"""Observe-only Jev judge shadow: activation gates, fail-open, payload-free receipts."""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts/jev_judge_shadow.py"
REUSABLE = REPO_ROOT / ".github/workflows/pr-assessment-reusable.yml"

pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="pack-only runner")

_spec = importlib.util.spec_from_file_location("jev_judge_shadow", SCRIPT)
shadow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shadow)

SHA = "abcdef1234567890"
SECRET_MESSAGE = "unique-finding-text-must-not-leak"
KEY = "test-key-value-not-real"


def _env(**over: str) -> dict[str, str]:
    env = {
        "JEV_ENABLED_JUDGE_FINDING_SHADOW": "1",
        "JEV_SHADOW_ENTITY": "example",
        "TYPESAFE_API_KEY": KEY,
        "GITHUB_REPOSITORY_OWNER": "example-org",
        "GITHUB_REPOSITORY": "example-org/example-repo",
    }
    env.update(over)
    return env


def _workspace(tmp_path: Path, decisions: dict[str, str]) -> dict[str, Path]:
    cands = tmp_path / "cands"
    log = tmp_path / "log"
    cands.mkdir()
    log.mkdir()
    (tmp_path / "src.py").write_text("x = 1\npassword = 'hunter2hunter2'\n")
    findings = [
        {
            "finding_id": fid,
            "file": "src.py",
            "line": 2,
            "severity": "WARNING",
            "message": SECRET_MESSAGE,
            "fix": "do x",
        }
        for fid in decisions
    ]
    (cands / "skill.json").write_text(
        json.dumps({"source": "skill", "findings": findings})
    )
    (cands / "manifest.json").write_text("{}")
    (log / f"7-{SHA[:8]}.jsonl").write_text(
        "\n".join(
            json.dumps({"finding_id": f, "decision": d}) for f, d in decisions.items()
        )
    )
    return {"candidates_dir": cands, "judge_log_dir": log, "workspace": tmp_path}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _opener(
    nouls: dict[str, float], model: str = shadow.MODEL, sink: list | None = None
):
    def opener(request, timeout):
        if sink is not None:
            sink.append(request)
        body = {
            "model": model,
            "answers": {q: {"type": "noul", "noul": v} for q, v in nouls.items()},
        }
        return _Resp(json.dumps(body).encode())

    return opener


ALL_HIGH = dict.fromkeys(shadow.judge_shadow_questions(), 0.9)


@pytest.mark.parametrize("model", ["jev-1.13.0", "jev-1.14.0", "jev-1.16.0"])
def test_explicit_model_pin_reaches_wire_receipt_and_summary(tmp_path, model):
    calls = []
    reason, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(**{shadow.MODEL_ENV: model}),
        opener=_opener(ALL_HIGH, model=model, sink=calls),
    )
    assert reason is None
    assert json.loads(calls[0].data)["model"] == model
    assert receipts[0]["pinned_model"] == model
    assert receipts[0]["shadow_class"] == "agreement_keep"
    assert model in shadow._summary(reason, receipts)


@pytest.mark.parametrize("model", ["", "jev-latest", "jev-1.15.0", " jev-1.14.0", "jev-1.14.0\n"])
def test_invalid_model_pin_refuses_before_transport(tmp_path, model):
    calls = []
    reason, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(**{shadow.MODEL_ENV: model}),
        opener=_opener(ALL_HIGH, sink=calls),
    )
    assert (reason, receipts, calls) == ("model_not_pinned", [], [])


def test_candidate_response_from_baseline_is_unavailable_and_payload_free(tmp_path):
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(**{shadow.MODEL_ENV: "jev-1.14.0"}),
        opener=_opener(ALL_HIGH, model="jev-1.13.0"),
    )
    assert receipts[0]["pinned_model"] == "jev-1.14.0"
    assert receipts[0]["shadow_class"] == "unavailable"
    assert receipts[0]["error_class"] == "ShadowResponseError"
    assert receipts[0]["override"] == "judge_unchanged"
    assert SECRET_MESSAGE not in json.dumps(receipts)


def test_generic_model_override_does_not_select_this_surface(tmp_path):
    calls = []
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(JEV_MODEL="jev-1.13.0"),
        opener=_opener(ALL_HIGH, sink=calls),
    )
    assert json.loads(calls[0].data)["model"] == shadow.MODEL
    assert receipts[0]["pinned_model"] == shadow.MODEL


def test_surface_model_pin_overrides_generic_model_when_both_are_set(tmp_path):
    calls = []
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(JEV_MODEL="jev-1.13.0", **{shadow.MODEL_ENV: "jev-1.14.0"}),
        opener=_opener(ALL_HIGH, model="jev-1.14.0", sink=calls),
    )
    assert json.loads(calls[0].data)["model"] == "jev-1.14.0"
    assert receipts[0]["pinned_model"] == "jev-1.14.0"
    assert receipts[0]["shadow_class"] == "agreement_keep"


