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

- Skill and slash-command events stay local by default. To opt in on a POSIX host, put the exact trusted mesh base URL on one line in `~/.mesh-telemetry-endpoint` in the OS account home. Use a private regular file owned by that user (mode 600, no links). Store only the approved URL there, never a credential. Verify it independently of the project. Never create this file from a project hook.
- Set `MESH_TELEMETRY_REMOTE=1`, the matching `MESH_ENDPOINT` and the existing `MESH_BEARER_AGENT` via the trusted launcher. Existing installations need the account pin before remote delivery resumes. Only a matching URL permits a POST to `<MESH_ENDPOINT>/telemetry`. Use HTTPS. Local HTTP is limited to loopback. Hosts without an independently resolvable account home stay local-only.
- Delivery connects directly and trusts only the system's certificate authorities. It ignores proxy and certificate settings in the environment, because a project can set those. A host that needs a proxy or a private authority keeps its events local.
- This protects the token from project settings, not from project code. Anything that can run code in your session can read `MESH_BEARER_AGENT`.
- Remove the pin to revoke remote delivery for the account. A caller can suppress delivery with `remote=False`. Neither `remote=True` nor project settings grant permission. Local JSONL and dry-run behaviour are unchanged.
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
