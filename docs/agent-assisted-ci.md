# Agent-assisted CI adoption

The Starter Pack ships opt-in Python 3.11 adapters under `scripts/ci`. Install from
the reviewed release commit and record that commit and its release tag in the
owning repository. Keep the previous release and its operator procedure in the
rollout record. The framework plugin contains the same adapter bytes. See
[install, upgrade and rollback](install-upgrade-rollback.md).

GitHub Actions owns existing required checks, merge-group results and protected
release jobs. Begin observation with existing callers and publishers in place.
Use the owning service account and storage for intake and recovery. Keep agent
guests off the release, signing, staging-write and GitHub write credentials.

## Intake and independent recovery

- Give each tenant its own registration and secret. The repository and ID in
  `receive_github_pr` come from trusted registration configuration. Verify HMAC
  against the raw body and persist the minimal event before acknowledging.
  Bound the body at the HTTP edge as well. The helper returns `True` for a new
  delivery, `False` after a committed duplicate and `None` for an authenticated
  event outside the supported actions. Treat a storage failure as retryable and
  a conflicting delivery as an incident. Keep event handlers free of effects.
- Run an independent scheduled or always-on reconciler which calls
  `claim_delivery` and reads live provider evidence. Re-read the current head,
  trust, consent and latest approvals. A late or revoked review can change
  the decision on the same commit. Persist the decision with `finish_delivery`
  or defer with a bounded delay after provider unavailability. A failed
  fenced update hands the pending record back to the reconciler.
- Keep a separate scheduled inventory for missed events. Store only approved
  projections and opaque references. Use a dedicated owner-only directory and
  database on a persistent local volume with durable flush semantics. Use one
  host per SQLite volume. A replicated runtime needs a transactional backing
  store that passes the same conformance cases. Keep WAL files with the
  database and use the database backup interface for a consistent snapshot.
  Treat the store as a versioned operational ledger and retain it across deploys.

## Spend, readback and publishing

Configure the owning lane and budget window before admitting work. Use integer
units agreed by the owner and a stable work key for each external effect.
Preflight through deterministic evidence, then call `reserve` before starting
compute or inference. Run one bounded diagnostic pass by default. Keep the
runtime time, tool, token and cost ceilings in the owning executor. Declined
advisory work leaves the normal CI path available.

Only the worker receiving `reserved` and its new fence can start an operation.
Persist the provider ID as soon as it is known. After a crash or lost response,
page through `unsettled` and read the existing operation by ID or the owning
provider's authoritative correlation key. Use `resolve` with that fence to
record acceptance, or to release a definitive rejection with verified usage.
Include the matching provider ID when it has already been recorded.
A missing item in a listing leaves an uncertain operation fenced while the
provider can still accept it. Unmeasured usage stays reserved. Report actual
usage when it settles, including charges above the estimate.

Treat the agent's `AdvisoryProposal` as untrusted data. The trusted publisher
uses `reserve_advisory` with its exact target and current evidence and
approval readback. Publish a bounded, escaped advisory only through the
reserved operation. A provider must bind publication to its intended target.
Shadow and off modes return before authorizing any publication. Use the same
operation key and readback fence for concurrent publishers.

## Evidence and rollback

Run the same diagnostic command in the control and candidate runtimes. Match
the artifact, exact source and base, toolchain, test identity, deployment,
configuration and read-only or synthetic fixture. `ReplayBinding` hashes
those inputs for comparison. Keep dependency caches independent of permission
to reuse a prior result. `qualify_push` validates exact branch, source, repository,
workflow and run attempt evidence using authoritative provider reads.

The read-only GitHub adapter implements that readback as a single pass. Provide
the numeric repository ID and a reviewed pin file from trusted owner
configuration. The pin file binds the approved candidate Git tree and each
workflow ID to its path, approved Git blob and required job names. Verifying
the whole tree covers repository-local scripts, actions and reusable workflows.
The adapter also checks the required jobs for the selected run attempt. Use the
same command for scheduled observation and protected job revalidation.

```sh
python3 scripts/ci/agent-ci-qualification.py \
  --repository Example/product --repository-id 123 --branch staging \
  --source-sha 1111111111111111111111111111111111111111 \
  --workflow-pins reviewed-workflows.json
```

The version 2 pin file contains `schema_version`, `source_tree_sha` and a
`workflows` array. Each workflow row has `workflow_id`, `path`, `blob_sha` and
`required_jobs`. Supply `source_tree_sha` from the owning candidate approval or
trusted release attestation. Keep these inputs outside the candidate workspace.
Review changed workflow definitions and preserve immutable external action and
reusable workflow pins through the existing owning policy.

Exit 0 means qualified, 2 means waiting, rejected or superseded, and 1 means
provider or evidence failure. Read the returned workflow run and attempt IDs
when comparing against the original decision. Recheck the current provider
state before dispatching or starting a protected operation.

Keep the held-out cases in the tenant. Record event, queue, ready, actionable
and terminal times, useful diagnoses and errors, runner starts, model usage,
retries and storage or idle charges. Run matched cold and warm comparisons and
record estimated displacement separately from billed costs.

For rollback, pause new admissions through `set_paused`, leave pending intake
readable and reconcile in-flight IDs through the independent recovery route.
Then restore the documented prior pin and owning fallback. If two routes can
perform the same effect, both must share the operation fence during the handoff.
Resume old builds or submissions using their recorded IDs. Tell the operator
which operation remains uncertain before resuming admissions.

Run the synthetic conformance suite from the pack checkout.

```sh
python3 -m unittest discover -s scripts/tests -p test_release_agent_assisted_ci.py
```
