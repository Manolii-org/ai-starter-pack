# Native Muse subscription execution

`scripts/muse-subscription.py` runs one coding task with the official Muse CLI
and a tenant-owned High/Everyday CLI onboarding credential. Install Python 3.12
and the official CLI (1.4.9 or newer) from `https://dev.meta.ai` first; inspect installation and
version before injecting a credential. The executor checks both the version
and the CLI help statement that the sandbox defaults on before credential injection. The durable v1 event contract was checked
with Muse 1.4.9. No SDK, shared runner, proxy, knowledge service or API-key fallback
is required.

Supply `MUSE_CODE_SUBSCRIPTION_KEY` from the owning tenant's approved secret store.
Never borrow another tenant's credential or substitute a dashboard PAYG key.
Ambient `META_API_KEY`, `MODEL_API_KEY`, `OPENAI_API_KEY`, `CODEX_API_KEY` and
`OPENAI_BASE_URL` are rejected. The runner uses the standard `muse-spark-1.3`
model with contributor mode explicitly off; contributor models and usage-priced
fallback are not supported.

```bash
python3 scripts/muse-subscription.py \
  --operation-id task-123-attempt-1 \
  --prompt-file /tmp/approved-task.md \
  --output-dir /tmp/muse-task-123-attempt-1 \
  --workdir "$PWD"
```

Use a unique operation/attempt directory outside the workspace. Add `--dry-run`
to verify local setup without model inference or artifact writes, including when
a completed result already exists (dry-run never substitutes historical reuse). Add `--read-only`
for a smoke prompt such as “Read AGENTS.md and report the repository name; modify
nothing.” That mode disables shell and write tools, so it tests provider execution
and final extraction, not project tests or PR delivery.

The executor strips delivery/database credentials and uses an isolated HOME.
Interactive input and delegated subagents are disabled; the OS sandbox remains on.
An exit-zero process without a completed provider terminal and nonempty final
answer fails. Partial deltas are retained for recovery and cannot substitute for
a missing terminal answer. Parsing streams the full trace with memory proportional
to a maximum 16 MiB JSON record. Larger records produce an explicit
`output_parse_error=event_record_exceeds_16_mib` failure, retaining the raw trace
for reconciliation; they are never silently skipped or retried as paid work. Timeouts and SIGINT/SIGTERM cancellation stop the process group
on POSIX hosts and retain partial output. The runner tracking ID is preserved so
GitHub Actions can clean up descendants if the parent is forcibly terminated. The output leaf directory and files use owner-only permissions; this is not a privilege boundary against
another process running as the same OS user. Keep secrets out of the checkout
and use a disposable runner/worktree. Saved-result reuse is a recovery aid, not
cryptographic attestation; the owning agent must verify source state and output.
Workflow integrations must upload only receipt.json and final.md; raw events and
stderr remain private diagnostics and must not be uploaded wholesale.

A matching completed operation can be read again without repeating paid inference;
the console receipt says `reused_completed_result`. Incomplete or mismatched
existing directories require reconciliation. This is historical result reuse,
not a fresh provider or source-state check.

The owning agent retains responsibility for task authority, path limits, project
validation, branch policy, independent review and PR creation using its existing
trusted tooling. Completion of the model turn does not attest those later steps.
This helper does not change product model routing, merge policy or production
deployment. Subscription mode is declared by the credential contract; account
plan, remaining quota and manual sessions still require provider-side evidence.
Receipts label billing evidence as a declared credential contract and explicitly
record that the account plan was not verified. Exit 2 requires reading the
structured status: blocked setup has no inference; failed, timed_out or interrupted
operations need reconciliation of their retained evidence before a new attempt.

The work directory is checked before setup. A process that cannot start after
preflight records `startup_failed` and the error class, preserving evidence
instead of leaving the receipt marked `running`.

## Optional controls

None of these change a plain invocation: with no tier, model or contract option
the model stays `muse-spark-1.3` at `high` effort, and the command line, receipt
keys and exit codes are those described above; a test pins that
(`tests/test_muse_executor_golden.py`). The executor ships no tier map, so no
consumer's model changes unless it supplies a profile file.

**Tier profiles.** `--task-tier light|standard|heavy --tier-profiles FILE` selects
the model and reasoning effort from a caller-owned JSON file:

```json
{
  "model": "muse-spark-1.3",
  "profiles_by_tier": {
    "light": {"model": "<standard-model-id>", "reasoning_effort": "medium"},
    "heavy": {"model": "<standard-model-id>", "reasoning_effort": "high"}
  },
  "allowed_models": ["<standard-model-id>"]
}
```

