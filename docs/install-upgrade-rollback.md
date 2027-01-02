# Install, upgrade and roll back

This page is the only install path. It uses the existing Copier template; there
is no second scaffolder.

## Before you start

- Python 3.11+ and `pipx install copier` (Copier 9.x).
- Git with network access to `github.com/Manolii-org/ai-starter-pack`.
- No Manolii platform connection, Doppler token or knowledge-layer account is
  needed. See [platform-connection.md](platform-connection.md).

## Pick a release (stable channel)

The **stable** channel is the newest plain `vX.Y.Z` tag (no `-rc`/pre-release
suffix). The **edge** channel is `main`; use it only to test unreleased changes.

```bash
PACK=https://github.com/Manolii-org/ai-starter-pack
TAG=$(git ls-remote --tags --refs --sort=-version:refname "$PACK" 'v*' \
      | awk '$2 ~ /^refs\/tags\/v[0-9]+\.[0-9]+\.[0-9]+$/ && !tag {tag=substr($2, 11)} END {print tag}')
test -n "$TAG" || exit 1
SHA=$(git ls-remote --tags "$PACK" "refs/tags/$TAG" "refs/tags/$TAG^{}" \
      | awk -v tag="refs/tags/$TAG" '$2 == tag {ref=$1} $2 == tag "^{}" {peeled=$1} END {print peeled ? peeled : ref}')
test "${#SHA}" -eq 40 || exit 1
echo "$TAG $SHA"
```

Do not use the "latest release" API: the repository also publishes component
releases (for example `litellm-product-v*`), so "latest" can name a release
that is not the pack. Always pin the 40-character commit, not the tag name:
tags are discovery labels, commits are what you run.

Every reviewed pack release also publishes `ai-starter-pack-vX.Y.Z-release-metadata.json`
and `ai-starter-pack-vX.Y.Z-release-notes.md` assets with the source archive. The
metadata records the supported reader range, immutable source revision, package
digest, minimum compatible consumer, upgrade command, change summary and previous
pin. The previous pin is the prior lower stable tag that is an ancestor of the
release source; it is a tag-to-tag comparison baseline, not evidence that the
prior tag was published as a GitHub Release. Read the metadata before upgrading;
if the current pin is outside the supported reader range or below the minimum
compatible consumer, treat the move as a migration rather than a routine update.

## New app: one command

```bash
copier copy --vcs-ref="$SHA" gh:Manolii-org/ai-starter-pack my-app
```

Copier asks the template questions. `org_name` derives the capability universe
for registered ecosystem organisations; `ip_owner` records the owning entity in
the generated repository context; `code_owner` is optional and empty means the
render does not invent review ownership. The generated repository context and
CODEOWNERS are first-render ownership surfaces: later template upgrades preserve
local edits rather than overwriting project ownership. Every platform-connected
feature (`oss_routing`, `kl_integration`, `langfuse_telemetry`, `mesh_telemetry`)
defaults to off. Choose `isolation_profile=strict` for a repository that must
never couple to maintainer-hosted services. The template defines no Copier
tasks or migrations, so `--trust` is not needed; a release that adds them will
say so in its notes.

Then commit the render and resolve the capability manifest. The resolver reads
plugins from a pack checkout at the **same** release:

```bash
cd my-app
git init -b main && git add -A && git commit -m "chore: render ai-starter-pack ${TAG}"
git clone --quiet "$PACK" ../pack-src && git -C ../pack-src checkout --quiet "$SHA"
python3 scripts/ai-resolve.py --registry ../pack-src            # dry run
python3 scripts/ai-resolve.py --registry ../pack-src --apply
python3 scripts/ai-resolve.py --registry ../pack-src --check    # exit 0 = no drift
```

Review and commit the resolver changes before running `copier update`.

A registry checkout at a different release fails closed with
`CONFLICT ... ref 'X' not satisfied by registry version Y`; check out the
release that `.copier-answers.yml` `_commit` names.

To record the channel in `ai-manifest.yaml`, use manifest schema 1.1 (see
[compatibility-policy.md](compatibility-policy.md)):

```yaml
schema_version: "1.1"
channel: stable
```

## Existing repository: adopt without re-rendering

Call the reusable workflows by commit SHA with a version comment:

```yaml
uses: Manolii-org/ai-starter-pack/.github/workflows/ci-reusable.yml@<SHA> # vX.Y.Z
```

and extend the Renovate preset so pack bumps arrive as reviewed PRs:

```json
{ "extends": ["github>Manolii-org/ai-starter-pack"] }
```

