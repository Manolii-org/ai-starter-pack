"""Trusted automation controller: ordering, holds, receipts and isolation."""

import importlib.util
import json
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
import codex_automation_worker as worker

REAL_CLAIM = worker.custody.claim

@pytest.fixture(autouse=True)
def _runner_temp(monkeypatch, tmp_path_factory):
    """Actions always sets RUNNER_TEMP; the claim ledger lives under it."""
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path_factory.mktemp("runner-temp")))


TARGET = {"repository": "example/automation", "pull_request": 7, "base_sha": "b" * 40,
          "head_sha": "a" * 40, "operation": "assessment", "request_run_id": 11,
          "request_run_attempt": 1, "request_workflow_id": 5, "request_artifact_id": 9,
          "head_ref": "feature"}
COMPLETION = {"model": "gpt-6.2-sol", "model_verification": "provider_reported",
              "usage": {"input_tokens": 10, "output_tokens": 2, "cached_input_tokens": 0},
              "input_chars": 40, "observed_at": "2026-11-14T03:30:00Z"}


class FakeGitHub:
    token = "fixture"
    repository = TARGET["repository"]


class FakeBroker:
    def __init__(self, completions, terminal=None):
        self.completions, self.terminal_error = completions, terminal

    def audit(self):
        return {"text_completions": list(self.completions)}


@pytest.fixture
def harness(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(worker.profiles, "select_automation",
                        lambda repo, role: events.append(("consent", role)) or {"role": role})
    monkeypatch.setattr(worker.custody, "claim",
                        lambda *a, **k: events.append(("claim", a[1]["operation"])) or "ack")

    @contextmanager
    def session(assignment, repo, role, **_kwargs):
        events.append(("session", role))
        yield {"fixture": True}, {}

    terminal = {}

    @contextmanager
    def serve(path, subscription, **kwargs):
        assert kwargs["text_only"] is True
        events.append(("broker", kwargs["expected_effort"]))
        yield FakeBroker([COMPLETION], terminal.get("value"))

    monkeypatch.setattr(worker, "serve", serve)
    monkeypatch.setattr(worker, "Subscription", lambda auth: auth)
    outputs = {"assessment": {"status": "completed", "pass": "assessment",
                              "ran": {"skills": ["scope-adherence"], "agents": []},
                              "candidates": {"scope-adherence.json": {"source": "scope-adherence", "findings": []}}},
               "judge": {"status": "completed", "pass": "judge",
                         "publication": [{"action": "review", "event": "COMMENT", "surviving": []}]}}

    def guest(image, source, broker_dir, context_file, candidates, value, *, seconds):
        events.append(("guest", value["role"]))
        assert oct(Path(context_file).stat().st_mode & 0o777) == "0o444"
        assert json.loads(Path(context_file).read_text())["role"] == value["role"]
        events.append(("roster", value["role"], tuple(value["selected_roles"])))
        if value["role"] == "judge":
            assert (candidates / "scope-adherence.json").exists()
        return outputs[value["role"]]

    def run(**changes):
        kwargs = {"run_id": 31, "run_attempt": 1, "workflow_sha": "c" * 40, "guest": guest,
                  "session": session, "image_builder": lambda d: "sha256:" + "1" * 64,
                  "source_loader": lambda d, t, token: (d / "source.git", ["policy.py"])}
        kwargs.update(changes)
        return worker.execute(FakeGitHub(), dict(TARGET), tmp_path, **kwargs)

    return run, events, outputs, terminal


def test_consent_precedes_custody_which_precedes_any_model_work(harness):
    run, events, _, _ = harness
    result, rows = run()
    assert result["state"] == "completed" and result["publication"][0]["event"] == "COMMENT"
    kinds = [e[0] for e in events]
    assert kinds.index("claim") > kinds.index("consent") and kinds.index("claim") < kinds.index("session")
    assert [e for e in events if e[0] == "guest"] == [("guest", "assessment"), ("guest", "judge")]
    assert [r["role"] for r in rows] == ["assessment", "judge"]
    assert all(r["transport"] == "subscription_broker" and r["cost_usd"] is None for r in rows)
    assert {r["workflow_sha"] for r in rows} == {"c" * 40} and rows[0]["run_id"] == 31


def test_missing_consent_never_claims_custody_or_reaches_a_model(harness, monkeypatch):
    run, events, _, _ = harness
    def refuse(repo, role):
        raise worker.profiles.ProfileError("automation_consent_missing")
    monkeypatch.setattr(worker.profiles, "select_automation", refuse)
    result, rows = run()
    assert result == {"state": "blocked_credentials", "reason": "automation_consent_missing"} and rows == []
    assert events == []


def test_prior_custody_holds_without_session_or_guest(harness, monkeypatch):
    run, events, _, _ = harness
    def held(*a, **k):
        raise worker.custody.CustodyHold("prior_execution_claim")
    monkeypatch.setattr(worker.custody, "claim", held)
    result, _ = run()
    assert result["state"] == "held" and not any(e[0] in {"session", "guest"} for e in events)


def test_an_unconfirmed_claim_holds_but_is_recorded_for_release(harness, monkeypatch, tmp_path):
    run, events, _, _ = harness
    def unconfirmed(*a, **k):
        raise worker.custody.ClaimUnconfirmed("execution_claim_ack_unknown")
    monkeypatch.setattr(worker.custody, "claim", unconfirmed)
    result, rows = run()
    assert result == {"state": "held", "reason": "execution_claim_ack_unknown"} and rows == []
    assert not any(e[0] in {"session", "guest"} for e in events)
    assert worker._claimed() == ["assessment"]


def test_a_plain_custody_hold_records_no_claim(harness, monkeypatch):
    run, _, _, _ = harness
    def held(*a, **k):
        raise worker.custody.CustodyHold("execution_already_claimed")
    monkeypatch.setattr(worker.custody, "claim", held)
    run()
    assert worker._claimed() == []


def test_held_assessment_never_runs_the_judge(harness):
    run, events, outputs, _ = harness
    outputs["assessment"] = {"status": "held", "reason": "stage_failed:run-specialists.py"}
    result, rows = run()
    assert result["state"] == "held" and ("guest", "judge") not in events
    assert len(rows) == 1  # the spent assessment completion is still measured


def test_quota_exhaustion_is_blocked_not_retried(harness):
    run, events, _, terminal = harness
    terminal["value"] = "subscription_quota_exhausted"
    result, _ = run()
    assert result["state"] == "blocked_quota" and [e for e in events if e[0] == "guest"] == [("guest", "assessment")]


@pytest.mark.parametrize("name", ["../escape.json", "a b.json", "x.py"])
def test_guest_candidate_names_cannot_escape_the_handoff_directory(harness, name):
    run, _, outputs, _ = harness
    outputs["assessment"]["candidates"] = {name: {}}
    result, _ = run()
    assert (result["state"], result["reason"]) == ("failed", "candidate_name_invalid")


def test_empty_diff_completes_without_model_work(harness):
    run, events, _, _ = harness
    result, rows = run(source_loader=lambda d, t, token: (d, []))
    assert result["reason"] == "empty_diff" and rows == [] and not any(e[0] == "session" for e in events)


def test_guest_container_is_networkless_read_only_and_credential_free(tmp_path):
    value = worker.context_document(TARGET, worker.policy(), "assessment", 31, 1)
    args = worker.guest_args("sha256:" + "1" * 64, "n", tmp_path / "s", tmp_path / "b",
                             tmp_path / "c.json", None, value)
    joined = " ".join(args)
    assert args[args.index("--network") + 1] == "none" and "--read-only" in args
    assert "dst=/input/repo,readonly" in joined and "dst=/input/codex-automation.json,readonly" in joined
    assert "TOKEN" not in joined and "AUTH" not in joined and "DOPPLER" not in joined
    assert "--env HTTPS_PROXY=" in joined and "/input/candidates" not in joined


def test_policy_roster_excludes_security_and_restricted_roles():
    config = worker.policy()
    for name in config["roster"]:
        path = ROOT / ".claude/agents" / f"{name}.md"
        path = path if path.exists() else ROOT / ".claude/skills" / name / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        assert "required_security_review: true" not in text and "data_sensitivity: restricted" not in text


@pytest.mark.parametrize("change", [{"schema": "x"}, {"roster": []}, {"roster": ["Bad Name"]},
                                    {"data_sensitivity": "restricted"}, {"data_sensitivity": "public"},
                                    {"max_requests": 0},
                                    {"reasoning_effort": "low"}])
def test_invalid_controller_policy_is_refused(monkeypatch, tmp_path, change):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), **change}))
    monkeypatch.setattr(worker, "CONFIG", path)
    with pytest.raises(worker.Incomplete):
        worker.policy()


