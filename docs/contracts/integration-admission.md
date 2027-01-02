# Integration Admission

Integration Admission is a deterministic, reusable merge-candidate planning capability. It
reduces duplicate validation without treating a cache hit, prior status name, branch, or
ancestor as proof.

## Assurance identity

Exact reuse requires the same repository installation, source-tree OID, test-contract
digest, dependency/input closure, accepted producer version, surface, execution environment,
and an original `executed_pass`. Composed reuse permits a different whole-tree OID only when
the surface's complete `input_closure_digest` is unchanged. Reused evidence can never cite
other reused evidence as its producer.

The input closure covers the surface, everything that can affect it, the global
invalidators, and every tracked file that no surface owns. Nobody has said what an
unowned file affects, so a change to one ends composed reuse. Naming a file under `inputs`
adds it to that surface's closure but does not own it. A changed file that git does not track
yet counts too.

## Evidence

Evidence uses its own schema, version 2. Every field is required and no other field is
allowed:

| Field | Meaning |
|---|---|
| `schema_version` | `2` |
| `repository`, `installation_id` | Where the run happened |
| `surface`, `test_contract_digest`, `input_closure_digest` | What was checked, by which contract, over which inputs |
| `tree_oid` | The tree the run checked out |
| `producer_version` | Immutable producer identity: a full commit SHA or a SHA-256 digest |
| `execution_environment` | Runner image and toolchain identity, such as an image digest |
| `verdict` | `executed_pass` |
| `issued_at`, `expires_at` | UTC, `YYYY-MM-DDTHH:MM:SSZ`, at most 7 days apart |
| `run_id`, `run_attempt` | The original run, never a run that reused an earlier result |

`run_attempt` is a JSON number. Every other field except `schema_version` is a string, including
`run_id`. GitHub's own contexts and API mix the two, so convert them.

The planner checks validity against its own clock. It refuses evidence that is expired,
issued in the future, malformed, revoked, cancelled, second-hand, from another environment,
or from a producer the caller did not accept. Each refusal is listed in the plan's
`rejected_evidence`, and the surface gets a fresh run. Evidence without an expiry (schema 1)
stays readable as history and is never reused.

Reuse also needs three things from the caller. Without any one of them every check runs fresh:

- **Proof of origin.** Verify who produced each item, then list its digest in
  `authenticated_evidence_json`. Get the digest from
  `python3 scripts/ci/integration_admission.py digest item.json`. It is the SHA-256 of the
  item as JSON with sorted keys, no spaces, non-ASCII characters escaped and no final newline.
- **A named environment.** Set `execution_environment` to something that changes when the
  image or toolchain does. A label such as `ubuntu-latest` is not enough and is never assumed.
- **Revocations.** List runs to refuse in `revoked_runs_json`, as `run_id` or
  `run_id/attempt`.

An unreadable list, or an entry in another form, stops the plan. It is never treated as empty.

A later record for the same work that is not a pass outranks an earlier pass, whether or not
anyone verified it. So does a record that revokes the pass's own run. Pass the failures you
know about, not only the passes.

"Re-run failed jobs" keeps the first plan. The verdict checks the expiry of reused evidence
again, but it cannot see a new revocation: after revoking a run, re-run all jobs.

## Plan

The plan uses schema 2. `selection.test` holds the surfaces whose result the change can
affect: the changed ones and everything downstream of them. `selection.build` holds the
prerequisites those surfaces need. A prerequisite never selects its other consumers, so
editing one application does not select its siblings.

Lanes run as separate jobs on clean checkouts. Each lane therefore starts with the
prerequisites its own surfaces need, in dependency order, even when another lane also builds
them or a previous pass was reused. A reused pass proves the prerequisite works. It does not
put its output on the runner.

An unmapped file blocks the plan, unless the same change edits a global invalidator and
either the trusted or the proposed config owns the file. That exception lets one change add or
remove a surface with its files. Every trusted surface then runs.

Commands always come from the trusted config. Checks that a change adds or rewrites
therefore do not run in that change. `untested_surfaces` names them,
`full_validation_required` is true and the verdict is `executed_incomplete`. This has two
effects on how you split work:

- **Add a surface, then use it.** A change that does both fails when an existing surface needs
  the new one built first, because the trusted config does not build it.
- **Remove a surface in two changes.** First remove its consumers and give its files to
  another surface, or give it a command that passes without its folder. Then delete the files
  and the entry. Its trusted commands still run in the change that deletes it, so a change
  cannot drop a check by deleting what it checks.

A blocked plan has no lanes and no selection, and
`full_validation_required` is true. Readers must check `schema_version` and `blocked` before
using anything else. An unknown schema, a blocked plan, a missing field or
`full_validation_required` means full validation. The workflow publishes that last field as an
output. Run your full suite unless it is exactly `false`.

