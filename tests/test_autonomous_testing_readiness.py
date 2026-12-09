from __future__ import annotations

import copy
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "autonomous_testing_readiness.py"
FIXTURE = REPO / "tests" / "fixtures" / "autonomous-testing" / "valid.yaml"


def load_docs():
    return yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))


def write_docs(tmp_path: Path, docs):
    (tmp_path / "docs.yaml").write_text(yaml.safe_dump(docs), encoding="utf-8")


def run_validator(root: Path, *args: str):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_valid_fixture_reaches_release_gated(tmp_path):
    result = run_validator(FIXTURE.parent, "--require-state", "release_gated", "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "release_gated"' in result.stdout
    assert '"errors": []' in result.stdout


def test_unknown_connector_reference_is_an_error(tmp_path):
    docs = load_docs()
    for doc in docs:
        if doc["kind"] == "capability-binding":
            doc["requires"]["connector_grants"] = ["missing-grant"]
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 1
    assert "unknown connector grant missing-grant" in result.stdout


def test_secret_material_key_is_rejected(tmp_path):
    docs = load_docs()
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["client_secret"] = "not-a-real-secret-but-forbidden-shape"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 1
    assert "credential material key is forbidden" in result.stdout


def test_secret_ref_metadata_is_allowed(tmp_path):
    write_docs(tmp_path, load_docs())
    result = run_validator(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "credential material key is forbidden" not in result.stdout


def test_missing_probe_evidence_stops_at_declared(tmp_path):
    docs = [
        doc for doc in load_docs()
        if doc["kind"] not in {"probe-receipt", "run-evidence"}
    ]
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--require-state", "provisioned")
    assert result.returncode == 2
    assert "example-product-uat: declared" in result.stdout
    assert "below required state provisioned" in result.stdout


def test_latest_drift_probe_regresses_binding(tmp_path):
    docs = copy.deepcopy(load_docs())
    drifted = copy.deepcopy(docs[5])
    drifted["id"] = "probe-infra-drifted"
    drifted["result"] = "drifted"
    drifted["observed_at"] = "2026-01-02T00:00:00Z"
    docs.append(drifted)
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--require-state", "release_gated")
    assert result.returncode == 2
    assert "infrastructure/example-worker/infrastructure/exact-live-inventory: drifted" in result.stdout


def test_service_layer_evidence_does_not_count_as_autonomous(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["evidence_class"] = "partial_service"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0
    assert '"state": "probe_passing"' in result.stdout
    assert '"autonomous_verified": false' in result.stdout


def test_vendor_probe_names_must_match_declared_validation_contract(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "vendor-positive":
            doc["probe"]["name"] = "unexpected-positive-probe"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "applied"' in result.stdout
    assert '"probe_passing": false' in result.stdout


def test_capability_binding_requires_at_least_one_connector_grant(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "capability-binding":
            doc["requires"]["connector_grants"] = []
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 1
    assert "connector_grants" in result.stdout


def test_non_managed_identity_grant_requires_secret_ref(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc.pop("secret_ref")
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 1
    assert "requires secret_ref unless auth.type is managed-identity" in result.stdout


def test_managed_identity_grant_may_omit_secret_ref(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["auth"]["type"] = "managed-identity"
            doc.pop("secret_ref")
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
