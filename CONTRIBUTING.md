# Contributing

## External contributions are not accepted yet

This repository does not accept contributions from people or organisations
outside Manolii Pty Ltd until contribution terms (a contributor licence
agreement or equivalent) exist. Pull requests from external entities will be
closed without review, whatever their size.

You are welcome to:

- open issues for defects, documentation gaps and feature requests;
- report vulnerabilities privately as described in [SECURITY.md](SECURITY.md);
- fork the repository under the Apache-2.0 licence for your own use.

This section will be replaced when contribution terms are published.

## Internal contributors

- Work on a task branch; never push to `main`.
- Pin every `uses:` to a full commit SHA with a `# vX.Y.Z` comment.
- Keep pack-only files (tests, docs, tooling that must not render into
  consumers) in `copier.yml` `_exclude`.
- Follow [docs/compatibility-policy.md](docs/compatibility-policy.md) for any
  change to manifest fields, workflow inputs or defaults.
- Run the affected checks before pushing (`docs/agent-validation.md`).
- Everything merged here is published under Apache-2.0. Do not add code that
  must stay proprietary, or code owned by a client or another company.