def test_disabled_controller_admits_nothing(monkeypatch):
    monkeypatch.delenv("CODEX_AUTOMATION_ENABLED", raising=False)
    assert worker.prepare(object(), {}) is None


def test_advisory_comment_is_marked_and_bounded():
    body = worker.comment_body(TARGET, {"state": "completed", "reason": "adjudicated", "publication": [
        {"action": "review", "event": "REQUEST_CHANGES",
         "surviving": [{"file": "p.py", "line": 1, "message": "x" * 1000}] * 30}]})
    assert body.startswith(worker.MARKER) and body.count("\n- p.py:1 ") == 20 and "x" * 301 not in body


@pytest.mark.parametrize("coverage,partial", [({"adjudicated": True}, False), ({"adjudicated": False}, True),
                                              ({}, True), (None, True)])
def test_partial_review_is_not_shown_as_the_whole_review(coverage, partial):
    body = worker.comment_body(TARGET, {
        "state": "completed", "reason": "adjudicated", "passes": {"judge": {"coverage": coverage}},
        "publication": [{"action": "review", "event": "COMMENT",
                         "surviving": [{"file": "p.py", "line": 1, "message": "m"}]}]})
    assert ("**Partial review:**" in body) is partial and "\n- p.py:1 m" in body


def test_workflow_is_default_off_trusted_checkout_and_secret_free():
    text = (ROOT / ".github/workflows/codex-automation-worker.yml").read_text()
    flow = yaml.safe_load(text)
    on = flow.get("on", flow.get(True))
    assert on["workflow_run"]["workflows"] == ["Codex Automation Request"]
    job = flow["jobs"]["execute"]
    assert "vars.CODEX_AUTOMATION_ENABLED == 'true'" in job["if"]
    checkout = job["steps"][0]["with"]
    assert checkout["ref"] == "${{ github.workflow_sha }}" and checkout["persist-credentials"] is False
    # Least privilege (zizmor excessive-permissions): nothing at workflow level.
    assert flow["permissions"] == {}
    assert flow["jobs"]["execute"]["permissions"] == {
        "contents": "read", "actions": "read", "pull-requests": "write", "issues": "write", "statuses": "write"}
    # The editor job never sees a secret; only the separate publisher holds one.
    execute_text = yaml.safe_dump(flow["jobs"]["execute"])
    assert "secrets." not in execute_text
    publish = flow["jobs"]["publish_fix"]
    assert publish["needs"] == "execute" and "vars.CODEX_AUTOMATION_PUBLISH == 'true'" in publish["if"]
    assert set(re.findall(r"secrets\.([A-Z_]+)", text)) == {"CODEX_AUTOMATION_PUBLISH_TOKEN",
                                                             "MUSE_CODE_SUBSCRIPTION_KEY"}
    # Each secret stays in its own job: the publisher's token and the Muse key.
    assert set(re.findall(r"secrets\.([A-Z_]+)", yaml.safe_dump(publish))) == {"CODEX_AUTOMATION_PUBLISH_TOKEN"}
    muse = yaml.safe_dump(flow["jobs"]["muse_fallback"])
    assert set(re.findall(r"secrets\.([A-Z_]+)", muse)) == {"MUSE_CODE_SUBSCRIPTION_KEY"}
    assert publish["permissions"] == {"contents": "read", "pull-requests": "write", "issues": "write"}
    steps = {step.get("name"): step for step in publish["steps"]}
    run = steps["Publish once with the separate credential"]
    assert run["env"]["PUBLICATION_ADMITTED"] == "${{ steps.custody.outputs.skip == 'false' }}"
    assert run["run"] == "python3 -I trusted/scripts/ci/autofix-publish.py"
    assert steps["Native custody and hold admission"]["run"] == "bash trusted/scripts/ci/autofix-custody.sh"


@pytest.mark.parametrize("name", ["codex-automation-worker.yml", "codex-automation-worker-reusable.yml"])
def test_publisher_is_told_which_target_branch_was_admitted(name):
    jobs = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())["jobs"]
    assert jobs["execute"]["outputs"]["base_ref"] == "${{ steps.worker.outputs.base_ref }}"
    publish = next(s for s in jobs["publish_fix"]["steps"] if "autofix-publish.py" in s.get("run", ""))
    assert publish["env"]["EXPECTED_BASE_REF"] == "${{ needs.execute.outputs.base_ref }}"


