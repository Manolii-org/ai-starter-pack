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
import hashlib
import json
import math
import re
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    import yaml
    from yaml.composer import ComposerError
    from yaml.constructor import ConstructorError
    from yaml.events import AliasEvent
except ImportError:  # pragma: no cover - environment dependent
    yaml = None

if yaml is not None:
    class DeclarationLoader(yaml.SafeLoader):
        """Declaration YAML: timestamps stay strings and aliases stay forbidden."""

        def compose_node(self, parent, index):
            if self.check_event(AliasEvent):
                event = self.get_event()
                raise ComposerError(
                    "while composing a declaration", None,
                    "YAML aliases are forbidden", event.start_mark,
                )
            return super().compose_node(parent, index)

    DeclarationLoader.yaml_implicit_resolvers = {
        key: [
            (tag, regexp) for tag, regexp in resolvers
            if tag != "tag:yaml.org,2002:timestamp"
        ]
        for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def construct_timestamp_as_scalar(loader, node):
        return loader.construct_scalar(node)

    DeclarationLoader.add_constructor(
        "tag:yaml.org,2002:timestamp", construct_timestamp_as_scalar
    )

    def construct_unique_mapping(loader, node, deep=False):
        loader.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=True)
            try:
                hash(key)
            except TypeError as exc:
                raise ConstructorError(
                    "while constructing a declaration mapping", node.start_mark,
                    "unhashable mapping key", key_node.start_mark,
                ) from exc
            if key in mapping:
                raise ConstructorError(
                    "while constructing a declaration mapping", node.start_mark,
                    "duplicate mapping key", key_node.start_mark,
                )
            mapping[key] = loader.construct_object(value_node, deep)
        return mapping

    DeclarationLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_unique_mapping
    )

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


class DuplicateObjectMemberError(ValueError):
    pass


def unique_object_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateObjectMemberError("duplicate object member")
        result[key] = value
    return result


PARSE_ERRORS = (json.JSONDecodeError, DuplicateObjectMemberError) + ((yaml.YAMLError,) if yaml is not None else ())
RFC3339_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)$")
MAX_DECLARATION_DEPTH = 64
KIND_BRANCHES = {
    "fixture-identity": 0,
    "connector-grant": 1,
    "capability-binding": 2,
    "scenario-matrix": 3,
    "meeting-runner": 4,
    "provisioning-receipt": 5,
    "probe-receipt": 6,
    "run-evidence": 7,
}


def normalise_rfc3339(value: str) -> str:
    if len(value) > 10 and value[10] == "t":
        value = value[:10] + "T" + value[11:]
    if value.endswith("z"):
        value = value[:-1] + "Z"
    return value


def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(normalise_rfc3339(value))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def load_documents(root: Path) -> tuple[list[dict[str, Any]], list[str], bool, bool]:
    documents: list[dict[str, Any]] = []
    errors: list[str] = []
    shape_error_seen = False
    load_error_seen = False
    paths = sorted(
        path for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in {".json", ".yaml", ".yml"}
    )
    if not paths:
        errors.append(f"no .json/.yaml/.yml documents found under {root}")
        return documents, errors, shape_error_seen, load_error_seen
    for path in paths:
        rel = path.relative_to(root)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{rel}: unreadable: {exc}")
            load_error_seen = True
            continue
        try:
            if path.suffix.lower() == ".json":
                loaded = json.loads(text, object_pairs_hook=unique_object_members)
                items = loaded if isinstance(loaded, list) else [loaded]
            else:
                if yaml is None:
                    errors.append(f"{rel}: PyYAML is required for YAML documents")
                    load_error_seen = True
                    continue
                items = list(yaml.load_all(text, Loader=DeclarationLoader))
                if len(items) == 1 and isinstance(items[0], list):
                    items = items[0]
        except PARSE_ERRORS + (ValueError, RecursionError) as exc:
            errors.append(f"{rel}: {parse_error_summary(exc)}")
            load_error_seen = True
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"{rel}#{index + 1}: document must be an object")
                shape_error_seen = True
                continue
            shape_errors = declaration_shape_errors(item)
            for invalid_path, reason in shape_errors:
                errors.append(f"{rel}#{index + 1}:{invalid_path}: {reason}")
            if shape_errors:
                # Discard the entire item when shape errors are observed so
                # borrower/receipt evidence tied to a binding never reaches
                # maturity evaluation with incomplete items.
                shape_error_seen = True
                continue
            item = dict(item)
            item["__source"] = str(rel)
            documents.append(item)
    if not documents:
        errors.append(f"no declaration documents loaded under {root}")
    return documents, errors, shape_error_seen, load_error_seen