def test_empty_candidate_run_summary_preserves_selected_pin(tmp_path):
    ws = _workspace(tmp_path, {"orphan": "post"})
    (ws["candidates_dir"] / "skill.json").write_text(
        json.dumps({"source": "skill", "findings": []})
    )
    calls = []
    env = _env(**{shadow.MODEL_ENV: "jev-1.14.0"})
    reason, receipts = shadow.run_shadow(
        **ws,
        pr_number=7,
        head_sha=SHA,
        env=env,
        opener=_opener(ALL_HIGH, model="jev-1.14.0", sink=calls),
    )
    assert (reason, receipts, calls) == (None, [], [])
    summary = shadow._summary(reason, receipts, model=env[shadow.MODEL_ENV])
    assert "jev-1.14.0" in summary and "jev-1.13.0" not in summary
    assert "observed=0" in summary


def test_main_forwards_candidate_pin_to_empty_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(shadow.MODEL_ENV, "jev-1.14.0")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(shadow, "run_shadow", lambda **_: (None, []))
    assert shadow.main(["--pr-number", "7", "--sha", SHA, "--output", str(tmp_path / "o")]) == 0
    summary = capsys.readouterr().out
    assert "jev-1.14.0" in summary and "jev-1.13.0" not in summary
    assert "observed=0" in summary


def test_main_invalid_pin_still_refuses_before_transport(tmp_path, monkeypatch, capsys):
    for key, value in _env(**{shadow.MODEL_ENV: "jev-latest", "CLIENT_AI_POLICY": ""}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    calls = []
    monkeypatch.setattr(shadow, "evaluate", lambda *args, **kwargs: calls.append(args))
    assert shadow.main(["--pr-number", "7", "--sha", SHA, "--output", str(tmp_path / "o")]) == 0
    assert calls == []
    assert "not run (model_not_pinned)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"JEV_ENABLED_JUDGE_FINDING_SHADOW": "0"}, "flag_off"),
        ({"JEV_ENABLED_JUDGE_FINDING_SHADOW": "true"}, "flag_off"),
        ({"JEV_ENABLED_JUDGE_FINDING_SHADOW": ""}, "flag_off"),
        ({"GITHUB_REPOSITORY_OWNER": "CPDcheck"}, "owner_denied"),
        ({"GITHUB_REPOSITORY_OWNER": "cpdcheck"}, "owner_denied"),
        ({"CLIENT_AI_POLICY": "1"}, "client_ai_policy"),
        ({"JEV_SHADOW_ENTITY": ""}, "entity_unset"),
        ({"JEV_SHADOW_ENTITY": "Manolii; rm"}, "entity_unset"),
        ({"TYPESAFE_API_KEY": ""}, "credential_unavailable"),
    ],
)
def test_refusals_never_call_provider(tmp_path, over, reason):
    calls: list = []
    got, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(**over),
        opener=_opener(ALL_HIGH, sink=calls),
    )
    assert (got, receipts, calls) == (reason, [], [])


def test_cpdcheck_denied_even_with_every_opt_in(tmp_path):
    reason, _ = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(GITHUB_REPOSITORY_OWNER="CPDcheck", JEV_SHADOW_ENTITY="cpdcheck"),
        opener=_opener(ALL_HIGH),
    )
    assert reason == "owner_denied"


def test_classification_and_payload_free_receipts(tmp_path):
    low = dict(ALL_HIGH, novelty=0.1)
    sent: list = []
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"kept": "post", "dropped": "drop"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(),
        opener=_opener(low, sink=sent),
    )
    classes = {r["finding_id"]: r["shadow_class"] for r in receipts}
    assert classes == {"kept": "false_drop_candidate", "dropped": "agreement_drop"}
    blob = json.dumps(receipts)
    assert SECRET_MESSAGE not in blob and KEY not in blob and "src.py" not in blob
    assert all(
        r["pinned_model"] == shadow.MODEL and r["entity"] == "example" for r in receipts
    )
    state = json.loads(sent[0].data)["state"]
    assert "hunter2hunter2" not in state and "[REDACTED]" in state


def test_findings_without_judge_decision_are_not_sent(tmp_path):
    ws = _workspace(tmp_path, {"a": "post"})
    (ws["judge_log_dir"] / f"7-{SHA[:8]}.jsonl").write_text("")
    calls: list = []
    reason, receipts = shadow.run_shadow(
        **ws,
        pr_number=7,
        head_sha=SHA,
        env=_env(),
        opener=_opener(ALL_HIGH, sink=calls),
    )
    assert (reason, receipts, calls) == ("no_judge_decisions", [], [])


@pytest.mark.parametrize(
    "opener",
    [
        _opener(ALL_HIGH, model="jev-latest"),
        _opener({"accuracy": 0.9}),
        _opener(dict(ALL_HIGH, accuracy=1.5)),
    ],
)
def test_invalid_responses_fail_open(tmp_path, opener):
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(),
        opener=opener,
    )
    assert receipts[0]["shadow_class"] == "unavailable"
    assert receipts[0]["error_class"] == "ShadowResponseError"