@pytest.mark.parametrize("extra,expected", [({"base_ref": "staging"}, "staging"), ({}, "")])
def test_run_hands_the_admitted_target_branch_to_the_publisher(monkeypatch, tmp_path, extra, expected):
    packet = tmp_path / "packet"
    packet.mkdir()
    output = tmp_path / "output"
    for key, value in {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output), "GITHUB_RUN_ID": "1",
                       "GITHUB_RUN_ATTEMPT": "1", "GITHUB_WORKFLOW_SHA": "c" * 40,
                       "GITHUB_REPOSITORY": TARGET["repository"]}.items():
        monkeypatch.setenv(key, value)
    for key in ("CODEX_AUTOMATION_HOSTED", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(key, raising=False)
    (worker._state_dir() / "target.json").write_text(json.dumps({**TARGET, **extra}))
    monkeypatch.setattr(worker, "GitHub", lambda *identity: FakeGitHub())
    monkeypatch.setattr(worker, "execute", lambda *a, **k: (
        {"state": "completed", "autofix": {"packet_dir": str(packet)}}, []))
    assert worker.main(["worker", "run"]) == 0
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["packet"] and values["head_ref"] == TARGET["head_ref"] and values["base_ref"] == expected


def test_image_closure_includes_the_secret_shape_catalog_or_refuses(monkeypatch, tmp_path):
    captured = {}
    def docker(*args):
        captured["context"] = Path(args[-1])
        assert (captured["context"] / "opt/automation/.ai/security/token-shapes.json").is_file()
        assert (captured["context"] / "opt/automation/scripts/run-judge.py").is_file()
        (tmp_path / "image.id").write_text("sha256:" + "2" * 64)
        return ["true"], {}
    monkeypatch.setattr(worker, "docker", docker)
    assert worker.build_image(tmp_path) == "sha256:" + "2" * 64
    monkeypatch.setattr(worker, "CLOSURE_DATA", ("missing/catalog.json",))
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(worker.Incomplete, match="failed_install"):
        worker.build_image(other)


def test_failed_guest_still_measures_spent_completions(harness):
    run, _, _, _ = harness
    def explode(*a, **k):
        raise worker.Incomplete("failed_scan")
    result, rows = run(guest=explode)
    assert result["state"] == "failed" and len(rows) == 1 and rows[0]["role"] == "assessment"


def test_comment_neutralises_markdown_mentions_and_unknown_events():
    body = worker.comment_body(TARGET, {"state": "completed", "reason": "x`y", "publication": [
        {"action": "review", "event": "APPROVE\n@everyone",
         "surviving": [{"file": "a`b.py", "line": 1,
                        "message": "``` [click](https://evil.invalid) ![i](x) @org/team\nnext"}]}]})
    assert "@\u200borg/team" in body and "@org" not in body
    assert "](https" not in body and "\\[click\\]" in body and "```" not in body
    assert "UNKNOWN" in body and "APPROVE\n" not in body
    assert body.count("\n- ") == 1 and "\nnext" not in body


class PublishGitHub(FakeGitHub):
    def __init__(self, head, comments):
        self.head, self.comments, self.posted, self.statuses = head, comments, [], []
        self.repository = TARGET["repository"]

    def json(self, route, method="GET", data=None):
        if method == "POST":
            (self.statuses if route.startswith("/statuses/") else self.posted).append(data)
            return {}
        return {"state": "open", "head": {"sha": self.head}}

    def pages(self, route):
        return self.comments


@pytest.mark.parametrize(("head", "comments", "posts"), [
    ("a" * 40, [], 1),
    ("f" * 40, [], 0),
    ("a" * 40, [{"user": {"id": 41898282}, "body": worker.MARKER + "\n<!-- head=" + "a" * 40 + " -->"}], 0),
    ("a" * 40, [{"user": {"id": 5}, "body": worker.MARKER + "\n<!-- head=" + "a" * 40 + " -->"}], 1),
])
def test_publish_rechecks_head_and_dedupes_only_on_trusted_author(monkeypatch, tmp_path, head, comments, posts):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", TARGET["repository"])
    state = tmp_path / "codex-automation"
    (state / "result").mkdir(parents=True)
    (state / "target.json").write_text(json.dumps(TARGET))
    (state / "result/result.json").write_text(json.dumps({"state": "completed", "publication": []}))
    fake = PublishGitHub(head, comments)
    monkeypatch.setattr(worker, "GitHub", lambda repo, token: fake)
    assert worker.main(["x", "publish"]) == 0
    assert len(fake.posted) == posts
    # Publishing never touches the execution claim; the separate release step does.
    assert fake.statuses == []


def test_judge_context_expects_exactly_the_dispatched_roles(harness):
    """Found by a real-container run: a judge roster wider than the dispatched
    roles makes every undispatched role count as missing evidence."""
    run, events, outputs, _ = harness
    outputs["assessment"]["ran"] = {"skills": ["scope-adherence", "security-boundary-test"], "agents": ["systems-consistency"]}
    result, _ = run()
    rosters = {e[1]: e[2] for e in events if e[0] == "roster"}
    assert result["state"] == "completed"
    assert rosters["judge"] == ("scope-adherence", "security-boundary-test", "systems-consistency")
    assert set(rosters["assessment"]) == set(worker.policy()["roster"])


@pytest.mark.parametrize("ran", [{"skills": ["Bad Name"]}, {"agents": [1]}])
def test_invalid_dispatched_roles_fail_closed_before_the_judge(harness, ran):
    run, events, outputs, _ = harness
    outputs["assessment"]["ran"] = ran
    result, _ = run()
    assert result["reason"] == "dispatched_roles_invalid" and ("guest", "judge") not in events


def test_guest_image_closure_has_only_installed_third_party_imports():
    """Found by a real-container run: the image lacked PyYAML. Every non-stdlib
    import in the guest closure must be installed by the runtime Dockerfile."""
    import ast
    packages = {"yaml": "python3-yaml"}
    closure = ["scripts/run-pr-classifier.py", "scripts/run-specialists.py", "scripts/run-broad-agents.py",
               "scripts/run-judge.py", "scripts/ci/codex_automation_guest.py", "scripts/ci/codex_automation_adapter.py",
               "scripts/ci/codex_automation_context.py", "scripts/ci/codex_subscription_text.py",
               "scripts/ci/codex_text_response.py", "scripts/lib/subscription_guest.py",
               "scripts/lib/agent_capabilities.py", "scripts/lib/sast_evidence.py"]
    local = {p.stem for p in (ROOT / "scripts").rglob("*.py")} | {"lib", "ci"}
    found = set()
    for rel in closure:
        for node in ast.walk(ast.parse((ROOT / rel).read_text(encoding="utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) and node.module and node.level == 0 else [])
            found |= {n.split(".")[0] for n in names}
    third_party = found - set(sys.stdlib_module_names) - local
    assert third_party <= set(packages), third_party
    dockerfile = (ROOT / "scripts/ci/codex-automation-runtime/Dockerfile").read_text()
    for name in third_party:
        assert packages[name] in dockerfile
    assert "https://deb.debian.org" in dockerfile and "ARG APT_PROXY=DIRECT" in dockerfile


def test_a_capacity_refusal_names_its_condition_in_the_result_and_comment(harness):
    run, events, _, _ = harness

    @contextmanager
    def exhausted(assignment, repo, role, **_kwargs):
        raise worker.profiles.ProfileError("profile_capacity_exhausted", {
            "condition": "window_high", "window": "secondary", "used_percent": 84.0, "resets_at": 1800000000})
        yield  # pragma: no cover

    result, rows = run(session=exhausted)
    assert result["state"] == "blocked_quota" and result["reason"] == "profile_capacity_exhausted"
    assert result["capacity"]["condition"] == "window_high" and rows == []
    body = worker.comment_body(TARGET, result)
    assert "**Capacity check:** condition window\\_high · window secondary · used\\_percent 84.0" in body


def test_a_bare_profile_refusal_adds_no_capacity_field(harness):
    run, _, _, _ = harness

    @contextmanager
    def busy(assignment, repo, role, **_kwargs):
        raise worker.profiles.ProfileError("profile_session_busy")
        yield  # pragma: no cover

    result, _ = run(session=busy)
    assert result["state"] == "blocked_quota" and "capacity" not in result
    assert "Capacity check" not in worker.comment_body(TARGET, result)


def test_held_detail_is_retained_but_never_published():
    body = worker.comment_body(TARGET, {"state": "held", "reason": "stage_failed:run-pr-classifier.py",
                                        "passes": {"assessment": {"detail": "SECRET-LIKE-STDERR"}}})
    assert "SECRET-LIKE-STDERR" not in body



def enable_autofix(monkeypatch, tmp_path, *, rounds=0, admission=True, publish="true"):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), "autofix": True}))
    monkeypatch.setattr(worker, "CONFIG", path)
    monkeypatch.setenv("CODEX_AUTOMATION_PUBLISH", publish)
    monkeypatch.setattr(worker, "prior_autofix_rounds", lambda g, t: rounds)
    monkeypatch.setattr(worker, "editor_admission", lambda t: admission)


def test_autofix_is_off_by_default_and_never_claims_or_runs(harness):
    run, events, outputs, _ = harness
    outputs["judge"]["publication"] = [{"action": "review", "event": "COMMENT",
                                        "surviving": [{"file": "p.py", "line": 1, "message": "m"}]}]
    result, _ = run()
    assert "autofix" not in result and not any(e[1:] == ("autofix",) for e in events if len(e) > 1)
    assert worker.policy().get("autofix", False) is False


def test_autofix_runs_after_judge_with_its_own_consent_custody_and_receipts(harness, monkeypatch, tmp_path):
    run, events, outputs, _ = harness
    enable_autofix(monkeypatch, tmp_path)
    outputs["judge"]["publication"] = [{"action": "review", "event": "REQUEST_CHANGES", "surviving": [
        {"file": "p.py", "line": 2, "message": "wildcard accepted", "fix": "reject", "severity": "ERROR",
         "finding_id": "abc", "extra": "dropped"}]}]
    claims = []
    monkeypatch.setattr(worker.custody, "claim", lambda g, t, **k: claims.append(t["operation"]) or "ack")
    outputs["autofix"] = {"status": "completed", "pass": "autofix", "outcome": "no_safe_fix"}
    seen = {}

    result, rows = run(guest=lambda image, source, b, c, cand, value, *, seconds: (
        seen.setdefault(value["role"], json.loads((cand / "autofix-findings.json").read_text()) if value["role"] == "autofix" else None),
        outputs[value["role"]])[1])
    assert claims == ["assessment", "autofix"]
    assert ("consent", "autofix") in events
    assert seen["autofix"] == [{"file": "p.py", "line": 2, "severity": "ERROR", "message": "wildcard accepted",
                                "fix": "reject", "finding_id": "abc"}]
    assert result["autofix"] == {"outcome": "no_safe_fix"}
    assert [r["role"] for r in rows] == ["assessment", "judge", "autofix"]