def parse_error_summary(exc: Exception) -> str:
    """Return parser location metadata without copying source-line content."""
    mark = getattr(exc, "problem_mark", None)
    line = getattr(exc, "lineno", None)
    column = getattr(exc, "colno", None)
    if mark is not None:
        line = mark.line + 1
        column = mark.column + 1
    location = f" at line {line}, column {column}" if line is not None and column is not None else ""
    return f"parse error ({type(exc).__name__}){location}"


def declaration_shape_errors(value: Any) -> list[tuple[str, str]]:
    """Return JSON-compatibility and recursion errors without recursive descent."""
    errors: list[tuple[str, str]] = []
    stack: list[tuple[Any, tuple[str, ...], frozenset[int]]] = [(value, (), frozenset())]
    while stack:
        current, path, ancestors = stack.pop()
        display_path = ".".join(path) or "<root>"
        if len(path) > MAX_DECLARATION_DEPTH:
            errors.append((display_path, "excessive nesting is forbidden"))
            continue
        if isinstance(current, (dict, list)):
            identity = id(current)
            if identity in ancestors:
                errors.append((".".join((*path, "<recursive>")) or "<recursive>", "recursive collections are forbidden"))
                continue
            next_ancestors = ancestors | {identity}
            if isinstance(current, dict):
                for key, child in current.items():
                    key_text = key if isinstance(key, str) else f"<{type(key).__name__}>"
                    child_path = (*path, str(key_text))
                    if not isinstance(key, str):
                        errors.append((".".join(child_path) or "<root>", "mapping keys must be strings"))
                    stack.append((child, child_path, next_ancestors))
            else:
                for index, child in enumerate(current):
                    stack.append((child, (*path, str(index)), next_ancestors))
        elif isinstance(current, int) and not isinstance(current, bool):
            # Avoid an uncaught ValueError when the canonical JSON encoder
            # serialises a declaration for the fixture hash; Python's
            # int-to-decimal conversion refuses integers whose digit count
            # exceeds sys.get_int_max_str_digits().
            try:
                str(current)
            except ValueError:
                errors.append((display_path, "integer exceeds canonical serialization limit"))
        elif isinstance(current, float) and not math.isfinite(current):
            errors.append((display_path, "non-finite numbers are forbidden"))
        elif current is not None and not isinstance(current, (str, int, float, bool)):
            errors.append((display_path, f"unsupported declaration value type {type(current).__name__}"))
    return errors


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
            if not path and key == "__source":
                continue
            if not isinstance(key, str):
                errors.append(f"{'.'.join(path) or '<root>'}: mapping keys must be strings")
                continue
            key_text = key
            display = ".".join((*path, key_text))
            reference_role = bool(
                path and path[-1] == "additional_secret_refs" and isinstance(child, dict)
            )
            if not reference_role and secret_key_forbidden(key_text, in_ref):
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
        errors.append("jsonschema is required for schema validation; install the validation dependencies")
        return errors, warnings
    if not SCHEMA_PATH.exists():
        errors.append(f"schema missing: {SCHEMA_PATH}")
        return errors, warnings
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator_cls = getattr(jsonschema, "Draft202012Validator", None) or jsonschema.validators.validator_for(schema)
    format_checker = jsonschema.FormatChecker()

    @format_checker.checks("date-time")
    def valid_datetime(value: object) -> bool:
        if not isinstance(value, str):
            return True
        if not RFC3339_DATETIME.fullmatch(value):
            return False
        try:
            datetime.fromisoformat(normalise_rfc3339(value))
        except ValueError:
            return False
        return True

    validator = validator_cls(schema, format_checker=format_checker)
    for doc in documents:
        source = doc.get("__source", "<unknown>")
        public_doc = {
            key: value for key, value in doc.items()
            if isinstance(key, str) and not key.startswith("__")
        }
        for error in sorted(validator.iter_errors(public_doc), key=lambda e: list(e.path)):
            selected = error
            kind = public_doc.get("kind")
            branch = KIND_BRANCHES.get(kind) if isinstance(kind, str) else None
            if error.validator == "oneOf" and branch is not None:
                branch_errors = [
                    context for context in error.context
                    if list(context.absolute_schema_path)[:2] == ["oneOf", branch]
                ]
                if branch_errors:
                    selected = jsonschema.exceptions.best_match(branch_errors)
            while selected.context:
                selected = jsonschema.exceptions.best_match(selected.context)
            location = ".".join(str(part) for part in selected.path) or "<root>"
            schema_location = ".".join(str(part) for part in selected.absolute_schema_path) or "<root>"
            rule = selected.validator
            if isinstance(selected.validator_value, (str, int, float, bool)):
                rule = f"{rule} {selected.validator_value!r}"
            elif selected.validator == "required" and isinstance(selected.validator_value, list):
                rule = f"{rule} {selected.validator_value!r}"
            errors.append(f"{source}:{location}: violates {rule} at schema {schema_location}")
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
    constraints = child.get("constraints") if child.get("kind") == "fixture-identity" else None
    allowed = constraints.get("allowed_environments") if isinstance(constraints, dict) else None
    if isinstance(allowed, list) and parent.get("environment") not in allowed:
        errors.append(
            f"{parent.get('__source')}: {label} {child.get('id')} does not allow environment "
            f"{parent.get('environment')!r}"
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
            if binding.get("product") != matrices[matrix_id].get("product"):
                errors.append(
                    f"{binding.get('__source')}: scenario matrix {matrix_id} has product="
                    f"{matrices[matrix_id].get('product')!r}, expected {binding.get('product')!r}"
                )

    for matrix in matrices.values():
        cell_ids: set[str] = set()
        for cell in matrix.get("cells", []):
            cell_id = cell.get("id")
            if cell_id in cell_ids:
                errors.append(f"{matrix.get('__source')}: duplicate scenario matrix cell id {cell_id}")
            cell_ids.add(cell_id)

    run_ids: dict[tuple[str, str, str, str], str] = {}
    for evidence in indexed.get("run-evidence", {}).values():
        binding_id = evidence.get("binding_ref")
        matrix_id = evidence.get("matrix_ref")
        if binding_id not in bindings:
            errors.append(f"{evidence.get('__source')}: unknown capability binding {binding_id}")
        if matrix_id not in matrices:
            errors.append(f"{evidence.get('__source')}: unknown scenario matrix {matrix_id}")
        started = parse_time(str(evidence.get("started_at", "")))
        finished = parse_time(str(evidence.get("finished_at", "")))
        if started > finished:
            errors.append(f"{evidence.get('__source')}: run evidence finished before it started")
        scope = (
            str(binding_id),
            str(evidence.get("universe")),
            str(evidence.get("environment")),
            str(evidence.get("run_id")),
        )
        if all(scope) and scope in run_ids:
            errors.append(
                f"{evidence.get('__source')}: duplicate run_id {evidence.get('run_id')} "
                f"for capability binding {binding_id}; first declared in {run_ids[scope]}"
            )
        else:
            run_ids[scope] = str(evidence.get("__source"))
        run_cell_ids: set[str] = set()
        for cell in evidence.get("cells", []):
            cell_id = cell.get("id")
            if cell_id in run_cell_ids:
                errors.append(f"{evidence.get('__source')}: duplicate run evidence cell id {cell_id}")
            run_cell_ids.add(cell_id)
    return errors


def select_latest(candidates: list[dict[str, Any]], time_field: str) -> dict[str, Any] | None:
    if not candidates:
        return None
    latest_time = max(parse_time(str(item.get(time_field, ""))) for item in candidates)
    latest = [item for item in candidates if parse_time(str(item.get(time_field, ""))) == latest_time]
    def priority(item: dict[str, Any]) -> tuple[int, str, str]:
        result = str(item.get("result", ""))
        rank = 0 if result in REGRESSION_RESULTS else 1 if result != "pass" else 2
        return (rank, result, str(item.get("id", "")))
    return min(latest, key=priority)


def latest_probe(
    probes: list[dict[str, Any]],
    subject_kind: str,
    subject_id: str,
    probe_class: str,
    probe_name: str | None = None,
    universe: str | None = None,
    environment: str | None = None,
) -> dict[str, Any] | None:
    matching = [
        probe for probe in probes
        if probe.get("subject", {}).get("kind") == subject_kind
        and probe.get("subject", {}).get("id") == subject_id
        and probe.get("probe", {}).get("class") == probe_class
        and (probe_name is None or probe.get("probe", {}).get("name") == probe_name)
        and (universe is None or probe.get("universe") == universe)
        and (environment is None or probe.get("environment") == environment)
    ]
    return select_latest(matching, "observed_at")


def probe_passed(
    probes: list[dict[str, Any]],
    subject_kind: str,
    subject_id: str,
    probe_class: str,
    probe_name: str | None = None,
    universe: str | None = None,
    environment: str | None = None,
    expected_product_revision: str | None = None,
) -> bool:
    latest = latest_probe(probes, subject_kind, subject_id, probe_class, probe_name, universe, environment)
    if not latest or latest.get("result") != "pass":
        return False
    if expected_product_revision is not None:
        evidence = latest.get("evidence") or {}
        return evidence.get("product_revision") == expected_product_revision
    return True


def probe_regression_details(
    probes: list[dict[str, Any]],
    ids: set[tuple[str, str]],
    universe: str,
    environment: str,
) -> list[tuple[str, str]]:
    regressions: list[tuple[str, str]] = []
    seen: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for probe in probes:
        subject = probe.get("subject", {})
        key = (
            subject.get("kind"),
            subject.get("id"),
            probe.get("probe", {}).get("class"),
            probe.get("probe", {}).get("name"),
        )
        if (
            not all(key)
            or (subject.get("kind"), subject.get("id")) not in ids
            or probe.get("universe") != universe
            or probe.get("environment") != environment
        ):
            continue
        seen.setdefault(key, []).append(probe)
    for (kind, subject_id, probe_class, probe_name), candidates in seen.items():
        regression_candidates = [
            probe for probe in candidates
            if probe.get("result") in REGRESSION_RESULTS
        ]
        regression = select_latest(regression_candidates, "observed_at")
        if regression is None:
            continue
        regression_time = parse_time(str(regression.get("observed_at", "")))
        recovered = any(
            probe.get("result") == "pass"
            and parse_time(str(probe.get("observed_at", ""))) > regression_time
            for probe in candidates
        )
        if not recovered:
            result = regression.get("result")
            regressions.append((probe_class, f"{kind}/{subject_id}/{probe_class}/{probe_name}: {result}"))
    return regressions


def probe_regressions(
    probes: list[dict[str, Any]],
    ids: set[tuple[str, str]],
    universe: str,
    environment: str,
) -> list[str]:
    return [text for _, text in probe_regression_details(probes, ids, universe, environment)]


def canonical_declaration_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def current_fixture_declaration_hash(
    binding: dict[str, Any], indexed: dict[str, dict[str, dict[str, Any]]]
) -> str | None:
    """Digest the current fixture declarations that a binding's evidence must match."""
    requires = binding.get("requires", {})
    fixture_ids = set(requires.get("fixture_identities", []))
    grants = indexed.get("connector-grant", {})
    for grant_id in requires.get("connector_grants", []):
        grant = grants.get(grant_id)
        if grant is None:
            continue
        fixture_id = grant.get("resource_scope", {}).get("fixture_identity")
        if fixture_id:
            fixture_ids.add(fixture_id)
    fixtures = []
    fixture_index = indexed.get("fixture-identity", {})
    for fixture_id in sorted(fixture_ids):
        fixture = fixture_index.get(fixture_id)
        if fixture is None:
            return None
        fixtures.append({key: value for key, value in fixture.items() if key != "__source"})
    return hashlib.sha256(canonical_declaration_json(fixtures).encode("utf-8")).hexdigest()


def qualifying_runs(
    runs: list[dict[str, Any]],
    binding: dict[str, Any],
    matrix: dict[str, Any] | None,
    expected_product_revision: str | None = None,
    expected_fixture_hash: str | None = None,
) -> list[dict[str, Any]]:
    if matrix is None:
        return []
    required_cells = {cell.get("id") for cell in matrix.get("cells", [])}
    candidates = []
    infrastructure_required = bool((binding.get("requires") or {}).get("infrastructure"))
    for run in runs:
        run_cells = {cell.get("id"): cell for cell in run.get("cells", [])}
        revisions = run.get("revisions") or {}
        if (
            run.get("binding_ref") == binding.get("id")
            and run.get("matrix_ref") == matrix.get("id")
            and run.get("universe") == binding.get("universe")
            and run.get("environment") == binding.get("environment")
            and revisions.get("matrix") == matrix.get("version")
            and expected_fixture_hash is not None
            and revisions.get("fixture_declaration_hash") == expected_fixture_hash
            and (not infrastructure_required or revisions.get("infrastructure"))
            and (
                expected_product_revision is None
                or revisions.get("product") == expected_product_revision
            )
            and run.get("verdict") == "pass"
            and run.get("evidence_class") == "verified_live"
            and run.get("human_steps") == 0
            and set(run_cells) == required_cells
            and all(cell.get("status") == "pass" for cell in run_cells.values())
        ):
            candidates.append(run)
    return candidates


def qualifying_run(
    runs: list[dict[str, Any]],
    binding: dict[str, Any],
    matrix: dict[str, Any] | None,
    expected_product_revision: str | None = None,
) -> dict[str, Any] | None:
    return select_latest(
        qualifying_runs(runs, binding, matrix, expected_product_revision),
        "finished_at",
    )


def release_probe_for_run(
    probes: list[dict[str, Any]],
    binding_id: str,
    universe: str,
    environment: str,
    run_id: str,
) -> dict[str, Any] | None:
    matching = [
        probe for probe in probes
        if probe.get("subject", {}).get("kind") == "release-gate"
        and probe.get("subject", {}).get("id") == binding_id
        and probe.get("probe", {}).get("class") == "release-gate"
        and probe.get("universe") == universe
        and probe.get("environment") == environment
        and (probe.get("evidence") or {}).get("run_id") == run_id
    ]
    return select_latest(matching, "observed_at")


def release_evidence_pair(
    probes: list[dict[str, Any]],
    binding_id: str,
    universe: str,
    environment: str,
    runs: list[dict[str, Any]],
    release_cutoff: datetime,
    reference_time: datetime,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    probes_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for probe in probes:
        if (
            probe.get("subject", {}).get("kind") == "release-gate"
            and probe.get("subject", {}).get("id") == binding_id
            and probe.get("probe", {}).get("class") == "release-gate"
            and probe.get("universe") == universe
            and probe.get("environment") == environment
        ):
            run_id = str((probe.get("evidence") or {}).get("run_id", ""))
            if run_id:
                probes_by_run[run_id].append(probe)
    pairs: list[tuple[datetime, datetime, dict[str, Any], dict[str, Any]]] = []
    for run in runs:
        run_id = str(run.get("run_id", ""))
        if not run_id:
            continue
        probe = select_latest(probes_by_run.get(run_id, []), "observed_at")
        if probe is None or probe.get("result") != "pass":
            continue
        observed = parse_time(str(probe.get("observed_at", "")))
        finished = parse_time(str(run.get("finished_at", "")))
        if release_cutoff <= observed <= reference_time and observed >= finished:
            pairs.append((observed, finished, run, probe))
    if not pairs:
        return None
    _, _, run, probe = max(pairs, key=lambda pair: (pair[0], pair[1], str(pair[2].get("id", ""))))
    return run, probe


REGRESSION_STAGE = {
    "infrastructure": "provisioned",
    "credential-resolution": "credentialled",
    "runtime-configuration": "applied",
    "vendor-positive": "probe_passing",
    "vendor-negative": "probe_passing",
    "release-gate": "release_gated",
}


def binding_maturity(
    binding: dict[str, Any],
    indexed: dict[str, dict[str, dict[str, Any]]],
    release_cutoff: datetime,
    reference_time: datetime,
    expected_product_revision: str | None = None,
) -> dict[str, Any]:
    binding_id = binding["id"]
    requires = binding.get("requires", {})
    grant_ids = list(requires.get("connector_grants", []))
    infra_ids = list(requires.get("infrastructure", []))
    probes = [
        probe for probe in indexed.get("probe-receipt", {}).values()
        if parse_time(str(probe.get("observed_at", ""))) <= reference_time
    ]
    runs = [
        run for run in indexed.get("run-evidence", {}).values()
        if parse_time(str(run.get("finished_at", ""))) <= reference_time
    ]
    universe = binding.get("universe")
    environment = binding.get("environment")
    matrix = indexed.get("scenario-matrix", {}).get((binding.get("acceptance") or {}).get("matrix"))
    runtime_probe = latest_probe(
        probes, "capability-binding", binding_id, "runtime-configuration", None, universe, environment
    )
    runtime_revision = None
    if runtime_probe is not None and runtime_probe.get("result") == "pass":
        evidence = runtime_probe.get("evidence") or {}
        revision = evidence.get("product_revision")
        if isinstance(revision, str) and revision:
            runtime_revision = revision
    effective_product_revision = expected_product_revision or runtime_revision
    expected_fixture_hash = current_fixture_declaration_hash(binding, indexed)
    autonomous_runs = (
        qualifying_runs(
            runs,
            binding,
            matrix,
            effective_product_revision,
            expected_fixture_hash,
        )
        if effective_product_revision
        else []
    )
    autonomous_run = select_latest(autonomous_runs, "finished_at")
    release_pair = (
        release_evidence_pair(
            probes,
            binding_id,
            universe,
            environment,
            autonomous_runs,
            release_cutoff,
            reference_time,
        )
        if expected_product_revision
        else None
    )

    subject_ids = {("capability-binding", binding_id), ("release-gate", binding_id)}
    subject_ids.update(("connector-grant", grant_id) for grant_id in grant_ids)
    subject_ids.update(("infrastructure", infra_id) for infra_id in infra_ids)
    qualifying_run_by_id = {
        str(run.get("run_id", "")): run
        for run in autonomous_runs
        if str(run.get("run_id", ""))
    }
    regression_probes = []
    for probe in probes:
        if (
            probe.get("subject", {}).get("kind") == "release-gate"
            and probe.get("subject", {}).get("id") == binding_id
            and probe.get("probe", {}).get("class") == "release-gate"
            and probe.get("universe") == universe
            and probe.get("environment") == environment
            and probe.get("result") == "pass"
        ):
            evidence = probe.get("evidence") or {}
            run = qualifying_run_by_id.get(str(evidence.get("run_id", "")))
            if run is None or parse_time(str(probe.get("observed_at", ""))) < parse_time(str(run.get("finished_at", ""))):
                continue
        regression_probes.append(probe)
    regression_details = probe_regression_details(regression_probes, subject_ids, universe, environment)
    regressions = [text for _, text in regression_details]
    checks = {
        "designed": True,
        "declared": not validate_references_for_one(binding, indexed),
        "provisioned": all(
            probe_passed(probes, "infrastructure", infra_id, "infrastructure", None, universe, environment)
            for infra_id in infra_ids
        ),
        "credentialled": all(
            probe_passed(probes, "connector-grant", grant_id, "credential-resolution", None, universe, environment)
            for grant_id in grant_ids
        ),
        "applied": bool(
            runtime_revision
            and (expected_product_revision is None or runtime_revision == expected_product_revision)
        ),
        "probe_passing": all(
            probe_passed(
                probes, "connector-grant", grant_id, "vendor-positive",
                (indexed.get("connector-grant", {}).get(grant_id) or {}).get("validation", {}).get("probe"),
                universe,
                environment,
            )
            and probe_passed(
                probes, "connector-grant", grant_id, "vendor-negative",
                (indexed.get("connector-grant", {}).get(grant_id) or {}).get("validation", {}).get("negative_probe"),
                universe,
                environment,
            )
            for grant_id in grant_ids
        ),
        "autonomous_verified": autonomous_run is not None,
        "release_gated": release_pair is not None,
    }

    # A regression remains active until the same named probe later passes. Do
    # not advertise a maturity stage whose evidence family still has an
    # unresolved expired/revoked/drifted receipt, even when a differently named
    # receipt also passes.
    for probe_class, _ in regression_details:
        stage = REGRESSION_STAGE.get(probe_class)
        if stage is None:
            continue
        for affected in MATURITY_ORDER[MATURITY_ORDER.index(stage):]:
            checks[affected] = False

    state = "designed"
    next_requirement = None
    for stage in MATURITY_ORDER[1:]:
        if checks[stage]:
            state = stage
        else:
            next_requirement = stage
            break

    return {
        "id": binding_id,
        "product": binding.get("product"),
        "environment": binding.get("environment"),
        "state": state,
        "next_requirement": next_requirement or "complete",
        "fixture_declaration_hash": expected_fixture_hash,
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
        else:
            same_universe_environment(errors, binding, fixtures[fixture_id], "fixture identity")
    for grant_id in requires.get("connector_grants", []):
        if grant_id not in grants:
            errors.append(f"unknown connector grant {grant_id}")
        else:
            grant = grants[grant_id]
            same_universe_environment(errors, binding, grant, "connector grant")
            if grant.get("auth", {}).get("type") != "managed-identity" and not grant.get("secret_ref"):
                errors.append(
                    f"connector grant {grant_id} requires secret_ref unless auth.type is managed-identity"
                )
            fixture_id = grant.get("resource_scope", {}).get("fixture_identity")
            if fixture_id not in fixtures:
                errors.append(f"connector grant {grant_id} references unknown fixture identity {fixture_id}")
            else:
                same_universe_environment(errors, grant, fixtures[fixture_id], "fixture identity")
    for runner_id in requires.get("meeting_runners", []):
        if runner_id not in runners:
            errors.append(f"unknown meeting runner {runner_id}")
        else:
            same_universe_environment(errors, binding, runners[runner_id], "meeting runner")
    matrix_id = binding.get("acceptance", {}).get("matrix")
    if matrix_id not in matrices:
        errors.append("unknown scenario matrix")
    else:
        matrix = matrices[matrix_id]
        same_universe_environment(errors, binding, matrix, "scenario matrix")
        if binding.get("product") != matrix.get("product"):
            errors.append(
                f"scenario matrix {matrix_id} has product={matrix.get('product')!r}, "
                f"expected {binding.get('product')!r}"
            )
        cell_ids: set[str] = set()
        for cell in matrix.get("cells", []):
            cell_id = cell.get("id")
            if cell_id in cell_ids:
                errors.append(f"duplicate scenario matrix cell id {cell_id}")
            cell_ids.add(cell_id)
    run_ids: set[tuple[str, str, str]] = set()
    for evidence in indexed.get("run-evidence", {}).values():
        if evidence.get("binding_ref") != binding.get("id"):
            continue
        started = parse_time(str(evidence.get("started_at", "")))
        finished = parse_time(str(evidence.get("finished_at", "")))
        if started > finished:
            errors.append("run evidence finished before it started")
        scope = (
            str(evidence.get("universe")),
            str(evidence.get("environment")),
            str(evidence.get("run_id")),
        )
        if all(scope):
            if scope in run_ids:
                errors.append(f"duplicate run_id {evidence.get('run_id')} for capability binding")
            run_ids.add(scope)
        run_cell_ids: set[str] = set()
        for cell in evidence.get("cells", []):
            cell_id = cell.get("id")
            if cell_id in run_cell_ids:
                errors.append(f"duplicate run evidence cell id {cell_id}")
            run_cell_ids.add(cell_id)
    return errors


def validate(
    root: Path,
    release_cutoff: datetime,
    reference_time: datetime,
    expected_product_revision: str | None = None,
) -> dict[str, Any]:
    documents, errors, shape_error_seen, load_error_seen = load_documents(root)
    indexed, index_errors = index_documents(documents)
    errors.extend(index_errors)
    schema_errors, warnings = schema_validate(documents)
    errors.extend(schema_errors)
    for doc in documents:
        source = doc.get("__source", "<unknown>")
        for error in scan_secret_shapes(doc):
            errors.append(f"{source}:{error}")

    # Declaration-shape failures silently drop the offending items before they
    # can be indexed, so receipts tied to a binding (e.g. a later `drifted`
    # receipt whose YAML carried an extra `!!binary` metadata field) would
    # disappear from maturity evidence without the binding itself flipping to a
    # below-threshold state. Suppress maturity evaluation whenever any shape
    # error was observed; the CLI gate still rejects the run with a non-zero
    # exit code, and the entry-point validation surfaces the shape errors.
    if schema_errors or shape_error_seen or load_error_seen or index_errors:
        bindings = []
    else:
        errors.extend(validate_references(indexed))
        bindings = [
            binding_maturity(binding, indexed, release_cutoff, reference_time, expected_product_revision)
            for binding in sorted(indexed.get("capability-binding", {}).values(), key=lambda item: item["id"])
        ]
    fixture_hashes = {}
    if not index_errors:
        fixture_hashes = {
            binding_id: current_fixture_declaration_hash(binding, indexed)
            for binding_id, binding in sorted(indexed.get("capability-binding", {}).items())
        }
    return {
        "root": str(root),
        "documents": len(documents),
        "errors": errors,
        "warnings": warnings,
        "fixture_declaration_hashes": fixture_hashes,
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
    parser.add_argument(
        "--release-evidence-max-age-hours",
        type=float,
        default=24.0,
        help="maximum age of passing release-gate evidence; default: 24",
    )
    parser.add_argument(
        "--reference-time",
        help="ISO timestamp used as 'now' for deterministic evidence freshness validation",
    )
    parser.add_argument(
        "--product-revision",
        help="exact product revision required in live run evidence; optional only below release_gated, where a passing runtime-configuration receipt may infer it",
    )
    args = parser.parse_args()

    if not math.isfinite(args.release_evidence_max_age_hours) or args.release_evidence_max_age_hours <= 0:
        parser.error("--release-evidence-max-age-hours must be a finite positive number")
    if args.require_state == "release_gated" and not args.product_revision:
        parser.error("--product-revision is required when --require-state release_gated")
    if args.reference_time:
        if not RFC3339_DATETIME.fullmatch(args.reference_time):
            parser.error("--reference-time must be an RFC3339 timestamp with at most microsecond precision")
        try:
            reference_time = datetime.fromisoformat(normalise_rfc3339(args.reference_time))
        except ValueError:
            parser.error("--reference-time must be an ISO timestamp")
        if reference_time.tzinfo is None:
            reference_time = reference_time.replace(tzinfo=UTC)
    else:
        reference_time = datetime.now(UTC)
    try:
        release_cutoff = reference_time - timedelta(hours=args.release_evidence_max_age_hours)
    except OverflowError:
        parser.error("--release-evidence-max-age-hours is too large to produce a valid cutoff")

    report = validate(args.root, release_cutoff, reference_time, args.product_revision)
    report["release_evidence_policy"] = {
        "max_age_hours": args.release_evidence_max_age_hours,
        "reference_time": reference_time.isoformat(),
        "product_revision": args.product_revision,
    }
    if args.require_state and not report["bindings"]:
        report["errors"].append("--require-state requires at least one capability-binding document")
    require_state_failed = False
    if args.require_state and not report["errors"]:
        required = maturity_rank(args.require_state)
        below = [
            binding["id"] for binding in report["bindings"]
            if maturity_rank(binding["state"]) < required
        ]
        regressed = [
            binding["id"] for binding in report["bindings"]
            if binding["regressions"]
        ]
        if below or regressed:
            require_state_failed = True
            report["require_state_failure"] = {
                "required_state": args.require_state,
                "below_required_state": below,
                "active_regressions": regressed,
            }

    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_text(report)

    if report["errors"]:
        return 1
    if require_state_failed:
        if args.format == "text":
            failure = report["require_state_failure"]
            if failure["below_required_state"]:
                print(
                    f"error: {len(failure['below_required_state'])} binding(s) below required state "
                    f"{args.require_state}: {', '.join(failure['below_required_state'])}"
                )
            if failure["active_regressions"]:
                print(
                    f"error: {len(failure['active_regressions'])} binding(s) have active regressions: "
                    f"{', '.join(failure['active_regressions'])}"
                )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
