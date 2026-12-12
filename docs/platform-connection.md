# Platform-connection contract

The pack is complete without any Manolii platform connection (knowledge layer,
LiteLLM proxy, agent mesh, Doppler, Langfuse). A consumer that never connects,
for example a separate company's repository, gets every security control and
every core workflow.

## Rules

1. **Off by default.** `platform_connection` in `ai-manifest.yaml` (schema
   1.1) is disabled unless `enabled: true` is set explicitly. Every Copier
   question that couples to a hosted service (`oss_routing`, `kl_integration`,
   `langfuse_telemetry`, `mesh_telemetry`) defaults to `false`;
   `isolation_profile=strict` refuses all of them.
2. **Security checks fail closed.** Secret scanning and workflow security
   (`secret-scan*.yml`, `workflow-security-reusable.yml`) need no platform
   credential and never use `continue-on-error: true`. A scanner that cannot
   run fails the job; it does not pass silently.
3. **Platform-enhanced features fail open, visibly.** A feature that only adds
   value when connected (for example knowledge-layer write-back in
   `scripts/session-retrospective.py`) skips when its credential is absent and
   prints a notice such as `[session-retro] kl-only: KL not configured; skip`.
   It never blocks a commit, a PR or CI.
4. **No silent upgrade.** Connecting is an explicit consumer action: set the
   Copier flag or the manifest field, and provide the credential through the
   consumer's own secret store.

## Feature map

| Feature | Needs | Unconnected behaviour |
|---|---|---|
| Secret scanning, OSV, workflow pins, actionlint, zizmor | none | runs; fails closed |
| Copier render, `ai-resolve.py` manifest resolution | none | runs |
| Session retrospective KL write-back | `MCP_API_KEY` + entity | local record only; skip notice |
| OSS model routing | LiteLLM proxy | direct provider calls only |
| Langfuse tracing | Langfuse keys | dormant |
| Mesh cost/outcome telemetry | mesh URL + bearer | not rendered |

## Enforcement

`tests/test_platform_connection_contract.py` checks rules 1 to 3 on every CI
run: the manifest default, the Copier defaults, the shipped manifest, the
absence of platform secrets and `continue-on-error` in the security workflows,
and the visible fail-open skip of the knowledge-layer write-back. Add a row to
the feature map and a test case when a new platform-enhanced feature lands.

## Out of scope

This contract adds no platform features. It does not describe the platform's
own APIs; those are documented where the platform is maintained.
