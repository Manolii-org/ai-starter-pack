# Allowlisting the pack's plugin marketplace in managed settings

Claude Code plugins can ship hooks, and hooks run on the developer's machine with that developer's
credentials. An organisation that installs the pack's plugin should therefore pin which marketplaces
Claude Code may load, rather than allowing any marketplace a repository names.

## Recommended managed settings

Put this in the organisation's managed settings file (deployed by MDM or your device tooling, not
committed to a repository; see Anthropic's Claude Code settings documentation for the file
location per OS):

```json
{
  "strictKnownMarketplaces": [
    { "source": "github", "repo": "Manolii-org/ai-starter-pack", "ref": "v1.25.1" }
  ]
}
```

- `strictKnownMarketplaces` is an allowlist. With it set, users and repositories cannot add other
  marketplaces. Add each additional marketplace your organisation approves.
- An empty list (`[]`) blocks all marketplaces.
- Leave it unset only if you accept that any repository can introduce a marketplace.

## Repository-level discovery

Repositories may still declare the marketplace in `.claude/settings.json` so it is offered to
developers:

```json
{
  "extraKnownMarketplaces": {
    "manolii": {
      "source": { "source": "github", "repo": "Manolii-org/ai-starter-pack", "ref": "v1.25.1" }
    }
  }
}
```

`extraKnownMarketplaces` proposes the marketplace. The managed allowlist must match the source,
repository and release ref. To roll out a new release:

1. Add a separate `strictKnownMarketplaces` entry for the new ref while keeping the old entry.
2. Change `extraKnownMarketplaces` to the new ref in each repository. With automatic updates
   disabled, run `/plugin`, open **Marketplaces**, select `manolii` and choose **Update marketplace**.
3. Remove the old managed entry after confirming repositories have moved and their plugins load.

## Why pinning matters for this pack

- Consumers tracking `main` can receive new commits on refresh. Consumers with a release ref
  advance when they select the approved ref and refresh the installed plugin.
- `.github/CODEOWNERS` assigns owners to plugin and registry hooks. The managed allowlist limits
  marketplace installation to the approved source and ref.
- Install plugins from an approved release.

Exact key names and file locations are defined by Claude Code and can change; check the current
Claude Code settings documentation before deploying.
