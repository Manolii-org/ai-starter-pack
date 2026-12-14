# Plugin identity: `framework@manolii` (`manolii-framework` is deprecated)

**Decision (2026-12-10):** the Claude Code plugin's single identity is the registry plugin
**`framework`** in the `manolii` marketplace (`framework@manolii`, source
`registry/platform/framework`). `docs/registry.md` already names it the go-forward home.

**`manolii-framework@manolii` is a deprecated alias.** It is generated from the same content and
stays installable until **2027-06-30**. After that date it is removed from
`.claude-plugin/marketplace.json` in a minor release, with a CHANGELOG entry and a cross-org notice.

| | `framework` (use this) | `manolii-framework` (deprecated) |
|---|---|---|
| Marketplace entry | `framework`, source `./registry/platform/framework` | `manolii-framework`, source `./plugin/manolii-framework` |
| Enable | `"enabledPlugins": {"framework@manolii": true}` | `"manolii-framework@manolii": true` |
| Commands | `/framework:*` | `/manolii-framework:*` |
| Removal | n/a | 2027-06-30 |

## Migrating a consumer

1. In `.claude/settings.json`, replace `"manolii-framework@manolii": true` with
   `"framework@manolii": true` under `enabledPlugins`. The marketplace entry
   (`extraKnownMarketplaces`) does not change.
2. Replace `/manolii-framework:` with `/framework:` in any docs or prompts that invoke commands.
3. Do not enable both at once: the skills and agents would be listed twice.

`.claude/settings.json` is a locked file in some repositories (for example master). There, the
change goes through the owner's settings process, not an agent edit.
