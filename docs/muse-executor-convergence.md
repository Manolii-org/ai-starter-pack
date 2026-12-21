# Muse executor convergence (WP1b)

Pack-maintainer note; not rendered into consumer repositories. Owner decision H18
(2026-12-21): one Muse executor, keeping the tier profiles master uses today, so no
consumer's model changes.

## What is shared

`scripts/muse-subscription.py` (this repository) and master's
`scripts/muse_code_subscription_worker.py` build the same command line, parse the same
durable v1 event envelope and treat only a completed terminal with a non-empty answer
as success. `scripts/muse-executor-parity.py` proves the parsing and the tier resolution
over the recorded streams in `tests/fixtures/muse`. One known divergence is not in
those fixtures: the Pack also accepts a single `run.model.configured` event as served-model
evidence (labelled `configured`) when a CLI emits no `run.usage`, and master's worker does
not; the cutover below removes that divergence. The configured path is covered by
`tests/test_muse_executor_tiers.py`:

```bash
python3 scripts/muse-executor-parity.py --master-root /path/to/master [--require-master]
```

Exit 0 identical, 1 mismatch, 3 master absent with `--require-master` (without it the
check reports `skipped` and exits 0). It runs master's worker in a subprocess, exports
master's `profiles_by_tier` registry block, loads it through the Pack's own
`load_tier_profiles`, and compares every tier's resolved model and effort and the no-tier
default. It detects differences in how the two executors resolve tiers and the default; it
does not detect registry additions themselves. Both sides read master's exported
`SUBSCRIPTION_MODELS`, so a model master adds is invisible here unless the two executors
resolve some tier or the default to different models. Run it from master CI with the Pack
checked out. The Pack's own tests do
not depend on master (`tests/test_muse_executor_parity.py` skips only its real-master
comparison when master is absent; its drift-detection tests run every time against a
stand-in).

The fixtures are built from the documented envelope, not captured from a live CLI run
(none was available). Replace or extend them with real captures when one is.

## Where the executors differed and how each is resolved

| Difference | Resolution |
| --- | --- |
| Key source: master falls back to a secret-store fetch | Stays a master adapter. The Pack keeps env-only; master resolves the key and exports `MUSE_CODE_SUBSCRIPTION_KEY` before calling it. |
| Output redaction, process-group kill, prompt snapshot, CLI version and sandbox attestation, completed-result reuse | Already in the Pack and absent from master; master gains them by switching. |
| Provider stdin | Pack now closes it (master already did). |
| Tier profiles, model allow-list | Added to the Pack as opt-in `--task-tier`, `--tier-profiles`, `--model`. No profiles ship in the Pack. |
| `blocked_auth` / `blocked_quota` receipts, master exit codes, usage frames | Added behind `--status-contract master`; default Pack output is unchanged. |
| Read-only probe with served-model check | Added as `--probe` (the Pack's `--read-only` keeps its meaning). |
| Receipt fields and `transport` | Left as the Pack's (`transport=native_cli`); master's ledger reads `runtime_provider`, `status`, `completed_at`/`started_at` and, when a valid usage frame was exposed during the run, `provider_usage` (otherwise the field is omitted — receipt consumers must not depend on it being unconditionally present). |
| Tier escalation from a packet's `allowed_paths` (`--packet`) | Stays with master: it resolves the effective tier before invoking the Pack executor. |
| Env filter (allow-list vs deny-list), home directory | Pack's stricter allow-list and temporary home are kept. |
| Oversized event record | Identical: terminal `output_limit_exceeded`, partial deltas kept as final (checked by the parity script). |

## Master step 2 (not part of this change)

1. Export master's `profiles_by_tier` block (plus `model` and the allow-list
   `SUBSCRIPTION_MODELS`) from `config/managed-cli-providers.yaml` to a JSON profile file
   at run time (a few lines in a small adapter; the parity script's `export` shows the shape).
2. Make `scripts/muse_code_subscription_worker.py` a thin adapter that resolves the
   effective tier (`codex_model_profile.resolve`, `--packet`), resolves the key with
   `resolve_muse_subscription_key` (fallback fetch) into the child environment, then runs the
   Pack executor.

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
   master CI **before** cutover (without `--master-root` it reports `skipped`).
   Parity imports the worker's own parser, probe and usage helpers, so it can only
   run while they exist: it compares parsing and tier outcomes, not the adapter.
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
   and the adapter tests pass. At the same time, retire the parity job, or point it
   at the recorded fixtures. Keep `scripts/tests/test_muse_subscription_key.py` for
   the adapter.

## Rollback

An older executor does not know the probe, schema, tier or status-contract
markers in a receipt. It could reuse an opt-in run's directory as an ordinary
result. Before rolling back to a release without them, move every output
directory written with `--probe`, `--no-shell`, `--output-schema`, `--task-tier` or
`--status-contract master` out of the executor's output path. Keep them, because
an incomplete paid run's receipt and trace are its reconciliation evidence;
delete one only after it has been reconciled. Use new operation IDs for any re-run.
