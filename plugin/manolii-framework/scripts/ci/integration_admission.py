#!/usr/bin/env python3
"""Plan deterministic integration admission without executing repository commands.

The planner is intentionally standard-library-only. It validates the portable JSON
configuration, selects the surfaces to test and the prerequisites to build, computes
deterministic contract and per-surface input-closure digests, and accepts provenance-bound
evidence that has not expired. A caller executes the returned lane commands; this module
never evaluates PR-authored strings as shell code.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1  # The admission configuration a project owns or generates.
PLAN_SCHEMA_VERSION = 2
EVIDENCE_SCHEMA_VERSION = 2
ENGINE_VERSION = "2"
MAX_EVIDENCE_LIFETIME = timedelta(days=7)
MAX_CLOCK_SKEW = timedelta(minutes=5)
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_IMMUTABLE_PRODUCER = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
_REVOKED_RUN = re.compile(r"[1-9][0-9]{0,19}(?:/[1-9][0-9]{0,9})?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
UNNAMED_ENVIRONMENT = "unspecified"
# The reusable workflow replaces this directory with its own inputs, so a tracked file
# there is identified by the commit and not by what is on disk.
WORK_DIRECTORY = ".integration-admission/"
_EVIDENCE_TEXT_FIELDS = (
    "repository", "installation_id", "tree_oid", "test_contract_digest", "producer_version",
    "surface", "input_closure_digest", "execution_environment", "verdict", "issued_at",
    "expires_at", "run_id",
)
_EVIDENCE_FIELDS = frozenset(_EVIDENCE_TEXT_FIELDS) | {"schema_version", "run_attempt"}


class AdmissionError(ValueError):
    """Configuration or evidence cannot safely produce an admission plan."""


def canonical_digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _patterns(value: Any, where: str, *, nonempty: bool = False) -> list[str]:
    if not isinstance(value, list) or (nonempty and not value):
        raise AdmissionError(f"{where} must be {'a non-empty' if nonempty else 'an'} array")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise AdmissionError(f"{where} entries must be non-empty strings")
    if len(value) != len(set(value)):
        raise AdmissionError(f"{where} contains duplicates")
    return value


def load_config(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdmissionError(f"cannot load config {path}: {exc}") from exc
    if not isinstance(config, dict) or config.get("schema_version") != SCHEMA_VERSION:
        raise AdmissionError(f"config schema_version must equal {SCHEMA_VERSION}")
    if set(config) - {
        "schema_version", "required_context", "unknown_paths", "global_invalidators", "surfaces"
    }:
        raise AdmissionError(f"unknown top-level keys: {sorted(set(config) - {'schema_version', 'required_context', 'unknown_paths', 'global_invalidators', 'surfaces'})}")
    if not isinstance(config.get("required_context"), str) or not config["required_context"].strip():
        raise AdmissionError("required_context must be a non-empty string")
    if config.get("unknown_paths", "block") not in {"block", "all"}:
        raise AdmissionError("unknown_paths must be block or all")
    config.setdefault("unknown_paths", "block")
    config.setdefault("global_invalidators", [])
    _patterns(config["global_invalidators"], "global_invalidators")
    surfaces = config.get("surfaces")
    if not isinstance(surfaces, dict) or not surfaces:
        raise AdmissionError("surfaces must be a non-empty object")
    names = set(surfaces)
    allowed = {"paths", "commands", "depends_on", "invalidates", "inputs", "lane", "working_directory"}
    for name, surface in surfaces.items():
        if not isinstance(name, str) or not name or not isinstance(surface, dict):
            raise AdmissionError("surface names must be non-empty strings with object values")
        if set(surface) - allowed:
            raise AdmissionError(f"surface {name} has unknown keys: {sorted(set(surface) - allowed)}")
        _patterns(surface.get("paths"), f"surfaces.{name}.paths", nonempty=True)
        _patterns(surface.get("commands"), f"surfaces.{name}.commands", nonempty=True)
        for key in ("depends_on", "invalidates", "inputs"):
            surface.setdefault(key, [])
            _patterns(surface[key], f"surfaces.{name}.{key}")
        surface.setdefault("lane", "default")
        surface.setdefault("working_directory", ".")
        if not isinstance(surface["lane"], str) or not surface["lane"]:
            raise AdmissionError(f"surfaces.{name}.lane must be a non-empty string")
        if not isinstance(surface["working_directory"], str) or not surface["working_directory"]:
            raise AdmissionError(f"surfaces.{name}.working_directory must be a non-empty string")
        missing = (set(surface["depends_on"]) | set(surface["invalidates"])) - names
        if missing:
            raise AdmissionError(f"surface {name} references unknown surfaces: {sorted(missing)}")
    _reject_dependency_cycles(surfaces)
    return config


def _reject_dependency_cycles(surfaces: dict[str, Any]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            raise AdmissionError(f"surface dependency cycle includes {name}")
        if name in visited:
            return
        visiting.add(name)
        for dependency in surfaces[name]["depends_on"]:
            visit(dependency)
        visiting.remove(name)
        visited.add(name)

    for name in surfaces:
        visit(name)


def matches(path: str, pattern: str) -> bool:
    # fnmatch does not give `dir/**` the intuitive match for the directory itself.
    prefix = pattern[:-3] if pattern.endswith("/**") else None
    return fnmatch.fnmatchcase(path, pattern) or (prefix is not None and path == prefix)


@dataclass(frozen=True)
class Selection:
    """What a change needs. `test` and `build` never overlap."""

    test: frozenset[str]
    build: frozenset[str]
    unknown: tuple[str, ...] = ()
    scope: str = "mapped"  # or why every surface was selected


def _closure(start: Iterable[str], edges: dict[str, set[str]]) -> set[str]:
    reached = set(start)
    pending = list(reached)
    while pending:
        for target in edges.get(pending.pop(), set()) - reached:
            reached.add(target)
            pending.append(target)
    return reached


def downstream(surfaces: dict[str, Any], start: Iterable[str]) -> set[str]:
    """Surfaces whose result can change: dependants and invalidation targets, transitively."""
    edges: dict[str, set[str]] = {name: set(surface["invalidates"]) for name, surface in surfaces.items()}
    for name, surface in surfaces.items():
        for dependency in surface["depends_on"]:
            edges[dependency].add(name)
    return _closure(start, edges)


def prerequisites(surfaces: dict[str, Any], start: Iterable[str]) -> set[str]:
    """`start` and everything it needs built first, transitively."""
    return _closure(start, {name: set(surface["depends_on"]) for name, surface in surfaces.items()})


def split_selection(surfaces: dict[str, Any], direct: Iterable[str]) -> tuple[frozenset[str], frozenset[str]]:
    """Resolve impact first and prerequisites second.

    The order matters. Following a prerequisite back to its other consumers would select
    every sibling that shares a library with the one surface that changed.
    """
    test = downstream(surfaces, direct)
    return frozenset(test), frozenset(prerequisites(surfaces, test) - test)


def execution_order(surfaces: dict[str, Any], names: Collection[str]) -> list[str]:
    """Prerequisite-first order, deterministic for equal inputs."""
    order: list[str] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        for dependency in sorted(surfaces[name]["depends_on"]):
            visit(dependency)
        if name in names:
            order.append(name)

    for name in sorted(names):
        visit(name)
    return order


def _matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(matches(path, pattern) for pattern in patterns)


def _touched(surfaces: dict[str, Any], changed: list[str], *keys: str) -> dict[str, list[str]]:
    """Changed files matched by each surface's patterns under `keys`."""
    patterns = {name: [item for key in keys for item in surface[key]] for name, surface in surfaces.items()}
    return {name: [path for path in changed if _matches_any(path, patterns[name])] for name in surfaces}