def test_autofix_without_surviving_findings_spends_nothing(harness, monkeypatch, tmp_path):
    run, events, _, _ = harness
    enable_autofix(monkeypatch, tmp_path)
    result, rows = run()
    assert result["autofix"] == {"outcome": "nothing_to_fix"} and ("consent", "autofix") not in events
    assert [r["role"] for r in rows] == ["assessment", "judge"]


def test_autofix_consent_refusal_never_claims_custody(harness, monkeypatch, tmp_path):
    run, _, outputs, _ = harness
    enable_autofix(monkeypatch, tmp_path)
    outputs["judge"]["publication"] = [{"action": "review", "event": "COMMENT",
                                        "surviving": [{"file": "p.py", "line": 1, "message": "m"}]}]
    claims = []
    monkeypatch.setattr(worker.custody, "claim", lambda g, t, **k: claims.append(t["operation"]) or "ack")

    def consent(repo, role):
        if role == "autofix":
            raise worker.profiles.ProfileError("automation_role_not_consented")
        return {"role": role}
    monkeypatch.setattr(worker.profiles, "select_automation", consent)
    result, _ = run()
    assert result["autofix"] == {"outcome": "blocked_credentials", "reason": "automation_role_not_consented"}
    assert claims == ["assessment"]


@pytest.mark.parametrize("event", ["APPROVE", "UNKNOWN"])
def test_only_findings_from_a_blocking_or_comment_review_are_repairable(event):
    assert worker.surviving_findings([{"action": "review", "event": event,
                                       "surviving": [{"file": "p.py", "line": 1}]}]) == []
    assert worker.surviving_findings([{"action": "advisory", "detail": "x"}]) == []



FINDING_REVIEW = [{"action": "review", "event": "COMMENT", "surviving": [{"file": "p.py", "line": 1, "message": "m"}]}]


@pytest.mark.parametrize(("kwargs", "outcome"), [
    ({"publish": "false"}, {"outcome": "publication_disabled"}),
    ({"rounds": 1}, {"outcome": "round_cap_reached", "rounds": 1}),
    ({"rounds": None}, {"outcome": "held", "reason": "autofix_history_unverified"}),
    ({"admission": "editor_admission_held"}, {"outcome": "held", "reason": "editor_admission_held"}),
])
def test_autofix_preconditions_hold_before_consent_custody_or_model(harness, monkeypatch, tmp_path, kwargs, outcome):
    """Review P1/P2: no self-repair loop, no editor without publication, and the
    accepted custody/owner gate runs before any editor work."""
    run, events, outputs, _ = harness
    enable_autofix(monkeypatch, tmp_path, **kwargs)
    outputs["judge"]["publication"] = FINDING_REVIEW
    claims = []
    monkeypatch.setattr(worker.custody, "claim", lambda g, t, **k: claims.append(t["operation"]) or "ack")
    result, rows = run()
    assert result["autofix"] == outcome and result["publication"] == FINDING_REVIEW
    assert claims == ["assessment"] and ("consent", "autofix") not in events
    assert [r["role"] for r in rows] == ["assessment", "judge"]


def test_autofix_failure_never_discards_the_finished_judge_outcome(harness, monkeypatch, tmp_path):
    run, _, outputs, _ = harness
    enable_autofix(monkeypatch, tmp_path)
    outputs["judge"]["publication"] = FINDING_REVIEW
    def boom(*a, **k):
        raise OSError("custody POST failed")
    monkeypatch.setattr(worker.custody, "claim", lambda g, t, **k: boom() if t["operation"] == "autofix" else "ack")
    result, _ = run()
    assert result["state"] == "completed" and result["publication"] == FINDING_REVIEW
    assert result["autofix"] == {"outcome": "failed", "reason": "OSError"}


class CommitsGitHub(FakeGitHub):
    def __init__(self, messages):
        self.messages = messages

    def pages(self, route):
        assert route == "/pulls/7/commits"
        return [{"commit": {"message": m}} for m in self.messages]


def test_prior_rounds_count_only_autofix_commits():
    assert worker.prior_autofix_rounds(CommitsGitHub(["feat: x", "[autofix] a", "fix: [autofix] b"]), TARGET) == 1
    assert worker.prior_autofix_rounds(CommitsGitHub(["x"] * 250), TARGET) is None


def test_editor_admission_uses_the_accepted_custody_script(monkeypatch, tmp_path):
    seen = {}
    def fake_run(cmd, env, **kwargs):
        seen["cmd"], seen["env"] = cmd, env
        Path(env["GITHUB_OUTPUT"]).write_text("skip=false\n")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(worker.subprocess, "run", fake_run)
    assert worker.editor_admission(TARGET) is True
    assert seen["cmd"][1].endswith("scripts/ci/autofix-custody.sh")
    assert seen["env"]["EXPECTED_HEAD"] == TARGET["head_sha"] and seen["env"]["PR_NUMBER"] == "7"
    def held(cmd, env, **kwargs):
        Path(env["GITHUB_OUTPUT"]).write_text("skip=true\n")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(worker.subprocess, "run", held)
    assert worker.editor_admission(TARGET) == "editor_admission_held"



class CustodyGitHub:
    """Native-shaped reads for the real custody.claim (no mock of the claim)."""
    repository = TARGET["repository"]
    token = "fixture"

    def __init__(self):
        repo = {"id": 1, "full_name": self.repository}
        controller = {"id": 31, "path": worker.custody.WORKFLOW, "workflow_id": 3, "event": "workflow_run",
                      "head_sha": "c" * 40, "status": "in_progress", "conclusion": None,
                      "repository": repo, "head_repository": repo}
        producer = {"id": 11, "path": ".github/workflows/codex-automation-request.yml", "workflow_id": 9,
                    "event": "pull_request", "head_sha": TARGET["head_sha"], "status": "completed",
                    "conclusion": "success", "repository": repo, "head_repository": repo}
        self.data = {"": repo, "/actions/runs/31": controller, "/actions/runs/11": producer,
                     "/actions/workflows/codex-automation-worker.yml": {"id": 3, "path": worker.custody.WORKFLOW}}
        self.rows = []

    def json(self, route, *, method="GET", data=None):
        if method == "GET":
            return dict(self.data[route])
        row = {**data, "id": 25 + len(self.rows), "creator": {"id": worker.custody.BOT_ID}}
        self.rows.append(row)
        return dict(row)

    def pages(self, route):
        return [dict(r) for r in self.rows]


def test_real_custody_claim_authenticates_the_running_controller_not_the_producer(harness, monkeypatch, tmp_path):
    """Codex review P1: custody must bind the running worker run (run_id), not the
    completed request run; the worker suite previously mocked the claim."""
    _, events, _, _ = harness
    monkeypatch.setattr(worker.custody, "claim", REAL_CLAIM)
    fake = CustodyGitHub()
    result, _ = worker.execute(fake, dict(TARGET), tmp_path,
                                  run_id=31, run_attempt=1, workflow_sha="c" * 40,
                                  guest=lambda *a, **k: {"status": "held", "reason": "stop_after_claim"},
                                  session=harness_session(events),
                                  image_builder=lambda d: "sha256:" + "1" * 64,
                                  source_loader=lambda d, t, token: (d / "source.git", ["policy.py"]))
    assert result["reason"] == "stop_after_claim", result
    assert [r["context"] for r in fake.rows] == ["codex-automation-execution/assessment/pr-7"]
    assert fake.rows[0]["target_url"].endswith("/actions/runs/31")
    with pytest.raises(worker.custody.CustodyHold, match="execution_controller_refused"):
        REAL_CLAIM(CustodyGitHub(), {**TARGET, "operation": "assessment"}, producer_run_id=11,
                   workflow_sha="c" * 40, enabled=True)


def harness_session(events):
    @contextmanager
    def session(assignment, repo, role, **_kwargs):
        events.append(("session", role))
        yield {}, {}
    return session


class CountingBroker(FakeBroker):
    def audit(self):
        return {"requests": 3, "text_completions": list(self.completions)}


