"""The proxy monitor keeps one incident per outage and never publishes response text."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/monitor-litellm.yml"
RESPONSE_TEXT = "response-text-that-must-stay-private"
RUN_URL = "https://example.invalid/run/1"

CURL = """#!/usr/bin/env python3
import os, sys
sys.stdout.write(os.environ["CURL_BODY"] + "\\n__HTTP_CODE__:" + os.environ["CURL_STATUS"])
sys.exit(int(os.environ.get("CURL_RC", "0")))
"""
GH = """#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["CALLS"], "a") as handle:
    handle.write(json.dumps(a) + "\\n")
if a[:2] == ["issue", "list"]:
    if os.environ.get("LIST_FAILS"):
        sys.exit(1)
    print(os.environ.get("OPEN_ISSUE", ""))
"""


def _step(name):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["probe"]["steps"]
    return next(step["run"] for step in steps if step["name"].startswith(name))


def _run(tmp_path, name, **env):
    tools = tmp_path / "bin"
    tools.mkdir(exist_ok=True)
    for tool, source in (("curl", CURL), ("gh", GH), ("sleep", "#!/bin/sh\n")):
        (tools / tool).write_text(source)
        (tools / tool).chmod(0o755)
    (tmp_path / "calls").write_text("")
    (tmp_path / "env").write_text("")
    result = subprocess.run(
        ["bash", "-c", _step(name)], cwd=tmp_path, capture_output=True, text=True, check=False,
        env={"PATH": f"{tools}:{os.environ['PATH']}", "CALLS": str(tmp_path / "calls"),
             "GITHUB_ENV": str(tmp_path / "env"), "REPO": "o/r", "RUN_URL": RUN_URL,
             "PROXY_BASE": "https://proxy.invalid", "LITELLM_MASTER_KEY": "fixture", **env},
    )
    exported = dict(line.split("=", 1) for line in (tmp_path / "env").read_text().splitlines())
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    return result, exported, calls


@pytest.mark.parametrize("status,rc,body,reason", [
    ("401", "0", RESPONSE_TEXT, "a key was rejected"),
    ("403", "0", RESPONSE_TEXT, "a key was rejected"),
    ("402", "0", RESPONSE_TEXT, "a spend or rate limit was reached"),
    ("429", "0", RESPONSE_TEXT, "a spend or rate limit was reached"),
    ("503", "0", RESPONSE_TEXT, "the proxy or its provider is unavailable"),
    ("503", "0", f"Guardrail: advisor unavailable {RESPONSE_TEXT}", "the advisor model"),
    ("200", "0", json.dumps({"content": [], "note": RESPONSE_TEXT}), "the answer held no text"),
    ("404", "0", RESPONSE_TEXT, "unexpected status"),
    ("000", "28", f"curl: (28) timed out {RESPONSE_TEXT}", "no complete HTTP response"),
])
def test_correctness_failure_gives_a_reason_and_no_response_text(tmp_path, status, rc, body, reason):
    result, exported, _ = _run(tmp_path, "Layer 2", CURL_STATUS=status, CURL_RC=rc, CURL_BODY=body)
    assert exported["SONNET_OK"] == "false"
    assert f"http={status}" in exported["SONNET_DETAIL"] and reason in exported["SONNET_DETAIL"]
    assert RESPONSE_TEXT not in json.dumps(exported) + result.stdout + result.stderr


def test_a_real_answer_still_passes(tmp_path):
    body = json.dumps({"content": [{"type": "text", "text": "OK"}]})
    _, exported, _ = _run(tmp_path, "Layer 2", CURL_STATUS="200", CURL_BODY=body)
    assert exported == {"SONNET_OK": "true"}


def test_liveness_failure_publishes_the_status_only(tmp_path):
    result, exported, _ = _run(tmp_path, "Layer 1", PROXY_URL="https://proxy.invalid/",
                               CURL_STATUS="502", CURL_BODY=RESPONSE_TEXT)
    assert exported["HEALTH_OK"] == "false" and "http=502" in exported["HEALTH_DETAIL"]
    assert RESPONSE_TEXT not in json.dumps(exported) + result.stdout + result.stderr


INCIDENTS = [
    ("Manage liveness", "HEALTH_OK", "HEALTH_DETAIL", "litellm-liveness-down"),
    ("Manage correctness", "SONNET_OK", "SONNET_DETAIL", "litellm-correctness-down"),
]


@pytest.mark.parametrize("step,flag,detail,label", INCIDENTS)
def test_first_failure_opens_one_labelled_issue(tmp_path, step, flag, detail, label):
    result, _, calls = _run(tmp_path, step, **{flag: "false", detail: "http=401 - a key was rejected"})
    assert result.returncode == 0, result.stderr
    create = next(call for call in calls if call[:2] == ["issue", "create"])
    assert create[create.index("--label") + 1] == label
    body = create[create.index("--body") + 1]
    assert "http=401 - a key was rejected" in body and RUN_URL in body


@pytest.mark.parametrize("step,flag,detail,label", INCIDENTS)
def test_repeat_failure_rewrites_the_open_issue_without_a_comment(tmp_path, step, flag, detail, label):
    result, _, calls = _run(tmp_path, step, OPEN_ISSUE="41", **{flag: "false", detail: "http=503"})
    assert result.returncode == 0, result.stderr
    assert not any(call[:2] in (["issue", "create"], ["issue", "comment"]) for call in calls)
    update = next(call for call in calls if "PATCH" in call)
    assert "repos/o/r/issues/41" in update
    body = next(arg for arg in update if arg.startswith("body="))
    assert "http=503" in body and "## Triage" in body and RUN_URL in body


@pytest.mark.parametrize("step,flag,detail,label", INCIDENTS)
def test_recovery_still_closes_the_issue(tmp_path, step, flag, detail, label):
    _, _, calls = _run(tmp_path, step, OPEN_ISSUE="41", **{flag: "true"})
    assert any(call[:3] == ["issue", "close", "41"] for call in calls)


@pytest.mark.parametrize("step,flag,detail,label", INCIDENTS)
def test_unreadable_issue_list_never_opens_a_duplicate(tmp_path, step, flag, detail, label):
    result, _, calls = _run(tmp_path, step, LIST_FAILS="1", **{flag: "false"})
    assert result.returncode != 0
    assert not any(call[:2] == ["issue", "create"] for call in calls)
