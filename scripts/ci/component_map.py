#!/usr/bin/env python3
"""Validate, compile and explain project-owned component impact maps.

This module is deliberately standard-library-only and offline. It never executes the
check commands it carries: commands are copied into the existing integration-admission
contract for the trusted caller to execute. The generated plan is deterministic for the
same JSON inputs and contains no timestamps, hostnames, absolute paths or credentials.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1  # The component map a project owns.
REPORT_SCHEMA_VERSION = 2
ENGINE_VERSION = "component-map/v2"
MAX_CONTRACT_SNAPSHOT_BYTES = 10 * 1024 * 1024
MAX_TOTAL_CONTRACT_SNAPSHOT_BYTES = 50 * 1024 * 1024
MAX_EXTERNAL_CONTRACTS = 256
MAX_COMPONENTS = 512
MAX_LIST_ITEMS = 1024
MAX_TARGET_ITEMS = 256
MAX_JSON_INPUT_BYTES = 10 * 1024 * 1024
MAX_JSON_DEPTH = 128
MAX_CHANGED_FILES = 8192  # A move counts twice, once for each path.
MAX_PATH_CHARS = 1024
_IDENTIFIER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


class ComponentMapError(ValueError):
    """The declaration cannot safely produce deterministic impact evidence."""


def canonical_payload(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_payload(value).encode()).hexdigest()


def formatted(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _integration_module() -> Any:
    name = "integration_admission_for_component_map"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().with_name("integration_admission.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ComponentMapError("integration admission engine is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _strings(value: Any, where: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ComponentMapError(f"{where} must be {'a non-empty' if nonempty else 'an'} array")
    if len(value) > MAX_LIST_ITEMS:
        raise ComponentMapError(f"{where} exceeds {MAX_LIST_ITEMS} entries")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ComponentMapError(f"{where} entries must be non-empty strings")
    if len(value) != len(set(value)):
        raise ComponentMapError(f"{where} contains duplicates")
    return list(value)


def _has_nonportable_prefix(value: str) -> bool:
    return "\\" in value or value.startswith("/") or _DRIVE_PREFIX.match(value) is not None


def _safe_relative(value: Any, where: str, *, allow_dot: bool = False) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > MAX_PATH_CHARS:
        raise ComponentMapError(f"{where} must be a non-empty portable relative path within {MAX_PATH_CHARS} characters")
    if _has_nonportable_prefix(value):
        raise ComponentMapError(f"{where} must use portable forward-slash relative paths")
    parts = value.split("/")
    if any(part in {"", ".."} for part in parts):
        raise ComponentMapError(f"{where} must be canonical and stay inside the repository")
    if value == "." and not allow_dot:
        raise ComponentMapError(f"{where} must name a file or directory below the repository root")
    if value != "." and any(part == "." for part in parts):
        raise ComponentMapError(f"{where} must not contain redundant dot segments")
    return value


def _safe_pattern(value: Any, where: str) -> str:
    """Validate a portable repository-relative glob without accessing the filesystem."""
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > MAX_PATH_CHARS:
        raise ComponentMapError(f"{where} entries must be non-empty portable path patterns within {MAX_PATH_CHARS} characters")
    if _has_nonportable_prefix(value):
        raise ComponentMapError(f"{where} entries must use portable forward-slash relative paths")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ComponentMapError(f"{where} entries must be canonical and stay inside the repository")
    return value


def _patterns(value: Any, where: str, *, nonempty: bool = False) -> list[str]:
    return [
        _safe_pattern(item, where)
        for item in _strings(value, where, nonempty=nonempty)
    ]


def _identifier(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ComponentMapError(
            f"{where} must match {_IDENTIFIER.pattern} (lowercase stable identifier)"
        )
    return value


def _check_json_depth(value: Any) -> None:
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ComponentMapError(f"JSON input exceeds depth {MAX_JSON_DEPTH}")
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)


def _read_bounded_regular_file(path: Path) -> bytes:
    """Read a regular JSON input file without trusting its reported size or following links."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ComponentMapError(f"JSON input must be a regular file: {path}")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except OSError as exc:
        raise ComponentMapError(f"cannot load JSON {path}: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ComponentMapError(f"JSON input must be a regular file: {path}")
        chunks: list[bytes] = []
        size = 0
        while size <= MAX_JSON_INPUT_BYTES:
            chunk = os.read(fd, min(1024 * 1024, MAX_JSON_INPUT_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError as exc:
        raise ComponentMapError(f"cannot load JSON {path}: {exc}") from exc
    finally:
        os.close(fd)
    payload = b"".join(chunks)
    if len(payload) > MAX_JSON_INPUT_BYTES:
        raise ComponentMapError(f"JSON input exceeds {MAX_JSON_INPUT_BYTES} bytes: {path}")
    return payload


def _read_json(path: Path) -> Any:
    payload = _read_bounded_regular_file(path)
    try:
        value = json.loads(payload.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise ComponentMapError(f"cannot load JSON {path}: {exc}") from exc
    _check_json_depth(value)
    return value


def _bounded_file(root: Path, relative: str) -> Path:
    root_real = root.resolve()
    candidate = root_real / relative
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ComponentMapError(f"pinned contract snapshot is unreadable: {relative}") from exc
    try:
        resolved.relative_to(root_real)
    except ValueError as exc:
        raise ComponentMapError(f"pinned contract snapshot escapes the repository: {relative}") from exc
    if resolved != candidate or not resolved.is_file() or resolved.is_symlink():
        raise ComponentMapError(f"pinned contract snapshot must be a regular in-repository file: {relative}")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise ComponentMapError(f"pinned contract snapshot is unreadable: {relative}") from exc
    if size > MAX_CONTRACT_SNAPSHOT_BYTES:
        raise ComponentMapError(
            f"pinned contract snapshot exceeds {MAX_CONTRACT_SNAPSHOT_BYTES} bytes: {relative}"
        )
    return resolved


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ComponentMapError(f"cannot read pinned contract snapshot {path.name}: {exc}") from exc
    return digest.hexdigest()


def _validate_source(value: Any, component: str, repository: str) -> dict[str, str]:
    where = f"components.{component}.source"
    if not isinstance(value, dict):
        raise ComponentMapError(f"{where} must be an object")
    if set(value) != {"repository", "path"}:
        raise ComponentMapError(f"{where} must contain exactly repository and path")
    source_repository = value["repository"]
    if not isinstance(source_repository, str) or not _REPOSITORY.fullmatch(source_repository):
        raise ComponentMapError(f"{where}.repository must use owner/repository form")
    if source_repository != repository:
        raise ComponentMapError(
            f"{where}.repository must equal the project repository; use an external contract for another repository"
        )
    source_path = _safe_relative(value["path"], f"{where}.path", allow_dot=True)
    return {"repository": source_repository, "path": source_path}


def _validate_targets(value: Any, component: str) -> list[dict[str, Any]]:
    where = f"components.{component}.deployment_targets"
    if value is None:
        return []
    if not isinstance(value, list):
        raise ComponentMapError(f"{where} must be an array")
    if len(value) > MAX_TARGET_ITEMS:
        raise ComponentMapError(f"{where} exceeds {MAX_TARGET_ITEMS} entries")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        item_where = f"{where}[{index}]"
        if not isinstance(item, dict) or set(item) - {
            "target", "environment", "kind", "verification", "required_evidence", "recovery_reference"
        }:
            raise ComponentMapError(f"{item_where} has unknown keys or is not an object")
        target = item.get("target")
        if not isinstance(target, str) or not target.strip():
            raise ComponentMapError(f"{item_where}.target must be a non-empty string")
        if target in seen:
            raise ComponentMapError(f"{where} repeats target {target}")
        seen.add(target)
        for key in ("verification", "required_evidence"):
            _strings(item.get(key, []), f"{item_where}.{key}")
        output = {
            "target": target,
            "environment": item.get("environment", target),
            "kind": item.get("kind", "service"),
            "verification": list(item.get("verification", [])),
            "required_evidence": list(item.get("required_evidence", [])),
        }
        for key in ("environment", "kind"):
            if not isinstance(output[key], str) or not output[key].strip():
                raise ComponentMapError(f"{item_where}.{key} must be a non-empty string")
        if item.get("recovery_reference") is not None:
            output["recovery_reference"] = _safe_relative(
                item["recovery_reference"], f"{item_where}.recovery_reference"
            )
        result.append(output)
    return result


def validate_component_map(raw: Any, *, root: Path | None = None, verify_pins: bool = True) -> dict[str, Any]:
    """Return a normalized map or raise a fixed validation error.

    The validator is intentionally independent of the JSON Schema package so portable
    CI and offline replays have the same stdlib-only behavior. The shipped JSON Schema is
    a consumer-facing structural contract; these checks are authoritative and add cross-reference semantics.
    """
    if not isinstance(raw, dict):
        raise ComponentMapError("component map must be an object")
    allowed = {
        "schema_version", "organisation", "repository", "required_context", "unknown_paths",
        "global_invalidators", "external_contracts", "components",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise ComponentMapError(f"unknown top-level keys: {sorted(unknown)}")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise ComponentMapError(f"schema_version must equal {SCHEMA_VERSION}")
    organisation = raw.get("organisation")
    repository = raw.get("repository")
    if not isinstance(organisation, str) or not organisation.strip():
        raise ComponentMapError("organisation must be a non-empty string")
    if not isinstance(repository, str) or not _REPOSITORY.fullmatch(repository):
        raise ComponentMapError("repository must use owner/repository form")
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "organisation": organisation,
        "repository": repository,
        "required_context": raw.get("required_context", "Integration Admission"),
        "unknown_paths": raw.get("unknown_paths", "block"),
        "global_invalidators": raw.get("global_invalidators", []),
        "external_contracts": raw.get("external_contracts", {}),
        "components": {},
    }
    if not isinstance(result["required_context"], str) or not result["required_context"].strip():
        raise ComponentMapError("required_context must be a non-empty string")
    if result["unknown_paths"] not in {"block", "all"}:
        raise ComponentMapError("unknown_paths must be block or all")
    result["global_invalidators"] = _patterns(
        result["global_invalidators"], "global_invalidators"
    )

    external = result["external_contracts"]
    if not isinstance(external, dict):
        raise ComponentMapError("external_contracts must be an object")
    if len(external) > MAX_EXTERNAL_CONTRACTS:
        raise ComponentMapError(f"external_contracts exceeds {MAX_EXTERNAL_CONTRACTS} entries")
    normalized_external: dict[str, Any] = {}
    total_snapshot_bytes = 0
    for name in sorted(external):
        contract = external[name]
        _identifier(name, f"external contract name {name!r}")
        where = f"external_contracts.{name}"
        if not isinstance(contract, dict) or set(contract) != {"producer", "snapshot", "sha256"}:
            raise ComponentMapError(f"{where} must contain exactly producer, snapshot and sha256")
        producer = contract["producer"]
        if not isinstance(producer, str) or not producer.strip():
            raise ComponentMapError(f"{where}.producer must be a non-empty string")
        snapshot = _safe_relative(contract["snapshot"], f"{where}.snapshot")
        sha256 = contract["sha256"]
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise ComponentMapError(f"{where}.sha256 must be lowercase hex sha256")
        if verify_pins and root is not None:
            path = _bounded_file(root, snapshot)
            total_snapshot_bytes += path.stat().st_size
            if total_snapshot_bytes > MAX_TOTAL_CONTRACT_SNAPSHOT_BYTES:
                raise ComponentMapError(
                    f"pinned contract snapshots exceed {MAX_TOTAL_CONTRACT_SNAPSHOT_BYTES} bytes in total"
                )
            actual = _sha256_file(path)
            if actual != sha256:
                raise ComponentMapError(f"pinned contract snapshot digest mismatch: {snapshot}")
        normalized_external[name] = {
            "producer": producer,
            "snapshot": snapshot,
            "sha256": sha256,
        }
    result["external_contracts"] = normalized_external

    components = raw.get("components")
    if not isinstance(components, dict) or not components:
        raise ComponentMapError("components must be a non-empty object")
    if len(components) > MAX_COMPONENTS:
        raise ComponentMapError(f"components exceeds {MAX_COMPONENTS} entries")
    component_keys = {
        "application", "type", "owner", "source", "paths", "inputs", "checks", "depends_on",
        "invalidates", "exports_contracts", "consumes_contracts", "aliases", "lifecycle",
        "lane", "working_directory", "deployment_targets", "recovery_reference",
    }
    for component_id, value in components.items():
        _identifier(component_id, f"component id {component_id!r}")
        where = f"components.{component_id}"
        if not isinstance(value, dict):
            raise ComponentMapError(f"{where} must be an object")
        extra = set(value) - component_keys
        if extra:
            raise ComponentMapError(f"{where} has unknown keys: {sorted(extra)}")
        for required in ("type", "owner", "source", "paths", "checks", "lifecycle"):
            if required not in value:
                raise ComponentMapError(f"{where}.{required} is required")
        component = {
            "application": value.get("application", component_id),
            "type": value["type"],
            "owner": value["owner"],
            "source": _validate_source(value["source"], component_id, repository),
            "paths": _patterns(value["paths"], f"{where}.paths", nonempty=True),
            "inputs": _patterns(value.get("inputs", []), f"{where}.inputs"),
            "checks": _strings(value["checks"], f"{where}.checks", nonempty=True),
            "depends_on": [
                _identifier(item, f"{where}.depends_on entry")
                for item in _strings(value.get("depends_on", []), f"{where}.depends_on")
            ],
            "invalidates": [
                _identifier(item, f"{where}.invalidates entry")
                for item in _strings(value.get("invalidates", []), f"{where}.invalidates")
            ],
            "exports_contracts": [
                _identifier(item, f"{where}.exports_contracts entry")
                for item in _strings(value.get("exports_contracts", []), f"{where}.exports_contracts")
            ],
            "consumes_contracts": [
                _identifier(item, f"{where}.consumes_contracts entry")
                for item in _strings(value.get("consumes_contracts", []), f"{where}.consumes_contracts")
            ],
            "aliases": [
                _identifier(item, f"{where}.aliases entry")
                for item in _strings(value.get("aliases", []), f"{where}.aliases")
            ],
            "lifecycle": value["lifecycle"],
            "lane": value.get("lane", "default"),
            "working_directory": _safe_relative(
                value.get("working_directory", "."), f"{where}.working_directory", allow_dot=True
            ),
            "deployment_targets": _validate_targets(value.get("deployment_targets"), component_id),
        }
        for key in ("application", "type", "owner", "lane"):
            if not isinstance(component[key], str) or not component[key].strip():
                raise ComponentMapError(f"{where}.{key} must be a non-empty string")
        if component["lifecycle"] not in {"active", "deprecated", "retired"}:
            raise ComponentMapError(f"{where}.lifecycle must be active, deprecated or retired")
        if component_id in component["depends_on"] or component_id in component["invalidates"]:
            raise ComponentMapError(f"{where} must not reference itself")
        if "deployment_targets" in value and value["deployment_targets"] is None:
            raise ComponentMapError(f"{where}.deployment_targets must not be null")
        if value.get("recovery_reference") is not None:
            component["recovery_reference"] = _safe_relative(
                value["recovery_reference"], f"{where}.recovery_reference"
            )
        result["components"][component_id] = component

    executable = {
        name for name, component in result["components"].items()
        if component["lifecycle"] != "retired"
    }
    if not executable:
        raise ComponentMapError("at least one active or deprecated component is required")
    for name, component in result["components"].items():
        where = f"components.{name}"
        if component["lifecycle"] == "retired":
            if component["deployment_targets"]:
                raise ComponentMapError(f"{where} is retired and must not retain deployment targets")
            continue
        for key in ("depends_on", "invalidates"):
            missing = set(component[key]) - executable
            if missing:
                raise ComponentMapError(
                    f"{where}.{key} references unknown or retired components: {sorted(missing)}"
                )

    contract_owner: dict[str, str] = {}
    for name in sorted(executable):
        for contract in result["components"][name]["exports_contracts"]:
            if contract in normalized_external:
                raise ComponentMapError(f"contract {contract} is both internal and external")
            previous = contract_owner.get(contract)
            if previous is not None:
                raise ComponentMapError(
                    f"contract {contract} is exported by both {previous} and {name}"
                )
            contract_owner[contract] = name
    for name in sorted(executable):
        missing = [
            contract for contract in result["components"][name]["consumes_contracts"]
            if contract not in contract_owner and contract not in normalized_external
        ]
        if missing:
            raise ComponentMapError(
                f"components.{name}.consumes_contracts references unknown contracts: {sorted(missing)}"
            )

    executable_aliases: dict[str, str] = {}
    for name in sorted(executable):
        for alias in result["components"][name]["aliases"]:
            if alias in result["components"]:
                raise ComponentMapError(f"alias {alias} collides with a component id")
            previous = executable_aliases.get(alias)
            if previous is not None:
                raise ComponentMapError(
                    f"alias {alias} is duplicated by active or deprecated components {previous} and {name}"
                )
            executable_aliases[alias] = name

    _reject_dependency_cycles(result["components"], executable)
    return result


def _reject_dependency_cycles(components: dict[str, Any], executable: set[str]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            raise ComponentMapError(f"component dependency cycle includes {name}")
        if name in visited:
            return
        visiting.add(name)
        for dependency in sorted(components[name]["depends_on"]):
            if dependency in executable:
                visit(dependency)
        visiting.remove(name)
        visited.add(name)

    for name in sorted(executable):
        visit(name)


def load_component_map(path: Path, *, root: Path | None = None, verify_pins: bool = True) -> dict[str, Any]:
    raw = _read_json(path)
    return validate_component_map(raw, root=root, verify_pins=verify_pins)


def internal_contract_owners(component_map: dict[str, Any]) -> dict[str, str]:
    return {
        contract: name
        for name, component in sorted(component_map["components"].items())
        if component["lifecycle"] != "retired"
        for contract in component["exports_contracts"]
    }


def invalidation_reasons(component_map: dict[str, Any]) -> dict[str, dict[str, set[str]]]:
    """Map source -> target -> deterministic reasons for integration invalidation edges."""
    owners = internal_contract_owners(component_map)
    edges: dict[str, dict[str, set[str]]] = {}
    components = component_map["components"]
    for source, component in components.items():
        if component["lifecycle"] == "retired":
            continue
        for target in component["invalidates"]:
            edges.setdefault(source, {}).setdefault(target, set()).add(f"invalidated_by:{source}")
    for consumer, component in components.items():
        if component["lifecycle"] == "retired":
            continue
        for contract in component["consumes_contracts"]:
            producer = owners.get(contract)
            if producer and producer != consumer:
                edges.setdefault(producer, {}).setdefault(consumer, set()).add(f"contract:{contract}")
    return edges


def external_contract_snapshots(
    component_map: dict[str, Any], component: dict[str, Any], owners: dict[str, str] | None = None
) -> set[str]:
    """Pinned external contract snapshots consumed by a component."""
    external = component_map["external_contracts"]
    if owners is None:
        owners = internal_contract_owners(component_map)
    return {
        external[contract]["snapshot"]
        for contract in component["consumes_contracts"]
        if contract not in owners and contract in external
    }


def external_contract_snapshot_patterns(
    component_map: dict[str, Any], component: dict[str, Any], owners: dict[str, str] | None = None
) -> set[str]:
    """Literal pinned snapshots escaped for use as fnmatch patterns."""
    return {
        glob.escape(snapshot)
        for snapshot in external_contract_snapshots(component_map, component, owners)
    }


def owned_paths(
    component_map: dict[str, Any], component: dict[str, Any], owners: dict[str, str] | None = None
) -> set[str]:
    """Owned direct-impact patterns, declared inputs and escaped pinned snapshots."""
    return (
        set(component["paths"])
        | set(component["inputs"])
        | external_contract_snapshot_patterns(component_map, component, owners)
    )


def patterns_without_files(root: Path, component_map: dict[str, Any]) -> list[str] | None:
    """Owned patterns that match no tracked file, or None outside a Git checkout.

    `[code]` in a pattern is a character class, so a folder with that name needs `[[]code]`.
    Without this list such a component would silently own nothing.
    """
    integration = _integration_module()
    try:
        files = integration.git_files(root)
    except integration.AdmissionError:
        return None
    owned = {
        pattern for item in component_map["components"].values()
        if item["lifecycle"] != "retired" for pattern in item["paths"]
    }
    return sorted(pattern for pattern in owned if not any(integration.matches(path, pattern) for path in files))


def compile_integration_config(
    component_map: dict[str, Any], *,
    map_path: str = "config/component-map.json",
    generated_path: str = "config/integration-admission.json",
) -> dict[str, Any]:
    """Compile the owned model into integration-admission schema v1.

    Command order is meaningful and therefore preserved exactly. Path, input and graph
    collections are sets semantically and are sorted for byte-stable output.
    """
    edges = invalidation_reasons(component_map)
    owners = internal_contract_owners(component_map)
    surfaces: dict[str, Any] = {}
    for name, component in sorted(component_map["components"].items()):
        if component["lifecycle"] == "retired":
            continue
        snapshots = sorted(external_contract_snapshot_patterns(component_map, component, owners))
        surfaces[name] = {
            # Declared inputs and pinned consumed contract snapshots are owned impact
            # input, not unmapped paths: changing them directly selects the consumer.
            "paths": sorted(owned_paths(component_map, component, owners)),
            "inputs": sorted(set(component["inputs"]) | set(snapshots)),
            "commands": list(component["checks"]),
            "depends_on": sorted(set(component["depends_on"])),
            "invalidates": sorted(set(component["invalidates"]) | set(edges.get(name, {}))),
            "lane": component["lane"],
            "working_directory": component["working_directory"],
        }
    invalidators = set(component_map["global_invalidators"])
    for path in (map_path, generated_path):
        _safe_relative(path, "generated configuration path")
        invalidators.add(path)
    config = {
        "schema_version": 1,
        "required_context": component_map["required_context"],
        "unknown_paths": component_map["unknown_paths"],
        "global_invalidators": sorted(invalidators),
        "surfaces": surfaces,
    }
    integration = _integration_module()
    # The admission engine intentionally owns the v1 contract. It currently exposes
    # validation through a path loader, so validate a temporary serialization rather
    # than weakening or duplicating its rules here. The temporary file never affects
    # the deterministic payload returned to callers.
    with tempfile.TemporaryDirectory(prefix="component-map-config-") as directory:
        probe = Path(directory) / "config.json"
        probe.write_text(formatted(config), encoding="utf-8")
        integration.load_config(probe)
    return config


def resolve_component(component_map: dict[str, Any], requested: str) -> str:
    if not isinstance(requested, str) or not requested:
        raise ComponentMapError("selected components must be non-empty strings")
    components = component_map["components"]
    if requested in components:
        if components[requested]["lifecycle"] == "retired":
            raise ComponentMapError(f"component {requested} is retired and cannot be selected for impact")
        return requested
    executable_matches = sorted(
        name for name, component in components.items()
        if component["lifecycle"] != "retired" and requested in component["aliases"]
    )
    if len(executable_matches) == 1:
        return executable_matches[0]
    if len(executable_matches) > 1:
        raise ComponentMapError(f"component alias {requested} is ambiguous")
    retired_matches = sorted(
        name for name, component in components.items()
        if component["lifecycle"] == "retired" and requested in component["aliases"]
    )
    if retired_matches:
        raise ComponentMapError(f"component alias {requested} resolves only to retired components")
    raise ComponentMapError(f"unknown component or alias: {requested}")


def _direct_matches(
    component_map: dict[str, Any], executable: set[str], changed: list[str]
) -> dict[str, list[str]]:
    integration = _integration_module()
    owners = internal_contract_owners(component_map)
    owned = {
        name: owned_paths(component_map, component_map["components"][name], owners)
        for name in executable
    }
    result: dict[str, list[str]] = {}
    for name in sorted(executable):
        matches = sorted({
            path for path in changed
            if any(integration.matches(path, pattern) for pattern in owned[name])
        })
        if matches:
            result[name] = matches
    return result


def _changed_path(value: Any) -> str:
    """Accept any path Git can track inside the repository.

    These are data from a diff, not patterns somebody declared, so spaces at the ends of a
    name or a backslash are legal. An unmapped name still blocks.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_CHARS:
        raise ComponentMapError(f"changed files must be non-empty strings within {MAX_PATH_CHARS} characters")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ComponentMapError("changed files must be canonical and stay inside the repository")
    return value


def _changed_paths(changed: list[str]) -> list[str]:
    if len(set(changed)) > MAX_CHANGED_FILES:
        raise ComponentMapError(f"changed files exceed {MAX_CHANGED_FILES} entries")
    return sorted({_changed_path(path) for path in changed})


def _component_report(component: dict[str, Any], reasons: set[str], matched: list[str]) -> dict[str, Any]:
    report = {
        "application": component["application"],
        "type": component["type"],
        "owner": component["owner"],
        "lifecycle": component["lifecycle"],
        "source": component["source"],
        "directly_changed": bool(matched),
        "matched_files": matched,
        "reasons": sorted(reasons),
        "depends_on": sorted(component["depends_on"]),
        "exports_contracts": sorted(component["exports_contracts"]),
        "consumes_contracts": sorted(component["consumes_contracts"]),
        "aliases": sorted(component["aliases"]),
        "deployment_targets": component["deployment_targets"],
    }
    if "recovery_reference" in component:
        report["recovery_reference"] = component["recovery_reference"]
    return report


def _executable(component_map: dict[str, Any]) -> set[str]:
    return {
        name for name, component in component_map["components"].items()
        if component["lifecycle"] != "retired"
    }


def _dependency_reasons(component_map: dict[str, Any], selection: Any, followed: set[str]) -> Any:
    """Yield (component, reason) for each dependency edge inside the selection."""
    for name in selection.test | selection.build:
        for dependency in component_map["components"][name]["depends_on"]:
            if dependency in selection.build:
                yield dependency, f"build_prerequisite_of:{name}"
            elif name in followed:
                yield name, f"depends_on:{dependency}"


def _consumer_reasons(component_map: dict[str, Any], selection: Any, followed: set[str]) -> Any:
    """Yield (component, reason) for each changed producer that reached a consumer."""
    for source, targets in invalidation_reasons(component_map).items():
        if source in selection.test:
            for target in followed & set(targets):
                yield from ((target, reason) for reason in targets[target])


def _selection_reasons(
    component_map: dict[str, Any], selection: Any, direct: dict[str, list[str]], explicit: list[str]
) -> dict[str, set[str]]:
    """Why each component is there. One that did not itself change lists every edge that reached it."""
    found = [(name, "direct_path_match") for name in direct]
    found += [(name, "explicit_selection") for name in explicit]
    selected = selection.test | selection.build
    if selection.scope != "mapped":
        found += [(name, selection.scope) for name in selected]
    else:
        followed = selection.test - set(direct) - set(explicit)
        found += _consumer_reasons(component_map, selection, followed)
        found += _dependency_reasons(component_map, selection, followed)
    reasons: dict[str, set[str]] = {name: set() for name in selected}
    for name, reason in found:
        reasons[name].add(reason)
    return reasons


def _file_owners(
    component_map: dict[str, Any], base_map: dict[str, Any] | None, changed: list[str]
) -> list[dict[str, Any]]:
    """Label each changed file from both sides, so a move shows its source and destination."""
    def owners(source: dict[str, Any]) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {path: [] for path in changed}
        for name, matches in sorted(_direct_matches(source, _executable(source), changed).items()):
            for path in matches:
                result[path].append(name)
        return result

    candidate = owners(component_map)
    base = owners(base_map) if base_map is not None else None
    return [
        {"path": path, "candidate": candidate[path], "base": base[path] if base is not None else None}
        for path in changed
    ]


def _plan_step(component_map: dict[str, Any], name: str, purpose: str) -> dict[str, Any]:
    component = component_map["components"][name]
    return {
        "component": name,
        "purpose": purpose,
        "lane": component["lane"],
        "working_directory": component["working_directory"],
        "commands": list(component["checks"]),
    }


def _release_candidate(component_map: dict[str, Any], name: str, reasons: set[str]) -> dict[str, Any]:
    component = component_map["components"][name]
    return {
        "component": name,
        "application": component["application"],
        "owner": component["owner"],
        "deployment_targets": component["deployment_targets"],
        "selection": "initial" if reasons & {"direct_path_match", "explicit_selection"} else "dependent_evidence",
        "reasons": sorted(reasons),
        **({"recovery_reference": component["recovery_reference"]} if "recovery_reference" in component else {}),
    }


def build_impact(
    component_map: dict[str, Any], changed: list[str], selected: list[str] | None = None,
    *, map_path: str = "config/component-map.json",
    generated_path: str = "config/integration-admission.json",
    base_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Report what a change affects. The report never authorises a release.

    `base_map` is the map from the trusted base. When it differs from the candidate map,
    ownership itself changed, so every component is selected.
    """
    selected = selected or []
    changed = _changed_paths(changed)
    if any(not isinstance(name, str) or not name for name in selected):
        raise ComponentMapError("selected components must be non-empty strings")
    explicit = sorted({resolve_component(component_map, item) for item in selected})
    config = compile_integration_config(component_map, map_path=map_path, generated_path=generated_path)
    integration = _integration_module()
    executable = _executable(component_map)
    base_config = None if base_map is None else compile_integration_config(
        base_map, map_path=map_path, generated_path=generated_path
    )
    map_changed = base_map is not None and canonical_digest(base_map) != canonical_digest(component_map)
    known = integration.select_surfaces(
        config, changed + [map_path] * map_changed, explicit, other_side=base_config
    )
    direct = _direct_matches(component_map, executable, changed)
    reasons = _selection_reasons(component_map, known, direct, explicit)
    blocked = bool(known.unknown)
    selection = known
    if blocked:
        # Nobody has said what the unmapped files affect. A partial list would read as
        # permission to skip the rest, so the plan is the full one and nothing is nominated.
        selection = integration.Selection(frozenset(executable), frozenset(), known.unknown)
        reasons = {name: reasons.get(name, set()) | {"unmapped_files_require_full_validation"} for name in executable}
    surfaces = config["surfaces"]
    order = integration.execution_order(surfaces, selection.test | selection.build)
    candidates = [] if blocked else [
        name for name in order
        if name in selection.test and component_map["components"][name]["deployment_targets"]
    ]
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "engine_version": ENGINE_VERSION,
        "organisation": component_map["organisation"],
        "repository": component_map["repository"],
        "input": {
            "changed_files": changed,
            "selected_components": selected,
            "base_component_map_digest": canonical_digest(base_map) if base_map is not None else None,
        },
        "component_map_digest": canonical_digest(component_map),
        "integration_contract_digest": integration.contract_digest(config),
        "blocked": blocked,
        "full_validation_required": blocked,
        "unknown_files": list(known.unknown),
        "file_owners": _file_owners(component_map, base_map, changed),
        "removed_components": sorted(_executable(base_map) - executable) if base_map is not None else [],
        "selection": {
            "test": [name for name in order if name in selection.test],
            "build": [name for name in order if name in selection.build],
            "candidates": candidates,
        },
        "known_impact": {
            "authority": "none" if blocked else "report_only",
            "components": integration.execution_order(surfaces, known.test | known.build),
        },
        "affected_components": [name for name in order if name in selection.test],
        "unaffected_components": sorted(executable - selection.test),
        "components": {
            name: _component_report(component_map["components"][name], reasons[name], direct.get(name, []))
            for name in order
        },
        "validation_plan": [
            _plan_step(component_map, name, "validate" if name in selection.test else "build_prerequisite")
            for name in order
        ],
        "release_candidates": [_release_candidate(component_map, name, reasons[name]) for name in candidates],
    }
    report["agent_context"] = agent_context(report)
    return report


def _inert(value: Any, limit: int = 240) -> str:
    """Candidate-controlled text that cannot break out of a code span, a table or a line."""
    text = str(value)
    if not text.isprintable():
        text = text.encode("unicode_escape").decode("ascii")
    text = text.replace("`", "\\x60")
    return text if len(text) <= limit else text[:limit] + "..."


def _code(value: Any, limit: int = 240) -> str:
    return f"`{_inert(value, limit)}`"


def _fenced(text: str) -> str:
    return text.replace("`", "\\x60")


def _cell(values: list[str]) -> str:
    return "<br>".join(_code(value).replace("|", "\\|") for value in values) or "—"


def _bounded(values: list[str], limit: int = 4) -> str:
    if not values:
        return "none"
    shown = values[:limit]
    suffix = f" +{len(values) - limit} more" if len(values) > limit else ""
    return ", ".join(shown) + suffix


def agent_context(report: dict[str, Any]) -> str:
    """Small deterministic context block suitable for a coding agent prompt."""
    lines = [
        f"Component impact for {report['repository']}:",
        f"- Changed files: {_bounded([_inert(path) for path in report['input']['changed_files']])}",
    ]
    if report["blocked"]:
        return "\n".join([
            *lines,
            f"- Unmapped files block admission: {_bounded([_inert(path) for path in report['unknown_files']])}",
            "- Run the repository's full validation. This report selects nothing and nominates no release.",
        ])
    selection = report["selection"]
    lines.append(f"- Validate: {_bounded(selection['test'])}")
    if selection["build"]:
        lines.append(f"- Build first, not under test: {_bounded(selection['build'])}")
    if selection["candidates"]:
        lines.append(f"- Release evidence required for: {_bounded(selection['candidates'])}")
    lines.append(
        "- Report only. The repository's required checks still apply, and nothing here approves a release."
    )
    return "\n".join(lines)


def _explain_components(report: dict[str, Any]) -> list[str]:
    if not report["affected_components"]:
        return ["No active component is affected by the supplied inputs."]
    lines = ["| Component | Owner | Lifecycle | Why affected | Matched files |", "|---|---|---|---|---|"]
    for name in report["affected_components"]:
        component = report["components"][name]
        cells = [
            _cell([name]), _cell([component["owner"]]), _cell([component["lifecycle"]]),
            _cell(component["reasons"]), _cell(component["matched_files"]),
        ]
        lines.append(f"| {' | '.join(cells)} |")
    return lines


def _explain_prerequisites(report: dict[str, Any]) -> list[str]:
    names = report["selection"]["build"] if "selection" in report else []
    if not names:
        return []
    return ["", "## Built first, not affected", "", *(
        f"- {_code(name)} (owner: {_code(report['components'][name]['owner'])})" for name in names
    )]


def _explain_plan(report: dict[str, Any]) -> list[str]:
    if not report["validation_plan"]:
        return ["No validation commands are required by this impact plan."]
    lines = []
    for index, item in enumerate(report["validation_plan"], 1):
        purpose = ", build prerequisite" if item.get("purpose") == "build_prerequisite" else ""
        lines.append(
            f"{index}. {_code(item['component'])} in {_code(item['working_directory'])} "
            f"(lane {_code(item['lane'])}{purpose})"
        )
        lines.extend(f"   - {_code(command, 1000)}" for command in item["commands"])
    return lines


def _explain_candidates(report: dict[str, Any]) -> list[str]:
    if report["blocked"]:
        return ["None. Unmapped files block every release candidate."]
    if not report["release_candidates"]:
        return ["No affected component declares a deployment target."]
    lines = []
    for item in report["release_candidates"]:
        lines.append(f"- {_code(item['component'])} (owner: {_code(item['owner'])}; selection: {_inert(item['selection'])})")
        for target in item["deployment_targets"]:
            evidence = _code(", ".join(target["required_evidence"]) or "declared verification only")
            verification = _code(", ".join(target["verification"]) or "no named verification")
            lines.append(
                f"  - {_code(target['target'])} in {_code(target['environment'])}: "
                f"verify {verification}; evidence: {evidence}"
            )
    return lines


def explain_report(report: dict[str, Any]) -> str:
    """Render a current report, or an earlier one as history."""
    version = report.get("schema_version")
    if type(version) is not int or not 1 <= version <= REPORT_SCHEMA_VERSION:
        raise ComponentMapError("impact report schema is not supported; run full validation")
    try:
        return _render_report(report, version)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ComponentMapError("impact report is malformed; run full validation") from exc


def _render_report(report: dict[str, Any], version: int) -> str:
    status = "blocked by unmapped files; run full validation" if report["blocked"] else "report-only impact plan"
    lines = [
        "# Component impact report",
        "",
        f"Repository: {_code(report['repository'])}",
        f"Status: **{status}**",
        f"Integration contract digest: {_code(report['integration_contract_digest'])}",
    ]
    # Earlier prompts told an agent to run only the listed commands, so they are not repeated.
    context = "Historical report. Run the repository's full validation."
    if version < REPORT_SCHEMA_VERSION:
        lines.extend(["", f"Report schema {version} is history. It can list unrelated components. Do not select work from it."])
    else:
        context = report["agent_context"]
    lines.extend(["", "## Affected components", "", *_explain_components(report), *_explain_prerequisites(report)])
    lines.extend(["", "## Validation plan", "", *_explain_plan(report)])
    lines.extend(["", "## Release candidates and evidence", "", *_explain_candidates(report)])
    if report["unknown_files"]:
        lines.extend(["", "## Unmapped files", "", *(f"- {_code(path)}" for path in report["unknown_files"])])
    lines.extend(["", "## Agent context", "", "```text", _fenced(context), "```", ""])
    return "\n".join(lines)


def _write_text_atomic(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(payload)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _load_changed(args: argparse.Namespace) -> list[str]:
    changed = list(args.changed_file or [])
    if args.changed_files_json:
        value = _read_json(args.changed_files_json)
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ComponentMapError("changed-files JSON must be an array of non-empty strings")
        changed.extend(value)
    return sorted(set(changed))


def _load_map(args: argparse.Namespace) -> dict[str, Any]:
    return load_component_map(args.map, root=args.root.resolve(), verify_pins=not args.no_verify_pins)


def _load_base_map(args: argparse.Namespace) -> dict[str, Any] | None:
    # Snapshots on disk belong to the candidate, so the base map's pins are not re-read.
    return load_component_map(args.base_map, root=args.root, verify_pins=False) if args.base_map else None


def _replay_base_map(
    prior_input: dict[str, Any], component_map: dict[str, Any], args: argparse.Namespace
) -> dict[str, Any] | None:
    """The base map to replay with. Most changes leave the map alone, so the current one serves."""
    recorded = prior_input.get("base_component_map_digest")
    if args.base_map is None and recorded is not None:
        if recorded != canonical_digest(component_map):
            raise ComponentMapError("this report compared two maps; pass the base one with --base-map")
        return component_map
    return _load_base_map(args)


def _project_relative(path: Path, root: Path, where: str) -> str:
    root_real = root.resolve()
    try:
        relative = path.resolve().relative_to(root_real).as_posix()
    except ValueError as exc:
        raise ComponentMapError(f"{where} must be inside the project root") from exc
    return _safe_relative(relative, where)


def _add_map_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--map", type=Path, default=Path("config/component-map.json"))
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--no-verify-pins", action="store_true", help=argparse.SUPPRESS)


def _compare_generated(
    component_map: dict[str, Any], generated: Path, *, map_path: str, generated_path: str
) -> None:
    expected = formatted(compile_integration_config(
        component_map, map_path=map_path, generated_path=generated_path
    ))
    try:
        actual = generated.read_text(encoding="utf-8")
    except OSError as exc:
        raise ComponentMapError(f"generated integration config is unreadable: {generated}: {exc}") from exc
    if actual != expected:
        raise ComponentMapError(
            f"generated integration config is stale: regenerate with component_map.py compile --output {generated}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="validate semantic map correctness")
    _add_map_arguments(validate)
    validate.add_argument("--generated", type=Path, default=Path("config/integration-admission.json"))
    validate.add_argument("--check-generated", action="store_true")

    compile_parser = sub.add_parser("compile", help="compile deterministic integration-admission config")
    _add_map_arguments(compile_parser)
    compile_parser.add_argument("--output", type=Path)
    compile_parser.add_argument("--generated-path")

    impact = sub.add_parser("impact", help="build a deterministic impact report")
    _add_map_arguments(impact)
    impact.add_argument("--changed-file", action="append", default=[])
    impact.add_argument("--changed-files-json", type=Path)
    impact.add_argument("--component", action="append", default=[])
    impact.add_argument("--base-map", type=Path, help="component map from the trusted base, to label both sides of a move")
    impact.add_argument("--generated-path", default="config/integration-admission.json")
    impact.add_argument("--output", type=Path)
    impact.add_argument("--summary", type=Path)

    explain = sub.add_parser("explain", help="render an impact report as Markdown")
    explain.add_argument("--report", type=Path, required=True)
    explain.add_argument("--output", type=Path)

    replay = sub.add_parser("replay", help="replay a report offline against the current map")
    _add_map_arguments(replay)
    replay.add_argument("--report", type=Path, required=True)
    replay.add_argument("--base-map", type=Path)
    replay.add_argument("--generated-path", default="config/integration-admission.json")
    replay.add_argument("--output", type=Path)

    init = sub.add_parser("init", help="write a default single-component starter map")
    init.add_argument("--output", type=Path, default=Path("config/component-map.json"))
    init.add_argument("--organisation", required=True)
    init.add_argument("--repository", required=True)
    init.add_argument("--component", default="app")
    init.add_argument("--application")
    init.add_argument("--type", default="application")
    init.add_argument("--owner", required=True)
    init.add_argument("--source-path", default=".")
    init.add_argument("--path", action="append", required=True)
    init.add_argument("--check", action="append", required=True)
    init.add_argument("--force", action="store_true")

    args = parser.parse_args(argv)
    if hasattr(args, "root"):
        args.root = args.root.resolve()
        for key in ("map", "base_map", "generated", "changed_files_json", "output", "summary", "report"):
            value = getattr(args, key, None)
            if isinstance(value, Path) and not value.is_absolute():
                setattr(args, key, args.root / value)
    try:
        if args.command == "validate":
            component_map = _load_map(args)
            if args.check_generated:
                _compare_generated(
                    component_map, args.generated,
                    map_path=_project_relative(args.map, args.root, "component map"),
                    generated_path=_project_relative(args.generated, args.root, "generated integration config"),
                )
            payload = formatted({
                "schema_version": SCHEMA_VERSION,
                "status": "valid",
                "components": len(component_map["components"]),
                "executable_components": sum(
                    item["lifecycle"] != "retired" for item in component_map["components"].values()
                ),
                "component_map_digest": canonical_digest(component_map),
                "generated_current": bool(args.check_generated),
                "patterns_without_files": patterns_without_files(args.root, component_map),
            })
            print(payload, end="")
            return 0

        if args.command == "compile":
            component_map = _load_map(args)
            if args.generated_path:
                generated_path = args.generated_path
            elif args.output:
                generated_path = _project_relative(args.output, args.root, "generated integration config")
            else:
                generated_path = "config/integration-admission.json"
            payload = formatted(compile_integration_config(
                component_map,
                map_path=_project_relative(args.map, args.root, "component map"),
                generated_path=generated_path,
            ))
            if args.output:
                _write_text_atomic(args.output, payload)
            else:
                print(payload, end="")
            return 0

        if args.command == "impact":
            component_map = _load_map(args)
            report = build_impact(
                component_map, _load_changed(args), list(args.component or []),
                map_path=_project_relative(args.map, args.root, "component map"),
                generated_path=args.generated_path,
                base_map=_load_base_map(args),
            )
            payload = formatted(report)
            if args.output:
                _write_text_atomic(args.output, payload)
            else:
                print(payload, end="")
            if args.summary:
                _write_text_atomic(args.summary, explain_report(report))
            return 2 if report["blocked"] else 0

        if args.command == "explain":
            report = _read_json(args.report)
            if not isinstance(report, dict):
                raise ComponentMapError("impact report must be an object")
            output = explain_report(report)
            if args.output:
                _write_text_atomic(args.output, output)
            else:
                print(output, end="")
            return 0

        if args.command == "replay":
            prior = _read_json(args.report)
            if not isinstance(prior, dict) or not isinstance(prior.get("input"), dict):
                raise ComponentMapError("impact report does not contain replayable input")
            changed = prior["input"].get("changed_files")
            selected = prior["input"].get("selected_components")
            if not isinstance(changed, list) or not isinstance(selected, list):
                raise ComponentMapError("impact report input must contain changed_files and selected_components")
            component_map = _load_map(args)
            current = build_impact(
                component_map, changed, selected,
                map_path=_project_relative(args.map, args.root, "component map"),
                generated_path=args.generated_path,
                base_map=_replay_base_map(prior["input"], component_map, args),
            )
            differing = sorted(key for key in set(prior) | set(current) if prior.get(key) != current.get(key))
            result = {
                "schema_version": SCHEMA_VERSION,
                "engine_version": ENGINE_VERSION,
                "replay": "matched" if not differing else "mismatch",
                "blocked": current["blocked"],
                "differing_keys": differing,
                "component_map_digest": canonical_digest(component_map),
            }
            payload = formatted(result)
            if args.output:
                _write_text_atomic(args.output, payload)
            else:
                print(payload, end="")
            return 0 if not differing else 2

        if args.command == "init":
            if args.output.exists() and not args.force:
                raise ComponentMapError(f"refusing to overwrite existing map: {args.output}")
            component_id = _identifier(args.component, "component")
            value = {
                "schema_version": SCHEMA_VERSION,
                "organisation": args.organisation,
                "repository": args.repository,
                "components": {
                    component_id: {
                        "application": args.application or component_id,
                        "type": args.type,
                        "owner": args.owner,
                        "source": {"repository": args.repository, "path": args.source_path},
                        "paths": args.path,
                        "inputs": [],
                        "checks": args.check,
                        "depends_on": [],
                        "invalidates": [],
                        "exports_contracts": [],
                        "consumes_contracts": [],
                        "aliases": [],
                        "lifecycle": "active",
                        "deployment_targets": [],
                    }
                },
            }
            normalized = validate_component_map(value, verify_pins=False)
            _write_text_atomic(args.output, formatted(normalized))
            print(formatted({"schema_version": SCHEMA_VERSION, "status": "initialized", "path": str(args.output)}), end="")
            return 0
    except (ComponentMapError, OSError, json.JSONDecodeError) as exc:
        print(f"component-map: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