@pytest.mark.parametrize("outcome", ["held", "raises", "terminal"])
def test_unmeasured_requests_survive_every_exit_after_broker_execution(harness, monkeypatch, outcome):
    """Codex review P2: only the adjudicated path kept the unknown-outcome count."""
    run, _, _, _ = harness

    @contextmanager
    def serve(path, subscription, **kwargs):
        yield CountingBroker([COMPLETION], "upstream_withheld" if outcome == "terminal" else None)
    monkeypatch.setattr(worker, "serve", serve)

    def guest(*a, **k):
        if outcome == "raises":
            raise worker.Incomplete("failed_scan")
        return {"status": "held", "reason": "stop"} if outcome == "held" else {"status": "completed"}
    result, rows = run(guest=guest)
    assert result["state"] != "completed" and result["unmeasured_requests"] == {"assessment": 2}
    assert len(rows) == 1


def test_admitted_pr_title_and_body_reach_the_guest_as_a_read_only_mount(harness, tmp_path):
    run, _, _, _ = harness
    seen = {}

    def guest(image, source, broker_dir, context_file, candidates, value, *, seconds):
        meta = Path(context_file).with_name("pr-meta.json")
        seen["meta"] = json.loads(meta.read_text())
        seen["mode"] = oct(meta.stat().st_mode & 0o777)
        seen["args"] = worker.guest_args("sha256:" + "1" * 64, "n", source, broker_dir, context_file,
                                         candidates, value)
        return {"status": "held", "reason": "stop"}
    run(guest=guest, pr_meta={"title": "Fix origin check", "body": "Closes #1. " + "x" * 70000})
    assert seen["meta"]["title"] == "Fix origin check" and seen["meta"]["body"].startswith("Closes #1.")
    assert seen["meta"]["body"].endswith("[truncated]") and len(seen["meta"]["body"]) < 66 * 1024
    assert seen["mode"] == "0o444"
    assert any(a.endswith("dst=/input/pr-meta.json,readonly") for a in seen["args"])


class MetaGitHub:
    def __init__(self, head):
        self.head = head

    def json(self, route, method="GET", data=None):
        assert route == "/pulls/7"
        return {"title": "T", "body": None, "head": {"sha": self.head}}


def test_pr_metadata_is_bound_to_the_admitted_head():
    assert worker.pr_metadata(MetaGitHub(TARGET["head_sha"]), TARGET) == {"title": "T", "body": ""}
    with pytest.raises(worker.requests_.RequestRefused, match="superseded"):
        worker.pr_metadata(MetaGitHub("b" * 40), TARGET)


def test_pr_metadata_is_argv_and_env_safe():
    """Independent review P3: NUL/C0 controls and unpaired surrogates never reach
    the guest's argv/env (they would crash prepare or hold every stage)."""
    value = worker._bounded("a\x00b\x01c\td\ne\ud800f", 1024)
    assert value == "abc\td\ne?f"
    value.encode("utf-8")


def test_unwritable_pr_metadata_fails_the_run_instead_of_escaping(harness, monkeypatch):
    run, _, _, _ = harness
    def boom(directory, meta):
        raise OSError("disk full")
    monkeypatch.setattr(worker, "write_pr_meta", boom)
    result, _ = run()
    assert result["state"] == "failed" and result["reason"] == "disk full"


# Kept from the [autofix] commit c7abf3d (approach-independent accounting tests).
def test_quota_exhaustion_retains_unmeasured_request_counts(harness):
    """Review P2: even when a pass fails the accounting must survive — the
    terminal-result artifact is the only persisted proof the controller ran."""
    run, _, _, terminal = harness
    terminal["value"] = "subscription_quota_exhausted"
    result, _ = run()
    assert result["state"] == "blocked_quota"
    # Counts the finally block computed before broker.terminal_error returned.
    assert "unmeasured_requests" in result and "assessment" in result["unmeasured_requests"]


def test_held_assessment_retains_unmeasured_request_counts(harness):
    """Review P2: a held verification still owes the unknown-cost accounting
    the receipt schema records for every exit after broker execution."""
    run, _, outputs, _ = harness
    outputs["assessment"] = {"status": "held", "reason": "stage_failed"}
    result, _ = run()
    assert result["state"] == "held"
    assert "unmeasured_requests" in result and "assessment" in result["unmeasured_requests"]


def test_unmeasured_requests_omitted_when_no_broker_session_ran(harness, monkeypatch):
    """Pre-custody/empty-diff exits never reach the broker, so the empty
    accounting is the truthful record — not a populated per-role map."""
    run, events, _, _ = harness
    def refuse(*a, **k):
        events.append(("claim",))
        raise worker.custody.CustodyHold("execution_already_claimed")
    monkeypatch.setattr(worker.custody, "claim", refuse)
    result, _ = run()
    assert result["state"] == "held" and "unmeasured_requests" not in result


def test_automation_sources_and_tests_stay_admissible_to_the_review_guard():
    """A landing PR's whole diff is screened by the reviewers' strict guard; a
    credential-shaped fixture (e.g. `token = "<8+ chars>"`) refused every
    specialist on #347. Keep this surface admissible."""
    spec = importlib.util.spec_from_file_location("_judge_guard", ROOT / "scripts/run-judge.py")
    judge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(judge)
    paths = sorted((ROOT / "scripts/ci").glob("codex_automation_*.py")) + sorted(
        (ROOT / "tests").glob("test_codex_automation_*.py"))
    assert len(paths) >= 10
    for path in paths:
        judge._require_safe_packet({"source": path.read_text(encoding="utf-8")})


def test_session_waits_and_guest_runs_are_bounded_by_one_job_deadline(harness, monkeypatch):
    """CodeRabbit (#347): lock waits and guest time must fit the execute job."""
    run, events, _, _ = harness
    seen = []

    @contextmanager
    def session(assignment, repo, role, *, wait_seconds):
        seen.append(("wait", role, wait_seconds))
        yield {}, {}

    def guest(image, source, broker_dir, context_file, candidates, value, *, seconds):
        seen.append(("guest", value["role"], seconds))
        return {"status": "held", "reason": "stop"}
    now = worker.time.monotonic()
    result, _ = run(session=session, guest=guest, deadline=now + 600)
    waits = [s for s in seen if s[0] == "wait"]
    guests = [s for s in seen if s[0] == "guest"]
    assert waits and waits[0][2] <= 600 - worker.MIN_GUEST_SECONDS - worker.GUEST_MARGIN_SECONDS
    assert guests and guests[0][2] <= 600 - worker.GUEST_MARGIN_SECONDS
    with pytest.raises(worker.Incomplete, match="controller_time_budget_exhausted"):
        worker._wait_budget(worker.time.monotonic() + 100)
    with pytest.raises(worker.Incomplete, match="controller_time_budget_exhausted"):
        worker._guest_budget(worker.time.monotonic() + 100, worker.policy())


def test_receipts_are_checkpointed_after_each_pass(harness, tmp_path):
    run, _, _, _ = harness
    checkpoint = tmp_path / "inference-receipts.jsonl"
    snapshots = []

    def guest(image, source, broker_dir, context_file, candidates, value, *, seconds):
        snapshots.append(checkpoint.read_text().count("\n") if checkpoint.exists() else 0)
        if value["role"] == "assessment":
            return {"status": "completed", "pass": "assessment", "ran": {"skills": ["scope-adherence"], "agents": []},
                    "candidates": {"scope-adherence.json": {"source": "scope-adherence", "findings": []}}}
        return {"status": "completed", "pass": "judge", "publication": []}
    result, rows = run(guest=guest, checkpoint=checkpoint)
    # The Judge pass starts with the assessment receipt already persisted.
    assert snapshots == [0, 1] and checkpoint.read_text().count("\n") == len(rows) == 2


def test_audit_is_taken_after_the_broker_has_shut_down(harness, monkeypatch):
    run, _, _, _ = harness
    order = []

    class Late(FakeBroker):
        def audit(self):
            order.append("audit")
            return {"requests": 1, "text_completions": [COMPLETION]}

    @contextmanager
    def serve(path, subscription, **kwargs):
        try:
            yield Late([])
        finally:
            order.append("shutdown")
    monkeypatch.setattr(worker, "serve", serve)
    run(guest=lambda *a, **k: {"status": "held", "reason": "stop"})
    assert order == ["shutdown", "audit"]


