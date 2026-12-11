# Allowlisting the pack's plugin marketplace in managed settings

Claude Code plugins can ship hooks, and hooks run on the developer's machine with that developer's
credentials. Pin the Pack marketplace to a reviewed commit and use the managed allowlist to control
which marketplace sources Claude Code can load.

## Recommended managed settings

Put this in the organisation's managed settings file (deployed by MDM or your device tooling, not
committed to a repository; see Anthropic's Claude Code settings documentation for the file
location per OS):

The example pins the commit behind `v1.25.1`. Marketplace SHA pins require Claude Code v2.1.324 or
later. See the [marketplace source reference](https://code.claude.com/docs/en/plugins/marketplace-reference#fields-by-type).

```json
{
  "strictKnownMarketplaces": [
    { "source": "github", "repo": "Manolii-org/ai-starter-pack", "ref": "321810f558463b2363d3372d669efcd3ea8283ec" }
  ]
}
```

- `strictKnownMarketplaces` is an allowlist. With it set, users and repositories cannot add other
  marketplaces. Add each additional marketplace your organisation approves.
- To keep `@skills-dir` plugins from user and project skills directories available, add
  `{ "source": "skills-dir" }` to the allowlist and leave `strictPluginOnlyCustomization` unset.
- An empty list (`[]`) blocks all marketplaces.
- Leave it unset only if you accept that any repository can introduce a marketplace.

## Repository-level discovery

Repositories may still declare the marketplace in `.claude/settings.json` so it is offered to
developers:

```json
{
  "extraKnownMarketplaces": {
    "manolii": {
      "source": { "source": "github", "repo": "Manolii-org/ai-starter-pack", "ref": "321810f558463b2363d3372d669efcd3ea8283ec" }
    }
  }
}
```

`extraKnownMarketplaces` proposes the marketplace. The managed allowlist must match the source,
repository and commit SHA. To roll out a new release:

1. Resolve the release tag to its full commit SHA. Review that commit and add a separate
   `strictKnownMarketplaces` entry for it alongside the current entry.
2. Change `extraKnownMarketplaces` to the approved commit in each repository. With automatic updates
   disabled, run `/plugin`, open **Marketplaces**, select `manolii` and choose **Update marketplace**.
3. Remove the old managed entry after confirming repositories have moved and their plugins load.

## Why pinning matters for this pack

- Consumers tracking `main` can receive new commits on refresh. Consumers with a commit pin
  advance when they select a new approved SHA and refresh the installed plugin.
- `.github/CODEOWNERS` assigns owners to plugin and registry hooks. The managed allowlist limits
  marketplace installation to the approved source and ref.
- Install plugins from an approved release.

Exact key names and file locations are defined by Claude Code and can change; check the current
Claude Code settings documentation before deploying.
