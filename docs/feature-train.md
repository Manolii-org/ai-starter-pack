# Feature trains (shippable increments)

Pack consumers copy this language; the SSOT for Manolii policy remains
`Manolii-org/master` `docs/feature-train.md` (G-P4 = yes, 2026-09-14).

`main` is the integration branch **and** staging. Incomplete **slices** must
not land on `main`. That is unchanged.

## Isolated-staging-held carve-out (G-P4)

Recoverable staging **UX** on held-prod / `isolated-staging-held` apps is not a
slice. Those apps may merge to `main` when preview/staging can be temporarily
worse until the next **release candidate** (`workflow_dispatch` / explicit
promote) while the **prod alias stays held**.

| Still forbidden on `main` | Allowed on held-prod `main` |
|---|---|
| Incomplete slices (`Shippable: no`, stacked trunk `main`, “migration now / app later”) | Staging UX recoverable on the next RC |
| Any merge that needs a sibling PR or a revert to become promotable | Expand-only / default-off / unused API |

**In scope (example profile):** product apps whose production promote is held
(BCP, Impaktful). **Out of scope:** control-plane, libraries, auto-promote
apps, and this pack itself. Do not copy dirty-staging into Knowledge Layer,
Lead-Converter, scrape, cryptotrading, or master.

## Separate staging and production branches

Repos that release from a long-lived `staging` branch to a separate production
branch (`prod` or `main`) work **staging first**: the version bump and every fix
land on `staging` before they reach production, so nothing has to be copied back.

- **Default:** release PR straight from `staging`, after the bump has merged there.
  Use a merge commit, not a squash: a squash hides the shared history, so later
  releases can conflict.
- **Release branch** (only when `staging` must keep moving): cut it from the
  `staging` commit that already has the bump. Validation fixes land on `staging`
  first, then are cherry-picked (`git cherry-pick -x`) onto the release branch.
- **Urgent hotfix:** the one exception. Copy it back to `staging` the same day.

Check a release candidate before opening its PR. It asks what merging the
candidate back into `staging` would change, so no output means nothing needs
copying back:

```bash
git fetch origin && T=$(git merge-tree --write-tree origin/staging HEAD) && git diff --stat --ignore-submodules=none origin/staging "$T" || echo "Conflict or error: compare by hand"
```

A listed file has changes `staging` lacks, and `staging` may have its own newer
changes to it. Bring them back with a merge or `git cherry-pick`, never by
overwriting the file. A change `staging` has since reverted
is not listed: confirm that it should still ship. The check does not say whether
a release branch is missing something newer on `staging`; that is normal after a
freeze.

After a hotfix, run the same check with `origin/<production branch>` in place of
`HEAD`, and treat the copy-back as done only when it lists nothing. One case it
cannot see: if the hotfix undoes a change that is also on `staging`, revert that
change on `staging` too and confirm it by hand. Otherwise the next release ships
it again.

Do **not** build automation that opens copy-back PRs. A PR opened with the default
`GITHUB_TOKEN` does not start the normal CI checks, so it needs a separate stored
write credential, all to fix a problem this order avoids. An advisory warning on
production PRs (read-only) plus one reminder issue that stays open until the
copy-back lands (`issues: write`) is enough; the default token covers both.

## Adoption

Do **not** bump consumer `@v*` pins for this language (G-P0). Do **not**
activate Integration Admission on every PR as a Wave H default
(`docs/contracts/integration-admission.md`).
