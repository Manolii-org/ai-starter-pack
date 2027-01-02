"""Structural safety tests for the portable Integration Admission reusable."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/integration-admission-reusable.yml"


def load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_one_stable_aggregate_and_runtime_lane_matrix() -> None:
    jobs = load()["jobs"]
    assert jobs["integration-admission"]["name"] == "Integration Admission"
    assert jobs["execute"]["strategy"]["matrix"]["item"]
    assert jobs["execute"]["if"].startswith("${{")


def test_candidate_config_is_never_the_command_authority() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert 'git show "${BASE_SHA}:${CONFIG_PATH}"' in text
    assert "trusted-config.json" in text
    assert "repository: Manolii-org/ai-starter-pack" in text
    assert "${{ inputs.pack_ref }}" in text
    assert "sparse-checkout-cone-mode: false" in text
    assert "bootstrap=true" in text
    assert "BOOTSTRAP" in text
    assert "full 40-character Git object IDs" in text
    assert "persist-credentials: false" in text


def test_deployment_events_and_secrets_are_absent() -> None:
    data = load()
    # PyYAML's YAML 1.1 resolver parses the unquoted `on` key as boolean true.
    assert set(data.get("on", data.get(True))) == {"workflow_call"}
    assert data["permissions"] == {"contents": "read"}
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "deployment" not in text.lower()
    assert "secrets." not in text


def test_shadow_does_not_hide_test_failure() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert 'if [ "$EXECUTE_RESULT" != "success" ]' in text
    assert "verdict=executed_fail" in text


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _prepare_inputs(repo: Path, base: str, evidence: str) -> subprocess.CompletedProcess:
    step = next(s for s in load()["jobs"]["plan"]["steps"] if s.get("id") == "trusted-config")
    env = {
        **os.environ, "BASE_SHA": base, "HEAD_SHA": _git(repo, "rev-parse", "HEAD"),
        "CONFIG_PATH": "config.json", "SHADOW": "false", "EVIDENCE_BUNDLE_JSON": evidence,
        "GITHUB_OUTPUT": str(repo.parent / "output"),
    }
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]], cwd=repo, env=env, capture_output=True, text=True)


@pytest.mark.parametrize("as_symlink", [False, True])
def test_candidate_files_cannot_supply_evidence_or_planner_code(tmp_path: Path, as_symlink: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "config.json").write_text('{"trusted": true}\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")

    # The candidate commits forged evidence and modules that shadow the stdlib.
    forged = repo / ("elsewhere" if as_symlink else ".integration-admission") / "evidence"
    forged.mkdir(parents=True)
    (forged / "zz.json").write_text('{"verdict": "executed_pass"}\n')
    if as_symlink:
        (repo / ".integration-admission").symlink_to("elsewhere")
    for module in ("json", "pathlib"):
        (repo / f"{module}.py").write_text("raise SystemExit('candidate module imported')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "candidate")

    supplied = {"surface": "app", "verdict": "executed_pass"}
    result = _prepare_inputs(repo, base, json.dumps([supplied]))

    assert result.returncode == 0, result.stdout + result.stderr
    work = repo / ".integration-admission"
    assert not work.is_symlink()
    assert [p.name for p in (work / "evidence").iterdir()] == ["0000.json"]
    assert json.loads((work / "evidence/0000.json").read_text()) == supplied
    assert json.loads((work / "trusted-config.json").read_text()) == {"trusted": True}
    assert "json.py" in json.loads((work / "changed.json").read_text())


def test_inline_python_is_isolated_from_the_candidate_checkout() -> None:
    action = ROOT / ".github/actions/component-impact/action.yml"
    for path in (WORKFLOW, action):
        assert "python3 -c" not in path.read_text(encoding="utf-8"), path


class OfflineRun:
    """Run this workflow's own step scripts and job conditions against a local repository.

    Nothing is reimplemented except GitHub's expression lookup. Each lane gets its own clean
    clone, as it does on a hosted runner. Commands write to `log`, so an empty log proves
    that no command ran.
    """

    def __init__(self, tmp_path: Path, origin: Path) -> None:
        self.origin = origin
        self.home = tmp_path / "run"
        self.log = tmp_path / "commands.log"
        self.workflow = load()
        self.pack = ROOT
        call = self.workflow.get("on", self.workflow.get(True))["workflow_call"]["inputs"]
        self.defaults = {name: spec.get("default", "") for name, spec in call.items()}

    def _value(self, name: str):
        scope, _, key = name.partition(".")
        if scope == "needs":
            job, _, field = key.partition(".")
            result = self.jobs[job]
            return result["result"] if field == "result" else result["outputs"].get(field.partition(".")[2], "")
        if scope == "steps":
            step, _, field = key.partition(".outputs.")
            return self.steps.get(step, {}).get(field, "")
        return {"inputs": self.inputs, "github": {"repository": "example/orchard"}}[scope].get(key, "")

    def _expression(self, text: str):
        """Evaluate the small expression subset this workflow uses."""
        # Operators first: a substituted value may itself contain `&&`.
        body = re.sub(r"!(?!=)", " not ", text.strip()[3:-2].replace("&&", " and ").replace("||", " or "))
        python = re.sub(
            r"'[^']*'|\b(?:inputs|needs|steps|github)\.[\w.-]+",
            lambda found: found[0] if found[0][0] == "'" else repr(self._value(found[0])), body,
        )
        return eval(python, {"__builtins__": {}}, {})

    def _text(self, value) -> str:
        def render(found: re.Match) -> str:
            result = self._expression(found[0])
            return str(result).lower() if isinstance(result, bool) else str(result)
        return re.sub(r"\$\{\{.*?\}\}", render, str(value))

    def _shell(self, script: str, cwd: Path, env: dict[str, str]) -> tuple[int, dict[str, str]]:
        output = self.home / "github-output"
        output.write_text("")
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script], cwd=cwd, capture_output=True, text=True, timeout=60,
            env={
                **os.environ, **env, "GITHUB_OUTPUT": str(output), "COMMAND_LOG": str(self.log),
                "GITHUB_STEP_SUMMARY": str(self.home / "summary.md"),
            },
        )
        self.messages += result.stdout + result.stderr
        pairs = (line.partition("=") for line in output.read_text().splitlines())
        return result.returncode, {key: value for key, _, value in pairs}

    def _clone(self, name: str, *, depth: int | None = None) -> Path:
        target = self.home / name
        limit = [] if depth is None else ["--depth", str(depth)]
        subprocess.run(["git", "clone", "-q", *limit, f"file://{self.origin}", str(target)], check=True)
        if depth is None:
            _git(target, "checkout", "-q", self.inputs["head_sha"])
        return target

    def _plan(self, depth: int | None) -> dict:
        checkout = self._clone("plan", depth=depth)
        scripts = checkout / ".integration-admission-pack/scripts/ci"
        scripts.mkdir(parents=True)
        for name in ("integration_admission.py", "component_map.py"):
            shutil.copy(self.pack / "scripts/ci" / name, scripts)
        job = self.workflow["jobs"]["plan"]
        for step in job["steps"]:
            if "if" in step and not self._expression(step["if"]):
                continue
            if "run" in step:
                code, outputs = self._shell(step["run"], checkout, {k: self._text(v) for k, v in step["env"].items()})
            elif "component-impact" in step["uses"]:
                code, outputs = self._action(step["with"], checkout)
            else:
                continue
            self.steps.setdefault(step.get("id", step.get("name")), {}).update(outputs)
            if code:
                return {"result": "failure", "outputs": {}}
        self.checkout = checkout
        return {"result": "success", "outputs": {k: self._text(v) for k, v in job["outputs"].items()}}

    def _action(self, given: dict, checkout: Path) -> tuple[int, dict]:
        action = yaml.safe_load((ROOT / ".github/actions/component-impact/action.yml").read_text())
        values = {name: spec.get("default", "") for name, spec in action["inputs"].items()}
        values.update({name: self._text(value) for name, value in given.items()})
        step = action["runs"]["steps"][0]
        env = {key: values[value[len("${{ inputs."):-len(" }}")]] for key, value in step["env"].items()}
        return self._shell(step["run"], checkout, env)

    def _execute(self) -> dict:
        job = self.workflow["jobs"]["execute"]
        if self.jobs["plan"]["result"] != "success" or not self._expression(job["if"]):
            return {"result": "skipped", "outputs": {}}
        step = next(item for item in job["steps"] if "run" in item)
        codes = []
        for index, lane in enumerate(json.loads(self.jobs["plan"]["outputs"]["lanes"])):
            checkout = self._clone(f"lane-{index}")
            codes.append(self._shell(step["run"], checkout, {"WORK_JSON": json.dumps(lane["work"])})[0])
        return {"result": "failure" if any(codes) else "success", "outputs": {}}

    def __call__(self, base: str, head: str, *, depth: int | None = None, **inputs) -> tuple[str, int]:
        """Return the published verdict and the exit code of the required check."""
        shutil.rmtree(self.home, ignore_errors=True)
        self.home.mkdir()
        self.log.write_text("")
        self.messages, self.steps, self.jobs = "", {}, {}
        self.inputs = {
            **self.defaults, "base_sha": base, "head_sha": head, "installation_id": "7",
            "accepted_producer": "a" * 40, **inputs,
        }
        self.jobs["plan"] = self._plan(depth)
        self.jobs["execute"] = self._execute()
        step = self.workflow["jobs"]["integration-admission"]["steps"][0]
        code, outputs = self._shell(step["run"], self.home, {k: self._text(v) for k, v in step["env"].items()})
        return outputs.get("verdict", ""), code

    @property
    def ran(self) -> list[str]:
        return self.log.read_text().split()

    @property
    def plan(self) -> dict:
        return json.loads((self.home / "plan/.integration-admission/plan.json").read_text())


def _surface(name: str, *, needs=(), lane: str = "python", command: str | None = None) -> dict:
    return {
        "paths": [f"{name}/**"], "commands": [command or f'echo {name} >> "$COMMAND_LOG"'],
        "depends_on": list(needs), "lane": lane,
    }


ORCHARD = {
    "schema_version": 1, "required_context": "Integration Admission", "global_invalidators": ["config/**"],
    "surfaces": {
        "apple": _surface("apple", needs=["trellis"]), "plum": _surface("plum", needs=["trellis"]),
        "trellis": _surface("trellis"),
    },
}
CONFIG = "config/integration-admission.json"


def _commit(repo: Path, files: dict[str, str | None] | None = None, message: str = "change") -> str:
    """Write files (None deletes), commit everything and return the commit."""
    for name, content in (files or {}).items():
        path = repo / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def orchard(tmp_path: Path) -> Path:
    repo = tmp_path / "orchard"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    _commit(repo, {f"{name}/main.py": f"{name}\n" * 20 for name in ORCHARD["surfaces"]}, "sources")
    return repo


def _adopted(repo: Path, config: dict = ORCHARD) -> str:
    return _commit(repo, {CONFIG: json.dumps(config)}, "adopt")


def test_report_only_runs_no_command_before_or_after_the_base_has_a_config(tmp_path: Path, orchard: Path) -> None:
    run = OfflineRun(tmp_path, orchard)
    before = _git(orchard, "rev-parse", "HEAD")
    adopted = _adopted(orchard)
    assert run(before, adopted, report_only=True) == ("report_only_plan", 0)
    assert run(before, adopted, report_only=True, shadow=False) == ("report_only_plan", 0)
    assert run.ran == []

    changed = _commit(orchard, {"apple/main.py": "edit"})
    for shadow in (True, False):
        assert run(adopted, changed, report_only=True, shadow=shadow) == ("report_only_plan", 0)
        assert run.ran == []
        assert [item["surface"] for item in run.plan["lanes"]["python"]] == ["trellis", "apple"]
    # The control: the same change does run its commands when nothing asks for a report only.
    # Shadow mode does not stop them.
    for shadow in (True, False):
        assert run(adopted, changed, shadow=shadow) == ("executed_pass", 0)
        assert run.ran == ["trellis", "apple"]


def test_report_only_never_passes_when_it_could_not_finish(tmp_path: Path, orchard: Path) -> None:
    run = OfflineRun(tmp_path, orchard)
    base = _adopted(orchard)
    unmapped = _commit(orchard, {"mystery": "x", "apple/main.py": "edit"})
    assert run(base, unmapped, report_only=True) == ("report_only_blocked", 0)
    assert run.plan["lanes"] == {}

    broken_map = _commit(orchard, {"config/component-map.json": "{not json"})
    assert run(base, broken_map, report_only=True) == ("report_only_unknown", 1)
    assert run(broken_map, _commit(orchard, {"config/component-map.json": None}), report_only=True) == (
        "report_only_unknown", 1,
    )
    broken_base = _commit(orchard, {CONFIG: "{not json"})
    assert run(broken_base, _commit(orchard, {"apple/main.py": "again"}), report_only=True) == (
        "report_only_unknown", 1,
    )
    assert run("0" * 40, unmapped, report_only=True) == ("report_only_unknown", 1)
    assert run.ran == []


@pytest.mark.parametrize("shadow", [True, False])
def test_missing_base_commit_is_a_failure_not_a_first_adoption(tmp_path: Path, orchard: Path, shadow: bool) -> None:
    run = OfflineRun(tmp_path, orchard)
    base = _adopted(orchard)
    head = _commit(orchard, {"apple/main.py": "edit"})
    assert run(base, head, depth=1, shadow=shadow) == ("blocked_infrastructure", 1)
    assert f"Commit {base} is not in this checkout" in run.messages
    assert run.ran == []


def test_stale_generated_config_makes_the_report_unknown(tmp_path: Path, orchard: Path) -> None:
    source = ROOT / "scripts/tests/fixtures/component-map/shared-library/component-map.json"
    engine = ROOT / "scripts/ci/component_map.py"
    _commit(orchard, {"config/component-map.json": source.read_text()})
    subprocess.run(
        ["python3", str(engine), "compile", "--root", str(orchard), "--output", CONFIG], check=True, timeout=30,
    )
    base = _commit(orchard)
    run = OfflineRun(tmp_path, orchard)
    changed = _commit(orchard, {"apps/apple/main.py": "edit"})
    assert run(base, changed, report_only=True) == ("report_only_plan", 0)
    report = json.loads((run.checkout / ".integration-admission/component-impact.json").read_text())
    assert report["selection"]["candidates"] == ["apple"]
    assert report["file_owners"] == [{"path": "apps/apple/main.py", "base": ["apple"], "candidate": ["apple"]}]

    text = (orchard / CONFIG).read_text()
    stale = _commit(orchard, {CONFIG: text.replace("python3 -m pytest apps/apple", "true")})
    assert run(changed, stale, report_only=True) == ("report_only_unknown", 1)
    assert run.ran == []


def test_fork_candidate_cannot_choose_the_commands(tmp_path: Path, orchard: Path) -> None:
    base = _adopted(orchard)
    fork = tmp_path / "fork"
    subprocess.run(["git", "clone", "-q", str(orchard), str(fork)], check=True)
    planted = json.loads(json.dumps(ORCHARD).replace("echo apple", "echo planted"))
    head = _commit(fork, {CONFIG: json.dumps(planted), "apple/main.py": "edit"})
    _git(orchard, "fetch", "-q", str(fork), "HEAD:refs/pull/1/head")
    run = OfflineRun(tmp_path, orchard)
    run_clone = run._clone

    def clone_with_pull_ref(name: str, *, depth: int | None = None) -> Path:
        # actions/checkout fetches a fork's commit by its ID.
        head_sha, run.inputs["head_sha"] = run.inputs["head_sha"], "main"
        target = run_clone(name, depth=depth)
        run.inputs["head_sha"] = head_sha
        _git(target, "fetch", "-q", "origin", "refs/pull/1/head")
        _git(target, "checkout", "-q", head_sha)
        return target

    run._clone = clone_with_pull_ref
    assert run(base, head, report_only=True) == ("report_only_plan", 0)
    assert run.ran == []
    assert run(base, head) == ("executed_pass", 0)
    assert "planted" not in run.ran and "apple" in run.ran


def test_merge_group_plans_every_change_in_the_group(tmp_path: Path, orchard: Path) -> None:
    base = _adopted(orchard)
    for name in ("apple", "plum"):
        _git(orchard, "checkout", "-q", "-b", name, base)
        _commit(orchard, {f"{name}/main.py": "edit"})
    _git(orchard, "checkout", "-q", "main")
    _git(orchard, "merge", "-q", "--no-ff", "-m", "one", "apple")
    _git(orchard, "merge", "-q", "--no-ff", "-m", "two", "plum")
    run = OfflineRun(tmp_path, orchard)
    assert run(base, _git(orchard, "rev-parse", "HEAD"), report_only=True) == ("report_only_plan", 0)
    assert run.plan["selection"] == {"test": ["apple", "plum"], "build": ["trellis"]}


@pytest.mark.parametrize(("change", "files"), [
    (lambda repo: _git(repo, "mv", "apple/main.py", "plum/moved.py"), ["apple/main.py", "plum/moved.py"]),
    (lambda repo: shutil.copy(repo / "apple/main.py", repo / "plum/copy.py"), ["plum/copy.py"]),
    (lambda repo: (repo / "apple/main.py").unlink(), ["apple/main.py"]),
    (lambda repo: (repo / "plum/ a\n b ").write_text("x"), ["plum/ a\n b "]),
])
def test_moves_copies_removals_and_odd_names_are_all_seen(tmp_path: Path, orchard: Path, change, files) -> None:
    base = _adopted(orchard)
    change(orchard)
    run = OfflineRun(tmp_path, orchard)
    assert run(base, _commit(orchard), report_only=True) == ("report_only_plan", 0)
    assert run.plan["changed_files"] == files
    assert run.plan["selection"]["test"] == sorted({name.split("/")[0] for name in files})


def test_candidate_cannot_hide_a_moved_submodule_pointer(tmp_path: Path, orchard: Path) -> None:
    config = json.loads(json.dumps(ORCHARD))
    config["surfaces"]["plum"]["paths"].append("vendor")
    config["surfaces"]["trellis"]["paths"].append(".gitmodules")
    entry = '[submodule "vendor"]\n\tpath = vendor\n\turl = https://example.invalid/vendor.git\n'

    def pointer(digit: str, extra: str = "") -> str:
        (orchard / ".gitmodules").write_text(entry + extra)
        _git(orchard, "add", "-A")
        _git(orchard, "update-index", "--add", "--cacheinfo", f"160000,{digit * 40},vendor")
        _git(orchard, "commit", "-qm", "pointer")
        return _git(orchard, "rev-parse", "HEAD")

    _adopted(orchard, config)
    base = pointer("1")
    run = OfflineRun(tmp_path, orchard)
    assert run(base, pointer("2", "\tignore = all\n"), report_only=True) == ("report_only_plan", 0)
    assert run.plan["changed_files"] == [".gitmodules", "vendor"]


def test_each_lane_works_from_a_clean_checkout(tmp_path: Path, orchard: Path) -> None:
    """A later-named prerequisite from another lane is built where it is needed."""
    config = {**ORCHARD, "surfaces": {
        "trellis": _surface("trellis", lane="build", command='mkdir out && echo built >> "$COMMAND_LOG"'),
        "apple": _surface("apple", needs=["trellis"], lane="one", command='test -d out && echo apple >> "$COMMAND_LOG"'),
        "plum": _surface("plum", needs=["trellis"], lane="two", command='test -d out && echo plum >> "$COMMAND_LOG"'),
    }}
    base = _adopted(orchard, config)
    run = OfflineRun(tmp_path, orchard)
    assert run(base, _commit(orchard, {"apple/main.py": "edit", "plum/main.py": "edit"})) == ("executed_pass", 0)
    assert run.ran == ["built", "apple", "built", "plum"]


def test_failed_check_fails_the_required_check_in_shadow_mode(tmp_path: Path, orchard: Path) -> None:
    config = json.loads(json.dumps(ORCHARD).replace("echo apple", "false; echo apple"))
    base = _adopted(orchard, config)
    run = OfflineRun(tmp_path, orchard)
    assert run(base, _commit(orchard, {"apple/main.py": "edit"}), shadow=True) == ("executed_fail", 1)
    assert run.ran == ["trellis"]


@pytest.mark.parametrize("bundle", ["{not json", '{"surface": "apple"}', "[1, null]", '[{"surface": "apple"}]'])
def test_unreadable_evidence_leads_to_fresh_checks(tmp_path: Path, orchard: Path, bundle: str) -> None:
    base = _adopted(orchard)
    run = OfflineRun(tmp_path, orchard)
    head = _commit(orchard, {"apple/main.py": "edit"})
    assert run(base, head, evidence_bundle_json=bundle) == ("executed_pass", 0)
    assert run.ran == ["trellis", "apple"]


def test_unreadable_trust_list_stops_the_plan(tmp_path: Path, orchard: Path) -> None:
    base = _adopted(orchard)
    run = OfflineRun(tmp_path, orchard)
    head = _commit(orchard, {"apple/main.py": "edit"})
    for name in ("revoked_runs_json", "authenticated_evidence_json"):
        assert run(base, head, **{name: "{"}) == ("blocked_infrastructure", 1)
    assert run.ran == []


def test_plan_from_an_older_engine_is_refused(tmp_path: Path, orchard: Path) -> None:
    base = _adopted(orchard)
    run = OfflineRun(tmp_path, orchard)
    run.pack = tmp_path / "old-pack"
    scripts = run.pack / "scripts/ci"
    scripts.mkdir(parents=True)
    shutil.copy(ROOT / "scripts/ci/component_map.py", scripts)
    (scripts / "integration_admission.py").write_text(
        "import sys\nopen('.integration-admission/plan.json', 'w')"
        ".write('{\"schema_version\": 1, \"blocked\": false, \"lanes\": {}}')\n"
    )
    head = _commit(orchard, {"apple/main.py": "edit"})
    assert run(base, head) == ("blocked_infrastructure", 1)
    assert "Pin pack_ref to the same release" in run.messages


PLANNED = json.dumps({"lanes": {"python": []}})
EMPTY = json.dumps({"lanes": {}})


@pytest.mark.parametrize(("changes", "verdict", "code"), [
    ({}, "executed_pass", 0),
    ({"EXECUTE_RESULT": "skipped"}, "blocked_infrastructure", 1),
    ({"EXECUTE_RESULT": "cancelled"}, "executed_fail", 1),
    ({"EXECUTE_RESULT": "failure"}, "executed_fail", 1),
    ({"EXECUTE_RESULT": "skipped", "PLAN_JSON": EMPTY}, "reused_or_not_applicable", 0),
    ({"EXECUTE_RESULT": "skipped", "PLAN_JSON": ""}, "blocked_evidence", 1),
    ({"PLAN_RESULT": "failure"}, "blocked_infrastructure", 1),
    ({"BLOCKED": "true", "EXECUTE_RESULT": "skipped"}, "blocked_configuration", 1),
    ({"BLOCKED": "true", "EXECUTE_RESULT": "skipped", "SHADOW": "true"}, "blocked_configuration", 0),
    ({"REPORT_ONLY": "true", "EXECUTE_RESULT": "skipped"}, "report_only_plan", 0),
    ({"REPORT_ONLY": "true"}, "report_only_unknown", 1),
    ({"REPORT_ONLY": "true", "EXECUTE_RESULT": "skipped", "BLOCKED": ""}, "report_only_unknown", 1),
    ({"REPORT_ONLY": "true", "EXECUTE_RESULT": "skipped", "COMPONENT_MAP": ""}, "report_only_unknown", 1),
    ({"REPORT_ONLY": "true", "EXECUTE_RESULT": "skipped", "PLAN_RESULT": "cancelled"}, "report_only_unknown", 1),
])
def test_aggregate_verdict_matches_what_actually_ran(tmp_path: Path, changes: dict, verdict: str, code: int) -> None:
    step = load()["jobs"]["integration-admission"]["steps"][0]
    output = tmp_path / "output"
    env = {
        "PLAN_RESULT": "success", "EXECUTE_RESULT": "success", "BLOCKED": "false", "SHADOW": "false",
        "BOOTSTRAP": "false", "PLAN_JSON": PLANNED, "REPORT_ONLY": "false", "COMPONENT_MAP": "absent", **changes,
    }
    assert set(env) == set(step["env"])
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]], capture_output=True, text=True,
        env={**os.environ, **env, "GITHUB_OUTPUT": str(output)},
    )
    assert (output.read_text(), result.returncode) == (f"verdict={verdict}\n", code)
