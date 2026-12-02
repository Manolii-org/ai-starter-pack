# Shared agent validation adoption

The authored source is this pack's `scripts/agent-check.py`,
`scripts/sync-agent-validation.py`, `scripts/install-agent-validation.py`,
portable contract tests, policy and `agent-validation` skill. The plugin and
platform registry are generated with `scripts/build-plugin.py` and
`scripts/build-registry.py`. Do not edit generated copies.

On an isolated consumer task branch in an exclusively used worktree, define `config/agent-checks.json`
from their actual CI commands, frozen installs, toolchain and integration branch.
Then run the installer from a reviewed checkout or framework bundle:

```sh
python3 /path/to/reviewed-pack/scripts/install-agent-validation.py \
  --repo-root "$PWD" --recipes /path/to/owner-recipes.json
python3 scripts/agent-check.py --provision --provider codex
```

For a later bounded update, omit `--recipes` to preserve owner recipes. Use
`--check` first to inspect drift. The installer prints `RECIPE-UNCOVERED <path>`
for any managed file no recipe check selects (a newer pack can manage new files);
add it to the check that validates the agent-validation files, or the portable
contract test fails.

Recipe details that keep receipts honest:

- `tool_requirements` maps a tool to a required version prefix, for example
  `{"node": "v24"}`. A different version reports the toolchain unavailable
  instead of passing on an unsupported runtime. Mirror the CI toolchain.
  Root requirements are probed even when no selected command lists that tool.
  Setup receipts bind platform and the root Python interpreter, explicit setup
  tools, and the exact tool contexts of selected checks consuming that setup.
  Declare every setup/check tool in `tools`; `cwd` and declared `env` select its
  context. Global requirements bind every selected context of their tool.
  An independent later setup may install an unrelated tool without invalidating
  this setup; a shared tool change still invalidates it. The final candidate
  receipt continues to bind and recheck every selected tool context. Earlier
  global-tool setup digests are revalidated under `agent-environment-tools/v2`;
  receipt schema v1 and existing readers remain supported.
  `git` is supported in `tools` and fingerprints `git --version` in the selected
  working directory and declared environment. Optional stderr diagnostics name
  observed component classes or tool-context identifiers and availability/output
  transitions, never environment variable names/values, private cache keys or raw
  tool-version output. Receipt fields and existing reason strings stay unchanged.
  These observations belong to that invocation; missing historical vectors remain
  unknown. Digest comparisons and fail-closed decisions remain authoritative.
- `ready_paths` bind dependency names, modes and regular file bytes. The walker
  reads linked targets only inside the owning repository; unsafe/external links
  or bounded-scan limits disable setup/PASS reuse while fresh checks still run.
  Tool caches such as `.cache`, `.vite-temp` and `__pycache__` stay excluded.
  List the dependency directory itself (`node_modules`, `.venv`), not only a
  sentinel file inside it: a sentinel proves setup ran but binds one file.
- What a cached PASS is bound to: tracked and untracked files (contents and the
  executable bit; other permission bits are not bound), ignored `.env*` files in
  the repository root, each selected check's or environment's `cwd`, and any
  exact repository-relative directories in its optional `dotenv_directories`
  (effective contents, keyed, including every file under a `.env*` directory;
  a link inside one binds its text and, for a file, the target's contents;
  an unreadable one binds its inode and times, and a directory that cannot be
  listed binds only its own state, so use `--no-cache` if a check reads a file
  inside it), the `ready_paths` trees, tool
  versions and the execution environment. Other ignored files, such as build
  caches, are not inputs. Run with `--no-cache` when a check depends on any of
  these unbound inputs; `ready_paths` must exist right after provisioning, so
  they suit what setup creates, not caches a check writes later.
- For a command that builds workspaces from the repository root, set
  `dotenv_directories` to the directories whose dotenv files the command uses.
  For example, declare `["apps/web"]` for a root command that loads `apps/web/.env`.
  On a setup environment, the declared files also bind the setup receipt. The
  validator reruns setup when that input changes and checks it again afterward.
- For a linked workspace, `ready_build_outputs` can name exact repository-relative
  files or directories that validation generates from tracked source.
  For example, `packages/shared/dist` can be out of scope for dependency readiness
  while installed dependency contents and the workspace source remain bound.
  Keep the command that builds the workspace before checks that consume its output.
- Patterns use `fnmatch`, where `*` also matches `/`: give a linter that only
  accepts workflow YAML `.github/workflows/*.yml` and `*.yaml`, not
  `.github/workflows/*`, if that directory holds other files. The installer records content hashes in
`.ai/agent-validation-source.json`; review the source revision and resulting
hashes in the adoption PR. It preserves unrelated instructions and settings.
The same policy is rendered at the start of AGENTS, Claude instructions and an
always-applied Cursor rule. Devin and Codex use repository AGENTS guidance; all
four providers explicitly execute the same command and record their actual
provider. Host hook execution must be demonstrated separately.

For a new Copier instance, set `agent_validation_base` to the owning integration
ref, for example `--data agent_validation_base=origin/trunk`, `origin/staging`,
or a local `master` branch in a repository without a remote. Initialize or fetch
that ref before validation. The default is `origin/main`; the runner never
silently substitutes `HEAD` for a missing integration ref. Copier renders this
answer into the initial owner recipe and preserves that recipe on later updates.

Run `sync-agent-validation.py --check` and the portable tests inside an existing
fast CI job. Avoid a standalone runner allocation for these small checks.
Keep local receipts ignored. Run owner security and final-candidate CI
independently; local evidence does not authorize a merge or guarded path.

Coordinate a source update through reviewed adoption PRs in each owning
repository. Private registries carry only the public platform capability and
their own universe. Do not activate unrelated integrations or copy another
universe's rules. Revert the adoption commit to roll back; restore a workflow's
runner independently if a Slim compatibility or runtime regression occurs.