`model` is the fallback for a tier with no profile (effort `high`). A model
outside the file's models plus `muse-spark-1.3`, any contributor model and any
malformed id is refused before a credential is injected. `--model ID` picks one
allowed model directly; `--task-tier` and `--model` are mutually exclusive, and
`--task-tier` also refuses an explicit `--reasoning-effort`. The selected tier is
recorded as `task_tier` in the receipt and bound into completed-result reuse.
Which models a tier maps to is a model-routing decision for the caller's own
change process; this helper only applies the file.

**No shell.** `--no-shell` keeps the workspace write tools and disables the shell tool, for bounded editing such as a repair leg whose diff a separate publisher validates. It is refused with `--read-only` or `--probe`, and enters the reuse identity only when used.

**Probe.** `--probe` (with an explicit `--workdir`, optionally `--output-schema`)
runs one tool-less turn (`--preset empty`, no shell, no write, no session log, one
step) and succeeds only if the requested model is verified under the terminal's
command. The preferred evidence is a `run.usage` frame reporting exactly one completed
call by that model (`served_model_evidence: usage`). Muse CLIs that no longer emit
`run.usage` report one `run.model.configured` event instead; the probe accepts it
when its command and run stream (id and kind, required on both) match the completed terminal and its `model_id` is
the requested model (`served_model_evidence: configured`). That event names the
model the run was configured with; it does not count served calls. Its `source`
label, when it is a short plain token, is recorded as `served_model_source`. When
both are present they must agree. The receipt then carries `served_model`. A probe
that otherwise completed but lacks that single verified model (missing, duplicated,
mismatched, or any tool activity) fails with
`output_parse_error=served_model_missing_mismatched_or_ambiguous`; a probe that
fails earlier keeps that earlier failure's error.

**Status contract.** `--status-contract master` reports the status vocabulary and
exit codes of Manolii's managed workflows, so a workflow that keys on them can use
this executor unchanged:

| Situation | default (`pack`) | `--status-contract master` |
| --- | --- | --- |
| Completed with verified terminal | `completed`, exit 0 | same |
| Dry run | `dry_run`, exit 0 | same |
| Forbidden env, missing key, CLI absent/old/unattested or unable to start, model not allowed | stdout `{"status":"blocked"}`, no receipt, exit 2 | `blocked_auth` receipt saved in an operation directory it creates exclusively (only printed on `--dry-run`). If the directory already exists or cannot be written, nothing is saved and the printed report adds `receipt_saved: false` and `receipt_error`; a directory it created but could not finish writing is removed again. Exit 2 |
| Other refused setup (empty prompt, workdir, unreconciled directory) | `blocked`, exit 2 | same as default |
| Provider failed or no completed terminal | `failed`, exit 2 | `failed`, exit is the provider's positive code, else 2 |
| Positive exit whose stderr names a quota, rate or plan limit | `failed`, exit 2 | `blocked_quota`, exit is the provider's code |
| Timeout | `timed_out` (receipt exit 124), exit 2 | `failed`, `stop_reason=timed_out`, exit 124 |
| Provider cannot start after preflight | `startup_failed` (receipt 127), exit 2 | `failed`, `stop_reason=startup_failed`, exit 127 |
| SIGINT/SIGTERM cancellation of the executor | `interrupted` (receipt 143), exit 2 | `failed`, `stop_reason=interrupted`, exit 143; never `blocked_quota` |
| Provider killed by a signal | `interrupted` or `failed` (receipt holds the negative status), exit 2 | `failed` (never `blocked_quota`, whatever stderr says), receipt `exit_code` 2 plus `provider_signal`, exit 2 |

Under the master contract the receipt also carries `auth_check` and
`subscription_plan`, a failed receipt carries `error`, and a well-formed
`usage/changed` frame is reported as `provider_usage` (with
`subscription_usage_available=true`). Under the master contract the receipt's
`exit_code` is always the code the process returns. A provider killed by a signal
exits 2 here where master's worker would propagate a negative code; callers only
test non-zero. The default contract keeps its existing receipts, so its
`exit_code` stays the provider's raw status.

The credential still comes only from the caller's `MUSE_CODE_SUBSCRIPTION_KEY`.
A caller that sources it elsewhere resolves it before invoking the executor and
exports it; the executor never fetches keys. The provider's stdin is closed.
