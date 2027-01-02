"""Tests for the portable Integration Admission planner."""

from __future__ import annotations

import importlib.util
import itertools
import json
import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts/ci/integration_admission.py"
SPEC = importlib.util.spec_from_file_location("integration_admission", MODULE_PATH)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)


NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=UTC)
PRODUCER = "a" * 40


def stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def evidence_item(**changes) -> dict:
    """One synthetic, currently valid result. `changes` overrides or, with None, removes."""
    item = {
        "schema_version": 2, "repository": "o/r", "installation_id": "7", "tree_oid": "tree",
        "test_contract_digest": "contract", "producer_version": PRODUCER, "surface": "api",
        "input_closure_digest": "input", "execution_environment": "unspecified",
        "verdict": "executed_pass", "issued_at": stamp(NOW - timedelta(hours=1)),
        "expires_at": stamp(NOW + timedelta(days=1)), "run_id": "101", "run_attempt": 1,
    }
    item.update(changes)
    return {key: value for key, value in item.items() if value is not None}


def judge(evidence: dict, **changes):
    arguments = {
        "repository": "o/r", "installation_id": "7", "tree_oid": "tree", "contract": "contract",
        "surface": "api", "input_digest": "input", "accepted_producers": {PRODUCER}, "now": NOW,
    }
    return module.validate_evidence(evidence, **{**arguments, **changes})


def plan_for(root: Path, value: dict, changed: list[str], evidence=(), **changes) -> dict:
    arguments = {
        "repository": "o/r", "installation_id": "7", "tree_oid": "tree",
        "accepted_producers": {PRODUCER}, "now": NOW,
    }
    return module.build_plan(root, value, changed, list(evidence), **{**arguments, **changes})


def current_evidence(root: Path, value: dict, surface: str, **changes) -> dict:
    return evidence_item(**{
        "surface": surface, "test_contract_digest": module.contract_digest(value),
        "input_closure_digest": module.surface_input_digest(root, value, surface, module.git_files(root)),
        **changes,
    })


def config() -> dict:
    return {
        "schema_version": 1,
        "required_context": "Integration Admission",
        "unknown_paths": "block",
        "global_invalidators": ["lock"],
        "surfaces": {
            "api": {
                "paths": ["api/**"], "commands": ["test-api"], "depends_on": ["schema"],
                "invalidates": [], "inputs": ["shared/**"], "lane": "node",
                "working_directory": ".",
            },
            "schema": {
                "paths": ["db/**"], "commands": ["test-db"], "depends_on": [],
                "invalidates": ["api"], "inputs": [], "lane": "database",
                "working_directory": ".",
            },
        },
    }


def write_repo(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name, content in (("api/a.py", "x"), ("db/a.sql", "y"), ("shared/a", "z"), ("lock", "1")):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)


def test_dependency_and_invalidation_closure() -> None:
    affected, unknown = module.affected_surfaces(config(), ["db/new.sql"])
    assert affected == {"schema", "api"}
    assert unknown == []


def test_global_invalidator_selects_every_surface() -> None:
    affected, unknown = module.affected_surfaces(config(), ["lock"])
    assert affected == {"schema", "api"}
    assert unknown == []


def test_unknown_path_blocks() -> None:
    affected, unknown = module.affected_surfaces(config(), ["mystery/file"])
    assert affected == set()
    assert unknown == ["mystery/file"]


def test_unknown_path_can_conservatively_select_all() -> None:
    value = config()
    value["unknown_paths"] = "all"
    affected, unknown = module.affected_surfaces(value, ["mystery/file"])
    assert affected == {"schema", "api"}
    assert unknown == []


def test_config_rejects_unknown_surface_reference(tmp_path: Path) -> None:
    value = config()
    value["surfaces"]["api"]["depends_on"] = ["missing"]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(value))
    with pytest.raises(module.AdmissionError, match="unknown surfaces"):
        module.load_config(path)


