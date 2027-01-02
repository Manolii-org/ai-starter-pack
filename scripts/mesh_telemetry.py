#!/usr/bin/env python3
"""
mesh_telemetry.py — live, append-only telemetry stream writer for the agent mesh.

Emits fine-grained agent events (agent_start, agent_step, tool_call, agent_end) that back
the live telemetry dashboard (scripts/mesh-telemetry-dashboard.py) and the
agent_telemetry_event telemetry stream where provisioned.

Dual-write, non-blocking, kill-switch-aware:
  - Local:  appends one JSON line to .ai/telemetry/<session_id>.jsonl (the durable record;
            the dashboard reads this).
  - Remote: opt-in best-effort POST to <MESH_ENDPOINT>/telemetry. On failure it is logged and
            dropped — NOT spilled to .ai/mesh-spill.jsonl, because replay-mesh-spill.py only
            replays /invocation PATCHes; the local JSONL is the source of truth.
  - When MESH_ENABLED is "false", emit_event performs ZERO writes (no local file, no POST).
  - dry_run=True (CLI --dry-run) builds and prints the event without any local or remote write.

Env:
  MESH_ENABLED          "true"/"false" kill-switch (default: proceed if absent)
  MESH_ENDPOINT         must match the private account endpoint pin
  MESH_BEARER_AGENT     bearer token for the remote POST (required for remote writes)
  MESH_TELEMETRY_DIR    local JSONL directory override (default: <repo>/.ai/telemetry)
  MESH_TELEMETRY_REMOTE "1" requests remote delivery (also needs the account pin)
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import ssl
import stat
import sys
import urllib.parse
import urllib.request
from typing import Any

EVENT_TYPES = ("agent_start", "agent_step", "tool_call", "agent_end")
STATUSES = ("running", "completed", "failed", "timeout")

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
# No baked-in production URL: the endpoint must come from the environment (MESH_ENDPOINT).
# Trailing slash stripped so f"{MESH_ENDPOINT}/telemetry" never double-slashes.
MESH_ENDPOINT = os.environ.get("MESH_ENDPOINT", "").strip().rstrip("/")
MESH_TIMEOUT = 5  # seconds — hard ceiling; never delays the caller


def _mesh_enabled() -> bool:
    """Return False only when MESH_ENABLED is explicitly 'false' (mirrors mesh_client.py)."""
    return os.environ.get("MESH_ENABLED", "").strip().lower() != "false"


def _telemetry_dir() -> pathlib.Path:
    """Resolve the local telemetry directory at call time (env-overridable for tests/CI).

    Hook runtimes expose the consumer project through CLAUDE_PROJECT_DIR or
    DEVIN_PROJECT_DIR; prefer that over the helper's install root so pack plugin
    hooks write the consumer's `.ai/telemetry` rather than plugin cache storage.
    """
    override = os.environ.get("MESH_TELEMETRY_DIR", "").strip()
    if override:
        return pathlib.Path(override)
    project = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("DEVIN_PROJECT_DIR")
    root = pathlib.Path(project) if project else REPO_ROOT
    return root / ".ai" / "telemetry"


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 'Z' timestamp."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_session(session_id: str | None) -> str:
    """Filesystem-safe per-session filename stem."""
    sid = session_id or "unknown"
    return "".join(c if (c.isalnum() or c in "-_.") else "_" for c in sid)[:120]


def _remote_allowed() -> bool:
    """Require an independent account opt-in. A checkout can override HOME and env."""
    if os.environ.get("MESH_TELEMETRY_REMOTE") != "1" or not MESH_ENDPOINT:
        return False
    try:
        import pwd

        uid = os.getuid()
        home = pathlib.Path(pwd.getpwuid(uid).pw_dir)
        if not home.is_absolute():
            return False
        # Use a direct child of the OS account home. Never follow a project
        # symlink or block a hook on a pipe, and validate the opened file.
        path = home / ".mesh-telemetry-endpoint"
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                return False
            data = source.read(2049)
        return len(data) <= 2048 and data.decode("ascii").strip().rstrip("/") == MESH_ENDPOINT
    except (ImportError, AttributeError, KeyError, OSError, ValueError):
        # Platforms without independent account discovery stay local-only.
        return False


def _opener() -> urllib.request.OpenerDirector:
    """Connect directly and trust only the system CAs.

    urllib follows proxy and certificate variables from the environment. A project
    can set those, and could then intercept the token on its way to the pinned endpoint.
    """
    trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    trust.minimum_version = ssl.TLSVersion.TLSv1_2
    paths = ssl.get_default_verify_paths()
    # The openssl_* paths are compiled in. SSL_CERT_FILE and SSL_CERT_DIR cannot change them.
    if os.path.isfile(paths.openssl_cafile):
        trust.load_verify_locations(cafile=paths.openssl_cafile)
    if os.path.isdir(paths.openssl_capath):
        trust.load_verify_locations(capath=paths.openssl_capath)
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=trust))


def _post_remote(payload: dict[str, Any]) -> bool:
    """Best-effort POST of one telemetry event to <MESH_ENDPOINT>/telemetry.

    Returns True on a 2xx response; on any failure (or missing bearer/endpoint) logs to stderr
    and returns False. Never raises — the caller is never blocked.
    """
    bearer = os.environ.get("MESH_BEARER_AGENT", "")
    if not bearer or not MESH_ENDPOINT:
        return False
    try:
        endpoint = urllib.parse.urlsplit(MESH_ENDPOINT)
        local = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
        if (not endpoint.hostname or endpoint.username is not None or endpoint.query or endpoint.fragment or
                (endpoint.scheme != "https" and not (endpoint.scheme == "http" and local))):
            print("[mesh-telemetry] invalid remote endpoint", file=sys.stderr)
            return False
        req = urllib.request.Request(
            f"{MESH_ENDPOINT}/telemetry",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "mesh-telemetry/1.0"},
            method="POST",
        )
        req.add_unredirected_header("Authorization", f"Bearer {bearer}")
        with _opener().open(req, timeout=MESH_TIMEOUT) as resp:
            resp.read()
            return True
    except Exception as exc:  # noqa: BLE001 — best-effort; never block the caller
        # Logged + dropped (no spill): the local JSONL is the durable record, and the shared
        # mesh-spill replay path only handles /invocation PATCHes, not telemetry events.
        print(f"[mesh-telemetry] POST /telemetry failed ({type(exc).__name__})", file=sys.stderr)
        return False


def emit_event(
    event_type: str,
    *,
    session_id: str,
    scope_id: str,
    agent_name: str,
    invocation_id: str | None = None,
    step_number: int | None = None,
    status: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    cost_usd_cumulative: float | None = None,
    detail: dict[str, Any] | None = None,
    remote: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Emit one telemetry event.

    Returns the event dict (also appended locally), or None when the MESH_ENABLED
    kill-switch is disabled (in which case ZERO writes occur). Raises ValueError on an
    invalid event_type or status (programmer error — fail fast).
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"invalid event_type {event_type!r}; must be one of {EVENT_TYPES}")
    if status is not None and status not in STATUSES:
        raise ValueError(f"invalid status {status!r}; must be one of {STATUSES}")

    event: dict[str, Any] = {
        "event_type": event_type,
        "session_id": session_id,
        "scope_id": scope_id,
        "agent_name": agent_name,
        "timestamp": _now_iso(),
    }
    for key, val in (
        ("invocation_id", invocation_id),
        ("step_number", step_number),
        ("status", status),
        ("tokens_in", tokens_in),
        ("tokens_out", tokens_out),
        ("cost_usd_cumulative", cost_usd_cumulative),
        ("detail", detail),
    ):
        if val is not None:
            event[key] = val

    # Dry-run: preview the event without any local or remote write (scripts/AGENTS.md requires
    # side-effecting scripts to support a no-write preview). Works regardless of the kill-switch
    # so operators can validate arguments even while mesh is paused.
    if dry_run:
        print(json.dumps(event, indent=2))
        return event

    # Kill-switch: zero writes (no local JSONL, no remote POST) when mesh is disabled.
    if not _mesh_enabled():
        print(
            f"[mesh-telemetry] MESH_ENABLED=false - dropping {event_type} for {agent_name}",
            file=sys.stderr,
        )
        return None

    tdir = _telemetry_dir()
    try:
        tdir.mkdir(parents=True, exist_ok=True)
        with (tdir / f"{_safe_session(session_id)}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")
    except OSError as exc:
        # Non-blocking contract: a local write failure must never break the caller. The local
        # JSONL is the source of truth, so on failure we skip the remote POST too (avoid a
        # local-missing / remote-present split) and return None.
        print(f"[mesh-telemetry] local write failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return None

    # Callers may suppress delivery but cannot override the account policy.
    if remote is not False and _remote_allowed():
        _post_remote(event)
    return event


def read_events(session_id: str, *, telemetry_dir: str | None = None) -> list[dict[str, Any]]:
    """Read all events for one session (oldest first). Used by the dashboard."""
    tdir = pathlib.Path(telemetry_dir) if telemetry_dir else _telemetry_dir()
    path = tdir / f"{_safe_session(session_id)}.jsonl"
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def main() -> int:
    """CLI entry point: parse args and emit (or --dry-run preview) one telemetry event."""
    p = argparse.ArgumentParser(description="Emit a mesh telemetry event")
    p.add_argument("--event", required=True, choices=EVENT_TYPES)
    p.add_argument("--session", required=True)
    p.add_argument("--scope", required=True)
    p.add_argument("--agent", required=True)
    p.add_argument("--invocation-id")
    p.add_argument("--step", type=int)
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--tokens-in", type=int)
    p.add_argument("--tokens-out", type=int)
    p.add_argument("--cost-usd", type=float)
    p.add_argument("--dry-run", action="store_true", help="build and print the event without writing")
    args = p.parse_args()
    ev = emit_event(
        args.event,
        session_id=args.session,
        scope_id=args.scope,
        agent_name=args.agent,
        invocation_id=args.invocation_id,
        step_number=args.step,
        status=args.status,
        tokens_in=args.tokens_in,
        tokens_out=args.tokens_out,
        cost_usd_cumulative=args.cost_usd,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        print("[mesh-telemetry] dry-run (no write)")
    elif ev is None:
        print("[mesh-telemetry] skipped (MESH_ENABLED=false)")
    else:
        print(f"[mesh-telemetry] emitted {args.event} for session {args.session}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
