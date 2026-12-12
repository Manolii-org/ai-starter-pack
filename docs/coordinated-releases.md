# Coordinated release capability

The capability reads version 1 and version 2 immutable release proposals and
activation-only continuation proposals. It does not execute migrations, activate
traffic or certify human approval. Existing product workflows remain authoritative.

## Owner boundaries

The control repo owns policy, adoption declarations and readers. This pack owns
the generic manifest schema, validator and admission-state primitives. The product
owns database/provider commands, qualification, backup storage/keys, live-state and
approval observers, locks, smoke, recovery authority and alerts. Publish only
generic code and synthetic fixtures here. Private overlays consume an immutable
reviewed pack revision. Do not copy product workflows into the public package.

The control repo's optional deployment-contract `release` block defaults to legacy.
The standalone `schemas/release-adoption.v1.schema.json` describes that block.
The pack's existing `schemas/deployment-contract.schema.json` describes a different
lane-model envelope and remains unchanged; never replace one with the other.
Shadow mode
compares evidence without another production operation or human decision.
Coordinated mode requires a qualified owner profile; a static declaration does not
establish live protection. Preserve installed decision scopes, actors and branch
rules. Combining distinct schema/activation decisions requires explicit owner
policy adoption. A legacy automatic declaration is not standing production authority. Qualify the owning native boundary before cutover; preserve installed controls until replacement admission is verified.

## Manifest validation

`schemas/release-manifest.v1.schema.json` binds the candidate, reviewed control and
capability revisions, policy and configuration digests, qualification run/attempt
and actual synchronized schema/fixture context, per-destination artifact/recovery
identities, engine-native ledger baseline/pending/after-state, timing and recovery
owners. It contains metadata, never SQL, database URLs, credentials or application
data. Arrays retain their engine-native order; duplicate identifiers are invalid.

`release_id` is SHA-256 of the subject encoded as UTF-8 JSON with sorted object
keys, compact separators, literal Unicode and no non-finite numbers. The top-level
schema version and ID are not part of their own hash. The trusted preparation job
retains the expected ID separately from the downloaded manifest. The validator
checks that independent expectation; matching it still does not attest what a
human approved or what is currently deployed.

The schema itself requires activation-only proposals to link predecessor/schema
evidence, select a new protected decision and carry empty pending migration lists.
Normal releases cannot claim continuation metadata. The portable validator also
checks identity, ledger and cross-field consistency. A synthetic complete normal
manifest is in `scripts/tests/fixtures/release-manifest.v1.json`; it is test data,
not a current approval or a deployable release.

Use the composite at `.github/actions/validate-release-manifest` with `manifest`
and `expected_release_id` from the trusted preparation dependency. It installs the
same pinned JSON Schema validator as the receipt action, validates, and returns
only `release_id`. Candidate checkout must not overwrite this trusted action or
the preparation/upload/output code. The action uses no production credential.

For local read-only verification:

```bash
python3 .github/actions/validate-release-manifest/release_manifest.py \
  --manifest /path/to/manifest.json --expected-release-id "$EXPECTED_RELEASE_ID" --dry-run
```

The validator rejects changed candidate/qualification context, duplicate targets,
unknown database dependencies, inconsistent ledger sets, tampering, invalid
deadlines, extra fields and pending SQL hidden in an activation-only proposal.
Version 1 qualifies one common candidate migration graph: one database or mirrors
of that same graph. Every database's migration digest must equal the tested
qualification digest. Heterogeneous migration graphs require a separately
qualified version/profile rather than an invented aggregate hash.
The owning adapter separately verifies real artifact/configuration provenance,
latest qualification, backup policy and current before-state.

## Exact external code sources (opt-in v2 reader input)

The default v2 reader keeps all component, unchanged-component and database source
repositories in the owning organization. An owner can compile a reviewed, pinned
local `schemas/release-source-policy.v1.schema.json` policy and pass it separately
as the keyword-only `trusted_source_policy` argument to `prepare`, `validate`,
`validate_native_binding` and `release_state.reserve`. This is an additional reader
input, not a release manifest field, nested release, service or human decision.
The action/CLI do not accept candidate-supplied policy. Old readers and default
calls still reject foreign sources. Version 1 rejects this opt-in input.

