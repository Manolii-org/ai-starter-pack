# Telemetry statement

- **Off by default.** A freshly rendered repository sends no telemetry. The
  Copier flags `langfuse_telemetry` and `mesh_telemetry` default to `false`,
  and `isolation_profile=strict` refuses them.
- **Opt-in only.** Telemetry starts only after the consumer sets a flag and
  supplies its own endpoint and credential. The pack ships no maintainer
  endpoint that receives data by default.
- **Content-free.** When enabled, the pack's telemetry contract covers
  metadata only: counts, durations, costs, model identifiers and outcomes. It
  must not carry prompts, completions, source code, diffs, file contents or
  secrets. For Langfuse/OpenTelemetry, leave prompt logging off (Claude Code's
  `OTEL_LOG_USER_PROMPTS` unset); that setting is the consumer's own.
- **Consumer-owned data.** Data goes to the endpoint the consumer configures.
  The maintainers receive nothing unless the consumer points telemetry at a
  maintainer service by agreement.
- **Turning it off.** Set the flag back to `false` and run `copier update`,
  or remove the endpoint credential; the code paths are dormant without it.

Changes to this statement are announced in `CHANGELOG.md` and follow the
[compatibility policy](compatibility-policy.md).
