"""ai-manifest schema 1.1: backward-compatible minor (functional plan WS6).

Proves that every 1.0 manifest (the one rendered by pack 2.0.0 included)
still loads in the resolver and validates against the schema, and that the
1.1 fields are optional, defaulted (stable channel, platform connection off)
and fail closed when malformed. The resolver and the schema must agree.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ai_resolve_minor", ROOT / "scripts" / "ai-resolve.py")
resolve = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = resolve  # dataclass field resolution needs the module registered
_spec.loader.exec_module(resolve)
jsonschema = pytest.importorskip("jsonschema")
SCHEMA = json.loads((ROOT / "schemas" / "ai-manifest.schema.json").read_text())

# Verbatim manifest rendered by pack v2.0.0 (`git show v2.0.0:ai-manifest.yaml`).
V2_0_0_MANIFEST = """\
version: 1
universe: unregistered
requires:
  - plugin: platform/framework
    ref: "2.0.0"
feature_flags:
  native_guidance_continuation: true
  native_guidance_operational_skills: true
surfaces: [claude-code, codex]
"""

V1_1_MANIFEST = """\
version: 1
schema_version: "1.1"
universe: unregistered
channel: edge
profile: saas-default
extension_points: [review.gate, release.notes]
platform_connection:
  enabled: true
  features: [kl-recall]
requires:
  - plugin: platform/framework
    ref: "2.1.0"
"""


def load(tmp_path, text):
    path = tmp_path / "ai-manifest.yaml"
    path.write_text(text)
    return resolve.load_manifest(path)


def schema_valid(text):
    return jsonschema.Draft202012Validator(SCHEMA).is_valid(yaml.safe_load(text))


@pytest.mark.parametrize("text", [V2_0_0_MANIFEST, (ROOT / "ai-manifest.yaml").read_text()],
                         ids=["pack-v2.0.0", "pack-current"])
def test_1_0_manifests_still_resolve_and_validate(tmp_path, text):
    data = load(tmp_path, text)
    assert data["version"] == 1
    assert schema_valid(text)
    assert resolve.manifest_channel(data) == "stable"
    assert resolve.platform_connection_enabled(data) is False


def test_1_1_manifest_resolves_with_declared_fields(tmp_path):
    data = load(tmp_path, V1_1_MANIFEST)
    assert schema_valid(V1_1_MANIFEST)
    assert resolve.manifest_channel(data) == "edge"
    assert resolve.platform_connection_enabled(data) is True


def test_platform_connection_is_off_unless_enabled_is_true(tmp_path):
    text = V1_1_MANIFEST.replace("enabled: true", "enabled: false")
    assert resolve.platform_connection_enabled(load(tmp_path, text)) is False


BAD = {
    "1.1 field without schema_version": V2_0_0_MANIFEST + "channel: stable\n",
    "1.1 field under explicit 1.0": V2_0_0_MANIFEST + 'schema_version: "1.0"\nchannel: stable\n',
    "unknown minor": V2_0_0_MANIFEST + 'schema_version: "1.2"\n',
    "numeric minor": V2_0_0_MANIFEST + "schema_version: 1.1\n",
    "unknown channel": V1_1_MANIFEST.replace("channel: edge", "channel: nightly"),
    "non-bool enabled": V1_1_MANIFEST.replace("enabled: true", 'enabled: "yes"'),
    "extra connection key": V1_1_MANIFEST.replace("  enabled: true", "  enabled: true\n  token: x"),
    "duplicate extension": V1_1_MANIFEST.replace("[review.gate, release.notes]", "[a.b, a.b]"),
    "bad profile": V1_1_MANIFEST.replace("saas-default", "Saas Default"),
    "null profile": V1_1_MANIFEST.replace("profile: saas-default", "profile: null"),
    "null connection": V1_1_MANIFEST.replace(
        "platform_connection:\n  enabled: true\n  features: [kl-recall]", "platform_connection: null"),
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_malformed_minor_fields_fail_closed_in_resolver_and_schema(tmp_path, name):
    with pytest.raises(SystemExit) as raised:
        load(tmp_path, BAD[name])
    assert raised.value.code == 2
    assert not schema_valid(BAD[name])