def _owned_patterns(config: dict[str, Any]) -> list[str]:
    """What counts as mapped. Naming a file as an input does not own it."""
    owned = [pattern for surface in config["surfaces"].values() for pattern in surface["paths"]]
    return owned + config["global_invalidators"]


def _unowned(config: dict[str, Any], changed: Iterable[str]) -> tuple[str, ...]:
    patterns = _owned_patterns(config)
    return tuple(path for path in changed if not _matches_any(path, patterns))


def select_surfaces(
    config: dict[str, Any], changed: list[str], also: Iterable[str] = (), *,
    other_side: dict[str, Any] | None = None,
) -> Selection:
    """Select from changed files, plus any surfaces the caller names in `also`.

    `other_side` is the config before or after this change, whichever `config` is not. When
    the change reaches everything anyway, a file that either side owns is mapped. Without
    that, no change could add or remove a surface together with its files.
    """
    surfaces = config["surfaces"]
    unknown = _unowned(config, changed)
    if any(_matches_any(path, config["global_invalidators"]) for path in changed):
        if other_side is not None:
            unknown = _unowned(other_side, unknown)
        blocking = unknown if config["unknown_paths"] == "block" else ()
        return Selection(frozenset(surfaces), frozenset(), blocking, scope="global_invalidator")
    if unknown and config["unknown_paths"] == "all":
        return Selection(frozenset(surfaces), frozenset(), scope="unknown_path_selects_all")
    # Declared inputs are part of the evidence identity, so a change to one is an impact too.
    touched = _touched(surfaces, changed, "paths", "inputs")
    test, build = split_selection(surfaces, {name for name, paths in touched.items() if paths} | set(also))
    return Selection(test, build, unknown)


