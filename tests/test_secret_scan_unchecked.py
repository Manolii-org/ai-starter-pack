"""Run the reusable TruffleHog step against a stub scanner. Nothing leaves the machine.

With --only-verified the scanner drops a result when the provider could not be
asked, and reports "0 verified, 0 unverified". trufflehog_report_unchecked
makes that case visible without changing what existing callers get.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOC = yaml.safe_load((ROOT / ".github/workflows/secret-scan-reusable.yml").read_text(encoding="utf-8"))
INPUTS = DOC.get("on", DOC.get(True))["workflow_call"]["inputs"]
STEP = next(s for s in DOC["jobs"]["gitleaks"]["steps"] if s.get("name") == "Run TruffleHog")

# Output copied from trufflehog 3.95.5: progress and totals share one log line.
STUB = """#!/bin/bash
printf '%s\\n' "$@" > args
[[ "$FOUND" == 0 ]] || echo "::warning file=a.env,line=1,endLine=1::Found unverified Postgres result"
[[ -z "$TOTALS" ]] || printf 'info-0\\ttrufflehog\\tfinished scanning\\t{"chunks": 3, %s, "scan_duration": "1ms"}\\n' "$TOTALS" >&2
exit "$RC"
"""


def totals(live, unchecked):
    return f'"verified_secrets": {live}, "unverified_secrets": {unchecked}'


def scan(folder, rc, counts, found=0, report="true", only_verified="true", **event):
    tool = folder / "trufflehog"
    tool.write_text(STUB, encoding="utf-8")
    tool.chmod(0o700)
    summary = folder / "summary"
    result = subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", STEP["run"]],
        cwd=folder,
        env={
            "PATH": f"{folder}:{os.environ['PATH']}",
            "TMPDIR": str(folder),
            "GITHUB_STEP_SUMMARY": str(summary),
            "RC": str(rc),
            "TOTALS": counts,
            "FOUND": str(found),
            "ONLY_VERIFIED": only_verified,
            "REPORT_UNCHECKED": report,
            "EVENT_NAME": "schedule",
            **event,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    args = (folder / "args").read_text(encoding="utf-8").splitlines()
    return result, args, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_option_is_off_by_default_and_needs_the_verified_mode():
    assert INPUTS["trufflehog_report_unchecked"] == {
        "type": "boolean",
        "default": False,
        "description": INPUTS["trufflehog_report_unchecked"]["description"],
    }
    assert STEP["env"]["REPORT_UNCHECKED"] == (
        "${{ inputs.trufflehog_report_unchecked && inputs.trufflehog_only_verified }}"
    )
    # The step relies on pipefail, which GitHub sets only for an explicit bash.
    assert STEP["shell"] == "bash"


@pytest.mark.parametrize(
    ("only_verified", "expected"),
    [("true", "--only-verified"), ("false", "--results=verified,unknown,unverified")],
)
@pytest.mark.parametrize("rc", [0, 1, 183])
def test_existing_callers_keep_their_arguments_and_exit_code(tmp_path, only_verified, expected, rc):
    result, args, summary = scan(tmp_path, rc, totals(0, 2), report="false", only_verified=only_verified)
    assert result.returncode == rc
    assert expected in args and len([a for a in args if a.startswith(("--results", "--only"))]) == 1
    assert summary == "" and "could not be checked" not in result.stdout


def test_option_asks_for_unchecked_results_and_keeps_strict_scan_errors(tmp_path):
    result, args, summary = scan(tmp_path, 0, totals(0, 0))
    assert result.returncode == 0 and "::warning" not in result.stdout
    assert "--results=verified,unknown" in args and "--only-verified" not in args
    assert {"--fail", "--fail-on-scan-errors"} <= set(args)
    assert "0 confirmed live, 0 could not be checked" in summary


def test_pull_requests_still_scan_only_their_own_commits(tmp_path):
    _, args, _ = scan(tmp_path, 0, totals(0, 0), EVENT_NAME="pull_request", PR_BASE="base", PR_HEAD="head")
    assert args[-4:] == ["--since-commit", "base", "--branch", "head"]


def test_unchecked_result_is_reported_without_failing(tmp_path):
    result, _, summary = scan(tmp_path, 183, totals(0, 2), found=2)
    assert result.returncode == 0
    assert "file=a.env,line=1" in result.stdout
    assert "::warning::2 possible secrets could not be checked" in result.stdout
    assert "0 confirmed live, 2 could not be checked" in summary


@pytest.mark.parametrize(
    ("rc", "counts", "expected"),
    [
        (183, totals(1, 0), 183),
        (183, totals(1, 3), 183),
        (0, totals(1, 0), 183),
        # Results reported, but the totals do not account for them.
        (183, totals(0, 0), 183),
        # The scan stopped early, or its totals are missing.
        (1, "", 1),
        (1, totals(0, 0), 1),
        (0, "", 1),
        (183, "", 1),
    ],
)
def test_live_secret_or_incomplete_scan_fails(tmp_path, rc, counts, expected):
    result, _, _ = scan(tmp_path, rc, counts)
    assert result.returncode == expected
    assert "::error::" in result.stdout