def test_config_rejects_dependency_cycle(tmp_path: Path) -> None:
    value = config()
    value["surfaces"]["schema"]["depends_on"] = ["api"]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(value))
    with pytest.raises(module.AdmissionError, match="cycle"):
        module.load_config(path)


def test_exact_and_composed_evidence_are_distinct(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    contract = module.contract_digest(value)
    input_digest = module.surface_input_digest(tmp_path, value, "api", module.git_files(tmp_path))
    evidence = current_evidence(tmp_path, value, "api", tree_oid="old")
    composed = judge(evidence, tree_oid="new", contract=contract, input_digest=input_digest)
    exact = judge({**evidence, "tree_oid": "new"}, tree_oid="new", contract=contract, input_digest=input_digest)
    assert composed == module.EvidenceDecision(True, "composed input closure")
    assert exact == module.EvidenceDecision(True, "exact tree")


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("repository", "other/r", "repository mismatch"),
        ("installation_id", "8", "installation mismatch"),
        ("test_contract_digest", "old", "test contract mismatch"),
        ("producer_version", "bad", "producer not accepted"),
        ("surface", "web", "surface mismatch"),
        ("input_closure_digest", "old", "input closure mismatch"),
        ("execution_environment", "other-runner", "execution environment mismatch"),
        ("verdict", "reused_exact_pass", "evidence is not an executed pass"),
        ("verdict", "reused_composed_pass", "evidence is not an executed pass"),
        ("verdict", "cancelled", "evidence is not an executed pass"),
        ("verdict", "revoked", "evidence is not an executed pass"),
    ],
)
def test_evidence_mismatch_fails_closed(field: str, value: str, reason: str) -> None:
    assert judge(evidence_item(**{field: value})) == module.EvidenceDecision(False, reason)


@pytest.mark.parametrize("tree_oid", ["tree", "another-tree"])
@pytest.mark.parametrize(
    ("issued_at", "expires_at", "reason"),
    [
        ("2020-01-01T00:00:00Z", "2020-01-02T00:00:00Z", "expired"),
        (stamp(NOW - timedelta(hours=1)), stamp(NOW), "expired"),
        (stamp(NOW + timedelta(hours=1)), stamp(NOW + timedelta(hours=2)), "issued in the future"),
        (stamp(NOW - timedelta(days=5)), stamp(NOW + timedelta(days=3)), "validity period too long"),
        (stamp(NOW), stamp(NOW - timedelta(seconds=1)), "malformed validity period"),
        ("2027-01-02", stamp(NOW + timedelta(hours=1)), "malformed validity period"),
        ("2027-01-02T11:00:00+00:00", stamp(NOW + timedelta(hours=1)), "malformed validity period"),
        ("2027-13-40T11:00:00Z", stamp(NOW + timedelta(hours=1)), "malformed validity period"),
    ],
)
def test_evidence_outside_its_validity_period_is_never_reused(
    tree_oid: str, issued_at: str, expires_at: str, reason: str
) -> None:
    # Both reuse modes share the rule: an exact tree does not excuse an old result.
    decision = judge(evidence_item(tree_oid=tree_oid, issued_at=issued_at, expires_at=expires_at))
    assert decision == module.EvidenceDecision(False, reason)


@pytest.mark.parametrize("field", sorted(module._EVIDENCE_FIELDS - {"schema_version"}))
def test_evidence_with_a_missing_field_is_never_reused(field: str) -> None:
    decision = judge(evidence_item(**{field: None}))
    assert decision == module.EvidenceDecision(False, f"missing fields: {[field]}")


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"reused_from": "101/1"}, "unknown fields"),
        ({"run_attempt": 0}, "malformed fields"),
        ({"run_attempt": True}, "malformed fields"),
        ({"run_attempt": "1"}, "malformed fields"),
        ({"run_id": "latest"}, "malformed fields"),
        ({"issued_at": 1}, "malformed fields"),
        ({"schema_version": 3}, "schema version mismatch"),
        ({"schema_version": "2"}, "schema version mismatch"),
        ({"schema_version": None}, "schema version mismatch"),
    ],
)
def test_malformed_second_hand_or_unknown_evidence_is_never_reused(changes: dict, reason: str) -> None:
    assert judge(evidence_item(**changes)) == module.EvidenceDecision(False, reason)


