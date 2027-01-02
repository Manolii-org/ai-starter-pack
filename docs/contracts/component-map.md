# Component Map

Component Map is the project-owned front door to Integration Admission. It declares what
the application is made of, who owns each part, which files and contracts affect it, how it
is validated, where it deploys, and which recovery evidence applies. The compiler turns that
model into the existing `integration-admission` v1 JSON contract.

Validation and impact output are metadata-only. They do not execute checks, approve a
release, deploy, mutate a service, or grant any provider authority.

## Files

- `config/component-map.json` — owned and reviewed by the product repository.
- `config/integration-admission.json` — generated from the map; do not hand-edit.
- `schemas/component-map.v1.schema.json` — external editor/schema contract.
- `scripts/ci/component_map.py` — stdlib-only offline validator, compiler, impact planner,
  explainer and replay checker.
- `.github/actions/component-impact/action.yml` — thin pinned report-only CI caller; it emits
  the machine report, Markdown explanation and bounded workflow summary without executing checks.

A simple application can start with one component:

```bash
python3 scripts/ci/component_map.py init \
  --output config/component-map.json \
  --organisation example-org \
  --repository example/application \
  --owner application-team \
  --path 'src/**' \
  --check 'python3 -m pytest'

python3 scripts/ci/component_map.py compile \
  --output config/integration-admission.json
```

Review both files before committing them. `init` is only a starting point: owners, checks,
contracts, targets and recovery references must describe the real repository.

## Owned model

Each active or deprecated component has a stable lowercase identifier and declares:

- application, type and owning team;
- source repository and repository-relative source path;
- owned path globs and extra input files;
- build prerequisites (`depends_on`) and explicit impact edges (`invalidates`);
- exported and consumed contract identifiers;
- accepted aliases for renamed components;
- lifecycle (`active`, `deprecated`, `retired`);
- validation commands, lane and working directory;
- deployment targets, required evidence, verification and recovery references.

A component in this project map must belong to the project repository. Cross-repository
coupling is represented as an external contract, not as executable ownership of another
repository. An external contract names its producer and a pinned in-repository snapshot with
a lowercase hex SHA-256. Validation fails if that file is absent, escapes the repository, is
symlinked, is too large, or no longer matches the pin. Declaration size, nesting depth,
component count, contract count and total pinned snapshot bytes are bounded because candidate
input is untrusted. Path and input patterns are portable forward-slash repository-relative
globs of at most 1024 characters: absolute paths, Windows separators, dot traversal, empty
segments and surrounding whitespace fail closed before any filesystem use. `[` starts a
character class, so write a folder named `[code]` as `[[]code]`. `validate` lists patterns that
match no tracked file in `patterns_without_files`. Impact input is
limited to 8192 distinct changed files, where a move counts as two; larger inputs fail closed rather than consuming the
trusted planning lane.

`retired` components remain useful history but are not executable. They cannot hold active
deployment targets, own contracts, or satisfy active references. Active aliases must be
unambiguous; dependency cycles, unknown components/contracts, self-references and duplicate
contract owners fail closed.

Evidence reuse validation remains owned by the existing Integration Admission
provenance-bound contract. Component Map carries target evidence requirements into impact and
release metadata, but does not weaken, replace or redefine those reuse rules.

## Compile and keep generated state current

```bash
python3 scripts/ci/component_map.py validate --check-generated
python3 scripts/ci/component_map.py compile --output config/integration-admission.json
python3 scripts/ci/component_map.py validate --check-generated
```

Compilation preserves the order of validation commands because command order can be
meaningful. Path, input and graph collections are sorted because they are sets. The map and
generated config paths are automatic global invalidators: changing ownership or generation
input reruns every surface rather than reusing narrow evidence.

`compile` validates the generated payload with the existing `integration_admission.py`
engine. Hand-written admission configs remain supported; adoption of the component map is
opt-in and additive. Do not mix hand edits into a generated file.

## Offline impact, explanation and replay

```bash
python3 scripts/ci/component_map.py impact \
  --changed-file services/api/routes.py \
  --output .ai/component-impact.json \
  --summary .ai/component-impact.md

python3 scripts/ci/component_map.py explain \
  --report .ai/component-impact.json \
  --output .ai/component-impact.md

python3 scripts/ci/component_map.py replay \
  --report .ai/component-impact.json
```

The machine report identifies:

- directly changed components and matched files;
- three separate sets under `selection`: `test` (components whose result the change can
  affect), `build` (prerequisites they need) and `candidates` (tested components with a
  deployment target). `affected_components` is the same set as `test`;
- why each component is there, including explicit and contract-driven invalidation edges;
- the owner of each changed file in the candidate map and, with `--base-map`, in the trusted
  base, so a move shows its source and destination;
- unmapped files and the owner-selected `block`/`all` policy outcome;
- validation commands in deterministic prerequisite-first order;
- release candidates, whether each is an initial direct selection or dependent evidence,
  target evidence requirements and recovery references;
- a short `agent_context` block suitable for a coding-agent prompt;
- stable component-map and integration-contract digests.

Reports use schema 2. Check `schema_version` and `blocked` before using any list:

- A file no component owns blocks the report, even when the change also edits a lockfile or
  the map. Pass `--base-map` when a change removes a component, so its deleted files still
  have an owner.
- A blocked report lists every component, nominates no release and sets
  `full_validation_required`. What it does know is in `known_impact`, marked with authority
  `none`, for diagnosis only.
- A schema 1 report can list unrelated components. `explain` still renders it, marked as
  history. Do not select work from it.
- An unknown schema means full validation.

No report approves a release or replaces a required check.

With `--base-map`, a map that differs from the base selects every component, because ownership
itself changed. `removed_components` names the ones that are gone. Replaying such a report
needs the same base map, passed with `--base-map`. The CI artifact includes it.

The report contains no timestamps, absolute paths, host-specific data, credentials or random
values. Replaying the recorded input against an unchanged map reproduces it byte-for-byte.
A mismatch exits non-zero and names the top-level fields that differ, which is the stale or
incomplete evidence signal.

## CI use

The generated `config/integration-admission.json` is consumed exactly as described in
[integration-admission.md](integration-admission.md). The reusable workflow validates the map,
rejects stale generated state, and emits a report-only machine impact artifact plus a bounded
CI summary; it never executes component commands from that report. The report action is
referenced with GitHub's same-commit `$/` self-repository syntax rather than a workspace
path; the action explicitly invokes the component-map runtime hydrated from the pinned pack.
Start the reusable workflow with `report_only: true`, compare its plan against the incumbent
checks, and retire no incumbent check until the required observation window and owner
approval allow replacement.

A caller still owns event admission, trusted base/head SHAs, workflow execution, evidence
publication, deployment approval and recovery. Component Map does not weaken those controls;
it gives them a reviewable project model and deterministic local replay.

## Rollback

Rollback is reversible because adoption is additive:

1. restore the incumbent validation contexts if any were retired;
2. remove the generated-file requirement or pin the previous generated config;
3. revert `config/component-map.json` and this tool together if the model itself is wrong;
   complete removal is a de-adoption decision and the reusable planner fails it closed until
   the owner uses the approved shadow/bootstrap path;
4. keep the existing integration-admission consumer contract if it is still valid.

Never respond to a bad generated plan by editing only the generated file. Fix the owning map,
regenerate, validate, and compare the new plan with incumbent evidence.