## Consumer contract

Call `.github/workflows/integration-admission-reusable.yml` from an unfiltered
`pull_request`/`merge_group` caller **only when the consumer has opted in**.
Wave H (2026-09-14) does **not** turn this planner on for every PR. Pass trusted
event-derived base/head SHAs. Supply a repository-local
`config/integration-admission.json` derived from the schema and example, or generate it from
an owned [`component-map`](component-map.md). Hand-written configs remain supported.
Pin the reusable to a full release commit SHA. The engine then comes from that same commit:
leave `pack_ref` out. Do not bump consumer pins solely to pick up this document.

The change is the difference between the head and the commit its branch started from, so a
branch behind its base is not charged with other merges. Commands still come from
`base_sha` itself. Do not call this from a push that rewrites history: dropped commits are not
part of that difference.

```yaml
name: Integration Admission

on:
  pull_request:
    branches: [main]
  merge_group:
    types: [checks_requested]

permissions:
  contents: read

jobs:
  admission:
    uses: Manolii-org/ai-starter-pack/.github/workflows/integration-admission-reusable.yml@<full release commit SHA> # vX.Y.Z
    with:
      config_path: config/integration-admission.json
      base_sha: ${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}
      head_sha: ${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha }}
      installation_id: ${{ github.event.installation.id || 'github-actions' }}
      accepted_producer: <the same full release commit SHA> # Renovate does not move this line.
      report_only: true
```

`report_only: true` plans and reports but runs no command, whether or not the base already has
a config. It is the only no-execution switch. `shadow: true` turns configuration problems into
warnings, but commands still run once the base has a config, and a failing command fails the
check.

A report-only run ends in one of three verdicts:

| Verdict | Check | Meaning |
|---|---|---|
| `report_only_plan` | passes | The report is complete. |
| `report_only_blocked` | passes with a warning | Unmapped files block the report. |
| `report_only_unknown` | fails | The report could not be completed: for example a missing base commit, a stale generated config, or an invalid or removed map. |

None of them replaces an existing check. Releases before this switch do not have it: use the
offline planner or the `component-impact` action there.

**Before you pin an earlier release, remove the whole caller job.** GitHub does not start a
workflow that passes an input the release does not know. Deleting only the `report_only` line
makes it start, but then commands run, because `shadow: true` never prevented that.

The reusable reads command authority from `base_sha`, not from candidate-edited config. It
runs no deployment, staging, browser, LLM, or production checks. Its lane runner receives no
secrets. A consumer may select an isolated self-hosted product-compute runner only when its
fork/trust and cleanup controls are appropriate for candidate code. When the optional
`component_map_path` exists in the candidate, the planner statically validates that map,
rejects a stale generated config, and emits a report-only machine/Markdown impact artifact
before planning; absent maps leave hand-written admission configs fully supported only when the
trusted base did not already adopt one. Removing an adopted map fails closed because the
planner cannot distinguish de-adoption from generated-config tampering. Shadow mode reports
that validation failure as a warning rather than a merge gate.

## Adoption order

1. Establish hosted and self-hosted compute baselines.
2. Add the caller with `report_only: true` without changing required checks.
3. Map every product path, dependency edge, generated contract, and global invalidator;
   use `config/component-map.json` when the repository wants owned dependency, alias,
   evidence and recovery metadata with deterministic local replay.
4. Compare the reported selection with what existing validation runs, then set
   `report_only: false` with `shadow: true` and compare assurance and minutes.
5. Make `Integration Admission` required while legacy contexts remain required.
6. Verify a controlled PR and phase-appropriate publisher integration ID.
7. Retire redundant legacy contexts only after replacement enforcement is proven.

Rollback reverses that sequence: restore and verify legacy contexts first, then remove the
replacement requirement. Never allow an interval with neither gate.

## Cost rules

- One planner, one job per required runtime lane, and one aggregate; never one matrix leg per
  individual check by default.
- Share checkout, runtime setup, dependency restore, and install within a lane.
- Exact/composed reuse starts no product lane for that surface.
- `not_applicable` is not a pass; `reused_*` is evidence-backed assurance.
- Cancel only obsolete cancel-safe PR/queue work. Never cancel durable migration, staging,
  deployment, or promotion work.
- Enforcement requires a measured non-positive GitHub-hosted-minutes delta or an explicit,
  bounded owner exception. Report total self-hosted compute separately.

## Current scope

The reusable implements configuration validation, affected-surface expansion, exact and
input-closure reuse planning, shared runtime lanes, and a stable aggregate. Cross-run
evidence discovery, Check Run publication, revocation storage, ruleset provisioning, and
tenant-partitioned webhook replay belong to the external Integration Admission broker and
must remain in shadow mode until those controls are deployed and validated.
