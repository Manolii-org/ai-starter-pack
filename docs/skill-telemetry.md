# Skill invocation telemetry

The framework hooks emit one metadata-only event when a skill is invoked through the agent `Skill` tool and when a user types a framework slash command.

## Event shape

Events use the mesh telemetry stream (`agent_telemetry_event`) as a `tool_call` with `agent_name = skill:<name>` and this allowlisted detail schema:

```json
{
  "schema": "skill-invocation/v1",
  "skill": "skill-or-command-name",
  "version_sha": "git blob sha of SKILL.md or command markdown",
  "invoked_by": "agent|user",
  "provider": "claude|cursor|codex|devin|openhands|unknown",
  "outcome": "success|error|unknown",
  "artifact_type": "skill|command"
}
```

When the host exposes a cumulative session-cost snapshot, `cost_usd_cumulative` is set on the outer telemetry event. When no snapshot exists the field is omitted; hooks do not invent zero-cost data.

**Privacy invariant:** prompt text, skill arguments, tool output, file contents, diffs, and command arguments are never included. The user-prompt path parses only the leading `/command` token and discards the rest.

## Transport and fallback

- Remote mesh POST: `<MESH_ENDPOINT>/telemetry` with `MESH_BEARER_AGENT`, when both are configured.
- Local fallback/audit copy: `.ai/telemetry/<session-id>.jsonl` in the consumer repo.
- `MESH_ENABLED=false` is a hard kill switch: zero local writes and zero remote posts.
- `MESH_SCOPE_ID` or `MESH_SCOPE_OVERRIDE` may pin the flat telemetry scope (`project:<repo>` or `ecosystem:<entity>`). Without it, the helper derives a project scope from `mesh-contract.yaml` when present, then from the repository directory name.

Remote delivery is best-effort and never blocks the agent. The local JSONL copy preserves the event when the endpoint or credentials are absent.

## Dry run

```bash
python3 plugin/manolii-framework/scripts/skill_telemetry.py \
  adaptable-development --invoked-by user --session-id manual \
  --repo-root "$PWD" --local-only --dry-run
```

The dry run prints the exact event and performs no local or remote write.
