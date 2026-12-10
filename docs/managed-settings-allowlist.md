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
    { "source": "github", "repo": "Manolii-org/ai-starter-pack" }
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
    "manolii": { "source": { "source": "github", "repo": "Manolii-org/ai-starter-pack" } }
  }
}
```

`extraKnownMarketplaces` only proposes a marketplace; under `strictKnownMarketplaces` it is
refused unless the managed allowlist also contains it.

## Why pinning matters for this pack

- A change to the pack's `main` branch or a release tag propagates to every consumer.
- Changes under `plugin/**/hooks/**` and `registry/**/hooks/**` require owner review
  (`.github/CODEOWNERS`), and release tags are protected by a ruleset. The managed allowlist is
  the consumer-side half of that control: it stops a lookalike marketplace from being used instead.
- Install plugins at a released version. Do not track `main`.

Exact key names and file locations are defined by Claude Code and can change; check the current
Claude Code settings documentation before deploying.
