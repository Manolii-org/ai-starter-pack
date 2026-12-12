# Security policy

## Reporting a vulnerability

Report privately through GitHub's **Report a vulnerability** button on this
repository's Security tab (private vulnerability reporting is enabled). Do not
open a public issue, pull request or discussion for a suspected vulnerability.

Include the affected release or commit, the file or workflow, reproduction
steps and the impact you expect. We acknowledge reports within 5 business days
and agree a disclosure date with you once a fix is ready.

## Supported versions

| Version | Security fixes |
|---|---|
| Latest major (stable channel) | yes |
| Previous major | for 90 days after the next major ships |
| `main` (edge) | fixed forward only |

See [docs/support-boundaries.md](docs/support-boundaries.md).

## Scope

In scope: the Copier template, reusable workflows, scripts and plugins in this
repository, and the files they render into consumer repositories.

Out of scope: consumer modifications, self-hosted runner configuration,
third-party actions (report those upstream; we will update our pins), and
optional hosted platform services.

## Consumer guidance

- Pin every `uses:` to a full commit SHA with a `# vX.Y.Z` comment.
- Keep secret scanning and workflow security required on your default branch.
- Never put credentials in `ai-manifest.yaml`, `.copier-answers.yml` or
  workflow files; use your own secret store.
