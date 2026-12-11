#!/usr/bin/env python3
"""Privacy-preserving skill/command invocation telemetry.

The emitted event deliberately carries invocation metadata only. It never reads,
accepts, or forwards prompt text, skill arguments, or file contents.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import sys
from typing import Any

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,119}$")
_COST_KEYS = (
    "cost_usd_cumulative",
    "session_cost_usd",
    "total_cost_usd",
    "cumulative_cost_usd",
)


def _utcnow() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalise_name(value: Any) -> str:
    """Return a bounded invocation name, or empty string when unsafe/invalid."""
    if not isinstance(value, str):
        return ""
    parts = value.strip().lstrip("/").split(None, 1)
    name = parts[0] if parts else ""
    return name if _NAME_RE.fullmatch(name) else ""


def slash_candidate(prompt: Any) -> str:
    """Extract only the command token from a leading-slash user prompt."""
    if not isinstance(prompt, str):
        return ""
    stripped = prompt.lstrip()
    if not stripped.startswith("/"):
        return ""
    return normalise_name(stripped[1:])


def _lookup_name(name: str) -> str:
    """Use the final segment for plugin-qualified names such as plugin:skill."""
    return name.rsplit(":", 1)[-1]


def locate_artifact(repo_root: str | pathlib.Path, name: str) -> tuple[str, pathlib.Path] | None:
    """Locate the invoked skill or command without reading its contents into telemetry."""
    root = pathlib.Path(repo_root)
    leaf = _lookup_name(name)
    search_roots = [root]
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if plugin_root:
        plugin_path = pathlib.Path(plugin_root)
        if plugin_path != root:
            search_roots.append(plugin_path)
    for search_root in search_roots:
        candidates = [
            ("skill", search_root / ".claude" / "skills" / leaf / "SKILL.md"),
            ("command", search_root / ".claude" / "commands" / f"{leaf}.md"),
            ("skill", search_root / "skills" / leaf / "SKILL.md"),
            ("command", search_root / "commands" / f"{leaf}.md"),
        ]
        for artifact_type, path in candidates:
            if path.is_file():
                return artifact_type, path
        for artifact_type, pattern in (
            ("skill", "plugin/*/skills/*/SKILL.md"),
            ("command", "plugin/*/commands/*.md"),
        ):
            for path in sorted(search_root.glob(pattern)):
                if (path.parent.name if artifact_type == "skill" else path.stem) == leaf:
                    return artifact_type, path
    return None


def git_blob_sha(path: pathlib.Path) -> str | None:
    """Compute the git blob SHA-1 for a file's exact current bytes."""
    try:
        content = path.read_bytes()
    except OSError:
        return None
    blob = b"blob " + str(len(content)).encode() + b"\0" + content
    return hashlib.sha1(blob, usedforsecurity=False).hexdigest()  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1 -- Git blob hash is SHA-1 by definition; this is an object-id correlation, not a security digest


def detect_provider(env: dict[str, str] | None = None) -> str:
    if env is None:
        env = dict(os.environ)
    if env.get("CURSOR_AGENT", "").strip().lower() in {"1", "true", "yes", "on"}:
        return "cursor"
    if env.get("DEVIN_AGENT", "").strip().lower() in {"1", "true", "yes", "on"} or env.get("DEVIN_SESSION_ID"):
        return "devin"
    if env.get("CODEX_AGENT") or env.get("CODEX_SESSION_ID"):
        return "codex"
    if env.get("OPENHANDS_PROJECT_DIR") or env.get("OPENHANDS_SESSION_ID"):
        return "openhands"
    if env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_PROJECT_DIR"):
        return "claude"
    return "unknown"


def _safe_session_file(repo_root: str | pathlib.Path, session_id: str) -> pathlib.Path:
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:32]
    return pathlib.Path(repo_root) / ".ai" / "spend-cache" / f"session-cost-{digest}.json"


