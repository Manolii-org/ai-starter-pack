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
      | grep -Ev -- '-(rc|alpha|beta)' | head -1 | sed 's#.*refs/tags/##')
SHA=$(git ls-remote "$PACK" "refs/tags/${TAG}^{}" | cut -f1)
echo "$TAG $SHA"
```

Do not use the "latest release" API: the repository also publishes component
releases (for example `litellm-product-v*`), so "latest" can name a release
that is not the pack. Always pin the 40-character commit, not the tag name:
tags are discovery labels, commits are what you run.

## New app: one command

```bash
copier copy --vcs-ref="$SHA" gh:Manolii-org/ai-starter-pack my-app
```

Copier asks the template questions. Every platform-connected feature
(`oss_routing`, `kl_integration`, `langfuse_telemetry`, `mesh_telemetry`)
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

## Upgrade

`copier update` needs a clean working tree with the previous render committed.

```bash
copier update --vcs-ref="<new release SHA>" --defaults
git diff --stat            # review; resolve any .rej files
git -C ../pack-src fetch --quiet && git -C ../pack-src checkout --quiet "<new release SHA>"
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
git revert <upgrade commit>     # preferred: keeps history
# or re-render the previous release over the tree:
copier update --vcs-ref="<previous release SHA>" --defaults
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