The policy binds the owning repository/entity, controller and capability revisions,
profile version and exact allowed code-source triples (`repo`, `sha`, `tree`). Its
canonical SHA-256 must equal `subject.policy_sha256`; qualification already binds
that digest. Wildcards, repository-only or organization-wide grants are invalid.
Only component and unchanged-component code can use an exact listed foreign
source, for example a generic shared runner image. Every database source must
remain in the owning organization, even if the same triple is allowed as code.
This grants no foreign targets, credentials, tenant/data access or deployment
authority. The owner still qualifies real Git/artifact provenance and its exact
entity target allowlist locally; metadata validation does not fetch source code.

For opt-in native binding the trusted executor's exact context additionally carries
`policy_sha256`, `profile_version`, `capability_sha` and `entity` from compiled
policy. Both subject `control_sha` and `execution.workflow_sha` must still match
the independent caller's `expected_controller_sha`. Supplying a matching digest
or policy is never native human approval. Callers must forward the same pinned
policy at preparation, admission and every protected revalidation. Foreign code
without the policy, a supplied policy mismatch or a mismatched native context
fails closed. A same-organization record still has the default reader's existing
semantics; the owner adapter must require its compiled profile independently.
The v1-only `activation_only` constructor still
rejects v2; prepare fresh v2 combined qualification for continuation/recovery.
No owner policy allowance, runtime cutover or production operation is installed
by publication of these generic readers.

## Required qualification roster (opt-in owner policy v2)

An owning adapter can compile source policy version 2 and pass it at the same
trusted reader boundaries. Retain the v1 policy fields and add a
`qualification_roster` with `schema_version: 1`, a positive integer
`scope_revision`, the exact `environment`, and a nonempty `required_checks`
list. Each check identifies the owning repository, native provider and workflow
as `repo`, `provider` and `workflow`. Record scope decisions and changes in the
owning ledger before updating the revision or replacing a required check.

The reader requires a successful qualification for every listed check and
rejects extra, missing, duplicated or cross-organization evidence. A native
run cannot satisfy two roster entries. Each entry retains the existing native
run, attempt, receipt digest, time window and exact combined-subject fields.
Changing the roster changes the policy digest, combined qualification digest
and release ID. Retest the approved replacement scope before submitting a new
release ID for a decision.

For enrolled routes, the controller must require the pinned roster policy
through preparation, admission and protected revalidation. The existing
default reader remains a structural reader for retained records. Native
provider evidence, installed approval, effective off, activation and recovery
remain separate observations. Qualify the updated reader in the owner's lane
before producing roster-enrolled records or enabling enforcement.

## Approval capability observation

`github_approval.py` reads the documented workflow-run review-history endpoint
using the owning `GH_TOKEN`; it refuses redirects and never retries with another
identity. Its machine-readable result is `unsupported`, `blocked` or
`unavailable`, always with `execution_authorized: false` and exit code 3.

That endpoint records reviewer, environment, state and comment. It does not bind
a manifest digest, exact job/attempt and authenticated decision timestamp.
Adding similarly named fields to a client JSON file does not repair that API
contract. A qualified provider-retained immutable linkage still needs a reviewed
adapter and actual transport evidence. The qualified native profile uses protected execution as its authority and does not depend on approval-history precision. Retain legacy execution and hold only paths whose actual native protection or credential boundary has not been proved. Do not use typed
confirmation, a dispatch actor or a mutable summary as a replacement.

## Interrupted activation and admission

After successful schema application, record the original release ID, successful
schema stage, completion time and per-target after-state in immutable evidence.
The trusted observer rechecks current live artifacts, ledger and policy. The
`activation_only` function prepares a new subject with empty SQL, the same pinned
application/configuration, new preparation identity and a new protected decision. A combined-release
profile preserves its `release` decision scope; separate schema/activation
profiles request the remaining `activation` decision. Policy digests do not
silently change meaning during continuation preparation.
It links the predecessor and expected schema-evidence digest. Preparation never
reserves a release or reuses an expired approval.

The continuation deadline must remain within the predecessor's declared maximum
schema-to-activation interval. Changed schema, artifact, policy, missing evidence
or expired compatibility requires the named recovery owner and a reviewed
forward-fix/incident decision. A destructive restore that loses later writes is
not an automatic rollback. Backup decryption-key availability and isolated restore
qualification are enablement requirements.