def untested_surfaces(config: dict[str, Any], candidate_config: dict[str, Any] | None) -> list[str]:
    """Surfaces whose checks this change adds or rewrites.

    Commands come from the trusted config, so the new ones do not run until the next change.
    """
    trusted = config["surfaces"]
    proposed = candidate_config["surfaces"] if candidate_config else {}
    return sorted(
        name for name, surface in proposed.items()
        if name not in trusted
        or any(surface[key] != trusted[name][key] for key in ("commands", "working_directory"))
    )


def affected_surfaces(config: dict[str, Any], changed: list[str]) -> tuple[set[str], list[str]]:
    """Every surface with work to do, and the unmapped files that block the plan."""
    selection = select_surfaces(config, changed)
    return set(selection.test | selection.build), list(selection.unknown)


def git_files(root: Path) -> dict[str, tuple[str, str]]:
    proc = subprocess.run(
        ["git", "ls-files", "--stage", "-z"], cwd=root, capture_output=True, check=False
    )
    if proc.returncode:
        raise AdmissionError(proc.stderr.decode(errors="replace").strip() or "git ls-files failed")
    entries: dict[str, tuple[str, str]] = {}
    for item in proc.stdout.split(b"\0"):
        if not item:
            continue
        metadata, raw_path = item.split(b"\t", 1)
        mode, oid, stage = metadata.decode("ascii").split()
        if stage != "0":
            raise AdmissionError("unmerged index entries cannot produce reusable evidence")
        entries[raw_path.decode(errors="surrogateescape")] = (mode, oid)
    return entries


def file_digest(root: Path, patterns: list[str], files: dict[str, tuple[str, str]]) -> str:
    selected = sorted({path for path in files if any(matches(path, pattern) for pattern in patterns)})
    entries = []
    for relative in selected:
        mode, object_oid = files[relative]
        path = root / relative
        if mode in {"120000", "160000"} or relative.startswith(WORK_DIRECTORY):
            content_identity = {"git_object": object_oid}
        elif path.is_file():
            content_identity = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        else:
            raise AdmissionError(f"tracked input is absent from the working tree: {relative}")
        entries.append({"path": relative, "mode": mode, **content_identity})
    return canonical_digest(entries)


def with_untracked(
    root: Path, files: dict[str, tuple[str, str]], changed: Iterable[str]
) -> dict[str, tuple[str, str]]:
    """Add changed files that git does not track yet, so their content counts too."""
    extra: dict[str, tuple[str, str]] = {}
    for relative in set(changed) - set(files):
        path = root / relative
        if path.is_symlink():
            extra[relative] = ("120000", os.readlink(path))
        elif path.is_file():
            extra[relative] = ("untracked", "")
    return {**files, **extra}


def contract_digest(config: dict[str, Any]) -> str:
    return canonical_digest({"engine_version": ENGINE_VERSION, "config": config})


def unmapped_digest(root: Path, config: dict[str, Any], files: dict[str, tuple[str, str]]) -> str:
    """Identity of the files no surface owns.

    Nobody has said what these files affect, so every surface's evidence depends on them.
    `select_surfaces` uses the same rule.
    """
    return file_digest(root, ["*"], {path: files[path] for path in _unowned(config, files)})


