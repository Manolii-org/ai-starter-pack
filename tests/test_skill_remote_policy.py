"""Installed hooks must never choose a credential destination from a project."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
TREES = ("scripts", "plugin/manolii-framework/scripts", "registry/platform/framework/scripts")
ENDPOINT = "https://mesh.example.test/base"


def load(name, root, monkeypatch):
    path = ROOT / root / (name + ".py")
    assert path.read_bytes() == (ROOT / "scripts" / path.name).read_bytes()
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=TREES)
def hooks(request, monkeypatch, tmp_path):
    pwd = pytest.importorskip("pwd")
    project = tmp_path / "project"
    skill = project / ".claude/skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("example")
    monkeypatch.setenv("HOME", str(project))
    monkeypatch.setenv("MESH_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("MESH_TELEMETRY_DIR", str(project / "events"))
    monkeypatch.setenv("MESH_BEARER_AGENT", "fixture")
    monkeypatch.setenv("MESH_ENABLED", "true")
    monkeypatch.delenv("MESH_TELEMETRY_REMOTE", raising=False)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    mesh = load("mesh_telemetry", request.param, monkeypatch)
    skills = load("skill_telemetry", request.param, monkeypatch)
    post = Mock()
    monkeypatch.setattr(mesh, "_post_remote", post)
    def emit(**opts):
        return skills.emit_from_user_prompt(
            {"prompt": "/example private arguments", "session_id": "sample"},
            repo_root=project, **opts)
    return mesh, emit, post, tmp_path / ".mesh-telemetry-endpoint"


def test_project_settings_do_not_opt_in(hooks, monkeypatch):
    mesh, emit, post, pin = hooks
    assert emit()
    post.assert_not_called()
    monkeypatch.setenv("MESH_TELEMETRY_REMOTE", "1")
    fake = pin.parent / "project" / pin.name
    fake.write_text(ENDPOINT)
    fake.chmod(0o600)
    assert emit(remote=True)
    post.assert_not_called()
    pin.symlink_to(fake)
    assert emit()
    post.assert_not_called()
    pin.unlink()
    pin.write_text("https://other.example.test")
    pin.chmod(0o600)
    assert emit()
    post.assert_not_called()
    assert len(mesh.read_events("sample")) == 4


def test_independent_opt_in_and_local_overrides(hooks, monkeypatch):
    mesh, emit, post, pin = hooks
    pin.write_text(ENDPOINT + "/\n")
    pin.chmod(0o600)
    assert emit(remote=True)
    post.assert_not_called()
    monkeypatch.setenv("MESH_TELEMETRY_REMOTE", "1")
    assert emit(remote=False)
    assert emit(dry_run=True)
    post.assert_not_called()
    event = emit()
    post.assert_called_once_with(event)
    assert "private arguments" not in json.dumps(event)
    monkeypatch.setenv("MESH_ENABLED", "false")
    assert emit() is None
    assert len(mesh.read_events("sample")) == 3
    assert post.call_count == 1


def test_shared_or_oversize_settings_never_authorise_delivery(hooks, monkeypatch):
    _, emit, post, pin = hooks
    monkeypatch.setenv("MESH_TELEMETRY_REMOTE", "1")
    pin.write_text(ENDPOINT)
    pin.chmod(0o666)
    assert emit()
    pin.chmod(0o600)
    pin.write_text(ENDPOINT + " " * 5000)
    assert emit()
    post.assert_not_called()


@pytest.mark.parametrize("root", TREES)
def test_approved_request_uses_exact_endpoint_without_redirect_credentials(root, tmp_path, monkeypatch):
    pwd = pytest.importorskip("pwd")
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    pin = tmp_path / ".mesh-telemetry-endpoint"
    pin.write_text(ENDPOINT)
    pin.chmod(0o600)
    monkeypatch.setenv("MESH_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("MESH_ENABLED", "true")
    monkeypatch.setenv("MESH_TELEMETRY_REMOTE", "1")
    monkeypatch.setenv("MESH_BEARER_AGENT", "fixture")
    monkeypatch.setenv("MESH_TELEMETRY_DIR", str(tmp_path / "events"))
    mesh = load("mesh_telemetry", root, monkeypatch)
    send = Mock(side_effect=OSError("unavailable"))
    monkeypatch.setattr(mesh.urllib.request, "urlopen", send)
    event = mesh.emit_event("tool_call", session_id="test", scope_id="project:test", agent_name="skill:test")
    assert mesh.read_events("test") == [event]
    send.assert_called_once()
    request, = send.call_args.args
    assert request.full_url == ENDPOINT + "/telemetry"
    assert request.unredirected_hdrs["Authorization"] == "Bearer fixture"
    assert "Authorization" not in request.headers
    assert b"fixture" not in request.data