`release_state.py` supplies a shared Git admission store under
`refs/release-state/<normalized-environment>`, outside application branches.
Qualify the custom-ref transport and its owning contents-write permission before
adoption; source fetch success is not proof that writes work. A state read denied
or concealed by the provider never becomes empty state, including HTTP 404.
Runtime reads require an initialized revision. `initialize_empty_for_adoption`
is a distinct bootstrap after writer closure and verified legacy drain; it can
only create an empty custom ref and cannot overwrite an existing ref. Never call
it as a runtime read-error fallback. The store retains exact parent
revisions and creates a unique child commit, then pushes with an atomic Git receive-pack expected-old lease. Two
concurrent children cannot both advance one revision, including identical
proposals created in the same second. An unknown write result holds for readback;
it is not permission to execute or blindly repeat the mutation.

`reserve` rejects an expired execution window using a timezone-aware admission
clock, then constructs a proposed state update; the caller must successfully
`compare_and_swap` the expected retained revision before claiming reservation.
It blocks new normal releases during every unresolved prior phase and enforces
one continuation per predecessor. Only `success`, `failed-before-writes` and
owner-qualified `recovered` close a normal admission. Record running phases
before mutation so runner loss remains unresolved rather than falsely complete.
Production workflow overlap and cross-repository database fencing are still
required; this metadata store does not replace them. Retention maintenance must
preserve active/recovery-held identities and prevent replay of expired scopes.

## Rollout and compatibility

Copier consumers receive the portable release action and schemas. Pack-maintenance
tests and their validation recipe stay in the pack checkout; consumers add their
product qualification to their existing CI and owner validation recipes.

Publish readers/schemas before producers; keep strict receipt v1/v2 unchanged.
Companion records join through the receipt's explicit `promote_run_url`, exact
attempt and immutable artifact ID. They do not infer identity from run titles or
workflow `head_sha`. Keep workflow names, required checks, holds, monitors and
legacy sessions compatible until their writers drain.

Shadow exit requires parity for both migration and no-migration cases and tested
tamper, interrupted activation, duplicate admission, backup retrieval/restore and
provider failure scenarios. Measure stage budgets; duration alone is insufficient.
Verify existing alerts cover held, overflow, interrupted and continuation states.
Define the legacy drain and exact canary abort/recovery owner before enablement.
The admission stop affects future requests and never cancels an active writer.

Native GitHub `queue: max` is bounded to 100 pending requests; ordering is by
wait-start, not guaranteed dispatch order. Overflow cancels new requests. Declare
`bounded-native` with its reconciliation route, rather than claiming unlimited
durability, and keep `cancel-in-progress: false` on the production writer.

From a pack checkout, run the owning shared-core, real-Git CAS, generated-drift
and consumer-render checks for a changed candidate with:

```bash
python3 scripts/agent-check.py --provider codex --provision
```

This provisions the recipe's isolated Python 3.12 environment with pinned
JSON Schema/PyYAML and pytest/Copier dependencies. The recipe covers its
configuration and legacy lane-model schema inputs as well as the release
capability. The runner selects recipes by changed paths, so a clean checkout
can legitimately skip this recipe.

To run the release recipe regardless of changed paths, start at the pack root
with `uv` installed and execute its trusted owner-defined commands explicitly:

```bash
python3 - <<'PY'
import json
import subprocess
from pathlib import Path

config = json.loads(Path("config/agent-checks.json").read_text())
recipe = next(c for c in config["checks"] if c["id"] == "release-manifest-contract")
environment = next(e for e in config["environments"] if e["id"] == recipe["environment"])
for command in environment["commands"] + recipe["commands"]:
    subprocess.run(command, check=True)
PY
```

This runs the same provisioning, tests and drift checks without relying on
change selection; it does not issue an agent-check receipt or release authority.

The final public candidate must also pass the existing secret scan. No model
call, additional business database or new approval service is added to releases.

## Version 2 selected release reader

`schemas/release-manifest.v2.schema.json` adds one entity-local component vector.
Use `prepare(subject, schema_version=2)` explicitly; the default remains v1.
The existing composite reads either version. Unknown versions fail closed, and
old v1 readers reject v2 rather than treating it as compatible execution input.
Publish these readers before any owner producer changes its installed profile.
Strict deployment receipt formats are unchanged.

Each selected component names its independent source repository/commit/tree,
optional promotion commit, artifact digest, configuration, feature states,
expected before-state, recovery artifact/digest, databases and ordered component
dependencies. Unchanged dependencies are explicit. Independent databases retain
their own source, adapter, writer, migration digest, ordered baseline/pending/after
sets, fixture and compatible consumers. There is no aggregate migration hash.
Qualification binds `digest(qualification_subject(subject))`, the complete
combined runtime vector, with provider/workflow/run/attempt, retained evidence,
first-attempt outcome, retries and no unsatisfied obligations. This digest is a
tested-input identity, not proof that a particular producer ran those tests;
the owning adapter must verify trusted producer identity and evidence contents.

