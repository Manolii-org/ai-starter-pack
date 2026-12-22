#!/usr/bin/env python3
"""Change-time guard for the GitHub Actions secrets contract (docs/gha-secrets-contract.md).

A PreToolUse guard, kept separate from ``pre-tool-use.py`` so the contract can
be adopted, tuned or removed without touching the model-routing and path
guards. ``pre-tool-use.py`` imports :func:`evaluate`; the module can also be run
directly as a hook (``python3 scripts/gha_secrets_guard.py < payload.json``).

It recognises writes to the two stores the contract governs:

* Doppler syncs and secrets: the Doppler MCP tools (``syncs_create|delete|update``,
  ``secrets_update|delete``), the REST endpoints ``api.doppler.com/v3/configs/config/syncs``
  and ``/v3/configs/config/secrets`` (write methods) and ``doppler secrets set|delete|upload``.
* GitHub Actions secrets: ``gh secret set|delete|remove`` and ``gh api`` / ``curl``
  writes to ``.../actions/secrets/...`` or ``.../environments/<env>/secrets/...``.

A write is allowed when the target repository has a fresh, hash-bound ack written
by ``check_gha_secret_contract.py --ack <owner/repo>`` after a passing run, or an
override recorded in ``.ai/bypass-log.jsonl`` by ``--override``. Command-shape
inspection is a tripwire, not a security boundary: it cannot see interpreter
writes or variable-built URLs. Standard library only.

Environment:
  GHA_SECRETS_GUARD_MODE            block (default) | warn (message on stderr, never blocks)
  GHA_SECRETS_GUARD_REQUIRE_MANIFEST 1 = also block in a repo with no config/gha-secrets.yaml
                                     (default: warn only, so unadopted repos are not wedged)
  GHA_CONTRACT_ACK_TTL_HOURS        ack / override freshness window (default 8)
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

MANIFEST_REL = "config/gha-secrets.yaml"
ACK_REL = ".ai/sessions/gha-contract-ack.json"
BYPASS_LOG_REL = ".ai/bypass-log.jsonl"
OVERRIDE_SCOPE = "gha-secrets-contract/override"
BYPASS_USE_SCOPE = "pretool/gha-secrets-contract-bypass"
DEFAULT_TTL_HOURS = 8.0
CLOCK_SKEW = _dt.timedelta(minutes=5)
DOC_PATH = "docs/gha-secrets-contract.md"
CHECKER = "scripts/check_gha_secret_contract.py"

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# MCP tool names. Servers can be namespaced by an opaque id
# (mcp__<uuid>__syncs_create), so the server segment is not matched.
_MCP_WRITE = re.compile(r"^mcp__.+?__(?:syncs_(?:create|delete|update)|secrets_(?:update|delete))$")

_GH_SECRET_PATH = re.compile(
    r"(?:^|/)(?:repos/(?P<owner>[^/?#]+)/(?P<repo>[^/?#]+)|repositories/\d+|orgs/[^/?#]+|organizations/[^/?#]+)"
    r"/(?:actions/secrets|environments/[^/?#]+/secrets)(?:[/?#]|$)"
)
_DOPPLER_SYNCS = re.compile(r"api\.doppler\.com/v3/configs/config/syncs(?:[/?#]|$)")
_DOPPLER_SECRETS = re.compile(r"api\.doppler\.com/v3/configs/config/secrets/?(?:[?#]|$)")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPERS = {"sudo", "env", "time", "nohup", "command", "exec", "nice", "builtin"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_OPERATORS = {";", "&&", "||", "|", "&", "|&", "(", ")", "\n"}


class Op:
    """One recognised write. ``repo`` is the explicit target (owner/repo) or None."""

    def __init__(self, kind: str, repo: str | None = None, detail: str = "") -> None:
        self.kind = kind
        self.repo = repo
        self.detail = detail

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Op({self.kind!r}, {self.repo!r}, {self.detail!r})"


# ── command classification ──────────────────────────────────────────────────


def _segments(command: str) -> list[list[str]]:
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    segments: list[list[str]] = [[]]
    for token in lex:
        if token in _OPERATORS or (token and set(token) <= set(";&|()")):
            segments.append([])
        else:
            segments[-1].append(token)
    return [s for s in segments if s]


def _strip_prefix(tokens: list[str]) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _ENV_ASSIGN.match(tok) or os.path.basename(tok) in _WRAPPERS:
            i += 1
            continue
        break
    return tokens[i:]


def _method(tokens: list[str], *, curl: bool) -> str | None:
    """Explicit HTTP method from ``-X``/``--request``/``--method`` forms, else None."""
    for i, tok in enumerate(tokens):
        if tok in ("-X", "--request", "--method") and i + 1 < len(tokens):
            return tokens[i + 1].upper()
        if tok.startswith(("--request=", "--method=")):
            return tok.split("=", 1)[1].upper()
        if tok.startswith("-X") and len(tok) > 2:
            return tok[2:].upper()
    return None


_BODY_FLAGS = {"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form",
               "--json", "-T", "--upload-file", "-f", "--field", "--raw-field", "--input"}


def _implicit_write(tokens: list[str]) -> bool:
    return any(t in _BODY_FLAGS or t.startswith(("--data=", "--form=", "--json=", "--field=", "--raw-field=",
                                                 "--input=")) for t in tokens)


def _classify_segment(tokens: list[str]) -> list[Op]:
    tokens = _strip_prefix(tokens)
    if not tokens:
        return []
    prog = os.path.basename(tokens[0])
    rest = tokens[1:]
    ops: list[Op] = []

    if prog in _SHELLS:
        for i, tok in enumerate(rest):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok and i + 1 < len(rest):
                return classify_bash(rest[i + 1])
        return []
    if prog == "eval":
        return classify_bash(" ".join(rest))

    if prog == "gh" and rest[:1] == ["secret"] and len(rest) > 1 and rest[1] in ("set", "delete", "remove"):
        repo = None
        for i, tok in enumerate(rest):
            if tok in ("-R", "--repo") and i + 1 < len(rest):
                repo = rest[i + 1]
            elif tok.startswith("--repo="):
                repo = tok.split("=", 1)[1]
        ops.append(Op("github-actions-secret-write", repo if repo and "/" in repo else None, f"gh secret {rest[1]}"))
        return ops

    if prog in ("gh", "curl", "wget", "http", "https"):
        if prog == "gh" and rest[:1] != ["api"]:
            return []
        method = _method(rest, curl=prog != "gh")
        if method is None and prog in ("http", "https") and rest and rest[0].upper() in WRITE_METHODS:
            method = rest[0].upper()
        if method is None and _implicit_write(rest):
            method = "POST"
        if method not in WRITE_METHODS:
            return []
        for tok in rest:
            m = _GH_SECRET_PATH.search(tok)
            if m:
                repo = f"{m.group('owner')}/{m.group('repo')}" if m.group("owner") else None
                ops.append(Op("github-actions-secret-write", repo, f"{prog} {method} actions secrets"))
            if _DOPPLER_SYNCS.search(tok):
                ops.append(Op("doppler-sync-write", None, f"{prog} {method} doppler syncs"))
            if _DOPPLER_SECRETS.search(tok):
                ops.append(Op("doppler-secret-write", None, f"{prog} {method} doppler secrets"))
        return ops

    if prog == "doppler" and "secrets" in rest:
        after = rest[rest.index("secrets") + 1:]
        if after and after[0] in ("set", "delete", "upload"):
            ops.append(Op("doppler-secret-write", None, f"doppler secrets {after[0]}"))
    return ops


def classify_bash(command: str) -> list[Op]:
    """Return the contract-governed writes a shell command would perform."""
    if not command or not isinstance(command, str):
        return []
    try:
        segments = _segments(command)
    except ValueError:
        # Unbalanced quoting: fall back to a whitespace split so a malformed
        # command cannot hide a write from the tripwire.
        segments = [command.split()]
    ops: list[Op] = []
    for seg in segments:
        ops.extend(_classify_segment(seg))
    return ops


def classify_tool(tool_name: str, tool_input: dict | None) -> list[Op]:
    if tool_name == "Bash":
        return classify_bash(str((tool_input or {}).get("command", "")))
    if _MCP_WRITE.match(tool_name or ""):
        kind = "doppler-sync-write" if "__syncs_" in tool_name else "doppler-secret-write"
        return [Op(kind, None, tool_name.rsplit("__", 1)[-1])]
    return []


# ── ack / override state ────────────────────────────────────────────────────


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ttl() -> _dt.timedelta:
    try:
        hours = float(os.environ.get("GHA_CONTRACT_ACK_TTL_HOURS", DEFAULT_TTL_HOURS))
    except ValueError:
        hours = DEFAULT_TTL_HOURS
    return _dt.timedelta(hours=hours if hours > 0 else DEFAULT_TTL_HOURS)


def _parse_ts(value: object) -> _dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_dt.timezone.utc)


def _fresh(ts: _dt.datetime | None, now: _dt.datetime) -> bool:
    return ts is not None and now - ttl() <= ts <= now + CLOCK_SKEW


def ack_valid(root: Path, target: str, cwd_repo: str | None, now: _dt.datetime) -> bool:
    """A fresh ack for ``target``; hash-bound to the manifest when it is this checkout's repo."""
    try:
        ack = json.loads((root / ACK_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(ack, dict) or str(ack.get("repo", "")).lower() != target.lower():
        return False
    if not _fresh(_parse_ts(ack.get("at")), now):
        return False
    manifest = root / MANIFEST_REL
    if (cwd_repo is None or cwd_repo.lower() == target.lower()) and manifest.is_file():
        return ack.get("manifest_sha256") == sha256_file(manifest)
    return True  # another checkout's manifest cannot be re-hashed from here; TTL-bound only


def override_valid(root: Path, target: str, now: _dt.datetime) -> bool:
    try:
        lines = (root / BYPASS_LOG_REL).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in reversed(lines[-500:]):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("scope") != OVERRIDE_SCOPE:
            continue
        if not str(row.get("reason", "")).strip():
            continue
        if str(row.get("repo", target)).lower() not in (target.lower(), "*"):
            continue
        if _fresh(_parse_ts(row.get("ts")), now):
            return True
    return False


def _log_bypass_use(root: Path, ops: list[Op], target: str, now: _dt.datetime) -> None:
    try:
        path = root / BYPASS_LOG_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": now.isoformat(),
            "scope": BYPASS_USE_SCOPE,
            "user": "agent",
            "repo": target,
            "reason": "override-used:" + ",".join(sorted({op.kind for op in ops})),
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError as exc:
        print(f"[GHA-CONTRACT] could not write the bypass-use audit row: {exc}", file=sys.stderr)


# ── repo resolution ─────────────────────────────────────────────────────────


def _git(args: list[str], cwd: Path) -> str:
    try:
        out = subprocess.run(["git", *args], capture_output=True, text=True, timeout=3, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def repo_root(cwd: str | Path) -> Path:
    cwd = Path(cwd or ".")
    top = _git(["rev-parse", "--show-toplevel"], cwd if cwd.is_dir() else Path("."))
    return Path(top) if top else cwd


def origin_repo(root: Path) -> str | None:
    url = _git(["remote", "get-url", "origin"], root)
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def manifest_repo(root: Path) -> str | None:
    try:
        text = (root / MANIFEST_REL).read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"(?m)^repo:\s*['\"]?([\w.-]+/[\w.-]+)['\"]?\s*(?:#.*)?$", text)
    return m.group(1) if m else None


# ── decision ────────────────────────────────────────────────────────────────


def _message(ops: list[Op], target: str, root: Path, manifest_exists: bool) -> str:
    kinds = ", ".join(sorted({op.detail or op.kind for op in ops}))
    if manifest_exists:
        how = (
            f"Read {DOC_PATH} and config/gha-secrets.yaml, then run "
            f"`python3 {CHECKER} --ack {target}` (it re-checks the manifest and writes the ack this guard needs). "
        )
    else:
        how = (
            f"This repo has no {MANIFEST_REL}; create one from templates/gha-secrets/gha-secrets.yaml "
            f"(see {DOC_PATH}), then run `python3 {CHECKER} --ack {target}`. "
        )
    return (
        f"[GHA-CONTRACT] {kinds} would change Doppler or GitHub Actions secret delivery for {target}. "
        "Do not infer the design from the live state: the repo's secrets design doc and manifest are "
        "authoritative, and a doc that contradicts what you see is the design, not stale. " + how +
        f"If the owner has explicitly authorised this exact change against the contract, record it with "
        f"`python3 {CHECKER} --override {target} --reason \"<owner authorisation>\"` (audited in "
        f"{BYPASS_LOG_REL}), then retry."
    )


def evaluate(data: dict, *, now: _dt.datetime | None = None, env: dict | None = None) -> dict | None:
    """Return ``{"action": "block"|"warn", "reason": str}`` or None to allow."""
    env = os.environ if env is None else env
    tool_name = str(data.get("tool_name", ""))
    ops = classify_tool(tool_name, data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {})
    if not ops:
        return None
    now = now or _dt.datetime.now(_dt.timezone.utc)
    root = repo_root(data.get("cwd") or ".")
    cwd_repo = origin_repo(root) or manifest_repo(root)
    manifest_exists = (root / MANIFEST_REL).is_file()
    mode = str(env.get("GHA_SECRETS_GUARD_MODE", "block")).strip().lower()
    if mode not in ("block", "warn"):
        mode = "block"

    unresolved = False
    for op in ops:
        target = op.repo or cwd_repo
        if target is None:
            unresolved = True
            continue
        if ack_valid(root, target, cwd_repo, now):
            continue
        if override_valid(root, target, now):
            _log_bypass_use(root, [op], target, now)
            continue
        message = _message(ops, target, root, manifest_exists)
        if not manifest_exists and op.repo is None and env.get("GHA_SECRETS_GUARD_REQUIRE_MANIFEST") != "1":
            # Not adopted here: advise, never wedge an unadopted repo.
            return {"action": "warn", "reason": message}
        return {"action": "block" if mode == "block" else "warn", "reason": message}
    if unresolved:
        return {
            "action": "block" if mode == "block" else "warn",
            "reason": (
                "[GHA-CONTRACT] Could not determine which repository this secret change targets "
                f"(no git origin and no {MANIFEST_REL}). Run from the target repo's checkout. See {DOC_PATH}."
            ),
        }
    return None


def main() -> int:
    try:
        data = json.loads(sys.stdin.read())
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    decision = evaluate(data)
    if decision is None:
        return 0
    if decision["action"] == "block":
        print(json.dumps({"decision": "block", "reason": decision["reason"]}))
    else:
        print(decision["reason"], file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