def test_worker_count_probe_failure_does_not_crash_the_stage(monkeypatch):
    """Independent review (#347): the guarded per-role path writes markers; the
    worker-count probe must not raise before it."""
    import importlib.util as iu
    for name in ("run-specialists.py", "run-broad-agents.py"):
        source = (ROOT / "scripts" / name).read_text()
        assert "subscription = _subscription_required()\n    except (OSError, RuntimeError, ImportError):" in source


def _release(monkeypatch, tmp_path, claims, result=None):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", TARGET["repository"])
    state = tmp_path / "codex-automation"
    state.mkdir(parents=True)
    (state / "target.json").write_text(json.dumps(TARGET))
    if claims is not None:
        (state / "claims.json").write_text(json.dumps(claims))
    if result is not None:
        (state / "result").mkdir()
        (state / "result/result.json").write_text(json.dumps(result))
    fake = PublishGitHub(TARGET["head_sha"], [])
    monkeypatch.setattr(worker, "GitHub", lambda repo, token: fake)
    return worker.main(["x", "release"]), fake


def test_release_closes_only_the_claims_this_run_made(monkeypatch, tmp_path):
    code, fake = _release(monkeypatch, tmp_path, ["assessment", "autofix"], {"state": "completed"})
    assert code == 0 and fake.posted == []
    contexts = sorted(s["context"] for s in fake.statuses)
    assert contexts == [f"codex-automation-execution/{op}/pr-{TARGET['pull_request']}" for op in ("assessment", "autofix")]
    assert all(s["state"] == "success" and "(completed)" in s["description"]
               and "Not a review verdict" in s["description"] for s in fake.statuses)


@pytest.mark.parametrize("claims", [None, [], ["bogus"]])
def test_release_without_a_recorded_claim_writes_nothing(monkeypatch, tmp_path, claims):
    """A held or blocked run made no claim; releasing would permanently fence an unrun head."""
    code, fake = _release(monkeypatch, tmp_path, claims, {"state": "held"})
    assert code == 0 and fake.statuses == []


def test_release_after_a_crash_reports_no_result(monkeypatch, tmp_path):
    code, fake = _release(monkeypatch, tmp_path, ["assessment"])
    assert code == 0 and len(fake.statuses) == 1 and "(no result)" in fake.statuses[0]["description"]


def test_a_claim_is_recorded_only_after_it_is_acknowledged(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    worker._record_claim("assessment")
    worker._record_claim("assessment")
    assert worker._claimed() == ["assessment"]


def test_a_released_claim_still_fences_re_execution():
    class Rows:
        repository = TARGET["repository"]

        def pages(self, route):
            return [{"context": f"codex-automation-execution/{TARGET['operation']}/pr-{TARGET['pull_request']}",
                     "state": "success"}]
    with pytest.raises(worker.custody.CustodyHold, match="execution_already_claimed"):
        worker.custody.claim(Rows(), TARGET, producer_run_id=1, workflow_sha="a" * 40, enabled=True)


def test_an_acknowledged_claim_is_recorded_for_release(harness):
    run, *_ = harness
    run()
    assert worker._claimed() == ["assessment"]


def test_a_held_claim_is_not_recorded(harness, monkeypatch):
    run, *_ = harness
    def hold(*a, **k):
        raise worker.custody.CustodyHold("execution_already_claimed")
    monkeypatch.setattr(worker.custody, "claim", hold)
    result, _ = run()
    assert result["state"] == "held" and worker._claimed() == []


def _history(*messages):
    rows = [{"sha": "0" * 40, "commit": {"message": m}} for m in messages]
    rows[-1]["sha"] = TARGET["head_sha"]
    return rows


def _commit_message(monkeypatch, message):
    calls = []

    def json_(self, route, *args, **kwargs):
        calls.append(route)
        assert route == f"/commits/{TARGET['head_sha']}"
        return {"commit": {"message": message}}

    monkeypatch.setattr(FakeGitHub, "json", json_, raising=False)
    return calls


def test_independence_holds_a_codex_authored_change_before_consent(harness, monkeypatch):
    run, events, _, _ = harness
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "true")
    _commit_message(monkeypatch, "fix\n\nX-Originating-Agent: codex")
    result, rows = run(pr_meta={"title": "t", "body": "plain"})
    assert result == {"state": "held", "reason": "review_independence_wait", "authoring_provider": "codex"}
    assert events == [] and rows == []


def test_a_codex_authored_change_goes_to_muse_when_the_owner_lists_it(harness, monkeypatch):
    run, events, _, _ = harness
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "true")
    _commit_message(monkeypatch, "fix\n\nX-Originating-Agent: codex")
    monkeypatch.setattr(FakeGitHub, "pages", lambda self, route: _history(
        "start\n\nX-Originating-Agent: claude-web", "fix\n\nX-Originating-Agent: codex"), raising=False)
    original = worker.independence_hold
    monkeypatch.setattr(worker, "independence_hold", lambda g, t, c, m: original(
        g, t, {**c, "review_providers": ["codex", "muse_code"]}, m))
    result, rows = run(pr_meta={"title": "t", "body": "plain"})
    assert result["state"] == "held" and events == [] and rows == []
    assert worker.muse_handoff(TARGET, result)["muse_head_sha"] == TARGET["head_sha"]


CODEX = "fix\n\nX-Originating-Agent: codex"


class _History:
    def __init__(self, pages):
        self.rows, self.routes = pages, []

    def json(self, route):
        return {"commit": {"message": CODEX}}

    def pages(self, route):
        self.routes.append(route)
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


@pytest.mark.parametrize(("body", "pages", "handed_over"), [
    ("plain", _history(CODEX), True),
    ("plain", _history(*["start"] * 248, CODEX), True),
    # Muse wrote part of it: in the body, or in a commit before the head.
    ("X-Originating-Agent: muse", _history(CODEX), False),
    ("plain", _history("start\n\nX-Originating-Agent: muse", CODEX), False),
    ("plain", _history("start\n\nX-Originating-Agent: managed-cli", CODEX), False),
    # The history cannot be read completely.
    ("x" * 9 + worker.TRUNCATED, _history(CODEX), False),
    ("plain", _history(*["start"] * 249, CODEX), False),
    ("plain", [], False),
    ("plain", None, False),
    ("plain", [None], False),
    ("plain", [{"sha": TARGET["head_sha"], "commit": {}}], False),
    ("plain", [{"sha": "0" * 40, "commit": {"message": CODEX}}], False),
    ("plain", worker.Incomplete("github_rate_limited"), False),
    ("plain", OSError("reset"), False),
])
def test_muse_never_gets_a_change_it_may_have_written(body, pages, handed_over):
    github = _History(pages)
    held = worker.independence_hold(
        github, TARGET, {"review_providers": ["codex", "muse_code"]}, {"body": body})
    assert held["state"] == "held" and held["authoring_provider"] == "codex"
    assert bool(worker.muse_handoff(TARGET, held)) is handed_over


SECURITY_ROLES = ["security-boundary-test", "shell-security"]
CLAUDE = "start\n\nX-Originating-Agent: claude-web"


@pytest.mark.parametrize(("body", "pages", "admitted"), [
    ("plain", _history("by a person"), True),
    ("X-Originating-Agent: claude-web", _history(CLAUDE, "more"), True),
    ("X-Originating-Agent: muse", _history("more"), True),
    # Codex wrote part of it: in the body, the head commit or an earlier commit.
    ("X-Originating-Agent: codex", _history(CLAUDE), False),
    ("plain", _history(CLAUDE, CODEX), False),
    ("plain", _history(CODEX, CLAUDE), False),
    ("X-Authoring-Provider: codex", _history(CLAUDE), False),
    # The author cannot be named.
    ("X-Originating-Agent: managed-cli", _history(CLAUDE), False),
    ("plain", _history(CLAUDE, "[autofix] repair the check"), False),
    # The history or the description cannot be read completely.
    ("x" * 9 + worker.TRUNCATED, _history(CLAUDE), False),
    (None, _history(CLAUDE), False),
    ("plain", _history(*["start"] * 250), False),
    ("plain", [], False),
    ("plain", None, False),
    ("plain", worker.Incomplete("github_rate_limited"), False),
    ("plain", OSError("reset"), False),
])
def test_codex_never_security_reviews_a_change_it_may_have_written(body, pages, admitted):
    roles = worker.admitted_security_roles(
        _History(pages), TARGET, {"subscription_security_roles": SECURITY_ROLES}, {"body": body})
    assert list(roles) == (SECURITY_ROLES if admitted else [])


