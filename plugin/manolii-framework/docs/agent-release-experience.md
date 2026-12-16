# Agent release experience

**Contract version:** 1.1.0. **Status:** target contract for qualified adoption.
This document does not change a repository's installed approval gates or authorize
production execution. Its owning release contract and platform controls apply.

## Approval for qualified delivery

The normal delivery path is automated preparation, source review, required
checks, integration, preview/staging, release qualification, production
authorization, execution, verification and outcome recording. Keep the owner's
branch topology: an integration branch is not necessarily `main`.

Development and staging need no routine human acknowledgement. In qualified
production workflows, the owning organization can also give named accounts
standing authorization for routine releases. An eligible release from one of
those accounts proceeds after automated qualification without an approval click.
All other releases use the owning workflow's native approval path. Failed
checks, explicit holds and unknown evidence stop the affected route. Required
checks, independent review and branch protection still apply.

Supply the shared evaluator with the organization-local approval profile
(`schema_version: 1`, GitHub `organization`, and numeric GitHub `actor_ids`).
Read it from reviewed control source and pass its independently resolved
revision. Authenticate the original request actor from the provider's trusted
request record and bind it to the exact release. A workflow input, commit
author, rerun actor, bot merge actor or mutable login alone cannot stand in for
that request. On a push-triggered release, preserve the authenticated request
through integration and associate it with the exact merged candidate. Keep
profiles and provider credentials in the owning organization's control plane.

Both paths bind authorization to the exact repository, target, source,
artifact, migration and recovery set. A changed candidate must qualify again.
Before enabling unattended operation, the owning adapter must verify the
current qualification receipt, resolve holds, bind its production credentials
to the reviewed workflow, and prove that every production writer is fenced.
Automatic authorization is a policy decision recorded under the original
requester's identity. A qualified native production gate records human decisions.

The approval also names the exact predeclared recovery action, recovery artifact
or deployment digest, and recovery migration set. A change to any of these
recovery fields requires a new decision.

Migrations and application activation belong to the same release plan. Complete
preparation and dry-runs before approval; then execute the approved migration set
and artifact in the declared compatibility order. Reuse that authorization only
for post-deploy smoke and the named recovery action, artifacts and migrations.
Keep those jobs least
privileged and confined to the approved subject; do not trigger another manual
approval merely to verify or recover that release. A destructive or out-of-plan
recovery needs its own decision. Preserve existing independent manual migration
controls until the normal release path has absorbed their protection.

A pre-merge `prod-write-ack` hold can retire only after every relevant production
writer is confined to this boundary, including provider Git integrations,
alternate dispatches, scripts, schema auto-apply and workflow changes. Merging
must not itself bypass the boundary. Do not remove reviewers from a shared
environment as a shortcut. Keep source-policy changes reviewed, protected and
evaluated from trusted code.

## Ownership through completion

A push, migration rename or requested new head SHA is a progress update within
an ongoing delivery task. Reply and continue review, repair, merge and requested
post-merge checks. Honor an explicit stop, handoff or publication-only scope.

Keep repair, merge, acceptance and production as separate commitments in the
existing task ledger. A completed repair cannot retire the parent. Ordinary
CI/review latency is a monitored wait. Record one actual owner, current PR/head,
remaining commitments, next action and any precise blocker. A working wake or
accepted durable handoff receipt is required to claim background continuation.
An unaccepted local note is not a handoff. Missing wake infrastructure is
`blocked_on_infra`, not a request for renewed consent. A production hold leaves
other authorized work runnable.

## Automatic evidence and cost

Reuse the existing CI decision, deployment and continuation receipts; do not add
a parallel approval service or mandatory model call. The trusted release
controller records candidate/policy/workflow versions, qualifying run and
attempt, approval actor/time/scope, migration and artifact digests, destination
before/after, verification/recovery outcome and next owner. Use existing semantic
outcomes: executed, no changes, deferred, policy held and failed. A held or skipped
job is not a completed deployment.

Derive a stable release identity from repository, target, source, artifact,
migration set, policy and the exact named recovery action, recovery artifact or
deployment digest, and recovery migration set. Bind each approval instance to
that full identity and distinguish reissued approvals in existing receipts.
Key idempotent stage events by release identity, approval instance and stage;
fence concurrent writers and deduplicate retries. A cancelled or expired approval cannot be
replayed for another candidate. Keep raw evidence and credentials entity-local;
share portable contracts and explicitly allowed aggregate metrics.

Use event-driven continuation and existing reconciliation, with bounded backoff.
Do not allocate a runner to await approval or add an extra per-PR poller. Reuse
evidence only when its source, subject, policy and trust context still match.
Preserve required status names. Measure human interventions before production
(target zero), manual decisions per production release (target zero on
qualified automatic routes), abandoned open PRs, approval delay, duplicate
jobs, repair rounds and total runner/model spend.
Report measured changes; an architectural saving estimate is not a saving.

## Adoption and rollback

`scripts/lib/release_subject.py` implements portable exact-candidate validation,
complete release identity, approval-scope comparison and per-approval stage keys.
It binds repository, target, source/artifact, ordered migrations/compatibility,
verification, trusted policy/workflow revisions and exact recovery. Every changed
field invalidates the comparison. Rejection, cancellation and expiry retain holds.
`production_approval_route` selects `automatic`, `human` or `hold`. A route
known to lack a qualified automatic writer uses the existing human path.
A foreign profile or changed policy holds the request. The automatic route
holds on unknown writer readiness or a mismatched qualification. The human
route uses the owning workflow's existing qualification and native approval
for the exact candidate. The adapter supplies current writer readiness and
hold state from its verified control plane. Compare a human decision with
`compare_approval` and verify its native provenance.
Owners must enforce the selected route in their trusted controller and durable
production fence. Shipping the helper alone is preparation for qualified
boundary adoption.

Inventory every production entry point and live protection first. Denied or
missing observations remain unknown. Exercise development, staging, a held exact
candidate, both approval routes, a foreign or unknown account, changed-head
invalidation, explicit holds, duplicate events, verification and recovery.
Prove that publishing a repair and reporting its SHA retain the merge
commitment. Verify each agent platform's actual hooks/wake
capability; an instruction file does not install them.

Release portable source through the existing immutable pack/registry route.
Keep provider resources, branch names, credentials and queue ownership in owning
overlays. Canary representative adapters before broad rollout; record the
installed pin and acceptance evidence per repository. Until then mark adoption
pending. Restore the prior source/pin to roll back guidance; revert a release
adapter without reopening an unprotected production writer. Never use a data
restore that discards new activity as a routine rollback.
