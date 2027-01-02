"""Structural safety tests for the portable Integration Admission reusable."""

import json
import os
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
