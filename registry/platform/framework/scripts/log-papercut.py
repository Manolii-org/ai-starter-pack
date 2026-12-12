#!/usr/bin/env python3
"""Capture a small, redacted agent-friction papercut locally and to the mesh.

This is an intentionally fail-open operator signal. It must never block the
agent's primary task, print bearer material, or require a particular MCP server.
"""

from __future__ import annotations

import argparse
import datetime
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCHEMA = "agent.papercut/v1"
MAX_SUMMARY = 500
MAX_CONTEXT = 240
LOCAL_SPILL = Path(".ai/papercuts.jsonl")

SECRET_PATTERNS = [
    re.compile(r"(?i)(bearer|token|api[_-]?key|secret|password|credential)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)\bbearer\s+[^\s,;]+"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
]


def clean_text(value: str, limit: int) -> str:
    text = " ".join((value or "").split())
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text[:limit]


def repo_slug(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    url = proc.stdout.strip()
    match = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?$", url)
    return f"{match.group(1)}/{match.group(2)}" if match else "unknown"


def session_id(env: dict[str, str]) -> str:
    for key in (
        "DEVIN_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CURSOR_SESSION_ID",
        "CODEX_SESSION_ID", "OPENHANDS_SESSION_ID",
    ):
        value = env.get(key)
        if value:
            return clean_text(value, 120)
    return "unknown"


def mesh_enabled(env: dict[str, str]) -> bool:
    return env.get("MESH_ENABLED", "").strip().lower() != "false"


def build_event(args: argparse.Namespace, env: dict[str, str], root: Path) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "recorded_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "repo": repo_slug(root),
        "session_id": session_id(env),
        "surface": clean_text(args.surface, 80),
        "category": args.category,
        "summary": clean_text(args.summary, MAX_SUMMARY),
        "skill": clean_text(args.skill or "", 120) or None,
        "command": clean_text(args.command or "", 120) or None,
        "context": clean_text(args.context or "", MAX_CONTEXT) or None,
        "frequency": args.frequency,
        "impact": args.impact,
    }


def append_local(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")


def mesh_scope(event: dict[str, Any]) -> str:
    repo = str(event.get("repo") or "unknown").split("/")[-1]
    slug = re.sub(r"[^a-z0-9-]+", "-", repo.lower()).strip("-") or "unknown"
    return f"project:{slug}"


def mesh_payload(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "event_type": "tool_call",
        "session_id": event.get("session_id") or "unknown",
        "scope_id": mesh_scope(event),
        "agent_name": "papercut",
        "status": "completed",
        "detail": event,
    }


def valid_mesh_endpoint(endpoint: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(endpoint.strip())
    except ValueError:
        return False
    local = parts.hostname in {"localhost", "127.0.0.1", "::1"}
    return bool(
        parts.hostname and parts.username is None
        and (parts.scheme == "https" or (parts.scheme == "http" and local))
    )


def post_mesh(endpoint: str, bearer: str, event: dict[str, Any]) -> tuple[bool, str]:
    if not valid_mesh_endpoint(endpoint):
        return False, "invalid-endpoint"
    body = json.dumps(mesh_payload(event), separators=(",", ":")).encode()
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/telemetry",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "agent-papercut/1.0",
        },
    )
    req.add_unredirected_header("Authorization", f"Bearer {bearer}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- endpoint is the operator-configured mesh sink; never user input
            return 200 <= resp.status < 300, f"http-{resp.status}"
    except (OSError, ValueError, http.client.HTTPException, urllib.error.URLError) as exc:
        return False, type(exc).__name__


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", required=True, help="One-sentence friction summary; no secrets")
    parser.add_argument("--category", required=True, choices=[
        "missing-tool", "bad-instructions", "permission", "flaky-tool", "wrong-default",
        "missing-context", "slow-workflow", "other",
    ])
    parser.add_argument("--surface", default="unknown", help="agent surface, for example devin/claude/cursor/codex")
    parser.add_argument("--skill", default="")
    parser.add_argument("--command", default="")
    parser.add_argument("--context", default="", help="Small non-sensitive reproduction or recovery note")
    parser.add_argument("--frequency", default="once", choices=["once", "repeat", "every-session"])
    parser.add_argument("--impact", default="minor", choices=["cosmetic", "minor", "material", "blocking"])
    parser.add_argument("--root", default=".")
    parser.add_argument("--local-file", default=str(LOCAL_SPILL))
    parser.add_argument("--dry-run", action="store_true", help="print the redacted event without writing or posting it")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    environ = dict(os.environ if env is None else env)
    root = Path(args.root).resolve()
    event = build_event(args, environ, root)
    if not event["summary"]:
        print("papercut summary is empty after redaction", file=sys.stderr)
        return 2

    if args.dry_run:
        print(json.dumps({"dry_run": True, "event": event}, sort_keys=True))
        return 0

    local_path = root / args.local_file
    try:
        append_local(local_path, event)
    except OSError as exc:
        print(f"papercut local capture failed: {type(exc).__name__}", file=sys.stderr)
        return 0

    mesh_status = "disabled"
    endpoint = environ.get("MESH_ENDPOINT", "")
    bearer = environ.get("MESH_BEARER_AGENT", "")
    if mesh_enabled(environ) and endpoint and bearer:
        ok, mesh_status = post_mesh(endpoint, bearer, event)
        mesh_status = mesh_status if ok else f"spilled:{mesh_status}"
    print(json.dumps({
        "captured": True,
        "local_file": str(local_path),
        "mesh": mesh_status,
        "category": event["category"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