def test_security_roles_stay_held_when_the_description_was_not_read():
    config = {"subscription_security_roles": SECURITY_ROLES}
    assert worker.admitted_security_roles(_History(_history(CLAUDE)), TARGET, config, None) == ()


def test_an_owner_who_moves_no_security_role_reads_no_commit_history():
    github = _History(_history(CLAUDE))
    assert worker.admitted_security_roles(github, TARGET, {}, {"body": "plain"}) == () and github.routes == []


@pytest.mark.parametrize("bad", ["shell-security", ["shell-security"] * 2, ["sast-scan"], ["security-deep-dive"],
                                 ["scope-adherence"], [None], [{}], None], ids=repr)
def test_the_policy_refuses_a_security_role_that_cannot_run_here(bad, monkeypatch, tmp_path):
    value = json.loads(worker._policy_path().read_text(encoding="utf-8"))
    path = tmp_path / "policy.json"
    monkeypatch.setattr(worker, "_policy_path", lambda: path)
    path.write_text(json.dumps({**value, "subscription_security_roles": SECURITY_ROLES}))
    assert worker.policy()["subscription_security_roles"] == SECURITY_ROLES
    path.write_text(json.dumps({**value, "subscription_security_roles": bad}))
    with pytest.raises(worker.Incomplete, match="controller_policy_invalid"):
        worker.policy()


@pytest.mark.parametrize(("message", "admitted"), [(CLAUDE, ["shell-security"]), (CODEX, [])])
def test_only_the_assessment_context_carries_the_admitted_security_roles(harness, monkeypatch, message, admitted):
    run, _, outputs, _ = harness
    config = {**worker.policy(), "subscription_security_roles": ["shell-security"]}
    monkeypatch.setattr(worker, "policy", lambda: config)
    monkeypatch.setattr(FakeGitHub, "pages", lambda self, route: _history(message), raising=False)
    seen = {}

    def guest(image, source, broker_dir, context_file, candidates, value, *, seconds):
        seen[value["role"]] = value
        return outputs[value["role"]]
    result, _ = run(guest=guest, pr_meta={"title": "t", "body": "plain"})
    assert result["state"] == "completed"
    assert seen["assessment"]["subscription_security_roles"] == admitted
    assert seen["assessment"]["selected_roles"] == sorted([*config["roster"], *admitted])
    assert seen["judge"]["subscription_security_roles"] == []
    assert seen["judge"]["selected_roles"] == ["scope-adherence"]


def test_the_default_order_reads_no_commit_history():
    github = _History(_history(CODEX))
    worker.independence_hold(github, TARGET, {}, {"body": "plain"})
    assert github.routes == []


def test_independence_reviews_another_providers_change(harness, monkeypatch):
    run, events, _, _ = harness
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "true")
    _commit_message(monkeypatch, "fix\n\nX-Authoring-Provider: muse_code")
    result, _ = run(pr_meta={"title": "t", "body": "X-Originating-Agent: managed-cli"})
    assert result["state"] == "completed"


def test_independence_is_off_by_default(harness, monkeypatch):
    run, _, _, _ = harness
    monkeypatch.delenv("REVIEW_PROVIDER_FAILOVER_ENABLED", raising=False)
    calls = _commit_message(monkeypatch, "X-Originating-Agent: codex")
    result, _ = run(pr_meta={"title": "t", "body": "X-Originating-Agent: codex"})
    assert result["state"] == "completed" and calls == []


def test_independence_rejects_an_invalid_provider_order_after_admission(monkeypatch):
    class Commit:
        def json(self, route):
            return {"commit": {"message": "X-Originating-Agent: codex"}}

    with pytest.raises(worker.Incomplete, match="controller_policy_invalid"):
        worker.independence_hold(Commit(), TARGET, {"review_providers": ["codex", "codex"]}, {"body": ""})
    with pytest.raises(worker.Incomplete, match="controller_policy_invalid"):
        worker.independence_hold(Commit(), TARGET, {"review_providers": []}, {"body": ""})


def test_independence_hold_failure_persists_a_failed_result(harness, monkeypatch):
    """Incomplete raised inside independence_hold (rate limit, 5xx, oversized,
    or invalid policy) must still reach the existing result.json path so the
    release step fences the head and the next attempt is free to retry."""
    run, events, _, _ = harness
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "true")

    def explode(github, target, config, pr_meta):
        raise worker.Incomplete("github_rate_limited")
    monkeypatch.setattr(worker, "independence_hold", explode)
    result, rows = run(pr_meta={"title": "t", "body": "X-Originating-Agent: codex"})
    assert result == {"state": "failed", "reason": "github_rate_limited"} and rows == []
    assert events == []


@pytest.mark.parametrize("bad", [["codex", "codex"], [], [{}], [["codex"]], [None]])
def test_invalid_provider_order_is_a_failed_result_at_runtime(harness, monkeypatch, bad):
    """An invalid review_providers order reaches execute() as a failed result,
    including non-hashable elements that would crash set() in valid_order."""
    run, events, _, _ = harness
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "true")
    _commit_message(monkeypatch, "X-Originating-Agent: codex")
    original = worker.independence_hold
    monkeypatch.setattr(worker, "independence_hold",
                        lambda g, t, c, m: original(g, t, {**c, "review_providers": bad}, m))
    result, rows = run(pr_meta=None)
    assert result == {"state": "failed", "reason": "controller_policy_invalid"} and rows == []
    assert events == []


def test_revision_coverage_replays_all_outcomes(harness):
    run, _, outputs, _ = harness
    binding = {k: TARGET[k] for k in ("repository", "pull_request", "base_sha", "head_sha")}
    binding.update(controller_run_id=31, controller_run_attempt=1)
    proof = {"binding": binding, "completed_roles": ["scope-adherence"], "adjudicated": True}
    outputs["judge"]["coverage"] = proof

    result, _ = run()

    def observe():
        return worker.revision_coverage(TARGET, result, 31, 1)

    coverage = observe()
    assert coverage["status"] == "complete" and coverage["missing_roles"] == []
    assert all(coverage[k] == v for k, v in binding.items())
    for key, wrong in (("head_sha", "f" * 40), ("base_sha", "e" * 40), ("pull_request", 9),
                       ("repository", "other/repo"), ("controller_run_id", 32), ("controller_run_attempt", 2)):
        proof["binding"] = {**binding, key: wrong}
        assert observe()["reason"] == "revision_or_attempt_mismatch"
    proof["binding"] = binding
    proof["completed_roles"] = []
    assert observe()["missing_roles"] == ["scope-adherence"]
    proof["completed_roles"] = ["scope-adherence"]
    proof["adjudicated"] = False
    assert observe()["reason"] == "no_verified_review"
    del outputs["judge"]["coverage"]
    assert observe()["reason"] == "coverage_evidence_unavailable"


@pytest.mark.parametrize(("source", "reason"), [("classifier_manifest_invalid", "assessment_input_or_classifier_failed"),
                                               ("subscription_quota_exhausted", "subscription_quota_exhausted")])
def test_revision_coverage_refused_runs(harness, source, reason):
    run, _, outputs, terminal = harness
    if source == "classifier_manifest_invalid":
        outputs["assessment"] = {"status": "held", "reason": source}
    else:
        terminal["value"] = source
    result, _ = run()
    quota = worker.revision_coverage(TARGET, result, 31, 1)
    assert quota["status"] == "incomplete" and quota["reason"] == reason
    assert quota["selected_roles"] is None


