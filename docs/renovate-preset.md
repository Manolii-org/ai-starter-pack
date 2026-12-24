# Renovate preset (`default.json`)

Consumers adopt the ecosystem's dependency policy by extending the pack:

```json
{
  "extends": ["github>Manolii-org/ai-starter-pack"]
}
```

Consumers that pin the preset to a release tag are also tracked:

```json
{
  "extends": ["github>Manolii-org/ai-starter-pack#v1.9.0"]
}
```

The preset's regex manager scans `renovate.json` for that form and opens the
next pack-bump PR. This is separate from the `.starter-pack-source` manager:
without the `renovate.json` manager, Renovate can resolve a pinned preset but
cannot discover that the pin itself is a dependency to update.

> **Bootstrap note:** a pinned preset does not follow later releases. Consumers
> still on v1.9.0 or earlier cannot load this manager from a newer pack commit.
> Ecosystem consumers are bootstrapped by the independently updated Manolii master or
> Buro org-local preset; a standalone consumer needs one final manual bump to
> the first release containing this manager. From that release onward, this
> manager discovers subsequent preset tags automatically.

## What it does

- **Automerges pin/digest rotations only** (GitHub-action digests, docker
  digests, `pin-dependencies`) via Renovate-managed automerge —
  `platformAutomerge` is deliberately **off** so Renovate itself waits for the
  branch's tests to pass before merging, and (with Renovate's default
  `ignoreTests: false`) refuses to automerge in a repo that has no tests at
  all. Nothing lands on a red or unverified build. These PRs have no semver
  surface; before this preset they accumulated for weeks across the ecosystem
  as pure review noise (see `manolii-org/master` `docs/ecosystem-audit.md`
  § fix-at-source).
- **Never automerges semver updates** — major/minor/patch stay
  manually-reviewed PRs, preserving each repo's existing "Automerge: Disabled"
  posture for anything with changeable behaviour.
- Keeps the ecosystem schedule convention (Monday before 9am, Europe/London)
  and the `dependencies` label. AI Starter Pack bump PRs additionally retain
  the `starter-pack` label and their existing commit-message topic; those
  metadata rules do not alter the semver manual-review policy.

## Pack pins: one grouped, reviewed PR

Consumers pin pack reusables and actions by full commit SHA with a version
comment:

```yaml
uses: Manolii-org/ai-starter-pack/.github/workflows/secret-scan-reusable.yml@<40-hex-sha> # v1.25.1
```

Renovate's built-in `github-actions` manager already updates these pins (SHA
and comment together) — no regex manager is needed. The preset's
`manolii-ai-starter-pack` rule groups **every** pack dependency (workflow and
action pins, version-commented `pack_ref`/`pack_sha` inputs, the
`renovate.json` preset pin and `.starter-pack-source`) into one PR per release,
so a repository never runs a mix of pack versions, and never automerges it —
digest-only rotations of a pack pin included. It matches
the owner case-insensitively (`Manolii-org` and `manolii-org`).

**Tag namespaces.** The pack also publishes component tags
(`email-capture-vX.Y.Z`, `feature-controls-vX.Y.Z`), legacy bare `v0.x`
email-capture tags and the retained legacy `v1` alias. Renovate must only ever propose
plain `vX.Y.Z` pack releases. The `github-actions` manager's default `docker`
versioning already treats the prefixed tags as invalid and `v1` as
incompatible with a `vX.Y.Z` pin, and bare `v0.x` tags sort below every `v1`
release; the rule's `allowedVersions` (`/^v?[1-9][0-9]*\.[0-9]+\.[0-9]+$/`)
enforces the same independently of versioning. Consumers pick the rule up when
they next bump their preset pin (or immediately, when extending the unpinned
preset).

## Precedence

Renovate merges configs with the consumer's own `renovate.json` last — but
note that `packageRules` are **concatenated**, not replaced, and a top-level
`"automerge": false` does NOT override a matching inherited packageRule. To
opt out of the preset's automerge entirely, a consumer must add a *later*
packageRule of its own:

```json
{
  "extends": ["github>Manolii-org/ai-starter-pack"],
  "packageRules": [
    { "matchPackageNames": ["*"], "automerge": false }
  ]
}
```

## Relationship to /ecosystem-audit

The audit's Amber tier merges green digest-pin PRs as a backstop and reports
each such merge under "Machinery drift" — once consumers extend this preset,
those backstop merges should trend to zero. A consumer whose digest PRs keep
appearing in the drift section hasn't adopted the preset yet.

## Third-party soak and opt-in pack patch automerge

- The default preset holds timestamped third-party updates for a **3-day `minimumReleaseAge`**.
  Releases that do not publish a timestamp are eligible without the wait
  (`default.json` sets `minimumReleaseAgeBehaviour: "timestamp-optional"`).
  Manolii-owned packages, including the pack, are exempt.
- **Pack patch automerge is opt-in.** Extend the extra preset after the default one:

  ```json
  {
    "extends": [
      "github>Manolii-org/ai-starter-pack",
      "github>Manolii-org/ai-starter-pack:pack-patch-automerge"
    ]
  }
  ```

  The grouped pack PR then automerges for **patch** releases only. It does so through
  Renovate-managed automerge after the consumer's own status checks pass, so it never merges with
  failing, pending or absent checks. Minor and major pack releases stay manually reviewed.
- Only plain `vX.Y.Z` releases are proposed (`allowedVersions`). Edge consumers pin candidate
  commits by hand (see [release identity](release-identity.md#4-cadence-and-channels)).