Feature readiness and off/kill generations are explicit and hashed. Development
cannot default enabled. Effective runtime activation must additionally honor
intentional off and kill state. Empty feature arrays prove no runtime isolation.
The reader does not publish flags, clear kills, apply SQL or activate artifacts.
Adapters still enforce their compiled owner/target allowlists and native graph
ordering/compatibility; same-organization source checks are only a portable floor.

`validate_native_binding` rechecks the independently retained subject digest,
reviewed controller, preparation run/attempt, protected execution run/job/attempt, native executor environment and
fixed execution deadline. Call it inside a separately qualified protected job,
using the reviewed adapter's native context and preparation dependency. It is not
an approval oracle: candidate JSON, a successful return or a copied context cannot
prove protection settings, reviewer entitlement or credential isolation. The owner
must prove those real native controls and acquire the actual mutation lock/CAS
before writes. Actor/time may remain unavailable; `github_approval.py` remains
non-authorizing audit enrichment. Never fabricate an approval timestamp or accept
an `approved` boolean from a downloaded record.

GitHub REST `PATCH force:false` is not a compare-and-swap guarantee for custom refs. The writer therefore uses ephemeral Git objects and `git push --atomic --force-with-lease=<custom-ref>:<expected-old>`; the expected-old identity is enforced by receive-pack. It never falls back to REST writes. Git credentials remain in repository-scoped process environment headers, redirects and credential-helper fallback are disabled, and existing proxy/CA trust is preserved. A rejected or ambiguous push holds for verified readback, never a blind retry. The owning trusted runner needs Git. Actual provider transport must be qualified using this adapter before production admission.

Version 2 records require explicitly adopted state schema v2. Its `admitted`
identities survive completed releases/restarts and prevent replay after later
work. Initialize only through `initialize_empty_for_adoption(schema_version=2)`
after owner-qualified legacy drain and writer closure; it cannot replace an
existing ref. There is no automatic state upgrade or missing-read fallback.
Retain tombstones and active/recovery history; the existing bounded store refuses
oversize writes instead of discarding replay evidence. The state schema v1 reader
remains supported. A live owner transport and mixed-reader cutover must still be
qualified before a v2 producer starts. Admission metadata never replaces provider
locks, native approval or expected live-state readback.

The v1 `activation_only` convenience builder deliberately refuses a v2 parent:
a v2 continuation needs freshly bound combined-state qualification, empty pending
sets, the predecessor/schema evidence and a new exact native decision. The v2
reader validates that explicit record; it does not synthesize fresh evidence.


## Portable component inputs and private mirrors

The framework plugin and platform registry now carry the same small component
as Copier consumers: `.github/actions/validate-release-manifest/` contains the
existing validator, admission/CAS module, optional non-authorizing history
observer and composite action. The four release schemas retain their `schemas/`
paths, so existing module-relative imports and reader paths remain valid.
Provider targets, credentials, queues, owner evidence and actual native human
protection remain in the owning adapter; importing this library grants none of
those authorities. History remains optional audit enrichment and never approval.

The normal `scripts/build-plugin.py` generator writes an acyclic
`source-inputs.json` from the eight canonical action/module/schema byte and Git
executable-mode identities. The record excludes itself from its digest; it is
compiled input provenance, not a nested release approval. Registry builds reuse
this output. Fresh `--out`/drift builds refuse stale canonical inputs rather than
repairing their source silently. Copier retains the same files and verifier.
An owning adapter may import its verifier or run:

```sh
python3 scripts/lib/delivery_component.py --root <component> \
  --expected-input-digest <independently-pinned-digest>
```

The observed digest alone is not trust, and the verifier never grants admission
or production authority. Old v1/v2 readers and the existing action path remain.

