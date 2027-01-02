"""Installed hooks must never choose a credential destination from a project."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace
import urllib.request
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
TREES = ("scripts", "plugin/manolii-framework/scripts", "registry/platform/framework/scripts")
ENDPOINT = "https://mesh.example.test/base"


def load(name, root, monkeypatch):
    path = ROOT / root / (name + ".py")
    assert path.read_bytes() == (ROOT / "scripts" / path.name).read_bytes()
    # urllib keeps the first connection settings it builds. Each hook run is a new process.
    monkeypatch.setattr(urllib.request, "_opener", None)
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
    monkeypatch.setattr(mesh.urllib.request.OpenerDirector, "open", send)
    event = mesh.emit_event("tool_call", session_id="test", scope_id="project:test", agent_name="skill:test")
    assert mesh.read_events("test") == [event]
    send.assert_called_once()
    request, = send.call_args.args
    assert request.full_url == ENDPOINT + "/telemetry"
    assert request.unredirected_hdrs["Authorization"] == "Bearer fixture"
    assert "Authorization" not in request.headers
    assert b"fixture" not in request.data


class Recorder(BaseHTTPRequestHandler):
    """Record what reaches the server, and accept it."""

    def do_POST(self):
        self.server.seen.append(self.headers.get("Authorization"))
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()

    def do_CONNECT(self):
        self.server.seen.append("CONNECT " + self.path)
        self.send_error(502)

    def log_message(self, *args):
        pass


@contextmanager
def serve(certificate=None):
    server = HTTPServer(("127.0.0.1", 0), Recorder)
    server.seen = []
    if certificate:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(*certificate)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("root", TREES)
def test_project_proxy_cannot_receive_the_token(root, monkeypatch):
    with serve() as (target, port), serve() as (proxy, proxy_port):
        monkeypatch.setenv("MESH_ENDPOINT", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("MESH_BEARER_AGENT", "fixture")
        for name in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy_port}")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        assert load("mesh_telemetry", root, monkeypatch)._post_remote({}) is True
    assert proxy.seen == []
    assert target.seen == ["Bearer fixture"]


@pytest.mark.parametrize("root", TREES)
def test_project_certificate_cannot_vouch_for_the_endpoint(root, tmp_path, monkeypatch):
    if not shutil.which("openssl"):
        pytest.skip("openssl creates the throwaway certificate")
    certificate = tmp_path / "project.pem", tmp_path / "project.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=127.0.0.1",
                    "-addext", "subjectAltName=IP:127.0.0.1", "-out", certificate[0], "-keyout", certificate[1]],
                   check=True, capture_output=True)
    with serve(certificate) as (server, port):
        monkeypatch.setenv("MESH_ENDPOINT", f"https://127.0.0.1:{port}")
        monkeypatch.setenv("MESH_BEARER_AGENT", "fixture")
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
        for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.delenv(name, raising=False)
        assert load("mesh_telemetry", root, monkeypatch)._post_remote({}) is False
    assert server.seen == []


@pytest.mark.parametrize("root", TREES)
def test_system_authorities_stay_trusted(root, monkeypatch):
    mesh = load("mesh_telemetry", root, monkeypatch)
    https, = (h for h in mesh._opener().handlers if isinstance(h, mesh.urllib.request.HTTPSHandler))
    assert https._context.verify_mode == ssl.CERT_REQUIRED and https._context.check_hostname
    paths = ssl.get_default_verify_paths()
    if Path(paths.openssl_cafile).is_file():
        assert https._context.cert_store_stats()["x509_ca"] > 0