def record_cost_snapshot(repo_root: str | pathlib.Path, session_id: str, cost_usd: float) -> None:
    """Record the host-computed cumulative session-cost snapshot for later hook processes."""
    if not session_id or not math.isfinite(cost_usd) or cost_usd < 0:
        return
    path = _safe_session_file(repo_root, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "cost_usd_cumulative": round(float(cost_usd), 8),
            "recorded_at": _utcnow(),
        }, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def read_cost_snapshot(repo_root: str | pathlib.Path, session_id: str) -> tuple[float, int] | None:
    """Read the latest cumulative cost snapshot; returns (cost, age_seconds)."""
    if not session_id:
        return None
    try:
        raw = json.loads(_safe_session_file(repo_root, session_id).read_text(encoding="utf-8"))
        cost = float(raw["cost_usd_cumulative"])
        recorded = datetime.datetime.strptime(raw["recorded_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.UTC
        )
        age = max(0, int((datetime.datetime.now(datetime.UTC) - recorded).total_seconds()))
        return cost, age
    except (OSError, ValueError, KeyError, TypeError):
        return None


def cost_snapshot(payload: dict[str, Any], repo_root: str | pathlib.Path, session_id: str) -> tuple[float, int] | None:
    """Use a host-exposed cost field when present, otherwise the session snapshot cache."""
    for key in _COST_KEYS:
        value = payload.get(key)
        if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
            return float(value), 0
    return read_cost_snapshot(repo_root, session_id)


def mesh_scope(repo_root: str | pathlib.Path) -> str:
    """Resolve the flat mesh telemetry scope without exposing repository content."""
    for key in ("MESH_SCOPE_ID", "MESH_SCOPE_OVERRIDE"):
        value = os.environ.get(key, "").strip()
        if re.fullmatch(r"(ecosystem|project):[a-z0-9-]+", value):
            return value
    root = pathlib.Path(repo_root)
    try:
        contract = (root / "mesh-contract.yaml").read_text(encoding="utf-8")
        match = re.search(r'^scope_id:\s*["\']?([^"\'\n]+)["\']?\s*$', contract, re.MULTILINE)
        scope = match.group(1).strip() if match else ""
        project = re.search(r"(?:^|:)project:([a-z0-9-]+)$", scope)
        if project:
            return f"project:{project.group(1)}"
        if re.fullmatch(r"(ecosystem|project):[a-z0-9-]+", scope):
            return scope
    except OSError:
        pass
    slug = re.sub(r"[^a-z0-9-]+", "-", root.name.lower()).strip("-") or "unknown"
    return f"project:{slug}"


def outcome_from_response(response: Any) -> str:
    if isinstance(response, dict):
        if response.get("success") is False or response.get("type") == "error" or response.get("error"):
            return "error"
        if response.get("success") is True:
            return "success"
    return "unknown"


def _artifact_version(repo_root: str | pathlib.Path, name: str) -> tuple[str | None, str | None]:
    located = locate_artifact(repo_root, name)
    if not located:
        return None, None
    artifact_type, path = located
    return artifact_type, git_blob_sha(path)


def build_detail(
    *,
    skill: str,
    invoked_by: str,
    provider: str,
    outcome: str,
    artifact_type: str | None,
    version_sha: str | None,
    cost_age_s: int | None,
) -> dict[str, Any]:
    detail: dict[str, Any] = {
        "schema": "skill-invocation/v1",
        "skill": skill,
        "invoked_by": invoked_by,
        "provider": provider,
        "outcome": outcome,
    }
    if artifact_type:
        detail["artifact_type"] = artifact_type
    if version_sha:
        detail["version_sha"] = version_sha
    if cost_age_s is not None:
        detail["cost_snapshot_age_s"] = cost_age_s
    return detail


def emit_invocation(
    *,
    repo_root: str | pathlib.Path,
    skill: str,
    invoked_by: str,
    provider: str | None = None,
    session_id: str = "unknown",
    outcome: str = "unknown",
    cost: tuple[float, int] | None = None,
    remote: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Emit one metadata-only skill invocation event through mesh_telemetry."""
    skill = normalise_name(skill)
    if not skill or invoked_by not in {"agent", "user"}:
        return None
    provider = provider or detect_provider()
    artifact_type, version_sha = _artifact_version(repo_root, skill)
    cost_value = None
    cost_age = None
    if cost is not None:
        cost_value, cost_age = cost
    detail = build_detail(
        skill=skill,
        invoked_by=invoked_by,
        provider=provider,
        outcome=outcome if outcome in {"success", "error", "unknown"} else "unknown",
        artifact_type=artifact_type,
        version_sha=version_sha,
        cost_age_s=cost_age,
    )
    status = {"success": "completed", "error": "failed"}.get(detail["outcome"])

    scripts_dir = pathlib.Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import mesh_telemetry

    return mesh_telemetry.emit_event(
        "tool_call",
        session_id=session_id or "unknown",
        scope_id=mesh_scope(repo_root),
        agent_name=f"skill:{skill}",
        status=status,
        cost_usd_cumulative=cost_value,
        detail=detail,
        remote=True if remote is None else remote,
        dry_run=dry_run,
    )


def emit_from_skill_tool(
    payload: dict[str, Any],
    *,
    repo_root: str | pathlib.Path,
    provider: str | None = None,
    remote: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    name = ""
    for key in ("skill", "skill_name", "name", "command"):
        name = normalise_name(tool_input.get(key))
        if name:
            break
    if not name:
        return None
    session_id = str(payload.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID") or "unknown")
    outcome = outcome_from_response(payload.get("tool_response"))
    if outcome == "unknown" and isinstance(payload.get("failed"), bool):
        outcome = "error" if payload["failed"] else "success"
    return emit_invocation(
        repo_root=repo_root,
        skill=name,
        invoked_by="agent",
        provider=provider,
        session_id=session_id,
        outcome=outcome,
        cost=cost_snapshot(payload, repo_root, session_id),
        remote=remote,
        dry_run=dry_run,
    )


def emit_from_user_prompt(
    payload: dict[str, Any],
    *,
    repo_root: str | pathlib.Path,
    provider: str | None = None,
    remote: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    name = slash_candidate(payload.get("prompt"))
    if not name or not locate_artifact(repo_root, name):
        return None
    session_id = str(payload.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID") or "unknown")
    return emit_invocation(
        repo_root=repo_root,
        skill=name,
        invoked_by="user",
        provider=provider,
        session_id=session_id,
        outcome="unknown",
        cost=cost_snapshot(payload, repo_root, session_id),
        remote=remote,
        dry_run=dry_run,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Emit one metadata-only skill invocation telemetry event")
    parser.add_argument("skill")
    parser.add_argument("--invoked-by", choices=("agent", "user"), required=True)
    parser.add_argument("--repo-root", default=os.getcwd())
    parser.add_argument("--session-id", default="manual")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--outcome", choices=("success", "error", "unknown"), default="unknown")
    parser.add_argument("--local-only", action="store_true", help="skip the remote mesh POST")
    parser.add_argument("--dry-run", action="store_true", help="print the event without writing local or remote telemetry")
    args = parser.parse_args()
    event = emit_invocation(
        repo_root=args.repo_root,
        skill=args.skill,
        invoked_by=args.invoked_by,
        provider=args.provider,
        session_id=args.session_id,
        outcome=args.outcome,
        remote=False if args.local_only else None,
        dry_run=args.dry_run,
    )
    return 0 if event is not None or args.dry_run else 1


if __name__ == "__main__":
    raise SystemExit(main())
