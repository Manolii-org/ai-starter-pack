# Compatibility and deprecation policy

## What is versioned

| Surface | Version | Where |
|---|---|---|
| Pack release | semver `vX.Y.Z` git tag | tags on this repository |
| Manifest file format | `version: 1` (major) + `schema_version: "1.N"` (minor) | `ai-manifest.yaml`, `schemas/ai-manifest.schema.json` |
| Reusable workflow inputs/outputs | follows the pack release | `.github/workflows/*-reusable.yml` |
| Plugin identity | marketplace id + plugin name | `.claude-plugin/marketplace.json` |

## Manifest schema semver

- **Major** (`version`). A breaking change to the manifest format raises
  `version` and ships with a migration note and a release in which both majors
  resolve. The resolver refuses an unknown major (fail closed).
- **Minor** (`schema_version`). Additive only: new optional fields with a
  default that preserves earlier behaviour. A manifest without
  `schema_version` is `1.0`. Every 1.x resolver release keeps resolving every
  earlier 1.x manifest; `tests/test_ai_manifest_schema_minor.py` proves that
  the v2.0.0 manifest still resolves.
- **Unknown minor fails closed.** A manifest that declares a minor this
  resolver does not know (for example `"1.2"` read by a 1.1 resolver) is
  refused with an upgrade message rather than read partially.
- A 1.1 field used without `schema_version: "1.1"` is refused, so older
  resolvers are never handed a manifest whose meaning they would ignore.

### Schema 1.1 fields (all optional)

| Field | Values | Default |
|---|---|---|
| `channel` | `stable`, `edge` | `stable` |
| `profile` | lowercase slug | none |
| `extension_points` | unique dotted ids, e.g. `ci.extra-checks` | none |
| `platform_connection` | `{enabled: bool, features: [slug]}` | disabled |

`platform_connection.enabled` must be the boolean `true` to turn the
connection on; any other value means off. See
[platform-connection.md](platform-connection.md).

## Pack releases

- **Patch**: fixes with no input, output or default change.
- **Minor**: additive inputs, outputs, files or manifest minors.
- **Major**: removed or renamed inputs, changed defaults, removed files,
  or a manifest major.

Every immutable pack release publishes machine-readable metadata. For a
release in major line `X`, `supported_reader_range` is `>=X.0.0 <(X+1).0.0`
and `minimum_compatible_consumer.pack_release` is `vX.0.0`: those consumers
can use the documented in-line upgrade path without crossing a breaking pack
boundary. This is separate from the security-support window below and from
manifest schema compatibility, which the metadata states independently.

## Deprecation

1. Announce in `CHANGELOG.md` and the release notes, naming the replacement
   and a removal date at least **90 days** and **one minor release** away.
2. Keep the old surface working until that date; emit a warning where code
   exists to emit one.
3. Remove only in a major release, after the date.

Current deprecations:

| Surface | Replacement | Removal not before |
|---|---|---|
| Plugin id `manolii-framework` | `framework@manolii` | 2027-06-30 |

## Support window

The latest major receives fixes. The previous major receives security fixes for
90 days after the next major ships. See [support-boundaries.md](support-boundaries.md).
