#!/usr/bin/env python3
"""GitHub Actions secrets contract checker (docs/gha-secrets-contract.md).

Offline (default, no credentials; safe in CI):
  every ``secrets.X`` read in ``.github/workflows/**`` and ``.github/actions/**``
  (except GITHUB_TOKEN) is declared in ``config/gha-secrets.yaml``; ``environment``
  class secrets are read only by jobs whose ``environment:`` is a listed one; the
  manifest itself is well formed (known classes, ``repo`` entries carry a Doppler
  reference). Exit 1 on any violation, reported as ``path:line: [rule] message``.

Online (``--doppler``; scheduled, names only, token from env ``DOPPLER_TOKEN``):
  the declared ``repo_sync`` config holds exactly the ``repo``-class keys, every
  reference points at an existing key, and ``GET /v3/integrations`` shows exactly
  one repo-level Actions sync for the repo, sourced from the declared config.
  ``--doppler-resolve`` additionally checks that each broker key has a computed
  value; values are read into memory only to test for presence and are never
  printed or stored. Without a token the online checks are skipped with a message.

Writes (never touch GitHub or Doppler):
  ``--ack OWNER/REPO``       after a passing run, write ``.ai/sessions/gha-contract-ack.json``
  ``--override OWNER/REPO --reason TEXT``  record an owner-authorised override in
                             ``.ai/bypass-log.jsonl`` for the change-time guard

Standard library plus PyYAML (already required by the pack's other checkers).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gha_secrets_guard as guard  # noqa: E402  (stdlib-only sibling module)

CLASSES = ("repo", "door-key", "manual", "environment")
TOP_KEYS = {"version", "repo", "contract_doc", "doppler", "secrets"}
SECRET_KEYS = {"class", "source", "purpose", "environments", "note"}
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# ${project.config.KEY}: fully qualified Doppler reference.
REFERENCE_RE = re.compile(r"^\$\{([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)\.([A-Za-z_][A-Za-z0-9_]*)\}$")
# Written into every synced target by Doppler itself (documented exception).
DOPPLER_INJECTED = frozenset({"DOPPLER_PROJECT", "DOPPLER_CONFIG", "DOPPLER_ENVIRONMENT"})
IGNORED_SECRETS = frozenset({"GITHUB_TOKEN"})
DOPPLER_API = "https://api.doppler.com"

_EXPR_RE = re.compile(r"\$\{\{(.*?)\}\}", re.S)
_DOT_REF = re.compile(r"(?<![\w.])secrets\.([A-Za-z_][A-Za-z0-9_-]*)")
_BRACKET_LITERAL = re.compile(r"(?<![\w.])secrets\[\s*(['\"])([A-Za-z_][A-Za-z0-9_-]*)\1\s*\]")
_BRACKET_ANY = re.compile(r"(?<![\w.])secrets\[")
_WHOLE_CONTEXT = re.compile(r"(?<![\w.'\"])secrets(?![\w.\[\-'\"])")
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")


@dataclass
class Finding:
    level: str  # "error" | "warning"
    rule: str
    path: str
    line: int
    message: str

    def render(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.level}: [{self.rule}] {self.message}"


@dataclass
class Ref:
    name: str | None  # None = dynamic / whole-context
    line: int
    path: str
    job: str | None
    envs: "EnvInfo | None"
    kind: str = "named"  # named | dynamic | whole | inherit
    interface: frozenset = field(default_factory=frozenset)
    is_call_workflow: bool = False


@dataclass
class EnvInfo:
    static: str | None = None
    literals: frozenset = field(default_factory=frozenset)  # candidate names of a dynamic expression


# ── manifest ────────────────────────────────────────────────────────────────


def _key_lines(text: str) -> dict[str, int]:
    """Line numbers of each entry under ``secrets:`` (for path:line reporting)."""
    lines: dict[str, int] = {}
    try:
        root = yaml.compose(text)
    except yaml.YAMLError:
        return lines
    if isinstance(root, yaml.MappingNode):
        for key, value in root.value:
            if key.value == "secrets" and isinstance(value, yaml.MappingNode):
                for k, _ in value.value:
                    lines[k.value] = k.start_mark.line + 1
            elif key.value in TOP_KEYS:
                lines.setdefault(f"@{key.value}", key.start_mark.line + 1)
    return lines


def load_manifest(path: Path) -> tuple[dict | None, dict[str, int], list[Finding]]:
    rel = str(path)
    if not path.is_file():
        return None, {}, [Finding("error", "manifest-missing", rel, 0,
                                  "manifest not found; create it from templates/gha-secrets/gha-secrets.yaml")]
    text = path.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        return None, {}, [Finding("error", "manifest-yaml", rel, 0, f"invalid YAML: {exc}")]
    return data, _key_lines(text), []


def validate_manifest(data: object, rel: str, lines: dict[str, int]) -> list[Finding]:
    out: list[Finding] = []

    def err(rule: str, msg: str, line: int = 0) -> None:
        out.append(Finding("error", rule, rel, line, msg))

    if not isinstance(data, dict):
        return [Finding("error", "manifest-shape", rel, 0, "manifest must be a mapping")]
    for key in sorted(set(data) - TOP_KEYS):
        err("manifest-shape", f"unknown top-level key {key!r}", lines.get(f"@{key}", 0))
    if data.get("version") != 1:
        err("manifest-shape", "version must be 1", lines.get("@version", 0))
    repo = data.get("repo")
    if not isinstance(repo, str) or not REPO_RE.match(repo):
        err("manifest-shape", "repo must be 'owner/name'", lines.get("@repo", 0))
    if "contract_doc" in data and not isinstance(data["contract_doc"], str):
        err("manifest-shape", "contract_doc must be a string", lines.get("@contract_doc", 0))

    dop = data.get("doppler")
    repo_sync = None
    if not isinstance(dop, dict):
        err("manifest-shape", "doppler must be a mapping with workplace and repo_sync", lines.get("@doppler", 0))
    else:
        for key in sorted(set(dop) - {"workplace", "repo_sync"}):
            err("manifest-shape", f"unknown doppler key {key!r}", lines.get("@doppler", 0))
        if not isinstance(dop.get("workplace"), str) or not dop.get("workplace"):
            err("manifest-shape", "doppler.workplace must be a non-empty slug", lines.get("@doppler", 0))
        if "repo_sync" not in dop:
            err("manifest-shape", "doppler.repo_sync is required (null when the repo has no sync)",
                lines.get("@doppler", 0))
        repo_sync = dop.get("repo_sync")
        if repo_sync is not None:
            if (not isinstance(repo_sync, dict) or set(repo_sync) != {"project", "config"}
                    or not all(isinstance(v, str) and v for v in repo_sync.values())):
                err("manifest-shape", "doppler.repo_sync must be null or {project, config}",
                    lines.get("@doppler", 0))
                repo_sync = None

    secrets = data.get("secrets")
    if not isinstance(secrets, dict):
        err("manifest-shape", "secrets must be a mapping of NAME to entry", lines.get("@secrets", 0))
        return out
    has_repo_class = False
    for name, entry in secrets.items():
        ln = lines.get(str(name), 0)
        if not isinstance(name, str) or not NAME_RE.match(name):
            err("manifest-name", f"invalid secret name {name!r}", ln)
            continue
        if name in IGNORED_SECRETS:
            err("manifest-name", f"{name} is the built-in token and must not be declared", ln)
            continue
        if not isinstance(entry, dict):
            err("manifest-shape", f"{name}: entry must be a mapping", ln)
            continue
        for key in sorted(set(entry) - SECRET_KEYS):
            err("manifest-shape", f"{name}: unknown key {key!r}", ln)
        cls = entry.get("class")
        if cls not in CLASSES:
            err("manifest-class", f"{name}: class must be one of {', '.join(CLASSES)} (got {cls!r})", ln)
            continue
        source = entry.get("source")
        if not isinstance(source, str) or not source.strip():
            err("manifest-source", f"{name}: source is required", ln)
            source = ""
        purpose = entry.get("purpose")
        if purpose is not None and not isinstance(purpose, str):
            err("manifest-shape", f"{name}: purpose must be a string", ln)
        if cls != "environment" and "environments" in entry:
            err("manifest-shape", f"{name}: environments is only valid for class environment", ln)
        if cls == "repo":
            has_repo_class = True
            if not REFERENCE_RE.match(source):
                note = entry.get("note")
                if source == "literal" and isinstance(note, str) and note.strip():
                    pass  # documented exception: a literal, with a note saying why
                else:
                    err("repo-class-without-reference",
                        f"{name}: class repo needs a Doppler reference source like "
                        "'${project.config.KEY}' (or source 'literal' with a note)", ln)
        elif cls == "door-key":
            if source != "manual":
                err("manifest-source", f"{name}: door-key source must be 'manual'", ln)
        elif cls == "manual":
            if source != "manual":
                err("manifest-source", f"{name}: manual source must be 'manual'", ln)
            if not (isinstance(purpose, str) and purpose.strip()):
                err("manifest-purpose", f"{name}: class manual must state why it is not in Doppler (purpose)", ln)
        elif cls == "environment":
            envs = entry.get("environments")
            if (not isinstance(envs, list) or not envs or not all(isinstance(e, str) and e for e in envs)
                    or len(set(envs)) != len(envs)):
                err("manifest-environments",
                    f"{name}: class environment needs a non-empty list of unique GitHub Environment names", ln)
    if has_repo_class and repo_sync is None and isinstance(dop, dict):
        err("manifest-shape", "repo-class secrets exist but doppler.repo_sync is null", lines.get("@doppler", 0))
    return out


# ── workflow scanning ───────────────────────────────────────────────────────


def _mask_literals(expr: str) -> str:
    return _STRING_LITERAL.sub(lambda m: "'" + "_" * (len(m.group(0)) - 2) + "'", expr)


def _scalar_line(node: yaml.ScalarNode, offset: int) -> int:
    base = node.start_mark.line + 1
    if node.style in ("|", ">"):
        base += 1
    return base + offset


def _scan_scalar(node: yaml.ScalarNode, key: str | None):
    """Yield (name|None, kind, line) for each secrets reference in a scalar value."""
    value = node.value
    spans: list[tuple[str, int]] = [(m.group(1), m.start(1)) for m in _EXPR_RE.finditer(value)]
    if not spans and key == "if":
        spans = [(value, 0)]
    for expr, start in spans:
        masked = _mask_literals(expr)
        found = set()
        for m in _DOT_REF.finditer(masked):
            found.add(m.start())
            yield m.group(1), "named", _scalar_line(node, value.count("\n", 0, start + m.start()))
        for m in _BRACKET_LITERAL.finditer(expr):
            found.add(m.start())
            yield m.group(2), "named", _scalar_line(node, value.count("\n", 0, start + m.start()))
        for m in _BRACKET_ANY.finditer(masked):
            if m.start() not in found and not _BRACKET_LITERAL.match(expr, m.start()):
                yield None, "dynamic", _scalar_line(node, value.count("\n", 0, start + m.start()))
        for m in _WHOLE_CONTEXT.finditer(masked):
            yield None, "whole", _scalar_line(node, value.count("\n", 0, start + m.start()))


def _env_info(node: yaml.Node | None) -> EnvInfo | None:
    if node is None:
        return None
    if isinstance(node, yaml.MappingNode):
        node = next((v for k, v in node.value if k.value == "name"), None)
        if node is None:
            return None
    if not isinstance(node, yaml.ScalarNode):
        return EnvInfo(static=None)
    if "${{" in node.value:
        literals = set()
        for m in _EXPR_RE.finditer(node.value):
            literals.update(s[1:-1] for s in _STRING_LITERAL.findall(m.group(1)))
        return EnvInfo(static=None, literals=frozenset(literals))
    return EnvInfo(static=node.value)


def _mapping_get(node: yaml.Node, key: str) -> yaml.Node | None:
    if isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == key:
                return v
    return None


def _interface_secrets(root: yaml.Node) -> frozenset:
    on = _mapping_get(root, "on") or _mapping_get(root, "true")
    call = _mapping_get(on, "workflow_call") if on is not None else None
    secrets = _mapping_get(call, "secrets") if call is not None else None
    if isinstance(secrets, yaml.MappingNode):
        return frozenset(k.value for k, _ in secrets.value)
    return frozenset()


def scan_file(path: Path, rel: str) -> tuple[list[Ref], list[Finding]]:
    try:
        root = yaml.compose(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as exc:
        return [], [Finding("error", "workflow-yaml", rel, 0, f"cannot parse workflow YAML: {exc}")]
    if not isinstance(root, yaml.MappingNode):
        return [], []
    interface = _interface_secrets(root)
    is_call = bool(interface) or _mapping_get(_mapping_get(root, "on") or root, "workflow_call") is not None
    refs: list[Ref] = []

    def walk(node: yaml.Node, key: str | None, job: str | None, envs: EnvInfo | None) -> None:
        if isinstance(node, yaml.ScalarNode):
            for name, kind, line in _scan_scalar(node, key):
                refs.append(Ref(name, line, rel, job, envs, kind, interface, is_call))
        elif isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                walk(v, k.value if isinstance(k, yaml.ScalarNode) else None, job, envs)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                walk(item, key, job, envs)

    for k, v in root.value:
        if k.value != "jobs" or not isinstance(v, yaml.MappingNode):
            walk(v, k.value, None, None)
            continue
        for jk, jv in v.value:
            job_id = jk.value
            envs = _env_info(_mapping_get(jv, "environment"))
            sec = _mapping_get(jv, "secrets")
            if isinstance(sec, yaml.ScalarNode) and sec.value == "inherit":
                refs.append(Ref(None, sec.start_mark.line + 1, rel, job_id, envs, "inherit", interface, is_call))
            walk(jv, None, job_id, envs)
    return refs, []


def workflow_files(root: Path) -> list[Path]:
    files: list[Path] = []
    wf = root / ".github" / "workflows"
    if wf.is_dir():
        files += [p for p in wf.rglob("*") if p.suffix in (".yml", ".yaml") and p.is_file()]
    act = root / ".github" / "actions"
    if act.is_dir():
        files += [p for p in act.rglob("*") if p.suffix in (".yml", ".yaml") and p.is_file()]
    return sorted(files)


def check_references(root: Path, manifest: dict) -> tuple[list[Finding], set[str]]:
    secrets = manifest.get("secrets") if isinstance(manifest.get("secrets"), dict) else {}
    findings: list[Finding] = []
    read: set[str] = set()
    for path in workflow_files(root):
        rel = path.relative_to(root).as_posix()
        refs, errs = scan_file(path, rel)
        findings += errs
        in_action = rel.startswith(".github/actions/")
        for ref in refs:
            if ref.kind == "inherit":
                findings.append(Finding(
                    "warning", "inherit-secrets", ref.path, ref.line,
                    f"job '{ref.job}' passes every secret with 'secrets: inherit'; list the secrets it needs "
                    "so the contract can verify them"))
                continue
            if ref.kind in ("dynamic", "whole"):
                findings.append(Finding(
                    "warning", "dynamic-secret-reference", ref.path, ref.line,
                    "secrets context used without a literal name; the contract cannot verify which secrets are read"))
                continue
            name = ref.name or ""
            if name in IGNORED_SECRETS:
                continue
            read.add(name)
            entry = secrets.get(name) if isinstance(secrets.get(name), dict) else None
            if entry is None:
                if name in ref.interface:
                    continue  # reusable-workflow interface name; the caller's own read is checked there
                findings.append(Finding("error", "undeclared-secret", ref.path, ref.line,
                                        f"secrets.{name} is read but not declared in config/gha-secrets.yaml"))
                continue
            if entry.get("class") != "environment":
                continue
            allowed = set(entry.get("environments") or [])
            findings += _check_environment(ref, name, allowed, in_action)
    return findings, read


def _check_environment(ref: Ref, name: str, allowed: set, in_action: bool) -> list[Finding]:
    where = f"job '{ref.job}'" if ref.job else "this file"
    listed = ", ".join(sorted(allowed)) or "none"
    if ref.job is None or in_action:
        return [Finding("warning", "environment-unverifiable", ref.path, ref.line,
                        f"environment-class secrets.{name} is read outside a job; the caller's environment "
                        f"cannot be verified (allowed: {listed})")]
    env = ref.envs
    if env is None:
        if ref.is_call_workflow and name in ref.interface:
            return []  # passed in by callers; each caller's read of it is checked in its own workflow
        return [Finding("error", "environment-secret-without-environment", ref.path, ref.line,
                        f"environment-class secrets.{name} is read by {where} which sets no environment: "
                        f"(allowed: {listed}); repo scope must never hold it")]
    if env.static is not None:
        if env.static in allowed:
            return []
        return [Finding("error", "environment-secret-wrong-environment", ref.path, ref.line,
                        f"environment-class secrets.{name} is read by {where} in environment "
                        f"'{env.static}', allowed: {listed}")]
    if env.literals:
        if env.literals & allowed:
            return []
        return [Finding("error", "environment-secret-wrong-environment", ref.path, ref.line,
                        f"environment-class secrets.{name} is read by {where} whose environment expression "
                        f"names {', '.join(sorted(env.literals))}; allowed: {listed}")]
    return [Finding("warning", "environment-unverifiable", ref.path, ref.line,
                    f"{where} computes its environment dynamically; cannot verify access to "
                    f"environment-class secrets.{name} (allowed: {listed})")]


def offline_check(root: Path, manifest_rel: str = guard.MANIFEST_REL) -> tuple[list[Finding], dict | None]:
    path = root / manifest_rel
    data, lines, findings = load_manifest(path)
    if data is None:
        return findings, None
    findings += validate_manifest(data, manifest_rel, lines)
    if isinstance(data, dict) and isinstance(data.get("secrets"), dict):
        refs, read = check_references(root, data)
        findings += refs
        for name, entry in data["secrets"].items():
            if name not in read and isinstance(entry, dict) and entry.get("class") in ("repo", "environment"):
                findings.append(Finding("warning", "declared-unused", manifest_rel, lines.get(str(name), 0),
                                        f"{name} is declared but no workflow reads it"))
    return findings, data if isinstance(data, dict) else None


# ── online (Doppler) ────────────────────────────────────────────────────────


class DopplerError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class DopplerClient:
    """Read-only Doppler API client. Never logs a response body or a token."""

    def __init__(self, token: str, base: str = DOPPLER_API) -> None:
        parsed = urllib.parse.urlparse(base)
        local = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
        if base.rstrip("/") != DOPPLER_API and not local:
            raise ValueError("the Doppler token may only be sent to https://api.doppler.com (or loopback in tests)")
        self.base = base.rstrip("/")
        self._token = token

    def get(self, path: str, params: dict | None = None) -> dict:
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self._token, "Accept": "application/json",
            "User-Agent": "gha-secrets-contract-check"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 (host validated above)
                # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL base is fixed to DOPPLER_API (or loopback) in DopplerClient.__init__
                payload = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise DopplerError(exc.code, f"HTTP {exc.code} from {path}") from None
        except (OSError, ValueError) as exc:
            raise DopplerError(0, f"{path} unavailable: {type(exc).__name__}") from None
        if not isinstance(payload, dict):
            raise DopplerError(0, f"{path} returned an unexpected shape")
        return payload

    def names(self, project: str, config: str) -> set[str]:
        payload = self.get("/v3/configs/config/secrets/names", {"project": project, "config": config})
        names = payload.get("names")
        if isinstance(names, list):
            return {n for n in names if isinstance(n, str)}
        if isinstance(payload.get("secrets"), dict):
            return set(payload["secrets"])
        raise DopplerError(0, "secret names response had an unexpected shape")

    def computed_present(self, project: str, config: str) -> dict[str, bool]:
        """Presence only: values stay in this frame and are dropped immediately."""
        payload = self.get("/v3/configs/config/secrets", {"project": project, "config": config})
        secrets = payload.get("secrets")
        if not isinstance(secrets, dict):
            raise DopplerError(0, "secrets response had an unexpected shape")
        result = {}
        for name, item in secrets.items():
            computed = item.get("computed") if isinstance(item, dict) else None
            result[name] = computed is not None and computed != ""
        del payload, secrets
        return result

    def integrations(self) -> list[dict]:
        # Syncs are listed here, in each integration's `syncs` array. The per-integration
        # endpoint (GET /v3/integrations/integration) and any /syncs list path return
        # nothing useful; do not conclude from them that syncs cannot be listed.
        payload = self.get("/v3/integrations")
        items = payload.get("integrations")
        if not isinstance(items, list):
            raise DopplerError(0, "integrations response had an unexpected shape")
        return [i for i in items if isinstance(i, dict)]


_REPO_KEYS = ("repo", "repository", "repo_name", "repository_name", "full_name", "name")
_ENV_KEYS = ("environment", "environment_name", "env", "env_name")


def _strings(mapping: object, keys: tuple[str, ...]) -> list[str]:
    if not isinstance(mapping, dict):
        return []
    return [str(mapping[k]) for k in keys if isinstance(mapping.get(k), (str, int)) and str(mapping[k]).strip()]


def classify_syncs(integrations: list[dict], repo: str) -> tuple[list[dict], int]:
    """Return (repo-level syncs attributed to ``repo``, count of GitHub syncs that cannot be attributed).

    Field names are read tolerantly because Doppler does not document the sync ``data`` shape for every
    integration; a sync that exposes no repository identity is counted as unattributable, never guessed.
    """
    owner, name = repo.split("/", 1)
    owner_l, name_l, full_l = owner.lower(), name.lower(), repo.lower()
    matched: list[dict] = []
    unattributed = 0
    for integ in integrations:
        if "github" not in str(integ.get("type", integ.get("kind", ""))).lower():
            continue
        for sync in integ.get("syncs") or []:
            if not isinstance(sync, dict):
                continue
            data = sync.get("data") if isinstance(sync.get("data"), dict) else {}
            ident = {s.lower() for s in _strings(data, _REPO_KEYS) + _strings(sync, _REPO_KEYS)}
            owners = {s.lower() for s in _strings(data, ("owner", "org", "organization"))}
            integ_data = integ.get("data") if isinstance(integ.get("data"), dict) else {}
            owners |= {s.lower() for s in _strings(integ_data, ("owner", "org", "organization", "login"))}
            if not ident:
                unattributed += 1
                continue
            hit = full_l in ident or (name_l in ident and (not owners or owner_l in owners))
            if not hit:
                continue
            if _strings(data, _ENV_KEYS) or _strings(sync, _ENV_KEYS):
                continue  # an environment-level sync is governed by the environment rules, not repo scope
            matched.append(sync)
    return matched, unattributed


def online_check(manifest: dict, client: DopplerClient, *, resolve: bool) -> list[Finding]:
    rel = guard.MANIFEST_REL
    out: list[Finding] = []
    secrets = manifest.get("secrets") or {}
    repo_class = {n: e for n, e in secrets.items() if isinstance(e, dict) and e.get("class") == "repo"}
    sync = (manifest.get("doppler") or {}).get("repo_sync")
    cache: dict[tuple[str, str], set[str] | None] = {}

    def names_of(project: str, config: str) -> set[str] | None:
        key = (project, config)
        if key not in cache:
            try:
                cache[key] = client.names(project, config)
            except DopplerError as exc:
                level = "warning" if exc.status in (401, 403) else "error"
                out.append(Finding(level, "doppler-unreadable", rel, 0,
                                   f"cannot read key names of {project}/{config}: {exc}"))
                cache[key] = None
        return cache[key]

    if sync:
        broker = names_of(sync["project"], sync["config"])
        if broker is not None:
            expected = set(repo_class)
            actual = broker - DOPPLER_INJECTED
            for name in sorted(actual - expected):
                out.append(Finding("error", "broker-extra-key", rel, 0,
                                   f"{sync['project']}/{sync['config']} holds {name}, which is not a repo-class "
                                   "secret in the manifest; the sync would push it to repo scope"))
            for name in sorted(expected - actual):
                out.append(Finding("error", "broker-missing-key", rel, 0,
                                   f"{sync['project']}/{sync['config']} lacks repo-class secret {name}"))
        if resolve:
            try:
                present = client.computed_present(sync["project"], sync["config"])
            except DopplerError as exc:
                out.append(Finding("warning", "doppler-unreadable", rel, 0, f"cannot resolve broker values: {exc}"))
            else:
                for name in sorted(repo_class):
                    if name in present and not present[name]:
                        out.append(Finding("error", "reference-unresolved", rel, 0,
                                           f"{name} has no computed value in {sync['project']}/{sync['config']}"))
    for name, entry in sorted(repo_class.items()):
        m = REFERENCE_RE.match(str(entry.get("source", "")))
        if not m:
            continue
        project, config, key = m.groups()
        target = names_of(project, config)
        if target is not None and key not in target:
            out.append(Finding("error", "reference-missing", rel, 0,
                               f"{name}: reference target {project}.{config}.{key} does not exist"))

    repo = manifest.get("repo")
    if isinstance(repo, str) and REPO_RE.match(repo):
        try:
            integrations = client.integrations()
        except DopplerError as exc:
            out.append(Finding("warning" if exc.status in (401, 403) else "error", "doppler-unreadable", rel, 0,
                               f"cannot list integrations: {exc}"))
        else:
            matched, unattributed = classify_syncs(integrations, repo)
            if sync is None:
                if matched:
                    out.append(Finding("error", "repo-sync-unexpected", rel, 0,
                                       f"{len(matched)} repo-level Actions sync(s) target {repo} but the manifest "
                                       "declares repo_sync: null"))
            elif len(matched) > 1:
                out.append(Finding("error", "repo-sync-count", rel, 0,
                                   f"{len(matched)} repo-level Actions syncs target {repo}; the contract allows exactly one"))
            elif len(matched) == 1:
                got = (matched[0].get("project"), matched[0].get("config"))
                if got != (sync["project"], sync["config"]):
                    out.append(Finding("error", "repo-sync-source", rel, 0,
                                       f"the repo-level sync for {repo} reads {got[0]}/{got[1]}, "
                                       f"not the declared {sync['project']}/{sync['config']}"))
            elif unattributed:
                out.append(Finding("warning", "repo-sync-unverifiable", rel, 0,
                                   f"no sync could be attributed to {repo}, but {unattributed} GitHub sync(s) expose "
                                   "no repository identity; confirm in the Doppler dashboard"))
            else:
                out.append(Finding("error", "repo-sync-missing", rel, 0,
                                   f"no repo-level Actions sync found for {repo}; expected "
                                   f"{sync['project']}/{sync['config']}"))
    return out


# ── ack / override ──────────────────────────────────────────────────────────


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_ack(ack_root: Path, repo: str, manifest_path: Path) -> Path:
    path = ack_root / guard.ACK_REL
    body = {"repo": repo, "manifest_sha256": guard.sha256_file(manifest_path),
            "at": _dt.datetime.now(_dt.timezone.utc).isoformat()}
    _atomic_write(path, json.dumps(body, indent=2) + "\n")
    return path


def write_override(ack_root: Path, repo: str, reason: str) -> Path:
    path = ack_root / guard.BYPASS_LOG_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": _dt.datetime.now(_dt.timezone.utc).isoformat(), "scope": guard.OVERRIDE_SCOPE,
           "user": "agent", "repo": repo, "reason": reason.strip(),
           "head": guard._git(["rev-parse", "HEAD"], ack_root)}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return path


# ── CLI ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo-root", type=Path, default=None, help="checkout to check (default: git root of cwd)")
    ap.add_argument("--manifest", default=guard.MANIFEST_REL, help="manifest path relative to --repo-root")
    ap.add_argument("--strict", action="store_true", help="treat warnings as violations")
    ap.add_argument("--json", action="store_true", help="machine-readable findings")
    ap.add_argument("--doppler", action="store_true", help="also run the online, names-only Doppler checks")
    ap.add_argument("--doppler-resolve", action="store_true",
                    help="with --doppler: check computed values exist (read in memory, never printed)")
    ap.add_argument("--require-online", action="store_true", help="fail instead of skipping when DOPPLER_TOKEN is unset")
    ap.add_argument("--doppler-api-url", default=DOPPLER_API, help=argparse.SUPPRESS)
    ap.add_argument("--ack", metavar="OWNER/REPO", help="after a passing run, write the change-time guard ack")
    ap.add_argument("--override", metavar="OWNER/REPO", help="record an owner-authorised override for the guard")
    ap.add_argument("--reason", help="why the override is authorised (required with --override)")
    args = ap.parse_args(argv)

    cwd_root = guard.repo_root(Path.cwd())
    root = (args.repo_root or cwd_root).resolve()

    if args.override:
        if not args.reason or len(args.reason.strip()) < 10:
            print("--override requires --reason with the owner's authorisation (at least 10 characters)", file=sys.stderr)
            return 2
        if not REPO_RE.match(args.override):
            print("--override takes OWNER/REPO", file=sys.stderr)
            return 2
        path = write_override(cwd_root, args.override, args.reason)
        print(f"override recorded for {args.override} in {path} (valid {guard.ttl()}; each use is logged)")
        return 0

    findings, manifest = offline_check(root, args.manifest)
    skipped_online = False
    if args.doppler and manifest is not None:
        token = os.environ.get("DOPPLER_TOKEN", "")
        if not token:
            skipped_online = True
            print("SKIP online checks: DOPPLER_TOKEN is not set (names-only token from the environment required).",
                  file=sys.stderr)
            if args.require_online:
                findings.append(Finding("error", "online-skipped", args.manifest, 0,
                                        "--require-online set but DOPPLER_TOKEN is not set"))
        else:
            try:
                client = DopplerClient(token, args.doppler_api_url)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            findings += online_check(manifest, client, resolve=args.doppler_resolve)

    errors = [f for f in findings if f.level == "error"]
    warnings = [f for f in findings if f.level == "warning"]
    failed = bool(errors) or (args.strict and bool(warnings))
    if args.json:
        print(json.dumps({"ok": not failed, "skipped_online": skipped_online,
                          "findings": [f.__dict__ for f in findings]}, indent=2))
    else:
        for f in findings:
            print(f.render())
        print(f"gha-secrets contract: {len(errors)} violation(s), {len(warnings)} warning(s)"
              f"{' (online skipped)' if skipped_online else ''}")

    if args.ack:
        if failed:
            print("not writing the ack: the contract check did not pass", file=sys.stderr)
            return 1
        declared = str((manifest or {}).get("repo", ""))
        if declared.lower() != args.ack.lower():
            print(f"not writing the ack: manifest repo is {declared!r}, not {args.ack!r}", file=sys.stderr)
            return 1
        path = write_ack(cwd_root, declared, root / args.manifest)
        print(f"ack written for {declared} at {path} (valid {guard.ttl()})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