def surface_input_digest(
    root: Path, config: dict[str, Any], name: str,
    files: dict[str, tuple[str, str]], *, unmapped: str | None = None,
) -> str:
    surfaces = config["surfaces"]
    influencers = {name}
    changed = True
    while changed:
        before = set(influencers)
        for current in before:
            influencers.update(surfaces[current]["depends_on"])
        for candidate, candidate_config in surfaces.items():
            if set(candidate_config["invalidates"]) & influencers:
                influencers.add(candidate)
        changed = influencers != before
    patterns = sorted({
        pattern
        for current in influencers
        for pattern in surfaces[current]["paths"] + surfaces[current]["inputs"]
    } | set(config["global_invalidators"]))
    surface = surfaces[name]
    return canonical_digest({
        "contract": contract_digest(config),
        "surface": name,
        "influencers": sorted(influencers),
        "commands": surface["commands"],
        "files": file_digest(root, patterns, files),
        "unmapped_files": unmapped if unmapped is not None else unmapped_digest(root, config, files),
    })


@dataclass(frozen=True)
class EvidenceDecision:
    reusable: bool
    reason: str


def evidence_digest(evidence: dict[str, Any]) -> str:
    """Identity a caller lists after it has authenticated the producer of this item."""
    return canonical_digest(evidence)


def _timestamp(value: str) -> datetime | None:
    if not _TIMESTAMP.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _malformed(evidence: dict[str, Any]) -> list[str]:
    """Fields with the wrong type or form. GitHub gives run IDs and attempts in both types."""
    fields = [key for key in _EVIDENCE_TEXT_FIELDS if not isinstance(evidence[key], str) or not evidence[key]]
    attempt = evidence["run_attempt"]
    if type(attempt) is not int or attempt < 1:
        fields.append("run_attempt")
    if "run_id" not in fields and not _RUN_ID.fullmatch(evidence["run_id"]):
        fields.append("run_id")
    return sorted(fields)


def _shape_problem(evidence: dict[str, Any]) -> str | None:
    """Why this item cannot be read as current evidence, or None."""
    version = evidence.get("schema_version")
    if type(version) is not int or version > EVIDENCE_SCHEMA_VERSION:
        return "schema version mismatch"
    if version < EVIDENCE_SCHEMA_VERSION:
        return f"evidence schema {version} has no expiry; kept as history only"
    missing = _EVIDENCE_FIELDS - set(evidence)
    if missing:
        return f"missing fields: {sorted(missing)}"
    if set(evidence) - _EVIDENCE_FIELDS:
        return "unknown fields"
    malformed = _malformed(evidence)
    return f"malformed fields: {malformed}" if malformed else None


def _validity_problem(evidence: dict[str, Any], now: datetime) -> str | None:
    issued, expires = _timestamp(evidence["issued_at"]), _timestamp(evidence["expires_at"])
    if issued is None or expires is None or expires <= issued:
        return "malformed validity period"
    if expires - issued > MAX_EVIDENCE_LIFETIME:
        return "validity period too long"
    if issued > now + MAX_CLOCK_SKEW:
        return "issued in the future"
    if expires <= now:
        return "expired"
    return None


@dataclass(frozen=True)
class EvidencePolicy:
    """What the caller trusts for one plan. None of it comes from the evidence itself."""

    repository: str
    installation_id: str
    tree_oid: str
    contract: str
    accepted_producers: Collection[str]
    now: datetime
    execution_environment: str = UNNAMED_ENVIRONMENT
    revoked_runs: Collection[str] = ()
    # Digests (`evidence_digest`) whose producer the caller has verified. Nothing else is reused.
    authenticated: Collection[str] = ()

    def __post_init__(self) -> None:
        # An entry that can never match would silently leave a revoked run in use.
        unreadable = sorted(item for item in self.revoked_runs if not _REVOKED_RUN.fullmatch(item))
        if unreadable:
            raise AdmissionError(f"revoked runs must be run_id or run_id/attempt, not {unreadable[:3]}")
        unreadable = sorted(item for item in self.authenticated if not _DIGEST.fullmatch(item))
        if unreadable:
            raise AdmissionError(f"authenticated evidence must be lowercase SHA-256 digests, not {unreadable[:3]}")