def test_evidence_written_before_expiry_existed_is_history_not_proof() -> None:
    legacy = {
        "schema_version": 1, "repository": "o/r", "installation_id": "7", "tree_oid": "tree",
        "test_contract_digest": "contract", "producer_version": PRODUCER, "surface": "api",
        "input_closure_digest": "input", "verdict": "executed_pass",
    }
    decision = judge(legacy)
    assert decision == module.EvidenceDecision(False, "evidence schema 1 has no expiry; kept as history only")


def test_producer_must_be_immutable_current_and_authenticated_where_required() -> None:
    moving = judge(evidence_item(producer_version="v1"), accepted_producers={"v1"})
    assert moving == module.EvidenceDecision(False, "producer is not immutable")
    item = evidence_item()
    for revoked in ({"101"}, {"101/1"}):
        assert judge(item, revoked_runs=revoked) == module.EvidenceDecision(False, "producer run revoked")
    assert judge(item, revoked_runs={"101/2", "202"}).reusable
    assert judge(item, authenticated=set()) == module.EvidenceDecision(False, "producer not authenticated")
    assert judge(item, authenticated={module.evidence_digest(item)}).reusable
    # A verified digest does not cover the same item with one field changed.
    altered = {**item, "run_attempt": 2}
    assert not judge(altered, authenticated={module.evidence_digest(item)}).reusable


