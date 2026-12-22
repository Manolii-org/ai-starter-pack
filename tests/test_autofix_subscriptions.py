"""Portable subscription-first autofix. No model, key service or network required."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "scripts/ci/autofix-subscriptions.py"


@pytest.fixture
def router():
    spec = importlib.util.spec_from_file_location("autofix_subscriptions", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_workflow_preserves_custody_and_separates_secrets():
    def workflow(name):
        return yaml.safe_load((ROOT / f".github/workflows/pr-autofix-{name}-reusable.yml").read_text())
    job = workflow("execution")["jobs"]["reusable_editor"]
    public = workflow("loop")["jobs"]["autofix"]
    assert not job.get("env")
    steps = {step.get("id"): step for step in job["steps"]}
    for stage, secret in (("codex", "CODEX_SUBSCRIPTION_AUTH_JSON"), ("muse", "MUSE_CODE_SUBSCRIPTION_KEY"),
                          ("openrouter", "OPENROUTER_API_KEY")):
        assert public["secrets"][secret] == "${{ inputs.provider_mode == 'subscription_first' && secrets." + secret + " || '' }}"
        assert [s.get("id") for s in job["steps"] if "secrets." + secret in str(s)] == [stage]
        assert "steps.custody_dispatch.outputs.skip == 'false'" in steps[stage]["if"]
        assert "inputs.provider_mode == 'subscription_first'" in steps[stage]["if"]
        assert "ANTHROPIC" not in str(steps[stage])
    assert "steps.codex.outputs.state == 'unavailable'" in steps["muse"]["if"]
    assert "steps.muse.outputs.state == 'unavailable'" in steps["openrouter"]["if"]
    assert "inputs.provider_mode != 'subscription_first'" in steps["claude"]["if"]
    assert "github.repository_id == vars.AUTOFIX_OPENROUTER_REPOSITORY_ID" in str(steps["openrouter"])
    assert "vars.AUTOFIX_OPENROUTER_ENABLED == 'true'" in str(steps["openrouter"])
    assert "steps.openrouter.outputs.state" in steps["verify_exec"]["if"]
    assert "steps.verify_exec.outcome" in job["outputs"]["activation"]
    assert SOURCE.read_text().rstrip() in steps["route-source"]["run"]


@pytest.mark.parametrize("limit,reset,usage,allowed", [
    (19, "daily", 0, True), (19, "daily", 17, True), (19, "daily", 17.01, False),
    (20, "daily", 0, False), (19, "weekly", 0, False), (None, "daily", 0, False),
    (19, "daily", -1, False), (19, "daily", float("nan"), False), (19, "daily", True, False),
])
def test_provider_must_enforce_daily_ceiling_before_paid_call(router, limit, reset, usage, allowed):
    assert router.admitted({"limit": limit, "limit_reset": reset, "usage_daily": usage, "limit_remaining": 19}) is allowed


def test_payment_refused_outside_bound_pilot(router, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY_ID", "111")
    monkeypatch.setenv("PAID_REPOSITORY_ID", "222")
    monkeypatch.setenv("PAID_ENABLED", "true")
    with pytest.raises(ValueError):
        router.openrouter("test", "test")


def test_git_packet_only_contains_admitted_edits(router, tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()
    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-qm", "base")
    base = git("rev-parse", "HEAD")
    for name in ["file.py", ".env", ".github/workflows/ci.yml", "AGENTS.md", "secrets.py"]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x=1\n")
    (tmp_path / "link").symlink_to("file.py")
    git("add", "-f", ".")
    git("commit", "-qm", "head")
    head = git("rev-parse", "HEAD")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    files = router.snapshot(base, head)
    assert files == {"file.py": "x=1\n"}
    def answer(path, after):
        return json.dumps({"edits": [{"path": path, "before": "x=1", "after": after}]})
    for name, replacement in [(".env", "x=2"), ("file.py", "fixture-secret"), ("../file.py", "x=2")]:
        with pytest.raises(ValueError):
            router.apply(head, files, answer(name, replacement), "fixture-secret")
        assert git("rev-parse", "HEAD") == head
    router.apply(head, files, answer("file.py", "x = 1"), "fixture-secret")
    assert git("show", "HEAD:file.py") == "x = 1"
    assert git("rev-parse", "HEAD^") == head
    assert git("log", "-1", "--format=%s").startswith("[autofix]")


def test_paid_provider_is_fixed_and_rechecks_returned_model(router, monkeypatch):
    import io
    calls = []
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            body = ({"data": {"limit": 19, "limit_reset": "daily", "usage_daily": 1, "limit_remaining": 18}}
                    if request.data is None else {"model": "wrong", "choices": [{"finish_reason": "stop"}]})
            return io.BytesIO(json.dumps(body).encode())
    monkeypatch.setattr(router.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setenv("GITHUB_REPOSITORY_ID", "111")
    monkeypatch.setenv("PAID_REPOSITORY_ID", "111")
    monkeypatch.setenv("PAID_ENABLED", "true")
    with pytest.raises(ValueError, match="unverified"):
        router.openrouter("request", "fixture")
    assert [r.full_url for r in calls] == ["https://openrouter.ai/api/v1/key", "https://openrouter.ai/api/v1/chat/completions"]
    assert json.loads(calls[1].data)["model"] == "deepseek/deepseek-v4.1-flash"
    assert b"anthropic" not in calls[1].data.lower()


@pytest.mark.parametrize("provider", ["codex", "muse"])
def test_missing_subscription_is_an_explicit_decline(router, monkeypatch, provider):
    monkeypatch.delenv(router.CREDENTIALS[provider], raising=False)
    assert router.run(provider) == "unavailable"


def test_codex_is_tool_free_and_refresh_free(router, monkeypatch, tmp_path):
    import base64
    import time
    (tmp_path / "empty").mkdir()
    (tmp_path / "codex").touch()
    token = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 800}).encode()).decode()
    auth = json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": f"sample.{token}.fixture",
                                                        "refresh_token": "private"}})
    def execute(argv, **kwargs):
        assert argv[argv.index("--sandbox")+1] == "read-only"
        assert "--ephemeral" in argv and "shell_tool" in argv
        assert set(kwargs["env"]) == {"HOME", "CODEX_HOME", "PATH"}
        assert not json.loads((tmp_path / "login/auth.json").read_text())["tokens"]["refresh_token"]
        Path(argv[argv.index("--output-last-message")+1]).write_text('{"edits":[]}')
        return subprocess.CompletedProcess(argv, 0, '{"type":"turn.completed"}')
    monkeypatch.setattr(router.subprocess, "run", execute)
    assert router.codex("request", auth, tmp_path, tmp_path) == '{"edits":[]}'


@pytest.mark.parametrize("result", ["failed", "blocked_quota", "completed"])
def test_muse_must_verify_its_tool_free_completion(router, monkeypatch, tmp_path, result):
    (tmp_path / "empty").mkdir()
    (tmp_path / "muse").touch()
    (tmp_path / "muse-subscription.py").touch()
    def execute(argv, **kwargs):
        assert "--probe" in argv
        assert set(kwargs["env"]) == {"MUSE_NO_AUTO_UPDATE", "PATH", "MUSE_CODE_SUBSCRIPTION_KEY"}
        output = Path(argv[argv.index("--output-dir")+1])
        output.mkdir()
        receipt = {"status": result, "probe": True, "model": "muse-spark-1.3",
                   "served_model": "muse-spark-1.3", "allow_usage_priced_api": False}
        (output / "receipt.json").write_text(json.dumps(receipt))
        (output / "final.md").write_text('{"edits":[]}')
        return subprocess.CompletedProcess(argv, int(result != "completed"))
    monkeypatch.setattr(router.subprocess, "run", execute)
    if result == "failed":
        with pytest.raises(ValueError, match="uncertain"):
            router.muse("request", "synthetic", tmp_path, tmp_path)
    else:
        expected = None if result == "blocked_quota" else '{"edits":[]}'
        assert router.muse("request", "synthetic", tmp_path, tmp_path) == expected


def test_candidate_capture_survives_missing_editor_output_without_publication():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pr-autofix-execution-reusable.yml").read_text())
    editor = workflow["jobs"]["reusable_editor"]
    steps = {s.get("id"): s for s in editor["steps"]}
    assert "timeout -k 5 30 gh api" in steps["trusted-base"]["run"]
    capture = steps["prepare"]["if"]
    assert "always()" in capture
    for stage in ("codex", "muse", "openrouter"):
        assert f"steps.{stage}.outcome == 'failure'" in capture
        assert f"steps.{stage}.outcome == 'success'" in capture
    assert "steps.verify_exec.outcome == 'success'" in editor["outputs"]["activation"]
    publisher = workflow["jobs"]["reusable_publisher"]
    assert "needs.reusable_editor.result == 'success'" in publisher["if"]
    assert "needs.reusable_editor.outputs.activation == 'active'" in publisher["if"]


@pytest.mark.parametrize("message,partial,decline", [
    ("Quota exceeded. Check your plan and billing details.", False, True),
    ("You’ve hit your usage limit. Try again later.", False, True),
    ("You’ve hit your usage limit for GPT. Switch to another model now, or retry.", False, True),
    ("unexpected status 401 Unauthorized: expired", False, True),
    ("Quota exceeded. Check your plan and billing details.", True, False),
    ("unknown network error", False, False),
    ("model says: You’ve hit your usage limit.", False, False),
])
def test_codex_message_only_terminal_refusal(router, monkeypatch, tmp_path, message, partial, decline):
    import base64
    import time
    (tmp_path / "empty").mkdir()
    (tmp_path / "codex").touch()
    expiry = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 800}).encode()).decode()
    login = json.dumps({"auth_mode": "chatgpt", "tokens": {"access_token": f"sample.{expiry}.fixture"}})
    events = [{"type": "thread.started"}, {"type": "turn.started"}]
    if partial:
        events.append({"type": "item.completed"})
    events.extend([{"type": "error", "message": message}, {"type": "turn.failed", "error": {"message": message}}])
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 1, "\n".join(map(json.dumps, events))))
    if decline:
        assert router.codex("request", login, tmp_path, tmp_path) is None
    else:
        with pytest.raises(ValueError, match="uncertain"):
            router.codex("request", login, tmp_path, tmp_path)