def _trust_problem(evidence: dict[str, Any], policy: EvidencePolicy) -> str | None:
    """Why this producer or run may not stand in for a fresh one, or None."""
    run = f"{evidence['run_id']}/{evidence['run_attempt']}"
    if policy.execution_environment == UNNAMED_ENVIRONMENT:
        return "this plan does not name its execution environment"
    if evidence["producer_version"] not in policy.accepted_producers:
        return "producer not accepted"
    if not _IMMUTABLE_PRODUCER.fullmatch(evidence["producer_version"]):
        return "producer is not immutable"
    if {run, evidence["run_id"]} & set(policy.revoked_runs):
        return "producer run revoked"
    if evidence_digest(evidence) not in policy.authenticated:
        return "producer not authenticated"
    return _validity_problem(evidence, policy.now)


def judge_evidence(
    evidence: dict[str, Any], policy: EvidencePolicy, *, surface: str, input_digest: str
) -> EvidenceDecision:
    """Decide whether one result may replace a fresh run. Every refusal leads to a fresh run."""
    problem = _shape_problem(evidence)
    if problem:
        return EvidenceDecision(False, problem)
    expected = (
        ("repository", policy.repository, "repository mismatch"),
        ("installation_id", policy.installation_id, "installation mismatch"),
        ("test_contract_digest", policy.contract, "test contract mismatch"),
        ("surface", surface, "surface mismatch"),
        ("input_closure_digest", input_digest, "input closure mismatch"),
        ("execution_environment", policy.execution_environment, "execution environment mismatch"),
        ("verdict", "executed_pass", "evidence is not an executed pass"),
    )
    for field, value, reason in expected:
        if evidence[field] != value:
            return EvidenceDecision(False, reason)
    problem = _trust_problem(evidence, policy)
    if problem:
        return EvidenceDecision(False, problem)
    mode = "exact tree" if evidence["tree_oid"] == policy.tree_oid else "composed input closure"
    return EvidenceDecision(True, mode)


def validate_evidence(
    evidence: dict[str, Any], *, repository: str, installation_id: str, tree_oid: str,
    contract: str, surface: str, input_digest: str, accepted_producers: Collection[str],
    now: datetime | None = None, **trust: Any,
) -> EvidenceDecision:
    """Keyword form of `judge_evidence`; `now` defaults to this machine's clock."""
    policy = EvidencePolicy(
        repository, installation_id, tree_oid, contract, accepted_producers, now or datetime.now(UTC), **trust
    )
    return judge_evidence(evidence, policy, surface=surface, input_digest=input_digest)


_SAME_WORK = (
    "repository", "installation_id", "surface", "test_contract_digest", "input_closure_digest",
    "execution_environment",
)


def _superseded(evidence: dict[str, Any], items: Iterable[dict[str, Any]]) -> bool:
    """Whether a record for the same work says this pass no longer holds.

    The other record needs no authentication: the worst a false one can do is cause a fresh run.
    """
    for other in items:
        if other.get("verdict") == "executed_pass" or any(other.get(key) != evidence[key] for key in _SAME_WORK):
            continue
        same_run = all(other.get(key) == evidence[key] for key in ("run_id", "run_attempt"))
        issued = str(other.get("issued_at"))
        if same_run or _timestamp(issued) is None or issued >= evidence["issued_at"]:
            return True
    return False


def _plan_lanes(
    surfaces: dict[str, Any], required: Collection[str], digests: dict[str, str]
) -> dict[str, list[dict[str, Any]]]:
    """Make each lane a self-contained job.

    Lanes run as separate jobs on clean checkouts, so one lane cannot use files another
    lane built. Each lane starts with the prerequisites its own surfaces need, in order.
    """
    members: dict[str, set[str]] = {}
    for name in required:
        members.setdefault(surfaces[name]["lane"], set()).add(name)
    return {
        lane: [
            {
                "surface": name, "commands": surfaces[name]["commands"],
                "working_directory": surfaces[name]["working_directory"],
                "input_closure_digest": digests[name],
                "purpose": "validate" if name in names else "build_prerequisite",
            }
            for name in execution_order(surfaces, prerequisites(surfaces, names))
        ]
        for lane, names in sorted(members.items())
    }