def test_plan_reuses_exact_evidence_and_executes_remaining_lane(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    plan = plan_for(tmp_path, value, ["db/a.sql"], [current_evidence(tmp_path, value, "api")])
    assert plan["surfaces"]["api"]["verdict"] == "reused_exact_pass"
    assert plan["surfaces"]["schema"]["verdict"] == "execution_required"
    assert set(plan["lanes"]) == {"database"}


def test_plan_runs_fresh_checks_and_names_each_refused_item(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    expired = current_evidence(
        tmp_path, value, "api", issued_at="2020-01-01T00:00:00Z", expires_at="2020-01-02T00:00:00Z"
    )
    plan = plan_for(tmp_path, value, ["api/a.py"], [expired, {"surface": "api"}])
    assert plan["surfaces"]["api"]["verdict"] == "execution_required"
    assert plan["rejected_evidence"] == [
        {"surface": "api", "reason": "expired"}, {"surface": "api", "reason": "schema version mismatch"},
    ]


def test_input_change_invalidates_composed_evidence(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    evidence = current_evidence(tmp_path, value, "api", tree_oid="old")
    (tmp_path / "shared/a").write_text("changed")
    plan = plan_for(tmp_path, value, ["api/a.py"], [evidence], tree_oid="new")
    assert plan["surfaces"]["api"]["verdict"] == "execution_required"
    assert "node" in plan["lanes"]


def test_dependency_change_invalidates_composed_evidence(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    evidence = current_evidence(tmp_path, value, "api", tree_oid="old")
    (tmp_path / "db/a.sql").write_text("changed")
    plan = plan_for(tmp_path, value, ["db/a.sql"], [evidence], tree_oid="new")
    assert plan["surfaces"]["api"]["verdict"] == "execution_required"
    assert set(plan["lanes"]) == {"node", "database"}


def test_undeclared_file_change_invalidates_composed_evidence(tmp_path: Path) -> None:
    """A file no surface declares is part of every result's identity."""
    write_repo(tmp_path)
    value = {**config(), "unknown_paths": "all"}
    (tmp_path / "Makefile").write_text("one")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    evidence = current_evidence(tmp_path, value, "api", tree_oid="old")
    unchanged = plan_for(tmp_path, value, ["api/a.py"], [evidence], tree_oid="new")
    assert unchanged["surfaces"]["api"]["verdict"] == "reused_composed_pass"
    (tmp_path / "Makefile").write_text("two")
    plan = plan_for(tmp_path, value, ["Makefile"], [evidence], tree_oid="new")
    assert plan["surfaces"]["api"]["verdict"] == "execution_required"


def test_executable_mode_change_invalidates_composed_evidence(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    files = module.git_files(tmp_path)
    before = module.surface_input_digest(tmp_path, value, "api", files)
    subprocess.run(
        ["git", "update-index", "--chmod=+x", "api/a.py"], cwd=tmp_path, check=True
    )
    after = module.surface_input_digest(tmp_path, value, "api", module.git_files(tmp_path))
    assert after != before


def test_gitlink_oid_is_part_of_input_digest(tmp_path: Path) -> None:
    write_repo(tmp_path)
    value = config()
    value["surfaces"]["api"]["paths"].append("vendor/**")
    first = "1" * 40
    second = "2" * 40
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", "160000", first, "vendor/lib"],
        cwd=tmp_path, check=True,
    )
    before = module.surface_input_digest(tmp_path, value, "api", module.git_files(tmp_path))
    subprocess.run(
        ["git", "update-index", "--cacheinfo", "160000", second, "vendor/lib"],
        cwd=tmp_path, check=True,
    )
    after = module.surface_input_digest(tmp_path, value, "api", module.git_files(tmp_path))
    assert after != before


def graph(edges: dict[str, list[str]], lanes: dict[str, str] | None = None, **extra) -> dict:
    """Synthetic config: each surface owns `<name>/**` and depends on the listed surfaces."""
    return {
        "schema_version": 1, "required_context": "Integration Admission", "unknown_paths": "block",
        "global_invalidators": ["lock"],
        "surfaces": {
            name: {
                "paths": [f"{name}/**"], "commands": [f"check-{name}"], "depends_on": needs,
                "invalidates": [], "inputs": [], "lane": (lanes or {}).get(name, "one"),
                "working_directory": ".",
            }
            for name, needs in edges.items()
        },
        **extra,
    }


def write_graph(root: Path, value: dict) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    for name in value["surfaces"]:
        (root / name).mkdir()
        (root / name / "file").write_text(name)
    (root / "lock").write_text("1")
    subprocess.run(["git", "add", "."], cwd=root, check=True)


ORCHARD = {"apple": ["trellis"], "cherry": ["trellis"], "plum": ["trellis"], "quince": ["trellis"], "trellis": []}


def test_one_app_change_does_not_select_siblings_through_a_shared_prerequisite(tmp_path: Path) -> None:
    value = graph(ORCHARD)
    write_graph(tmp_path, value)
    plan = plan_for(tmp_path, value, ["apple/file"])
    assert plan["selection"] == {"test": ["apple"], "build": ["trellis"]}
    assert [(item["surface"], item["purpose"]) for item in plan["lanes"]["one"]] == [
        ("trellis", "build_prerequisite"), ("apple", "validate"),
    ]
    assert plan["surfaces"]["trellis"]["verdict"] == "prerequisite_only"
    assert {plan["surfaces"][name]["verdict"] for name in ("cherry", "plum", "quince")} == {"not_applicable"}

    shared = plan_for(tmp_path, value, ["trellis/file"])
    assert set(shared["selection"]["test"]) == set(ORCHARD)
    assert shared["selection"]["build"] == []


def test_prerequisites_run_before_dependants_whatever_their_names() -> None:
    surfaces = graph({"a": ["m", "z"], "m": ["z"], "z": []})["surfaces"]
    assert module.execution_order(surfaces, {"a", "m", "z"}) == ["z", "m", "a"]
    diamond = graph({"a": ["c", "b"], "b": ["zz"], "c": ["zz"], "zz": []})["surfaces"]
    assert module.execution_order(diamond, set(diamond)) == ["zz", "b", "c", "a"]


def test_each_lane_builds_the_prerequisites_that_live_in_another_lane(tmp_path: Path) -> None:
    """Lanes are separate clean checkouts, so they cannot share files."""
    value = graph({"app": ["zlib"], "other": ["zlib"], "zlib": []}, {"app": "first", "other": "second", "zlib": "third"})
    write_graph(tmp_path, value)
    one = plan_for(tmp_path, value, ["app/file"])
    assert {lane: [item["surface"] for item in work] for lane, work in one["lanes"].items()} == {
        "first": ["zlib", "app"]
    }
    every = plan_for(tmp_path, value, ["zlib/file"])
    assert {lane: [item["surface"] for item in work] for lane, work in every["lanes"].items()} == {
        "first": ["zlib", "app"], "second": ["zlib", "other"], "third": ["zlib"],
    }


def test_reused_prerequisite_is_rebuilt_when_a_dependant_still_runs(tmp_path: Path) -> None:
    """A reused pass says the prerequisite works. It does not put its output on this runner."""
    value = graph({"app": ["zlib"], "zlib": []})
    write_graph(tmp_path, value)
    plan = plan_for(tmp_path, value, ["zlib/file"], [current_evidence(tmp_path, value, "zlib")])
    assert plan["surfaces"]["zlib"]["verdict"] == "reused_exact_pass"
    assert [(item["surface"], item["purpose"]) for item in plan["lanes"]["one"]] == [
        ("zlib", "build_prerequisite"), ("app", "validate"),
    ]


def test_reused_dependant_needs_no_prerequisite_work(tmp_path: Path) -> None:
    value = graph({"app": ["zlib"], "zlib": []})
    write_graph(tmp_path, value)
    plan = plan_for(tmp_path, value, ["app/file"], [current_evidence(tmp_path, value, "app")])
    assert plan["lanes"] == {}
    assert plan["surfaces"]["zlib"] == {"verdict": "not_applicable", "reason": "prerequisite output not needed"}


def test_blocked_plan_offers_no_work_and_no_partial_selection(tmp_path: Path) -> None:
    value = graph(ORCHARD)
    write_graph(tmp_path, value)
    plan = plan_for(tmp_path, value, ["apple/file", "mystery"], [current_evidence(tmp_path, value, "apple")])
    assert plan["blocked"] is True
    assert plan["full_validation_required"] is True
    assert plan["unknown_files"] == ["mystery"]
    assert plan["lanes"] == {}
    assert plan["selection"] == {"test": [], "build": []}
    assert {item["verdict"] for item in plan["surfaces"].values()} == {"blocked"}


def test_empty_and_lockfile_changes(tmp_path: Path) -> None:
    value = graph(ORCHARD)
    write_graph(tmp_path, value)
    empty = plan_for(tmp_path, value, [])
    assert (empty["blocked"], empty["lanes"]) == (False, {})
    assert set(plan_for(tmp_path, value, ["lock"])["selection"]["test"]) == set(ORCHARD)


def test_declared_input_selects_its_surface_even_when_another_surface_owns_the_file() -> None:
    value = config()
    value["surfaces"]["schema"]["paths"].append("shared/**")
    affected, unknown = module.affected_surfaces(value, ["shared/a"])
    assert affected == {"api", "schema"}
    value["surfaces"]["api"]["depends_on"] = []
    value["surfaces"]["schema"]["invalidates"] = []
    assert module.affected_surfaces(value, ["shared/a"]) == ({"api", "schema"}, [])
    # Declaring an input does not map it, so an otherwise unowned file still blocks.
    assert module.affected_surfaces(config(), ["shared/a"])[1] == ["shared/a"]


def _reference_selection(edges: dict[str, list[str]], changed: str) -> tuple[set[str], set[str]]:
    """The rule restated by path search instead of closure, as an independent check."""
    def needs(name: str) -> set[str]:
        return {name}.union(*(needs(item) for item in edges[name]))
    test = {name for name in edges if changed in needs(name)}
    return test, set().union(*(needs(name) for name in test)) - test


def test_selection_matches_an_independent_model_on_random_graphs() -> None:
    rng = random.Random(20270102)
    for _ in range(300):
        names = [f"s{index}" for index in range(rng.randint(1, 9))]
        rng.shuffle(names)
        edges = {name: rng.sample(names[:index], rng.randint(0, min(3, index))) for index, name in enumerate(names)}
        value = graph(edges)
        for changed in names:
            selection = module.select_surfaces(value, [f"{changed}/file"])
            assert (set(selection.test), set(selection.build)) == _reference_selection(edges, changed), (edges, changed)
            order = module.execution_order(value["surfaces"], selection.test | selection.build)
            for earlier, later in itertools.combinations(order, 2):
                assert later not in edges[earlier]


def _run_cli(root: Path, value: dict, *extra: str) -> tuple[int, dict]:
    (root.parent / "config.json").write_text(json.dumps(value))
    output = root.parent / "plan.json"
    output.unlink(missing_ok=True)
    status = module.main([
        "--config", str(root.parent / "config.json"), "--root", str(root), "plan",
        "--repository", "o/r", "--installation-id", "7", "--tree-oid", "tree",
        "--accepted-producer", PRODUCER, "--output", str(output), *extra,
    ])
    return status, json.loads(output.read_text()) if output.exists() else {}


def test_unreadable_evidence_leads_to_fresh_checks_not_an_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    value = graph({"app": []})
    write_graph(root, value)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "0.json").write_text("{not json")
    (evidence / "1.json").write_text("[]")
    (evidence / "2.json").write_bytes(b"\xff\xfe")
    (evidence / "3.json").write_text(json.dumps({"surface": ["app"]}))
    status, plan = _run_cli(root, value, "--changed-file", "app/file", "--evidence-dir", str(evidence))
    assert status == 0
    assert plan["surfaces"]["app"]["verdict"] == "execution_required"
    assert [item["reason"] for item in plan["rejected_evidence"]] == [
        "unreadable evidence file 0.json", "unreadable evidence file 1.json",
        "unreadable evidence file 2.json", "surface mismatch",
    ]


def test_cli_uses_this_machines_clock_and_the_callers_trust_lists(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    value = graph({"app": []})
    write_graph(root, value)
    issued = datetime.now(UTC)
    item = current_evidence(
        root, value, "app", issued_at=stamp(issued), expires_at=stamp(issued + timedelta(hours=1)),
        execution_environment="runner-a",
    )
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "0.json").write_text(json.dumps(item))
    trusted, revoked = tmp_path / "trusted.json", tmp_path / "revoked.json"
    trusted.write_text(json.dumps([module.evidence_digest(item)]))
    revoked.write_text("[]")
    arguments = (
        "--changed-file", "app/file", "--evidence-dir", str(evidence), "--execution-environment", "runner-a",
        "--authenticated-evidence-json", str(trusted), "--revoked-runs-json", str(revoked),
    )
    assert _run_cli(root, value, *arguments)[1]["surfaces"]["app"]["verdict"] == "reused_exact_pass"
    revoked.write_text('["101/1"]')
    assert _run_cli(root, value, *arguments)[1]["rejected_evidence"] == [
        {"surface": "app", "reason": "producer run revoked"}
    ]
    revoked.write_text("[]")
    trusted.write_text("[]")
    assert _run_cli(root, value, *arguments)[1]["rejected_evidence"] == [
        {"surface": "app", "reason": "producer not authenticated"}
    ]
    # An unreadable trust list stops planning. It never counts as an empty one.
    revoked.write_text("{")
    assert _run_cli(root, value, *arguments) == (2, {})
