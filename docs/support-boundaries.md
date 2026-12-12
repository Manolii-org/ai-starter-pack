# Support boundaries

## Supported

- The latest pack major on the stable channel (newest plain `vX.Y.Z` tag).
- Consumers pinned by full commit SHA to a release tag commit.
- Rendering and upgrading through Copier as described in
  [install-upgrade-rollback.md](install-upgrade-rollback.md).
- The reusable workflows on GitHub-hosted runners.
- Running with no platform connection ([platform-connection.md](platform-connection.md)).

## Best effort

- The previous major: security fixes for 90 days after the next major ships.
- The edge channel (`main`): no compatibility promise between commits.
- Self-hosted runners: the workflows avoid runner-specific assumptions, but
  runner provisioning and hardening are the consumer's responsibility.

## Not supported

- Mutable refs (`@main`, `@v1`, branch names) in workflow callers.
- Local edits to files the pack manages, outside `copier update`.
- Forks that change workflow security, secret scanning or pinning rules.
- Hosted platform services (knowledge layer, LiteLLM proxy, mesh): they are
  optional and are not part of the pack's support commitment.

## How to get help

Open an issue on this repository for defects and documentation gaps. Report
vulnerabilities privately as described in [SECURITY.md](../SECURITY.md).