def test_http_error_fails_open_without_body(tmp_path):
    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 401, "no", {}, io.BytesIO(b"secret body")
        )

    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(),
        opener=opener,
    )
    assert receipts[0]["error_class"] == "ShadowHTTPError"
    assert "secret body" not in json.dumps(receipts)


def test_non_https_base_url_refused(tmp_path):
    calls: list = []
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(TYPESAFE_BASE_URL="http://evil.example"),
        opener=_opener(ALL_HIGH, sink=calls),
    )
    assert calls == [] and receipts[0]["shadow_class"] == "unavailable"


def test_time_budget_stops_calls(tmp_path):
    ticks = iter([0.0] + [shadow.MAX_SHADOW_SECONDS + 1] * 20)
    calls: list = []
    _, receipts = shadow.run_shadow(
        **_workspace(tmp_path, {"a": "post", "b": "drop"}),
        pr_number=7,
        head_sha=SHA,
        env=_env(),
        opener=_opener(ALL_HIGH, sink=calls),
        clock=lambda: next(ticks),
    )
    assert calls == [] and {r["error_class"] for r in receipts} == {"TimeoutError"}


def test_excerpt_cannot_escape_workspace(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "outside.txt").write_text("outside")
    assert shadow._excerpt(tmp_path / "ws", "../outside.txt", 1)[0] == "unavailable"
    assert shadow._excerpt(tmp_path / "ws", "/etc/passwd", 1)[0] == "unavailable"


def test_main_always_exits_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("JEV_ENABLED_JUDGE_FINDING_SHADOW", "1")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(shadow, "run_shadow", lambda **_: 1 / 0)
    assert (
        shadow.main(["--pr-number", "7", "--sha", SHA, "--output", str(tmp_path / "o")])
        == 0
    )


def _judge_steps() -> dict[str, dict]:
    jobs = yaml.safe_load(REUSABLE.read_text())["jobs"]
    return {s.get("name", ""): s for s in jobs["judge"]["steps"]}


def test_workflow_shadow_is_opt_in_fail_open_and_uses_pack_copy():
    steps = _judge_steps()
    checkout = steps["Check out pack Jev shadow runner"]
    run = steps["Jev judge shadow (observe-only)"]
    upload = steps["Upload Jev judge shadow receipts"]
    assert checkout["with"]["repository"] == "Manolii-org/ai-starter-pack"
    assert checkout["with"]["persist-credentials"] is False
    gate = steps["Gate Jev shadow pack ref"]
    assert "inputs.jev_judge_shadow == 'on'" in gate["if"]
    assert "vars.JEV_ENABLED_JUDGE_FINDING_SHADOW == 'true'" in gate["if"]
    assert "steps.jev_gate.outputs.ok == 'true'" in checkout["if"]
    assert checkout["with"]["ref"] == "refs/tags/${{ inputs.pack_ref }}"
    assert all(
        s.get("continue-on-error") is True for s in (gate, checkout, run, upload)
    )
    assert ".pack-jev/scripts/jev_judge_shadow.py" in run["run"]
    key_expr = run["env"]["TYPESAFE_API_KEY"]
    assert "inputs.jev_judge_shadow == 'on'" in key_expr
    assert "secrets.JEV_TYPESAFE_API_KEY" in key_expr


def test_workflow_shadow_defaults_off():
    inputs = yaml.safe_load(REUSABLE.read_text())[True]["workflow_call"]["inputs"]
    assert inputs["jev_judge_shadow"]["default"] == "off"
    assert inputs["jev_entity"]["default"] == ""


@pytest.mark.parametrize(
    ("ref", "ok"),
    [
        ("v1", True),
        ("v1.4", True),
        ("v1.4.2", True),
        ("main", False),
        ("refs/pull/7/head", False),
        ("v1.4.2-rc1", False),
        ("v1\nok=true", False),
        ("3c0dd6704bfa9d08ccd01c0d803e6e2b9dd97b21", False),
        ("", False),
    ],
)
def test_workflow_gate_accepts_only_release_tags(tmp_path, ref, ok):
    gate = _judge_steps()["Gate Jev shadow pack ref"]
    out = tmp_path / "out"
    out.write_text("")
    subprocess.run(
        ["bash", "-e", "-c", gate["run"]],
        env={"PACK_REF": ref, "GITHUB_OUTPUT": str(out), "PATH": os.environ["PATH"]},
        check=True,
        capture_output=True,
    )
    assert ("ok=true" in out.read_text()) is ok


def test_no_redirect_opener_never_forwards_key():
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/leak")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/start",
            data=b"{}",
            headers={"Authorization": "Bearer sentinel"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as caught:
            shadow.open_no_redirect(request, timeout=5)
        caught.value.close()
        assert caught.value.code == 302
    finally:
        thread.join(5)
        server.server_close()
    assert hits == ["/start"]