def test_run_entry_retains_interrupted_revision_before_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "GitHub", lambda *_: FakeGitHub())
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", TARGET["repository"])
    monkeypatch.setenv("GITHUB_RUN_ID", "31")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_WORKFLOW_SHA", "c" * 40)
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(worker.hosted, "enabled", lambda: False)
    state = worker._state_dir()
    (state / "target.json").write_text(json.dumps(TARGET))
    path = state / "result/review-coverage.json"

    def interrupted(*args, **kwargs):
        assert json.loads(path.read_text())["reason"] == "interrupted"
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "execute", interrupted)
    with pytest.raises(KeyboardInterrupt):
        worker.main(["worker", "run"])
    assert json.loads(path.read_text())["head_sha"] == TARGET["head_sha"]
    monkeypatch.setattr(worker, "execute", lambda *args, **kw: ({"state": "blocked_credentials"}, []))
    assert worker.main(["worker", "run"]) == 0
    assert json.loads(path.read_text())["status"] == "incomplete"
    assert TARGET["base_sha"] in summary.read_text() and TARGET["head_sha"] in summary.read_text()


def test_admitted_request_leaves_coverage_before_worker_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "GitHub", lambda *_: FakeGitHub())
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_RUN_ID", "41")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    event = tmp_path / "event"
    event.write_text("{}")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setattr(worker, "prepare", lambda *_: TARGET)
    assert worker.main(["worker", "prepare"]) == 0
    coverage = json.loads((worker._state_dir() / "result/review-coverage.json").read_text())
    assert coverage["status"] == "incomplete" and coverage["controller_run_id"] == 41
    assert TARGET["head_sha"] in (tmp_path / "outputs").read_text()
    for filename in ("codex-automation-worker.yml", "codex-automation-worker-reusable.yml"):
        steps = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())["jobs"]["execute"]["steps"]
        upload = next(s for s in steps if s.get("name") == "Retain result and inference receipts")
        assert "steps.prepare.outputs.artifact" in upload["if"] and "always()" in upload["if"]


@pytest.mark.parametrize("result,handoff", [
    ({"state": "blocked_quota", "reason": "subscription_quota_exhausted"}, True),
    ({"state": "blocked_quota", "reason": "profile_capacity_exhausted"}, True),
    # A busy session is not low capacity: it clears on its own.
    ({"state": "blocked_quota", "reason": "profile_session_busy"}, False),
    ({"state": "blocked_credentials", "reason": "subscription_quota_exhausted"}, False),
    ({"state": "failed", "reason": "subscription_quota_exhausted"}, False),
    ({"state": "held", "reason": "diff_too_large"}, False),
    ({"state": "completed", "reason": "adjudicated"}, False),
    # Codex wrote the change: Muse stands in only when the owner lists it next.
    ({"state": "held", "reason": "review_independence_wait", "next_provider": "muse_code"}, True),
    ({"state": "held", "reason": "review_independence_wait", "next_provider": "claude"}, False),
    ({"state": "held", "reason": "review_independence_wait"}, False),
    ({"state": "held", "reason": "diff_too_large", "next_provider": "muse_code"}, False),
])
def test_muse_handoff_only_when_muse_may_stand_in(result, handoff):
    outputs = worker.muse_handoff(TARGET, result)
    if handoff:
        assert outputs == {"muse_fallback": "true", "muse_pr_number": str(TARGET["pull_request"]),
                           "muse_head_sha": TARGET["head_sha"], "muse_base_sha": TARGET["base_sha"]}
    else:
        assert outputs == {}


def test_muse_handoff_needs_exact_head_and_base_commits():
    low = {"state": "blocked_quota", "reason": "subscription_quota_exhausted"}
    for sha in ("", "abc", "A" * 40, "a" * 40 + "\n"):
        assert worker.muse_handoff({**TARGET, "head_sha": sha}, low) == {}
        assert worker.muse_handoff({**TARGET, "base_sha": sha}, low) == {}


def test_muse_handoff_never_crosses_an_owner_reduced_review_scope():
    low = {"state": "blocked_quota", "reason": "subscription_quota_exhausted"}
    assert worker.muse_handoff(TARGET, low, full_scope=False) == {}


@pytest.mark.parametrize("policy,full", [
    (lambda: {"review_exclude_paths": []}, True),
    (lambda: {}, True),
    (lambda: {"review_exclude_paths": ["docs/**"]}, False),
    (lambda: (_ for _ in ()).throw(worker.Incomplete("controller_policy_invalid")), False),
    (lambda: (_ for _ in ()).throw(OSError("missing")), False),
])
def test_run_muse_handoff_reads_the_owner_scope(monkeypatch, policy, full):
    monkeypatch.setattr(worker, "policy", policy)
    low = {"state": "blocked_quota", "reason": "subscription_quota_exhausted"}
    assert bool(worker.run_muse_handoff(TARGET, low)) is full
    own = {"state": "held", "reason": "review_independence_wait", "next_provider": "muse_code"}
    assert bool(worker.run_muse_handoff(TARGET, own)) is full


def test_run_muse_handoff_reads_no_policy_unless_muse_may_stand_in(monkeypatch):
    monkeypatch.setattr(worker, "policy", lambda: pytest.fail("policy read without a hand-off"))
    assert worker.run_muse_handoff(TARGET, {"state": "completed", "reason": "adjudicated"}) == {}


def test_run_entry_publishes_the_muse_handoff_with_the_state(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "GitHub", lambda *_: FakeGitHub())
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", TARGET["repository"])
    monkeypatch.setenv("GITHUB_RUN_ID", "31")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_WORKFLOW_SHA", "c" * 40)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(worker.hosted, "enabled", lambda: False)
    (worker._state_dir() / "target.json").write_text(json.dumps(TARGET))
    monkeypatch.setattr(worker, "execute", lambda *a, **k: (
        {"state": "blocked_quota", "reason": "subscription_quota_exhausted"}, []))
    monkeypatch.setattr(worker, "policy", lambda: {"review_exclude_paths": []})
    assert worker.main(["worker", "run"]) == 0
    lines = (tmp_path / "outputs").read_text().splitlines()
    assert "state=blocked_quota" in lines and "muse_fallback=true" in lines
    assert f"muse_head_sha={TARGET['head_sha']}" in lines
    assert f"muse_base_sha={TARGET['base_sha']}" in lines


def test_automation_workflows_expose_the_muse_handoff():
    for filename in ("codex-automation-worker.yml", "codex-automation-worker-reusable.yml"):
        data = yaml.safe_load((ROOT / ".github/workflows" / filename).read_text())
        outputs = data["jobs"]["execute"]["outputs"]
        for name in ("muse_fallback", "muse_pr_number", "muse_head_sha", "muse_base_sha"):
            assert outputs[name] == f"${{{{ steps.worker.outputs.{name} }}}}"
    reusable = yaml.safe_load((ROOT / ".github/workflows/codex-automation-worker-reusable.yml").read_text())
    exported = reusable[True]["workflow_call"]["outputs"]
    for name in ("muse_fallback", "muse_pr_number", "muse_head_sha", "muse_base_sha"):
        assert exported[name]["value"] == f"${{{{ jobs.execute.outputs.{name} }}}}"
    # Muse runs in the caller's own job, never inside the Codex automation job.
    assert set(reusable["jobs"]) == {"execute", "publish_fix"}
    template = yaml.safe_load((ROOT / ".github/workflows/codex-automation-worker.yml").read_text())
    job = template["jobs"]["muse_fallback"]
    assert job["uses"] == "$/.github/workflows/muse-fallback-review-reusable.yml"
    assert job["needs"] == "execute" and "needs.execute.outputs.muse_fallback == 'true'" in job["if"]
    assert "vars.MUSE_FALLBACK_ENABLED == 'true'" in job["if"]
    assert job["with"]["codex_unavailable"] is True
    # Muse reviews exactly the comparison Codex admitted.
    assert job["with"]["base_sha"] == "${{ needs.execute.outputs.muse_base_sha }}"
    assert job["with"]["pack_ref"] == "${{ github.workflow_sha }}"
    assert "MUSE_CODE_SUBSCRIPTION_KEY" not in str(template["jobs"]["execute"])
