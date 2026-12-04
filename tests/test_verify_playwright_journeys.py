import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / ".github/actions/verify-playwright-journeys/verify.py"
SELECTOR = {"project": "chromium", "file": "smoke.spec.ts", "title": "Save setting"}


def attempt(*statuses, project="chromium", expected="passed", result="expected"):
    return {
        "projectName": project,
        "expectedStatus": expected,
        "status": result,
        "results": [{"status": status} for status in statuses],
    }


def run_check(tmp_path, rows, *, mode="required", journeys=None, file="smoke.spec.ts"):
    report = tmp_path / "report.json"
    if rows is not None:
        report.write_text(json.dumps({
            "stats": {"expected": 99},
            "suites": [{"suites": [{"specs": [{
                "file": file, "title": "Save setting", "tests": rows,
            }]}]}],
        }))
    return subprocess.run(
        [
            sys.executable, str(CHECK), "--mode", mode, "--report", str(report),
            "--journeys", json.dumps([SELECTOR] if journeys is None else journeys),
        ],
        env={},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(("rows", "code", "detail"), [
    (None, 1, "report unavailable"),
    ([], 1, "missing"),
    ([attempt("passed", project="setup")], 1, "missing"),
    ([attempt("skipped", expected="skipped", result="skipped")], 1, "did not pass"),
    ([attempt("failed", expected="failed")], 1, "did not pass"),
    ([attempt("failed", "passed", result="flaky")], 0, "passed on retry"),
    ([attempt("passed")], 0, "1/1 verified"),
    ([attempt("passed"), attempt("passed")], 1, "ambiguous"),
])
def test_required_evidence(tmp_path, rows, code, detail):
    result = run_check(tmp_path, rows)
    assert result.returncode == code, result.stderr
    assert detail in result.stdout


def test_project_selection_and_advisory(tmp_path):
    assert run_check(tmp_path, [attempt("passed")], journeys=[{"project": "chromium"}]).returncode == 0
    result = run_check(tmp_path, [attempt("passed")], mode="advisory", journeys=[])
    assert result.returncode == 0
    assert "::warning::" in result.stdout


def test_missing_current_report_does_not_use_another_file(tmp_path):
    assert run_check(tmp_path, [attempt("passed")]).returncode == 0
    (tmp_path / "report.json").rename(tmp_path / "previous.json")
    assert run_check(tmp_path, None).returncode == 1


def test_setup_file_in_selected_project_does_not_count(tmp_path):
    result = run_check(
        tmp_path, [attempt("passed")], journeys=[{"project": "chromium"}], file="auth.setup.ts",
    )
    assert result.returncode == 1
    assert "missing" in result.stdout


def test_private_report_reaches_existing_classifier(tmp_path):
    workflow = yaml.safe_load((ROOT / ".github/workflows/e2e-playwright-reusable.yml").read_text())
    step = next(row for row in workflow["jobs"]["e2e"]["steps"] if row.get("id") == "classify_inputs")
    output = tmp_path / "github-output"
    report = str(tmp_path / "private" / "results.json")
    assert step["env"]["JOURNEY_REPORT"] == "${{ steps.journey_report.outputs.path }}"
    subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={
            "PATH": os.environ["PATH"], "WORKDIR": "app", "GITHUB_OUTPUT": str(output),
            "JOURNEY_REPORT": report, "CLASSIFY_RESULTS_IN": "test-results/",
        },
        check=True,
    )
    assert output.read_text().splitlines() == ["results<<EOF", report, "app/test-results/", "EOF"]
