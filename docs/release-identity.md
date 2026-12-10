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
| Repo variable | `RELEASE_APP_ID` (the App ID) |
| Secret | `RELEASE_APP_PRIVATE_KEY`, stored in the **`release` environment**, not at repo level |
| `release` environment | Required reviewer: the maintainer. Deployment branches: `main` only. |

If the variable or the secret is missing, the `Require the release App` step fails with an error
naming both. No tag is created with `GITHUB_TOKEN` as a fallback.

## 2. Tag protection (ruleset `release-tags-v`)

- Target: tags matching `refs/tags/v*`.
- Rules: restrict **creation**, **update** and **deletion**; block non-fast-forward.
- Bypass: the release App only (`bypass_mode: always`).
- Repository admins are not bypass actors. A human cuts a release by dispatching
  `release-tag.yml`.

**Floating major tags are retired.** The WS0 consumer inventory
(master `reports/pack-functional-consumer-inventory-2026-12-10.json`) found no consumer using `@v1`
or `@v2`. Every observed pin is a full SHA. The legacy `v1` tag (at `c4359cfd`) is deleted by the
operator before the ruleset is activated, and no `v2` tag is created. To restore `v1` if a consumer
turns out to need it:
`gh api repos/Manolii-org/ai-starter-pack/git/refs -f ref=refs/tags/v1 -f sha=c4359cfdb2b9c85f10a2d4146660a186290e4ae9`.

## 3. GitHub Releases and attestations

For every pack tag (`vX.Y.Z`) the `publish` job:
1. builds `ai-starter-pack-<tag>.tar.gz` with `git archive` of the tagged commit, plus a `.sha256`;
2. records a build-provenance attestation for the archive
   (`actions/attest-build-provenance`, SHA-pinned);
3. creates the GitHub Release with notes generated from merged PRs and attaches both files.

Component tags (`email-capture-v*`, `feature-controls-v*`) keep their own distribution.

**Consumer verification**

```bash
gh release download vX.Y.Z -R Manolii-org/ai-starter-pack -p 'ai-starter-pack-*.tar.gz'
gh attestation verify ai-starter-pack-vX.Y.Z.tar.gz -R Manolii-org/ai-starter-pack
```

A passing verification proves the archive was built by `release-tag.yml` in this repository, from
the commit the tag names. Workflow pins stay full commit SHAs. The archive is for audit and offline
installs.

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
   Confirm it carries both files and that `gh attestation verify` passes, then enable immutable
   releases.
