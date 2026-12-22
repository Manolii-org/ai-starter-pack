# Muse executor convergence (WP1b)

Pack-maintainer note; not rendered into consumer repositories. Owner decision H18
(2026-12-21): one Muse executor, keeping the tier profiles master uses today, so no
consumer's model changes.

## What is shared

Master's `scripts/muse_code_subscription_worker.py` resolves credentials and
exports tier profiles. It delegates parsing and execution to its pinned copy
of `scripts/muse-subscription.py`. Compare a Pack candidate with that copy
before changing the pin. Use trusted checkouts because the comparison imports
Python code from both repositories.

```bash
python3 scripts/muse-executor-parity.py --master-root /path/to/master [--require-master]
```

Exit 0 means agreement, 1 means an error or mismatch and 3 means a required
master checkout is absent. Without `--require-master`, an absent checkout
reports `skipped`. Set `MUSE_PARITY_MASTER_ROOT` to the master checkout when
running `tests/test_muse_executor_parity.py` to include the real comparison.

The check replays recorded streams against both parsers. It compares each
executor's tier choices, default model, reasoning effort and effective
allow-list with the adapter's expectations using its actual profile export.
Both executors use the same registry input, so this check cannot detect a
registry edit they both accept. Older master checkouts with their own parser
remain supported. Local fixtures exercise both layouts even without master.

The fixtures are built from the documented envelope, not captured from a live CLI run
(none was available). Replace or extend them with real captures when one is.

## Where the executors differed and how each is resolved

| Difference | Resolution |
| --- | --- |
| Key source: master falls back to a secret-store fetch | Stays a master adapter. The Pack keeps env-only; master resolves the key and exports `MUSE_CODE_SUBSCRIPTION_KEY` before calling it. |
| Output redaction, process-group kill, prompt snapshot, CLI version and sandbox attestation, completed-result reuse | Master inherits these safeguards from the pinned Pack executor. |
| Provider stdin | Pack now closes it (master already did). |
| Tier profiles, model allow-list | Added to the Pack as opt-in `--task-tier`, `--tier-profiles`, `--model`. No profiles ship in the Pack. |
| `blocked_auth` / `blocked_quota` receipts, master exit codes, usage frames | Added behind `--status-contract master`; default Pack output is unchanged. |
| Read-only probe with served-model check | Added as `--probe` (the Pack's `--read-only` keeps its meaning). |
| Receipt fields and `transport` | Left as the Pack's (`transport=native_cli`); master's ledger reads `runtime_provider`, `status`, `completed_at`/`started_at` and, when a valid usage frame was exposed during the run, `provider_usage` (otherwise the field is omitted — receipt consumers must not depend on it being unconditionally present). |
| Tier escalation from a packet's `allowed_paths` (`--packet`) | Stays with master: it resolves the effective tier before invoking the Pack executor. |
| Env filter (allow-list vs deny-list), home directory | Pack's stricter allow-list and temporary home are kept. |
| Oversized event record | Identical: terminal `output_limit_exceeded`, partial deltas kept as final (checked by the parity script). |

## Master step 2 (adapter contract)

1. Export master's `profiles_by_tier` block (plus `model` and the allow-list
   `SUBSCRIPTION_MODELS`) from `config/managed-cli-providers.yaml` to a JSON profile file
   at run time (a few lines in a small adapter; the parity script's `export` shows the shape).
2. Make `scripts/muse_code_subscription_worker.py` a thin adapter that resolves the
   effective tier (`codex_model_profile.resolve`, `--packet`) and supplies only the
   subscription credential to the Pack executor. A separate workflow step can
   resolve the key before the adapter launches the CLI.

   Two invocation paths, since `--task-tier` and `--model` are mutually exclusive:

   Both paths pass `--status-contract master`; without it the Pack reports its own
   statuses and exit codes (`blocked` with no receipt, `failed` instead of
   `blocked_quota`, no `provider_usage`).

   - **Tier path** — when the caller did not request a specific model: pass
     `--task-tier T --tier-profiles FILE --status-contract master`.
   - **Override path** — when the caller requests a specific model: pass
     `--model M --reasoning-effort E --status-contract master` (omit `--task-tier`,
     which would collide with `--model` in the parser's mutually exclusive group).
     Include `--tier-profiles` only when the model is not the standard model and
     the adapter needs the file's allow-list to authorize it.

   On both paths `--read-only` becomes `--probe`. `--output-schema` passes through
   only with `--probe`, because the Pack rejects a schema on any other run. Master's
   worker already accepts a schema only with `--read-only`, so every schema it
   accepts today reaches the Pack on a probe. The adapter keeps its own CLI so no
   workflow changes.
3. Vendor or pin the Pack script (SHA-pinned like other Pack components) and its fixtures;
   run `muse-executor-parity.py --master-root <master checkout> --require-master` in
   master CI before changing the pin. The check reads the adapter's `EXECUTOR`
   path and loads its parser, probe and usage helpers in a subprocess.
4. Check the adapter's externally visible results separately. The recorded streams
   in `tests/fixtures/muse/` outlive the worker, but `expected.json` holds only
   parser, quota, usage and served-model expectations: the same stream gives a
   different status for a different provider exit code. So each adapter test states
   its provider exit code (or stop reason) as an input, and takes the expected
   status, exit code and receipt fields from the master column of the
   status-contract table in `docs/muse-subscription.md`. The canary asserts
   `served_model`, `billing_mode`, `runtime_provider` and `allow_usage_priced_api`,
   all preserved; `task_tier` is new.
5. Delete the duplicated parser, probe and usage code from master once parity is green
   and the adapter tests pass. Keep the recorded fixtures for future releases
   and retain `scripts/tests/test_muse_subscription_key.py` for
   the adapter.

## Rollback

An older executor does not know the probe, schema, tier or status-contract
markers in a receipt. It could reuse an opt-in run's directory as an ordinary
result. Before rolling back to a release without them, move every output
directory written with `--probe`, `--output-schema`, `--task-tier` or
`--status-contract master` out of the executor's output path. Keep them, because
an incomplete paid run's receipt and trace are its reconciliation evidence;
delete one only after it has been reconciled. Use new operation IDs for any re-run.
