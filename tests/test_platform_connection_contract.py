"""Platform-connection contract (docs/platform-connection.md).

The pack must work with no Manolii platform connection:

* platform_connection is off unless a manifest enables it explicitly;
* the rendered defaults couple to no maintainer-hosted service;
* security checks fail closed and need no platform credential;
* platform-enhanced features fail open with a visible notice.
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Platform credentials. A security workflow that needs one of these could not
# run unconnected, so it would either fail open or block every consumer.
PLATFORM_SECRET_RE = re.compile(
    r"secrets\.(MCP_API_KEY|KL_[A-Z_]*|DOPPLER_[A-Z_]*|LITELLM_[A-Z_]*|"
    r"MESH_[A-Z_]*|LANGFUSE_[A-Z_]*|MN_[A-Z_]*|CODEX_AUTOMATION_[A-Z_]*)"
)
SECURITY_WORKFLOWS = (
    ".github/workflows/secret-scan-reusable.yml",
    ".github/workflows/secret-scan.yml",
    ".github/workflows/workflow-security-reusable.yml",
)
PLATFORM_FLAGS = ("oss_routing", "kl_integration", "langfuse_telemetry", "mesh_telemetry")


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def resolver():
    return _load("ai_resolve_platform_contract", "scripts/ai-resolve.py")


@pytest.fixture(scope="module")
def retro():
    return _load("session_retrospective_platform_contract", "scripts/session-retrospective.py")


def test_platform_connection_defaults_off(resolver):
    assert resolver.platform_connection_enabled({}) is False
    assert resolver.platform_connection_enabled({"platform_connection": {}}) is False
    assert resolver.platform_connection_enabled({"platform_connection": {"enabled": "true"}}) is False
    assert resolver.platform_connection_enabled({"platform_connection": {"enabled": True}}) is True


def test_shipped_manifest_does_not_enable_platform(resolver):
    data = yaml.safe_load((ROOT / "ai-manifest.yaml").read_text())
    assert resolver.platform_connection_enabled(data) is False


@pytest.mark.parametrize("flag", PLATFORM_FLAGS)
def test_copier_platform_flags_default_off(flag):
    questions = yaml.safe_load((ROOT / "copier.yml").read_text())
    assert questions[flag]["default"] is False, f"{flag} must default to off"


@pytest.mark.parametrize("rel", SECURITY_WORKFLOWS)
def test_security_workflows_need_no_platform_secret(rel):
    text = (ROOT / rel).read_text()
    assert not PLATFORM_SECRET_RE.search(text), f"{rel} depends on a platform credential"


@pytest.mark.parametrize("rel", SECURITY_WORKFLOWS)
def test_security_workflows_fail_closed(rel):
    text = (ROOT / rel).read_text()
    assert not re.search(r"continue-on-error:\s*true", text), f"{rel} must not swallow failures"


def test_kl_feature_fails_open_without_connection(retro, monkeypatch):
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    assert retro._kl_ready("manolii", local_only=False) is False


def test_kl_feature_skip_is_visible(retro, monkeypatch, capsys):
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    retro.mode_kl_only("session-without-platform")
    err = capsys.readouterr().err
    assert "KL not configured; skip" in err
