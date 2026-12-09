#!/usr/bin/env python3
"""Validate autonomous external-system testing declarations and readiness.

Input is a directory of public-safe YAML/JSON documents conforming to
schemas/autonomous-testing/autonomous-testing.v1.schema.json. The validator
performs schema validation when jsonschema is installed, cross-reference and
secret-shape checks, then derives capability maturity from probe receipts and
run evidence. It never reads secret values.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - environment dependent
    yaml = None

try:
    import jsonschema
except ImportError:  # pragma: no cover - environment dependent
    jsonschema = None

REPO = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO / "schemas" / "autonomous-testing" / "autonomous-testing.v1.schema.json"

MATURITY_ORDER = [
    "designed",
    "declared",
    "provisioned",
    "credentialled",
    "applied",
    "probe_passing",
    "autonomous_verified",
    "release_gated",
]
REGRESSION_RESULTS = {"expired", "revoked", "drifted"}

FORBIDDEN_EXACT_KEYS = {
    "password",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "client_secret",
    "client_secret_value",
    "private_key",
    "secret_value",
    "webhook_secret",
    "signing_secret",
}
ALLOWED_METADATA_SUFFIXES = ("_name", "_ref", "_id", "_ids", "_store", "_type", "_policy")
ALLOWED_SECRET_REF_KEYS = {"store", "name", "version"}
PARSE_ERRORS = (json.JSONDecodeError,) + ((yaml.YAMLError,) if yaml is not None else ())


def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def load_documents(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    documents: list[dict[str, Any]] = []
    errors: list[str] = []
    paths = sorted(
        path for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in {".json", ".yaml", ".yml"}
    )
    if not paths:
        errors.append(f"no .json/.yaml/.yml documents found under {root}")
        return documents, errors
    for path in paths:
        rel = path.relative_to(root)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"{rel}: unreadable: {exc}")
            continue
        try:
            if path.suffix.lower() == ".json":
                loaded = json.loads(text)
                items = loaded if isinstance(loaded, list) else [loaded]
            else:
                if yaml is None:
                    errors.append(f"{rel}: PyYAML is required for YAML documents")
                    continue
                items = [doc for doc in yaml.safe_load_all(text) if doc is not None]
                if len(items) == 1 and isinstance(items[0], list):
                    items = items[0]
        except PARSE_ERRORS as exc:
            errors.append(f"{rel}: parse error: {exc}")
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"{rel}#{index + 1}: document must be an object")
                continue
            item = dict(item)
            item["__source"] = str(rel)
            documents.append(item)
    return documents, errors


def secret_key_forbidden(key: str, in_secret_ref: bool) -> bool:
    normalised = key.lower().replace("-", "_")
    if in_secret_ref:
        return normalised not in ALLOWED_SECRET_REF_KEYS
    if normalised in FORBIDDEN_EXACT_KEYS:
        return True
    if normalised.endswith(("_token", "_secret", "_password", "_private_key")):
        return not normalised.endswith(ALLOWED_METADATA_SUFFIXES)
    return False


def scan_secret_shapes(value: Any, path: tuple[str, ...] = ()) -> list[str]:
    errors: list[str] = []
    if isinstance(value, dict):
        in_ref = bool(
            path
            and (
                path[-1] == "secret_ref"
                or (len(path) >= 2 and path[-2] == "additional_secret_refs")
            )
        )
        for key, child in value.items():
            if key.startswith("__"):
                continue
            key_text = str(key)
            display = ".".join((*path, key_text))
            if secret_key_forbidden(key_text, in_ref):
                errors.append(
                    f"{display}: credential material key is forbidden; use secret_ref metadata"
                )
            errors.extend(scan_secret_shapes(child, (*path, key_text)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            errors.extend(scan_secret_shapes(child, (*path, str(index))))
    elif isinstance(value, str) and "-----BEGIN" in value:
        errors.append(f"{'.'.join(path)}: embedded private key material is forbidden")
    return errors


def schema_validate(documents: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if jsonschema is None:
        warnings.append("jsonschema not installed; schema validation skipped")
        return errors, warnings
    if not SCHEMA_PATH.exists():
        errors.append(f"schema missing: {SCHEMA_PATH}")
        return errors, warnings
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator_cls = getattr(jsonschema, "Draft202012Validator", None) or jsonschema.validators.validator_for(schema)
    validator = validator_cls(schema)
    for doc in documents:
        source = doc.get("__source", "<unknown>")
        public_doc = {key: value for key, value in doc.items() if not key.startswith("__")}
        for error in sorted(validator.iter_errors(public_doc), key=lambda e: list(e.path)):
            location = ".".join(str(part) for part in error.path) or "<root>"
            errors.append(f"{source}:{location}: {error.message}")
    return errors, warnings


def index_documents(documents: list[dict[str, Any]]) -> tuple[dict[str, dict[str, dict[str, Any]]], list[str]]:
    indexed: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    errors: list[str] = []
    for doc in documents:
        kind = doc.get("kind")
        doc_id = doc.get("id")
        source = doc.get("__source", "<unknown>")
        if not isinstance(kind, str) or not isinstance(doc_id, str):
            errors.append(f"{source}: kind and id are required strings")
            continue
        if doc_id in indexed[kind]:
            errors.append(f"{source}: duplicate {kind} id {doc_id}")
            continue
        indexed[kind][doc_id] = doc
    return indexed, errors


def same_universe_environment(errors: list[str], parent: dict[str, Any], child: dict[str, Any], label: str) -> None:
    for field in ("universe", "environment"):
        if parent.get(field) != child.get(field):
            errors.append(
                f"{parent.get('__source')}: {label} {child.get('id')} has {field}="
                f"{child.get(field)!r}, expected {parent.get(field)!r}"
            )


def validate_references(indexed: dict[str, dict[str, dict[str, Any]]]) -> list[str]:
    errors: list[str] = []
    fixtures = indexed.get("fixture-identity", {})
    grants = indexed.get("connector-grant", {})
    bindings = indexed.get("capability-binding", {})
    matrices = indexed.get("scenario-matrix", {})
    runners = indexed.get("meeting-runner", {})

    for grant in grants.values():
        auth_type = grant.get("auth", {}).get("type")
        if auth_type != "managed-identity" and not grant.get("secret_ref"):
            errors.append(
                f"{grant.get('__source')}: connector grant {grant.get('id')} requires secret_ref "
                "unless auth.type is managed-identity"
            )
        fixture_id = grant.get("resource_scope", {}).get("fixture_identity")
        if fixture_id and fixture_id not in fixtures:
            errors.append(f"{grant.get('__source')}: unknown fixture identity {fixture_id}")
        elif fixture_id in fixtures:
            same_universe_environment(errors, grant, fixtures[fixture_id], "fixture identity")

    for binding in bindings.values():
        requires = binding.get("requires", {})
        for fixture_id in requires.get("fixture_identities", []):
            if fixture_id not in fixtures:
                errors.append(f"{binding.get('__source')}: unknown fixture identity {fixture_id}")
            else:
                same_universe_environment(errors, binding, fixtures[fixture_id], "fixture identity")
        for grant_id in requires.get("connector_grants", []):
            if grant_id not in grants:
                errors.append(f"{binding.get('__source')}: unknown connector grant {grant_id}")
            else:
                same_universe_environment(errors, binding, grants[grant_id], "connector grant")
        for runner_id in requires.get("meeting_runners", []):
            if runner_id not in runners:
                errors.append(f"{binding.get('__source')}: unknown meeting runner {runner_id}")
            else:
                same_universe_environment(errors, binding, runners[runner_id], "meeting runner")
        matrix_id = binding.get("acceptance", {}).get("matrix")
        if matrix_id not in matrices:
            errors.append(f"{binding.get('__source')}: unknown scenario matrix {matrix_id}")
        else:
            same_universe_environment(errors, binding, matrices[matrix_id], "scenario matrix")

    for evidence in indexed.get("run-evidence", {}).values():
        binding_id = evidence.get("binding_ref")
        matrix_id = evidence.get("matrix_ref")
        if binding_id not in bindings:
            errors.append(f"{evidence.get('__source')}: unknown capability binding {binding_id}")
        if matrix_id not in matrices:
            errors.append(f"{evidence.get('__source')}: unknown scenario matrix {matrix_id}")
    return errors


def latest_probe(
    probes: list[dict[str, Any]],
    subject_kind: str,
    subject_id: str,
    probe_class: str,
    probe_name: str | None = None,
) -> dict[str, Any] | None:
    matching = [
        probe for probe in probes
        if probe.get("subject", {}).get("kind") == subject_kind
        and probe.get("subject", {}).get("id") == subject_id
        and probe.get("probe", {}).get("class") == probe_class
        and (probe_name is None or probe.get("probe", {}).get("name") == probe_name)
    ]
    if not matching:
        return None
    return max(matching, key=lambda probe: parse_time(str(probe.get("observed_at", ""))))


def probe_passed(
    probes: list[dict[str, Any]],
    subject_kind: str,
    subject_id: str,
    probe_class: str,
    probe_name: str | None = None,
) -> bool:
    latest = latest_probe(probes, subject_kind, subject_id, probe_class, probe_name)
    return bool(latest and latest.get("result") == "pass")


def probe_regressions(probes: list[dict[str, Any]], ids: set[tuple[str, str]]) -> list[str]:
    regressions: list[str] = []
    seen: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for probe in probes:
        subject = probe.get("subject", {})
        key = (
            subject.get("kind"),
            subject.get("id"),
            probe.get("probe", {}).get("class"),
            probe.get("probe", {}).get("name"),
        )
        if not all(key) or (subject.get("kind"), subject.get("id")) not in ids:
            continue
        if key not in seen or parse_time(str(probe.get("observed_at", ""))) > parse_time(str(seen[key].get("observed_at", ""))):
            seen[key] = probe
    for (kind, subject_id, probe_class, probe_name), probe in seen.items():
        result = probe.get("result")
        if result in REGRESSION_RESULTS:
            regressions.append(f"{kind}/{subject_id}/{probe_class}/{probe_name}: {result}")
    return regressions


def qualifying_run(runs: list[dict[str, Any]], binding_id: str) -> dict[str, Any] | None:
    candidates = [
        run for run in runs
        if run.get("binding_ref") == binding_id
        and run.get("verdict") == "pass"
        and run.get("evidence_class") == "verified_live"
        and run.get("human_steps") == 0
        and run.get("cells")
        and all(cell.get("status") == "pass" for cell in run.get("cells", []))
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda run: parse_time(str(run.get("finished_at", ""))))


def binding_maturity(
    binding: dict[str, Any],
    indexed: dict[str, dict[str, dict[str, Any]]],
) -> dict[str, Any]:
    binding_id = binding["id"]
    requires = binding.get("requires", {})
    grant_ids = list(requires.get("connector_grants", []))
    infra_ids = list(requires.get("infrastructure", []))
    probes = list(indexed.get("probe-receipt", {}).values())
    runs = list(indexed.get("run-evidence", {}).values())

    checks = {
        "designed": True,
        "declared": not validate_references_for_one(binding, indexed),
        "provisioned": all(
            probe_passed(probes, "infrastructure", infra_id, "infrastructure") for infra_id in infra_ids
        ),
        "credentialled": all(
            probe_passed(probes, "connector-grant", grant_id, "credential-resolution") for grant_id in grant_ids
        ),
        "applied": probe_passed(probes, "capability-binding", binding_id, "runtime-configuration"),
        "probe_passing": all(
            probe_passed(
                probes, "connector-grant", grant_id, "vendor-positive",
                (indexed.get("connector-grant", {}).get(grant_id) or {}).get("validation", {}).get("probe"),
            )
            and probe_passed(
                probes, "connector-grant", grant_id, "vendor-negative",
                (indexed.get("connector-grant", {}).get(grant_id) or {}).get("validation", {}).get("negative_probe"),
            )
            for grant_id in grant_ids
        ),
        "autonomous_verified": qualifying_run(runs, binding_id) is not None,
        "release_gated": probe_passed(probes, "release-gate", binding_id, "release-gate"),
    }

    state = "designed"
    next_requirement = None
    for stage in MATURITY_ORDER[1:]:
        if checks[stage]:
            state = stage
        else:
            next_requirement = stage
            break

    subject_ids = {("capability-binding", binding_id), ("release-gate", binding_id)}
    subject_ids.update(("connector-grant", grant_id) for grant_id in grant_ids)
    subject_ids.update(("infrastructure", infra_id) for infra_id in infra_ids)
    regressions = probe_regressions(probes, subject_ids)
    return {
        "id": binding_id,
        "product": binding.get("product"),
        "environment": binding.get("environment"),
        "state": state,
        "next_requirement": next_requirement or "complete",
        "checks": checks,
        "regressions": regressions,
    }


def validate_references_for_one(
    binding: dict[str, Any], indexed: dict[str, dict[str, dict[str, Any]]]
) -> list[str]:
    """Return reference errors affecting one binding, without emitting global duplicates."""
    errors: list[str] = []
    fixtures = indexed.get("fixture-identity", {})
    grants = indexed.get("connector-grant", {})
    matrices = indexed.get("scenario-matrix", {})
    runners = indexed.get("meeting-runner", {})
    requires = binding.get("requires", {})
    for fixture_id in requires.get("fixture_identities", []):
        if fixture_id not in fixtures:
            errors.append(f"unknown fixture identity {fixture_id}")
    for grant_id in requires.get("connector_grants", []):
        if grant_id not in grants:
            errors.append(f"unknown connector grant {grant_id}")
    for runner_id in requires.get("meeting_runners", []):
        if runner_id not in runners:
            errors.append(f"unknown meeting runner {runner_id}")
    if binding.get("acceptance", {}).get("matrix") not in matrices:
        errors.append("unknown scenario matrix")
    return errors


def validate(root: Path) -> dict[str, Any]:
    documents, errors = load_documents(root)
    indexed, index_errors = index_documents(documents)
    errors.extend(index_errors)
    schema_errors, warnings = schema_validate(documents)
    errors.extend(schema_errors)
    errors.extend(validate_references(indexed))
    for doc in documents:
        source = doc.get("__source", "<unknown>")
        for error in scan_secret_shapes(doc):
            errors.append(f"{source}:{error}")

    bindings = [
        binding_maturity(binding, indexed)
        for binding in sorted(indexed.get("capability-binding", {}).values(), key=lambda item: item["id"])
    ]
    return {
        "root": str(root),
        "documents": len(documents),
        "errors": errors,
        "warnings": warnings,
        "bindings": bindings,
    }


def maturity_rank(state: str) -> int:
    try:
        return MATURITY_ORDER.index(state)
    except ValueError:
        return -1


def print_text(report: dict[str, Any]) -> None:
    print(f"documents: {report['documents']}")
    for warning in report["warnings"]:
        print(f"warning: {warning}")
    for binding in report["bindings"]:
        print(
            f"{binding['id']}: {binding['state']} "
            f"(next: {binding['next_requirement']})"
        )
        for regression in binding["regressions"]:
            print(f"  regression: {regression}")
    for error in report["errors"]:
        print(f"error: {error}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="directory containing declaration YAML/JSON files")
    parser.add_argument("--format", choices=["text", "json"], default="text")
    parser.add_argument(
        "--require-state",
        choices=MATURITY_ORDER,
        help="exit non-zero unless every capability binding reaches this maturity state",
    )
    args = parser.parse_args()

    report = validate(args.root)
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_text(report)

    if report["errors"]:
        return 1
    if args.require_state:
        required = maturity_rank(args.require_state)
        immature = [
            binding for binding in report["bindings"]
            if maturity_rank(binding["state"]) < required or binding["regressions"]
        ]
        if immature:
            if args.format == "text":
                print(f"error: {len(immature)} binding(s) below required state {args.require_state}")
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