Repositories opting into Integration Admission may generate its hand-off config from an
owned component map. This is additive; existing hand-written admission configs remain valid:

```bash
python3 scripts/ci/component_map.py init \
  --output config/component-map.json \
  --organisation your-org --repository your-org/your-app \
  --owner your-team --path 'src/**' --check 'python3 -m pytest'
python3 scripts/ci/component_map.py compile --output config/integration-admission.json
python3 scripts/ci/component_map.py validate --check-generated
```

Edit the generated starter map to match real owners, dependencies, contracts, checks,
targets and recovery references before committing. See
[contracts/component-map.md](contracts/component-map.md).

## Upgrade

`copier update` needs a clean working tree with the previous render committed.
Preview it first in a disposable copy. The preview uses the committed project
state, applies the target render only in that copy, and leaves the real working
tree untouched:

```bash
python3 scripts/pack-upgrade-preview.py --target "<new release SHA>" --diff
python3 scripts/pack-upgrade-preview.py --target "<new release SHA>" --check   # CI: exit 1 if the upgrade would change files
```

Review the reported files, including files preserved by the consumer-owned
`ai-manifest.yaml` / `config/agent-checks.json` contract. Then apply the real
upgrade deliberately:

```bash
copier update --vcs-ref="<new release SHA>" --defaults
git diff --stat            # review; resolve any .rej files
git -C ../pack-src fetch --quiet && git -C ../pack-src checkout --quiet "<new release SHA>"
```

Copier can preserve the repository's `ai-manifest.yaml`. In `requires`, update
the `platform/framework` entry's `ref` to the `version` in the target
checkout's `registry/platform/framework/.claude-plugin/plugin.json`. Two pack
releases can carry the same plugin version, so check out the registry by commit
as above; a matching `ref` does not prove the release. Keep any other capability pins aligned with
the registry versions they require.

If the resolver reports a conflict with files already in the checkout, review
their diffs. Move each conflicted file you intend to replace to a backup outside
the checkout. The resolver can then install the registry copy and record its
ownership. Review any local customisations before deciding how to reconcile
them. Then regenerate and check the materialised files:

```bash
python3 scripts/ai-resolve.py --registry ../pack-src --apply
python3 scripts/ai-resolve.py --registry ../pack-src --check
```

Commit the result on a branch and open a PR. Read the release notes and
`CHANGELOG.md` between your current and target versions first: a major version
can change workflow inputs. Workflow callers pinned by SHA are upgraded by the
Renovate preset, or by editing the SHA and its `# vX.Y.Z` comment together.

## Roll back

Copier records the rendered release in `.copier-answers.yml` (`_commit`). To
roll back an upgrade that has not merged, close its PR. To roll back one that
has:

```bash
git revert <upgrade commit>
```

Then re-run the resolver with `../pack-src` at the previous release. For
workflow callers, restore the previous SHA and `# vX.Y.Z` comment. Never point
a caller at a mutable ref (`@main`, `@v1`) to roll back.

## Verify

- `python3 scripts/ai-resolve.py --registry ../pack-src --check` exits 0.
- CI on the PR is green, including secret scanning and workflow security.
- `.copier-answers.yml` `_commit` names the release you intended.

## Rehearsal record

2026-12-10, clean throwaway repository, following this page only: install
v2.0.0 in 8 s; `copier update` to v2.1.0 in 19 s (34 paths changed, no `.rej`
files); `git revert` rollback in under 1 s. `_commit` read v2.0.0, v2.1.0 and
v2.0.0 at each step; resolver `--apply` and `--check` exited 0 against a
v2.0.0 registry checkout. Gaps found and fixed on this page: the latest-release
API named a non-pack release (`litellm-product-v0.4.3`); `--trust` was
unnecessary; the resolver needs `--registry` at the matching release.

2026-12-11 follow-up: Copier preserved the old framework pin and rewrote
resolver-tracked files when upgrading from 2.0.0 to 2.1.0. The upgrade steps
above now cover both cases.

2027-01-02, five throwaway projects built with invented names and no network
access: a simple app, a workspace, an API with a worker, a mobile client and a
validation-only consumer. Each was installed fresh at v2.14.0. Each was also
installed at v2.12.0, previewed, upgraded to v2.14.0, upgraded again without a
diff, rolled back to the exact earlier tree and upgraded once more. Local files
survived. Two agent files needed the move-aside step above in every upgrade.
Gap found and fixed on this page: the framework version is not listed in
`registry/plugins.json`.
