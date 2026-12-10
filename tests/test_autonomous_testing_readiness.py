from __future__ import annotations

import copy
import json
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
    result = run_validator(
        FIXTURE.parent,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "release_gated"' in result.stdout
    assert '"errors": []' in result.stdout
    assert '"fixture_declaration_hash": "d053f9fc5533543790a3c0956385e7433ed4aef56d9da7c2842ad3e52a622009"' in result.stdout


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
    result = run_validator(tmp_path, "--require-state", "release_gated", "--product-revision", "example-revision")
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


def test_malformed_observed_at_is_schema_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "infrastructure":
            doc["observed_at"] = "unknown"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "date-time" in result.stdout
    assert "Traceback" not in result.stderr


def test_schema_errors_do_not_print_rejected_values_in_text_or_json(tmp_path):
    marker = "synthetic-rejected-value-not-a-secret"
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["secret_ref"]["version"] = {"nested": marker}
    write_docs(tmp_path, docs)
    for fmt in ("text", "json"):
        result = run_validator(tmp_path, "--format", fmt)
        assert result.returncode == 1
        assert marker not in result.stdout
        assert marker not in result.stderr


def test_fixture_allowed_environments_are_enforced(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "fixture-identity":
            doc["constraints"]["allowed_environments"] = ["staging"]
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "does not allow environment 'uat'" in result.stdout
    assert '"declared": false' in result.stdout


def test_require_state_rejects_empty_binding_set(tmp_path):
    fixture_only = [doc for doc in load_docs() if doc["kind"] == "fixture-identity"]
    write_docs(tmp_path, fixture_only)
    result = run_validator(tmp_path, "--require-state", "release_gated", "--product-revision", "example-revision", "--format", "json")
    assert result.returncode == 1
    assert "requires at least one capability-binding document" in result.stdout


def test_invalid_document_shape_returns_schema_report_without_traceback(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["auth"] = None
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert '"bindings": []' in result.stdout
    assert "violates" in result.stdout
    assert "Traceback" not in result.stderr


def test_same_timestamp_non_passing_probe_wins_conflict(tmp_path):
    docs = copy.deepcopy(load_docs())
    conflict = copy.deepcopy(docs[5])
    conflict["id"] = "probe-infra-conflict"
    conflict["result"] = "drifted"
    docs.append(conflict)
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "infrastructure/example-worker/infrastructure/exact-live-inventory: drifted" in result.stdout
    assert '"provisioned": false' in result.stdout


def test_foreign_environment_probe_does_not_advance_or_regress_binding(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "infrastructure":
            doc["environment"] = "staging"
            doc["result"] = "revoked"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "declared"' in result.stdout
    assert '"provisioned": false' in result.stdout
    assert '"regressions": []' in result.stdout


def test_run_must_match_accepted_matrix_id_and_revision(tmp_path):
    docs = copy.deepcopy(load_docs())
    matrix = next(doc for doc in docs if doc["kind"] == "scenario-matrix")
    other_matrix = copy.deepcopy(matrix)
    other_matrix["id"] = "other-matrix"
    docs.append(other_matrix)
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["matrix_ref"] = "other-matrix"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"autonomous_verified": false' in result.stdout
    assert '"state": "probe_passing"' in result.stdout

    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["revisions"]["matrix"] = 2
    (tmp_path / "revision").mkdir()
    (tmp_path / "revision" / "docs.yaml").write_text(yaml.safe_dump(docs), encoding="utf-8")
    result = run_validator(tmp_path / "revision", "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"autonomous_verified": false' in result.stdout


def test_every_matrix_cell_must_pass_in_run_evidence(tmp_path):
    docs = copy.deepcopy(load_docs())
    matrix = next(doc for doc in docs if doc["kind"] == "scenario-matrix")
    matrix["cells"].append({
        "id": "negative-control",
        "action": "attempt an unapproved operation",
        "expected": "vendor denies access",
    })
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"autonomous_verified": false' in result.stdout


def test_additional_secret_reference_role_names_are_allowed(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            refs = doc.pop("additional_secret_refs")
            doc["additional_secret_refs"] = {"refresh_token": refs["webhook_signing"]}
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_nested_extension_credential_keys_are_scanned(tmp_path):
    docs = copy.deepcopy(load_docs())
    docs[0]["x_extension"] = {"__nested": {"client_secret": "forbidden-shape"}}
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path)
    assert result.returncode == 1
    assert "client_secret" in result.stdout
    assert "credential material key is forbidden" in result.stdout


def test_invalid_utf8_is_reported_as_a_declaration_error(tmp_path):
    (tmp_path / "bad.yaml").write_bytes(b"kind: fixture-identity\n\xff\xfe\n")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "bad.yaml" in result.stdout
    assert "unreadable" in result.stdout
    assert "Traceback" not in result.stderr


def test_non_string_yaml_keys_are_reported_without_crashing(tmp_path):
    (tmp_path / "bad.yaml").write_text("1: not-a-string-key\n", encoding="utf-8")
    result = run_validator(tmp_path)
    assert result.returncode == 1
    assert "mapping keys must be strings" in result.stdout
    assert "Traceback" not in result.stderr


def test_out_of_scope_reference_prevents_declared_maturity(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["environment"] = "staging"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "connector grant example-calendar-grant has environment" in result.stdout
    assert '"state": "designed"' in result.stdout
    assert '"declared": false' in result.stdout


def test_stale_release_evidence_is_not_release_gated(tmp_path):
    result = run_validator(FIXTURE.parent, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "autonomous_verified"' in result.stdout
    assert '"release_gated": false' in result.stdout


def test_reusable_lane_requires_immutable_pack_ref_before_hydration():
    workflow = yaml.safe_load(
        (REPO / ".github/workflows/autonomous-testing-readiness-reusable.yml").read_text(encoding="utf-8")
    )
    inputs = workflow.get("on", workflow.get(True))["workflow_call"]["inputs"]
    assert "full 40-character" in inputs["pack_ref"]["description"]
    steps = workflow["jobs"]["readiness"]["steps"]
    names = [step.get("name", "") for step in steps]
    assert names.index("Require immutable validator revision") < names.index("Hydrate pinned validator")
    gate = steps[names.index("Require immutable validator revision")]
    assert gate["env"]["PACK_REF"] == "${{ inputs.pack_ref }}"
    assert "^[0-9a-f]{40}$" in gate["run"]
    assert "product_revision" in inputs
    validate = steps[names.index("Validate declarations and maturity")]
    assert validate["env"]["PRODUCT_REVISION"] == "${{ inputs.product_revision }}"
    assert "mandatory for release_gated" in inputs["product_revision"]["description"]
    assert '"$REQUIRE_STATE" == release_gated' in validate["run"]
    assert "product_revision is required when require_state is release_gated" in validate["run"]
    assert '"${product_args[@]}"' in validate["run"]


def test_recursive_yaml_collection_is_rejected_without_source_excerpt(tmp_path):
    (tmp_path / "bad.yaml").write_text("a: &x\n  kind: fixture-identity\n  self: *x\n", encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "parse error" in result.stdout
    assert "Traceback" not in result.stderr
    assert "fixture-identity" not in result.stdout


def test_yaml_parse_report_omits_source_line_content(tmp_path):
    marker = "credential-looking-line-must-not-appear"
    (tmp_path / "bad.yaml").write_text(f"kind: [unclosed\n{marker}\n", encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "parse error" in result.stdout
    assert marker not in result.stdout
    assert marker not in result.stderr


def test_invalid_datetime_offset_minutes_are_schema_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt":
            doc["observed_at"] = "2026-01-01T00:30:00+01:99"
            break
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "date-time" in result.stdout


def test_non_string_kind_does_not_crash_schema_diagnostics(tmp_path):
    docs = copy.deepcopy(load_docs())
    docs[0]["kind"] = ["fixture-identity"]
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "violates" in result.stdout
    assert "Traceback" not in result.stderr


def test_non_fixture_constraints_extension_does_not_crash_or_apply_allowlist(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "scenario-matrix":
            doc["constraints"] = "extension-string"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json", "--reference-time", "2026-01-01T01:00:00Z", "--product-revision", "example-revision")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "does not allow environment" not in result.stdout


def test_same_time_revocation_beats_generic_failure(tmp_path):
    docs = copy.deepcopy(load_docs())
    base = next(doc for doc in docs if doc["kind"] == "probe-receipt")
    failure = copy.deepcopy(base)
    failure["id"] = "probe-infra-failure-same-time"
    failure["result"] = "fail"
    revoked = copy.deepcopy(base)
    revoked["id"] = "probe-infra-revoked-same-time"
    revoked["result"] = "revoked"
    docs.extend([failure, revoked])
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "infrastructure/example-worker/infrastructure/exact-live-inventory: revoked" in result.stdout
    assert '"provisioned": false' in result.stdout


def test_duplicate_matrix_cell_ids_are_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    matrix = next(doc for doc in docs if doc["kind"] == "scenario-matrix")
    matrix["cells"].append({
        "id": matrix["cells"][0]["id"],
        "action": "different unexecuted action",
        "expected": "different outcome",
    })
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "duplicate scenario matrix cell id" in result.stdout


def test_live_run_requires_fixture_and_infrastructure_revision_metadata(tmp_path):
    for missing in ("fixture_declaration_hash", "infrastructure"):
        docs = copy.deepcopy(load_docs())
        for doc in docs:
            if doc["kind"] == "run-evidence":
                doc["revisions"].pop(missing)
        target = tmp_path / missing
        target.mkdir()
        write_docs(target, docs)
        result = run_validator(target, "--format", "json", "--reference-time", "2026-01-01T01:00:00Z", "--product-revision", "example-revision")
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"autonomous_verified": false' in result.stdout


def test_wrong_product_revision_does_not_release_gate(tmp_path):
    result = run_validator(
        FIXTURE.parent,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "newer-revision",
    )
    assert result.returncode == 2
    assert '"autonomous_verified": false' in result.stdout
    assert '"release_gated": false' in result.stdout


def test_release_gated_requires_product_revision_argument():
    result = run_validator(
        FIXTURE.parent,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
    )
    assert result.returncode == 2
    assert "--product-revision is required when --require-state release_gated" in result.stderr
    assert not result.stdout


def test_future_run_and_probe_evidence_do_not_count_at_reference_time(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["finished_at"] = "2026-01-01T02:00:00Z"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json", "--reference-time", "2026-01-01T01:00:00Z", "--product-revision", "example-revision")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"autonomous_verified": false' in result.stdout


def test_future_regression_does_not_hide_current_pass(tmp_path):
    docs = copy.deepcopy(load_docs())
    regression = copy.deepcopy(next(doc for doc in docs if doc["kind"] == "probe-receipt"))
    regression["id"] = "probe-future-revoked"
    regression["result"] = "revoked"
    regression["observed_at"] = "2026-01-01T02:00:00Z"
    docs.append(regression)
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json", "--reference-time", "2026-01-01T01:00:00Z", "--product-revision", "example-revision")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"provisioned": true' in result.stdout
    assert '"regressions": []' in result.stdout


def test_overflowing_release_window_is_rejected_before_report():
    result = run_validator(FIXTURE.parent, "--release-evidence-max-age-hours", "1e12", "--format", "json")
    assert result.returncode == 2
    assert "too large" in result.stderr
    assert not result.stdout


def test_grant_fixture_dependency_error_prevents_declared_state(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["resource_scope"]["fixture_identity"] = "missing-fixture"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "unknown fixture identity missing-fixture" in result.stdout
    assert '"declared": false' in result.stdout
    assert '"state": "designed"' in result.stdout


def test_acceptance_matrix_product_must_match_binding_product(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "scenario-matrix":
            doc["product"] = "other-product"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "has product='other-product', expected 'example-product'" in result.stdout
    assert '"declared": false' in result.stdout


def test_unquoted_yaml_timestamps_remain_declaration_strings(tmp_path):
    text = FIXTURE.read_text(encoding="utf-8").replace(
        '"2026-01-01T00:30:00Z"', '2026-01-01T00:30:00Z'
    )
    (tmp_path / "docs.yaml").write_text(text, encoding="utf-8")
    result = run_validator(
        tmp_path,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "release_gated"' in result.stdout


def test_yaml_aliases_are_rejected_before_validation(tmp_path):
    (tmp_path / "bad.yaml").write_text(
        "base: &base\n  kind: fixture-identity\ncopy: *base\n",
        encoding="utf-8",
    )
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "parse error" in result.stdout
    assert "Traceback" not in result.stderr


def test_duplicate_run_cell_ids_are_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["cells"].append({
                "id": doc["cells"][0]["id"],
                "status": "fail",
                "summary": "conflicting duplicate result",
            })
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "duplicate run evidence cell id" in result.stdout


def test_release_receipt_must_identify_the_qualifying_run(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "release-gate":
            doc["evidence"]["run_id"] = "run-from-another-matrix-execution"
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "autonomous_verified"' in result.stdout
    assert '"release_gated": false' in result.stdout


def test_release_receipt_must_follow_run_completion(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "release-gate":
            doc["observed_at"] = "2026-01-01T00:19:00Z"
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "autonomous_verified"' in result.stdout
    assert '"release_gated": false' in result.stdout


def test_regression_caps_maturity_even_when_another_probe_name_passes(tmp_path):
    docs = copy.deepcopy(load_docs())
    runtime = next(
        doc for doc in docs
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "runtime-configuration"
    )
    revoked = copy.deepcopy(runtime)
    revoked["id"] = "probe-runtime-revoked-old-name"
    revoked["probe"]["name"] = "retired-runtime-config"
    revoked["result"] = "revoked"
    revoked["observed_at"] = "2026-01-01T00:01:30Z"
    docs.append(revoked)
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "credentialled"' in result.stdout
    assert '"next_requirement": "applied"' in result.stdout
    assert "retired-runtime-config: revoked" in result.stdout


def test_explicit_malformed_yaml_timestamp_is_schema_error_not_crash(tmp_path):
    text = FIXTURE.read_text(encoding="utf-8").replace(
        'observed_at: "2026-01-01T00:00:00Z"',
        'observed_at: !!timestamp 2026-02-30T00:00:00Z',
        1,
    )
    (tmp_path / "docs.yaml").write_text(text, encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "date-time" in result.stdout
    assert "Traceback" not in result.stderr


def test_explicit_valid_yaml_timestamp_remains_a_string(tmp_path):
    text = FIXTURE.read_text(encoding="utf-8").replace(
        'observed_at: "2026-01-01T00:00:00Z"',
        'observed_at: !!timestamp "2026-01-01T00:00:00Z"',
        1,
    )
    (tmp_path / "docs.yaml").write_text(text, encoding="utf-8")
    result = run_validator(
        tmp_path,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_sub_microsecond_declaration_timestamps_are_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["finished_at"] = "2026-01-01T00:20:00.1234567Z"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "date-time" in result.stdout


def test_sub_microsecond_reference_time_is_rejected_before_report():
    result = run_validator(
        FIXTURE.parent,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00.1234567Z",
    )
    assert result.returncode == 2
    assert "at most microsecond precision" in result.stderr
    assert not result.stdout


def test_autonomous_verified_defaults_to_runtime_configuration_revision():
    result = run_validator(
        FIXTURE.parent,
        "--require-state", "autonomous_verified",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"autonomous_verified": true' in result.stdout


def test_runtime_configuration_must_match_evaluated_product_revision(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "runtime-configuration":
            doc["evidence"]["product_revision"] = "previous-revision"
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "credentialled"' in result.stdout
    assert '"applied": false' in result.stdout


def test_duplicate_run_id_in_binding_scope_is_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    duplicate = copy.deepcopy(next(doc for doc in docs if doc["kind"] == "run-evidence"))
    duplicate["id"] = "run-example-duplicate"
    docs.append(duplicate)
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "duplicate run_id" in result.stdout


def test_run_finishing_before_it_started_is_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["started_at"] = "2026-01-01T00:21:00Z"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "finished before it started" in result.stdout


def test_regression_survives_later_failure_until_same_probe_passes(tmp_path):
    docs = copy.deepcopy(load_docs())
    infra = next(
        doc for doc in docs
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "infrastructure"
    )
    revoked = copy.deepcopy(infra)
    revoked["id"] = "probe-infra-revoked"
    revoked["result"] = "revoked"
    revoked["observed_at"] = "2026-01-01T00:01:00Z"
    failed = copy.deepcopy(infra)
    failed["id"] = "probe-infra-failed"
    failed["result"] = "fail"
    failed["observed_at"] = "2026-01-01T00:02:00Z"
    other_pass = copy.deepcopy(infra)
    other_pass["id"] = "probe-infra-other-pass"
    other_pass["probe"]["name"] = "other-inventory-probe"
    other_pass["observed_at"] = "2026-01-01T00:03:00Z"
    docs.extend([revoked, failed, other_pass])
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "declared"' in result.stdout
    assert "exact-live-inventory: revoked" in result.stdout


def test_same_named_probe_pass_clears_regression_despite_intervening_failure(tmp_path):
    docs = copy.deepcopy(load_docs())
    infra = next(
        doc for doc in docs
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "infrastructure"
    )
    revoked = copy.deepcopy(infra)
    revoked["id"] = "probe-infra-revoked"
    revoked["result"] = "revoked"
    revoked["observed_at"] = "2026-01-01T00:01:00Z"
    failed = copy.deepcopy(infra)
    failed["id"] = "probe-infra-failed"
    failed["result"] = "fail"
    failed["observed_at"] = "2026-01-01T00:02:00Z"
    recovered = copy.deepcopy(infra)
    recovered["id"] = "probe-infra-recovered"
    recovered["observed_at"] = "2026-01-01T00:03:00Z"
    docs.extend([revoked, failed, recovered])
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"regressions": []' in result.stdout


def test_duplicate_json_members_are_rejected_before_schema_validation(tmp_path):
    run = copy.deepcopy(next(doc for doc in load_docs() if doc["kind"] == "run-evidence"))
    encoded = json.dumps([run])
    encoded = encoded.replace('"verdict": "pass"', '"verdict": "fail", "verdict": "pass"', 1)
    (tmp_path / "docs.json").write_text(encoded, encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "DuplicateObjectMemberError" in result.stdout
    assert "Traceback" not in result.stderr


def test_empty_json_array_is_rejected_as_no_declarations(tmp_path):
    (tmp_path / "docs.json").write_text("[]", encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "no declaration documents loaded" in result.stdout


def test_missing_grant_secret_ref_prevents_dependent_declared_state(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc.pop("secret_ref")
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["bindings"][0]["state"] == "designed"
    assert report["bindings"][0]["checks"]["declared"] is False


def test_revision_bound_checks_are_false_without_any_product_revision(tmp_path):
    docs = [
        doc for doc in copy.deepcopy(load_docs())
        if not (
            doc["kind"] == "probe-receipt"
            and doc["probe"]["class"] == "runtime-configuration"
        )
    ]
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["checks"]["autonomous_verified"] is False
    assert report["bindings"][0]["checks"]["release_gated"] is False


def test_inferred_revision_does_not_release_gate_default_report():
    result = run_validator(
        FIXTURE.parent,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["state"] == "autonomous_verified"
    assert report["bindings"][0]["checks"]["autonomous_verified"] is True
    assert report["bindings"][0]["checks"]["release_gated"] is False


def test_runtime_and_release_receipts_require_identity_evidence(tmp_path):
    for probe_class, field in (
        ("runtime-configuration", "product_revision"),
        ("release-gate", "run_id"),
    ):
        docs = copy.deepcopy(load_docs())
        for doc in docs:
            if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == probe_class:
                doc["evidence"].pop(field)
        target = tmp_path / probe_class
        target.mkdir()
        write_docs(target, docs)
        result = run_validator(target, "--format", "json")
        assert result.returncode == 1
        assert field in result.stdout
        assert "violates required" in result.stdout
        assert "Traceback" not in result.stderr


def test_default_revision_inference_withholds_mismatched_run_evidence(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["revisions"]["product"] = "newer-revision"
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["checks"]["applied"] is True
    assert report["bindings"][0]["checks"]["autonomous_verified"] is False
    assert report["bindings"][0]["state"] == "probe_passing"


def test_release_gate_accepts_an_earlier_run_with_its_own_fresh_receipt(tmp_path):
    docs = copy.deepcopy(load_docs())
    original = next(doc for doc in docs if doc["kind"] == "run-evidence")
    later = copy.deepcopy(original)
    later["id"] = "run-example-later"
    later["run_id"] = "run-2026-01-01-later"
    later["started_at"] = "2026-01-01T00:15:00Z"
    later["finished_at"] = "2026-01-01T00:25:00Z"
    docs.append(later)
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--require-state", "release_gated",
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"state": "release_gated"' in result.stdout


def test_duplicate_yaml_mapping_keys_are_rejected_before_schema_validation(tmp_path):
    (tmp_path / "bad.yaml").write_text(
        "kind: fixture-identity\nkind: connector-grant\n",
        encoding="utf-8",
    )
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "parse error" in result.stdout
    assert "Traceback" not in result.stderr


def test_unhashable_yaml_mapping_key_is_reported_without_crashing(tmp_path):
    (tmp_path / "bad.yaml").write_text(
        "? [not, hashable]\n: value\n",
        encoding="utf-8",
    )
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "parse error" in result.stdout
    assert "Traceback" not in result.stderr


def test_unknown_capability_requirement_key_is_rejected(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "capability-binding":
            doc["requires"]["infrastucture"] = list(doc["requires"].get("infrastructure", []))
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "violates additionalProperties False" in result.stdout


def test_oversized_integer_conversion_is_a_per_file_parse_error(tmp_path):
    digits = "9" * 5000
    cases = {
        "bad.json": '{"version": ' + digits + '}',
        "bad.yaml": "version: " + digits + "\n",
    }
    for name, text in cases.items():
        target = tmp_path / name.split(".", 1)[1]
        target.mkdir()
        (target / name).write_text(text, encoding="utf-8")
        result = run_validator(target, "--format", "json")
        assert result.returncode == 1
        assert "parse error" in result.stdout
        assert "Traceback" not in result.stderr


def test_explicit_null_yaml_document_is_rejected(tmp_path):
    (tmp_path / "bad.yaml").write_text("---\n...\n", encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "document must be an object" in result.stdout
    assert "Traceback" not in result.stderr


def test_non_json_yaml_value_type_is_rejected_before_schema_validation(tmp_path):
    (tmp_path / "bad.yaml").write_text(
        "kind: fixture-identity\nid: bad-binary\npayload: !!binary aGVsbG8=\n",
        encoding="utf-8",
    )
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "unsupported declaration value type bytes" in result.stdout
    assert "Traceback" not in result.stderr


def test_deep_yaml_nesting_is_rejected_without_recursive_scan_crash(tmp_path):
    value = "leaf"
    for _ in range(80):
        value = "[" + value + "]"
    (tmp_path / "bad.yaml").write_text("kind: fixture-identity\nid: deep\npayload: " + value + "\n", encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "excessive nesting is forbidden" in result.stdout
    assert "Traceback" not in result.stderr


def test_invalid_duplicate_run_cells_do_not_yield_autonomous_maturity(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["cells"].append(copy.deepcopy(doc["cells"][0]))
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert "duplicate run evidence cell id" in json.dumps(report["errors"])
    assert report["bindings"][0]["state"] == "designed"
    assert report["bindings"][0]["checks"]["declared"] is False


def test_require_state_json_distinguishes_low_maturity_and_active_regressions(tmp_path):
    docs = copy.deepcopy(load_docs())
    drifted = copy.deepcopy(docs[5])
    drifted["id"] = "probe-infra-drifted"
    drifted["result"] = "drifted"
    drifted["observed_at"] = "2026-01-02T00:00:00Z"
    docs.append(drifted)
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--require-state", "release_gated",
        "--product-revision", "example-revision",
        "--format", "json",
    )
    assert result.returncode == 2
    report = json.loads(result.stdout)
    failure = report["require_state_failure"]
    assert failure["below_required_state"] == ["example-product-uat"]
    assert failure["active_regressions"] == ["example-product-uat"]


def test_active_regression_is_not_misreported_as_below_satisfied_required_state(tmp_path):
    docs = copy.deepcopy(load_docs())
    regressed = copy.deepcopy(docs[-1])
    regressed["id"] = "probe-release-gate-drifted"
    regressed["result"] = "drifted"
    regressed["observed_at"] = "2026-01-02T00:00:00Z"
    docs.append(regressed)
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--require-state", "applied",
        "--format", "json",
    )
    assert result.returncode == 2
    failure = json.loads(result.stdout)["require_state_failure"]
    assert failure["below_required_state"] == []
    assert failure["active_regressions"] == ["example-product-uat"]


def test_top_level_meeting_runners_is_rejected_as_misplaced_dependency(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "capability-binding":
            runners = doc["requires"].pop("meeting_runners")
            doc["meeting_runners"] = runners
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "violates additionalProperties False" in result.stdout


def test_resource_scope_rejects_misspelled_unknown_keys(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "connector-grant":
            doc["resource_scope"]["approved_resource"] = doc["resource_scope"].pop("approved_resources")
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "violates additionalProperties False" in result.stdout


def test_yaml_ordered_map_tuple_values_are_rejected_as_non_json_types(tmp_path):
    (tmp_path / "bad.yaml").write_text(
        "kind: fixture-identity\nid: tuple-value\npayload: !!omap\n  - a: 1\n",
        encoding="utf-8",
    )
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "unsupported declaration value type tuple" in result.stdout
    assert "Traceback" not in result.stderr


def test_declaration_shape_failure_suppresses_maturity_evaluation(tmp_path):
    write_docs(tmp_path, load_docs())
    (tmp_path / "bad.yaml").write_text(
        "kind: probe-receipt\nid: malformed-receipt\nmetadata: !!binary aGVsbG8=\n",
        encoding="utf-8",
    )
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert "unsupported declaration value type bytes" in json.dumps(report["errors"])
    assert report["bindings"] == []


def test_release_gate_regression_is_not_cleared_by_pass_with_unresolved_run(tmp_path):
    docs = copy.deepcopy(load_docs())
    release = next(
        doc for doc in docs
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "release-gate"
    )
    drifted = copy.deepcopy(release)
    drifted["id"] = "probe-release-gate-drifted"
    drifted["result"] = "drifted"
    drifted["observed_at"] = "2026-01-01T00:40:00Z"
    mistyped = copy.deepcopy(release)
    mistyped["id"] = "probe-release-gate-mistyped-run"
    mistyped["observed_at"] = "2026-01-01T00:50:00Z"
    mistyped["evidence"]["run_id"] = "run-from-another-matrix-execution"
    docs.extend([drifted, mistyped])
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["state"] == "autonomous_verified"
    assert report["bindings"][0]["checks"]["release_gated"] is False
    assert "release-gate" in json.dumps(report["bindings"][0]["regressions"])


def test_release_gate_regression_recovers_with_a_valid_replacement_pair(tmp_path):
    docs = copy.deepcopy(load_docs())
    release = next(
        doc for doc in docs
        if doc["kind"] == "probe-receipt" and doc["probe"]["class"] == "release-gate"
    )
    run = next(doc for doc in docs if doc["kind"] == "run-evidence")
    replacement_run = copy.deepcopy(run)
    replacement_run["id"] = "run-example-replacement"
    replacement_run["run_id"] = "run-2026-01-01-replacement"
    replacement_run["started_at"] = "2026-01-01T00:40:00Z"
    replacement_run["finished_at"] = "2026-01-01T00:45:00Z"
    drifted = copy.deepcopy(release)
    drifted["id"] = "probe-release-gate-drifted"
    drifted["result"] = "drifted"
    drifted["observed_at"] = "2026-01-01T00:35:00Z"
    replacement_pass = copy.deepcopy(release)
    replacement_pass["id"] = "probe-release-gate-replacement-pass"
    replacement_pass["observed_at"] = "2026-01-01T00:50:00Z"
    replacement_pass["evidence"]["run_id"] = "run-2026-01-01-replacement"
    docs.extend([replacement_run, drifted, replacement_pass])
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["state"] == "release_gated"
    assert report["bindings"][0]["regressions"] == []


def test_stale_fixture_hash_does_not_qualify_autonomous_evidence(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["revisions"]["fixture_declaration_hash"] = "0" * 64
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["state"] == "probe_passing"
    assert report["bindings"][0]["checks"]["autonomous_verified"] is False


def test_fixture_declaration_change_invalidates_historical_run_evidence(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "fixture-identity":
            doc["identity"]["display_name"] = "Renamed Synthetic Organiser"
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01T01:00:00Z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["bindings"][0]["checks"]["autonomous_verified"] is False


def test_lowercase_rfc3339_forms_are_accepted_consistently(tmp_path):
    docs = copy.deepcopy(load_docs())

    def lowercase_times(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"observed_at", "started_at", "finished_at"} and isinstance(child, str):
                    value[key] = child.replace("T", "t").replace("Z", "z")
                else:
                    lowercase_times(child)
        elif isinstance(value, list):
            for child in value:
                lowercase_times(child)

    lowercase_times(docs)
    write_docs(tmp_path, docs)
    result = run_validator(
        tmp_path,
        "--format", "json",
        "--reference-time", "2026-01-01t01:00:00z",
        "--product-revision", "example-revision",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["bindings"][0]["state"] == "release_gated"


def test_unloadable_evidence_file_suppresses_maturity_evaluation(tmp_path):
    write_docs(tmp_path, load_docs())
    (tmp_path / "broken.yaml").write_text("kind: probe-receipt\nid: [unterminated\n", encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert "parse error" in json.dumps(report["errors"])
    assert report["bindings"] == []


def test_duplicate_document_identity_suppresses_maturity_evaluation(tmp_path):
    docs = copy.deepcopy(load_docs())
    docs.append(copy.deepcopy(next(doc for doc in docs if doc["kind"] == "probe-receipt")))
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert "duplicate" in json.dumps(report["errors"])
    assert report["bindings"] == []


def test_non_finite_numbers_are_rejected_and_suppress_maturity(tmp_path):
    docs = copy.deepcopy(load_docs())
    for doc in docs:
        if doc["kind"] == "fixture-identity":
            doc["metadata"] = {"fixture_cost": float("nan")}
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert "non-finite numbers are forbidden" in json.dumps(report["errors"])
    assert report["bindings"] == []


def test_unrepresentable_integer_is_a_sanitised_declaration_error(tmp_path):
    text = FIXTURE.read_text(encoding="utf-8")
    huge = "0x" + "f" * 4000
    text = text.replace(
        "    forbidden_uses: [production-traffic, customer-data]\n",
        "    forbidden_uses: [production-traffic, customer-data]\n  metadata:\n    fixture_cost: " + huge + "\n",
        1,
    )
    (tmp_path / "docs.yaml").write_text(text, encoding="utf-8")
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    report = json.loads(result.stdout)
    assert "integer exceeds canonical serialization limit" in json.dumps(report["errors"])
    assert report["bindings"] == []


def test_malformed_hash_is_schema_error_but_expected_hash_remains_reported(tmp_path):
    docs = copy.deepcopy(load_docs())
    expected = "d053f9fc5533543790a3c0956385e7433ed4aef56d9da7c2842ad3e52a622009"
    for doc in docs:
        if doc["kind"] == "run-evidence":
            doc["revisions"]["fixture_declaration_hash"] = expected + "\n"
    write_docs(tmp_path, docs)
    result = run_validator(tmp_path, "--format", "json")
    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["bindings"] == []
    assert report["fixture_declaration_hashes"]["example-product-uat"] == expected
