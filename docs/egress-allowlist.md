# Egress allowlist for secret-bearing jobs (evaluation)

**Status:** audit mode, started 2026-12-10. **Decision on block mode:** not yet taken.

## What is running

`step-security/harden-runner` (SHA-pinned, `egress-policy: audit`) is the first step of the
`publish_fix` job in `.github/workflows/codex-automation-worker.yml`. That job holds
`CODEX_AUTOMATION_PUBLISH_TOKEN` and runs on a GitHub-hosted VM (`ubuntu-24.04`). Audit mode
records outbound connections and enforces Harden-Runner's Global Block List. The step is
`continue-on-error`, so the workflow continues if the action fails.

It is deliberately **not** added to:
- consumer-facing reusables: a new third-party step inside every consumer's secret-bearing job
  needs a cross-org notice first;
- PR Assessment: the review pipeline is on the do-not-touch list;
- jobs on self-hosted Fly runners or `ubuntu-slim` containers, where the agent is not supported.

## How to decide block mode

1. Collect at least 10 successful `publish_fix` runs and read each run's egress report.
2. Build the allowlist from the observed hosts. Expected: `github.com`, `api.github.com`,
   `uploads.github.com`, `objects.githubusercontent.com`, and the action download hosts.
3. Any host that is not explained by the job's code is a finding: investigate before going further.
4. Switch to `egress-policy: block` with `allowed-endpoints` set to that list only when two
   consecutive weeks show no new host. Keep the previous audit-mode SHA as the rollback.
5. Then repeat for the next secret-bearing GitHub-hosted job, one job at a time.

## Rollback

Delete the step, or set `egress-policy: audit` again if block mode breaks a run.