def _review_evidence(
    name: str, digest: str, items: list[dict[str, Any]], policy: EvidencePolicy
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The surface's verdict, plus the reason each refused item was refused."""
    result: dict[str, Any] = {"verdict": "execution_required", "input_closure_digest": digest}
    rejected = []
    for evidence in items:
        if evidence.get("surface") != name:
            continue
        decision = judge_evidence(evidence, policy, surface=name, input_digest=digest)
        if decision.reusable and _superseded(evidence, items):
            decision = EvidenceDecision(False, "a later result for the same work did not pass")
        if not decision.reusable:
            rejected.append({"surface": name, "reason": decision.reason})
        elif result["verdict"] == "execution_required":
            result["verdict"] = "reused_exact_pass" if decision.reason == "exact tree" else "reused_composed_pass"
            result["evidence"] = {
                "digest": evidence_digest(evidence),
                **{key: evidence[key] for key in ("run_id", "run_attempt", "issued_at", "expires_at")},
            }
    return result, rejected


def _admit(
    root: Path, config: dict[str, Any], selection: Selection, changed: list[str],
    items: list[dict[str, Any]], policy: EvidencePolicy,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    """Per-surface verdicts, lane work and refused evidence for a fully mapped change."""
    surfaces = config["surfaces"]
    report: dict[str, Any] = {name: {"verdict": "not_applicable", "reason": "surface not affected"} for name in surfaces}
    selected = selection.test | selection.build
    if not selected:
        return report, {}, []
    files = with_untracked(root, git_files(root), changed)
    unmapped = unmapped_digest(root, config, files)
    digests = {name: surface_input_digest(root, config, name, files, unmapped=unmapped) for name in selected}
    rejected: list[dict[str, str]] = []
    for name in sorted(selection.test):
        report[name], refused = _review_evidence(name, digests[name], items, policy)
        rejected += refused
    required = {name for name in selection.test if report[name]["verdict"] == "execution_required"}
    needed = prerequisites(surfaces, required)
    for name in selection.build:
        report[name] = (
            {"verdict": "prerequisite_only", "input_closure_digest": digests[name]} if name in needed
            else {"verdict": "not_applicable", "reason": "prerequisite output not needed"}
        )
    return report, _plan_lanes(surfaces, required, digests), rejected


def build_plan(
    root: Path, config: dict[str, Any], changed: list[str], evidence_items: list[dict[str, Any]],
    *, repository: str, installation_id: str, tree_oid: str, accepted_producers: Collection[str],
    now: datetime | None = None, candidate_config: dict[str, Any] | None = None, **trust: Any,
) -> dict[str, Any]:
    """Plan one change. `candidate_config` is what the change proposes; no command comes from it."""
    surfaces = config["surfaces"]
    selection = select_surfaces(config, changed, other_side=candidate_config)
    policy = EvidencePolicy(
        repository, installation_id, tree_oid, contract_digest(config), accepted_producers,
        now or datetime.now(UTC), **trust
    )
    blocked = bool(selection.unknown)
    untested = untested_surfaces(config, candidate_config)
    if blocked:
        # An unmapped file can affect anything, so a partial answer is not an answer.
        selection = Selection(frozenset(), frozenset(), selection.unknown)
        report: dict[str, Any] = {name: {"verdict": "blocked", "reason": "unmapped files"} for name in surfaces}
        lanes: dict[str, list[dict[str, Any]]] = {}
        rejected: list[dict[str, str]] = []
    else:
        report, lanes, rejected = _admit(root, config, selection, changed, evidence_items, policy)
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "engine_version": ENGINE_VERSION,
        "required_context": config["required_context"],
        "repository": repository,
        "installation_id": installation_id,
        "tree_oid": tree_oid,
        "test_contract_digest": policy.contract,
        "execution_environment": policy.execution_environment,
        "changed_files": changed,
        "unknown_files": list(selection.unknown),
        "blocked": blocked,
        "untested_surfaces": untested,
        "full_validation_required": blocked or bool(untested),
        "selection": {
            "test": execution_order(surfaces, selection.test),
            "build": execution_order(surfaces, selection.build),
        },
        "surfaces": report,
        "lanes": lanes,
        "rejected_evidence": rejected,
    }


def _read_evidence(directory: Path | None) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Read candidate evidence. Anything unreadable is reported and cannot be reused."""
    items: list[dict[str, Any]] = []
    unreadable: list[dict[str, str]] = []
    if directory is None or not directory.exists():
        return items, unreadable
    for path in sorted(directory.glob("*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            item = None
        if isinstance(item, dict):
            items.append(item)
        else:
            unreadable.append({"surface": "unknown", "reason": f"unreadable evidence file {path.name}"})
    return items, unreadable


def _string_set(path: Path, where: str) -> set[str]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise AdmissionError(f"{where} must be a JSON array of non-empty strings")
    return set(value)


def _changed_files(named: list[str], listing: Path | None) -> list[str]:
    extra = json.loads(listing.read_text(encoding="utf-8")) if listing else []
    if not isinstance(extra, list) or any(not isinstance(item, str) for item in extra):
        raise AdmissionError("changed-files JSON must be an array of strings")
    return sorted({*named, *extra})


def _candidate_config(path: Path | None) -> dict[str, Any] | None:
    """The proposed config, or None. One that cannot be read maps nothing."""
    try:
        return load_config(path) if path else None
    except AdmissionError as exc:
        print(f"integration-admission: the candidate config maps no files: {exc}", file=sys.stderr)
        return None


def _run_plan(args: argparse.Namespace, config: dict[str, Any]) -> int:
    changed = _changed_files(args.changed_file, args.changed_files_json)
    evidence, unreadable = _read_evidence(args.evidence_dir)
    trust = {
        name: _string_set(path, name.replace("_", " ")) if path else set()
        for name, path in (("authenticated", args.authenticated_evidence_json), ("revoked_runs", args.revoked_runs_json))
    }
    result = build_plan(
        args.root.resolve(), config, changed, evidence,
        repository=args.repository, installation_id=args.installation_id,
        tree_oid=args.tree_oid, accepted_producers=set(args.accepted_producer),
        execution_environment=args.execution_environment or UNNAMED_ENVIRONMENT,
        candidate_config=_candidate_config(args.candidate_config), **trust,
    )
    unreadable += [
        {"surface": "unknown", "reason": "surface mismatch"} for item in evidence
        if item.get("surface") not in list(config["surfaces"])
    ]
    result["rejected_evidence"] = unreadable + result["rejected_evidence"]
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(payload, encoding="utf-8")
    else:
        print(payload, end="")
    return 2 if result["blocked"] else 0


def _run_digest(path: Path) -> int:
    """Print the identity to list after checking who produced one evidence file."""
    value = json.loads(path.read_text(encoding="utf-8"))
    problem = _shape_problem(value) if isinstance(value, dict) else "not an object"
    if problem:
        raise AdmissionError(f"{path.name} is not reusable evidence: {problem}")
    print(evidence_digest(value))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, help="required for plan and contract")
    parser.add_argument("--root", type=Path, default=Path("."))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("contract")
    digest = sub.add_parser("digest", help="print the digest to list in authenticated evidence")
    digest.add_argument("evidence", type=Path)
    plan = sub.add_parser("plan")
    plan.add_argument("--changed-file", action="append", default=[])
    plan.add_argument("--changed-files-json", type=Path)
    plan.add_argument("--evidence-dir", type=Path)
    plan.add_argument(
        "--candidate-config", type=Path,
        help="config this change proposes, so it can add a surface with its files; no command is read from it",
    )
    plan.add_argument("--repository", required=True)
    plan.add_argument("--installation-id", required=True)
    plan.add_argument("--tree-oid", required=True)
    plan.add_argument("--accepted-producer", action="append", required=True)
    plan.add_argument(
        "--execution-environment", default=UNNAMED_ENVIRONMENT,
        help="runner image and toolchain identity; without one no evidence is reused",
    )
    plan.add_argument(
        "--authenticated-evidence-json", type=Path,
        help="array of evidence digests whose producer the caller verified; without it no evidence is reused",
    )
    plan.add_argument("--revoked-runs-json", type=Path, help="array of run IDs or run_id/attempt pairs to refuse")
    plan.add_argument("--output", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command != "digest" and args.config is None:
        parser.error("--config is required")
    try:
        if args.command == "digest":
            return _run_digest(args.evidence)
        config = load_config(args.config)
        if args.command == "contract":
            print(contract_digest(config))
            return 0
        return _run_plan(args, config)
    except (AdmissionError, OSError, ValueError, RecursionError) as exc:
        print(f"integration-admission: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
