# Releases: identity, protection, attestation and channels

How pack releases are cut, protected and verified. Plan source: master
`reports/plans/ai-starter-pack-functional-plan-2026-12-10/00-plan.md`, WS1 and WS3.

## 1. Release identity

`release-tag.yml` creates tags and Releases with a **dedicated GitHub App** token, never
`GITHUB_TOKEN`. The App is the only actor allowed to create `v*` tags.

| Setting | Value |
|---|---|
| App permissions | Repository: **Contents: read and write**, **Metadata: read**. Nothing else. |
| Installation | `Manolii-org/ai-starter-pack` only |
| Environment variable | `RELEASE_APP_ID` (the App ID), stored in `release` |
| Secret | `RELEASE_APP_PRIVATE_KEY`, stored in the **`release` environment**, not at repo level |
| `release` environment | Required reviewer: the maintainer. Deployment branches: `main` only. |

If the variable or the secret is missing, the `Require the release App` step fails with an error
naming both. No tag is created with `GITHUB_TOKEN` as a fallback.

### Standing authorization for a Pack release

The reviewed [owner profile](../config/workflow-owner-approvals.json) lists the
Manolii account eligible for the standing route. The native dispatch must come
from that GitHub account on protected `main`, and its first attempt must
select the exact workflow commit and a stable Pack tag. The preparation job
requires successful native CI, secret scan and plugin evaluation jobs from the
exact main push. It checks the run and job attempts, rechecks the live main
reference and binds the uncompressed source archive digest. Publication checks that digest
before attaching and attesting the archive. Unlisted accounts, component releases,
historical source pins and retries use `release`. A hold or failed qualification stops
the standing request before either writing job runs. A publication retry retains the
successful tag output and requires approval on `release` for that attempt.

An administrator provisions `release-standing` with a custom branch rule for
`main` only, and the repository-scoped Release App ID and private key as an
environment variable and secret. Keep the existing required-reviewer
`release` environment for the manual path. Audit that the reviewed
`release-tag.yml` is the only workflow entitled to enter the new environment.
After readback, enable the standing route with `PACK_STANDING_RELEASES_ENABLED`
set to `true`. Missing or drifted environment configuration stops the job
before the App token is minted. `PACK_STANDING_RELEASES_HOLD=true` stops new
standing approvals when a hold is needed.

Verify the native run records the requesting account, succeeds without a
waiting environment review, and publishes the attested archive and tag for the
selected commit. Exercise an unlisted requester and a stale source before
counting the route as adopted. Disable the repository variable to restore the
manual path.

## 2. Tag protection

Both rulesets target tags matching `refs/tags/v*`.

- `release-tags-v-creation` restricts **creation**. The release App is the only bypass actor.
- `release-tags-v-immutable` restricts **updates** and **deletion** and has no bypass actors.
- A maintainer cuts a release by dispatching `release-tag.yml` on `main`. The workflow verifies
  that the chosen source is reachable from `main`, and that its `pack.manifest.yml` names the same
  version as the tag, before creating a pack tag. Merge the version bump first.

**Floating major tags.** The WS0 inventory found no parsed consumer pin using `@v1` or `@v2`.
Before retiring `v1`, the operator verifies references that the inventory could not parse. If
no caller needs it, retire it before activating the immutability ruleset. Keep the existing
tag while that verification is pending.

## 3. GitHub Releases and attestations

For every pack tag (`vX.Y.Z`) the `publish` job:
1. builds `ai-starter-pack-<tag>.tar.gz` with `git archive` of the tagged commit, plus a `.sha256`;
2. records a build-provenance attestation for the archive
   (`actions/attest-build-provenance`, SHA-pinned);
3. creates a draft GitHub Release with generated notes, attaches both files, then publishes it.

If the tag job succeeded and publication failed, rerun the failed jobs to reuse the exact tag
and commit. If GitHub still shows a draft from the failed run, inspect it before retrying.

Component tags (`email-capture-v*`, `feature-controls-v*`) keep their own distribution.

**Consumer verification**

```bash
set -euo pipefail
REPO=Manolii-org/ai-starter-pack
TAG=vX.Y.Z
ARCHIVE="ai-starter-pack-${TAG}.tar.gz"
SHA=$(git ls-remote --exit-code "https://github.com/$REPO" "refs/tags/$TAG^{}" | awk 'NR == 1 {print $1}')
gh api "repos/$REPO/compare/$SHA...main?per_page=1" \
  --jq '.behind_by == 0 and (.status == "identical" or .status == "ahead")' | grep -qx true
gh release download "$TAG" -R "$REPO" -p "$ARCHIVE" -p "$ARCHIVE.sha256"
sha256sum --check "$ARCHIVE.sha256"
gh attestation verify "$ARCHIVE" -R "$REPO" \
  --signer-workflow "$REPO/.github/workflows/release-tag.yml" --source-ref refs/heads/main
python3 - "$ARCHIVE" "$SHA" <<'PY'
import sys
import tarfile

archive, expected = sys.argv[1:]
with tarfile.open(archive, "r:gz") as tar:
    actual = tar.pax_headers.get("comment")
if actual != expected:
    raise SystemExit(f"Archive commit {actual!r} does not match tag commit {expected}")
PY
```

Use a GitHub CLI version with `gh attestation verify` and run the commands in an empty
download directory. The attestation authenticates the archive's bytes and the release workflow
on `main`. The tar header comparison ties those bytes to the tagged commit, including when the
workflow was dispatched with an earlier commit SHA. Workflow pins stay full commit SHAs.

**Immutable releases.** After the first attested Release is published, the operator enables
immutable releases (Settings → General → Releases). From then on, a published Release's tag and
assets cannot change.

## 4. Cadence and channels

| Channel | Who | How |
|---|---|---|
| `edge` | Canary consumers: master, `actions-runner-fleet` | Pin the candidate **commit SHA** on `main` (with a `# candidate for vX.Y.Z` comment) by a manual PR, and run their own CI on it. |
| `stable` | All other consumers | Take the tagged `vX.Y.Z` through the grouped Renovate PR. |

- **Weekly release train:** on Monday, if `main` is ahead of the latest tag, name the candidate
  commit and open the edge pins. Tag that same commit `vX.Y.Z` once the edge consumers are green,
  normally by Thursday. A fix restarts the cycle on a new candidate commit. Out-of-band security
  releases skip the train.
- Channels are a process, not a moving tag: no `edge`, `stable` or `-rc` tag is created. Pack
  pre-release tags are refused by `release-tag.yml` (`tests/test_release_tag_namespaces.py`), and
  Renovate only proposes plain `vX.Y.Z`.
- A consumer's `ai-manifest.yaml` can record its channel. Until that field exists, the canary list
  above is authoritative.

## 5. Version lag

Master runs a weekly version-lag report across the WS0 consumer inventory. Its output is an
expiring workflow artefact, not a committed report. See master
`.github/workflows/pack-version-lag-weekly.yml`.

## 6. Dry run

Pack pre-release tags are refused by design, so the dry run is in two parts:
1. **App token path:** dispatch `release-tag.yml` with the next component pre-release tag (for
   example `feature-controls-vX.Y.Z-rc.N`, which the namespace already allows) and approve the
   `release` environment. Confirm the tag exists, is annotated, and that the run log shows the App
   token being minted.
2. **Release and attestation path:** the next weekly-train `vX.Y.Z` is the first attested Release.
   Verify both files, the attestation and the archive's embedded commit as above, then enable immutable
   releases.