An established private mirror can prepare just this public library through the
existing bootstrap's `--refresh-delivery-component` mode. It binds the consumed
public Pack HEAD, index, raw bytes and executable modes before writing. This
mode leaves the mixed-ownership plugin index, universe scopes/payloads,
allowlists, README, workflows and unrelated platform assets unchanged; it does
not run a scanner over owner payloads. Origin/private visibility and existing
marker digest checks remain mandatory. Only cooperating updates share the
existing repository mutex: snapshots plus rename are not an atomic content CAS
against an unrelated writer. Failures retain partial selected code and publish
no new provenance; restarting the exact same inputs reconciles only those known
files. Unknown collisions or unproved/downgrade source ancestry hold the refresh.
The installed JSON record cannot grant replacement authority by claiming new
hashes. Before reusing its ownership observations, the bootstrap proves its
commit/tree and the fixed previous public component paths, Git blobs, bytes and
modes against locally available immutable Pack objects. Missing objects hold;
the writer never fetches them or opens an owner payload. Owning source
preparation must supply the reviewed public history before a bounded refresh.
Public platform inventories open the raw owner root, every ancestor and each
child through retained no-follow directory descriptors before enumeration.
Opened children must match their observed physical identity; renamed parents
cannot redirect a scan. Membership, leaf metadata and bindings are rechecked,
with limits of 10,000 entries and 128 child levels. These are bounded repeated
observations, not an atomic filesystem snapshot or a global quiet period.

Previous-source ancestry is proved from SHA-checked raw commit objects and
their actual tree/parent headers, bounded to 10,000 commits and 1 MiB per commit.
Replace refs, graft/shallow overlays and commit-graph metadata do not establish
that proof; source Git calls disable those overlays, inherited Git overrides,
lazy fetching and credential prompts. Missing objects or unproved history hold
before writes without an automatic network fallback.

`registry/.delivery-component-source.json` records immutable consumed public
inputs outside the replaceable platform tree. The regular full refresh from an
updated Pack carries the component too. A pre-component full-refresh writer can
still remove it; the retained provenance must then fail verification against
missing/replaced files. Such a writer and its caller/source pins must be
inventoried, upgraded and qualified through owning gates before durability can
be claimed. A legacy unprovenanced full platform is not silently replaced: use
the narrow preparation until its owner has qualified a full refresh.

No mirror install is proven by this source record. The existing owning registry
lint/check identity, private-provider enforcement, source transport, consumers
and mutation writers still need actual qualification. The ordinary full mirror
lint can read private universe contents; run it only under its owning authority,
never as a generic public source scan. A source-only fixture or pin update is
neither native human-gate proof nor live fleet adoption. Build/test jobs retain
no deploy credentials, and the component introduces no model, database,
approval/signing service or deployment controller.

A newly generated full mirror scaffold keeps the existing `registry-lint` /
`registry-gate` identity and verifies the component against a literal compiled
input digest before lint. A component-only refresh deliberately preserves the
owner's existing workflow. Its owning PR must bind the independently reviewed
component pin to that gate and qualify the actual required check. An old full
refresh can replace both platform and workflow; upgrade/fence its callers and
pins before treating the installation as durable. The outside-platform source
record is retained evidence, never a substitute for the native gate.
Every existing outside-platform provenance record is checked before full
scaffold writes, including when platform is missing after a partial operation.
Unknown bytes remain untouched. Valid partial recovery still needs the actual
immutable source proof. A no-refresh rerun verifies the retained component and
compiles its retained digest into the gate, rather than the new source digest;
an unprovenanced legacy component holds before replacing its scaffold.
The final full-refresh provenance write compares the captured preflight record;
an observable intervening record change is retained and holds completion.

Distribution requires qualified no-follow, descriptor-relative POSIX file I/O
and an actual repository mutex. Unsupported hosts hold this distribution step;
there is no permissive path-based fallback. Reader/admission APIs and v1/v2
receipt compatibility remain separate from host qualification for installation.

Read-only source collection qualifies the raw worktree root and each ancestor
with retained no-follow descriptors before invoking Git, including index
metadata reads. Git runs in that retained root through the trusted parent
process descriptor path; root and ancestor bindings are checked around every
child invocation and throughout collection. Linked worktrees retain their
normal owning Git storage. Observable replacement holds the observation;
repeated checks do not prove an atomic snapshot or exclude changes that fully
reverse between observations. Local filesystem monitors and Git hooks are
disabled for these metadata commands, so read-only collection cannot invoke
repository-configured monitor or hook executables. Missing descriptor-path
support holds instead of falling back to a mutable pathname.

The retained Git-cwd adapter is currently qualified only on the tested Linux
host with a readable `/proc/<parent-pid>/fd/<root-fd>` path. This is a new
requirement for both component-only and full refresh from this source; it does
not establish macOS or Windows transport compatibility. An unavailable
descriptor path refuses source collection before scaffold writes. Keep each
unqualified owner's installed pin and protections until its actual transport
and full-refresh route are qualified; Linux qualification does not qualify
BCP mobile/macOS release tracks or authorize a fleet cutover. There is no
mutable-path fallback or routine operator prerequisite.
