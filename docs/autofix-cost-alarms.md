# Autofix cost alarms (OSS / proxy)

Portable guidance for universes that run pack Autofix with `provider_mode=proxy`
(LiteLLM). Do **not** hardcode secrets; discover names from Doppler (names-only)
and wire alerts to existing telemetry.

## Contract

- Autofix control-plane stays on **GitHub-hosted** runners (`ubuntu-latest`).
- Per-PR successful-fix cap: `max_successful_fixes` (default `1`) on
  `pr-autofix-loop-reusable.yml` — required before enabling Autofix on a product
  repo.
- Dual-ownership XOR: pack Autofix+relay **or** master Autofix+`auto-address-review.yml`,
  never both (`scripts/lint-autofix-xor.py`).

## Recommended alarm path (Buro / LiteLLM)

1. **Proxy spend** — LiteLLM + Langfuse (when enabled on the universe proxy).
   Typical Doppler names (verify live; do not invent):
   - `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`
   - LiteLLM master / proxy URL vars already required by `provider_mode=proxy`
2. **Workflow budget exhaustion** — Autofix posts
   `<!-- pack-autofix:budget-exhausted -->` when the per-PR `[autofix]` commit
   cap is hit. Alert on that marker or on repeated skips.
3. **Optional mesh** — OSS-safe dead-agent / spend telemetry is optional and must
   not block enablement (see product-repo ADR gates).

## Subscription-first pilot

Bind the optional paid backup to the approved pilot by setting
`AUTOFIX_OPENROUTER_REPOSITORY_ID` to its numeric GitHub repository ID. Configure one organisation-wide OpenRouter key in the owning
Doppler workspace. Use its normal Actions sync. Do not use a separate
allowance per repository. Leave `AUTOFIX_OPENROUTER_ENABLED` disabled until
the owner verifies the shared daily cap.

```yaml
with:
  provider_mode: subscription_first
  max_successful_fixes: '1'
secrets:
  CODEX_SUBSCRIPTION_AUTH_JSON: ${{ secrets.CODEX_SUBSCRIPTION_AUTH_JSON }}
  MUSE_CODE_SUBSCRIPTION_KEY: ${{ secrets.MUSE_CODE_SUBSCRIPTION_KEY }}
  OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
  GH_PAT: ${{ secrets.MN_GH_AUTOMATION_TOKEN }}
```

The controller checks OpenRouter's key metadata before a paid request.
The provider must enforce a daily limit no greater than $19 (95% of
$20). At least $2 must remain under that limit, including current daily
usage. A missing limit, weekly reset, ambiguous response or failed gate
stops the run. Concurrent calls share the provider-side limit. The reserve
is an admission estimate. Check provider billing for actual spend.

The paid call uses only the OpenRouter chat completions endpoint and
`deepseek/deepseek-v4.1-flash`, with at most 4,096 output tokens and
no tools. Neither the legacy model input nor a proxy key supplies this leg.
Existing proxy and direct callers remain on their pinned releases until
their owners migrate them. Keep legacy paid callers disabled.

### GitHub token

`GH_PAT` on the reusable, and `MN_GH_AUTOMATION_TOKEN` on the standalone
`pr-autofix-loop.yml`, are naming conventions, not maintainer-issued
credentials. Each tenant fills them with **its own** token, scoped to its own
repositories. When unset, Autofix uses the job's `GITHUB_TOKEN`; its pushes
then do not trigger `pull_request` workflows.

Data boundary: in proxy mode, everything the agent puts into a model request
goes to that endpoint. At minimum that includes the PR diff and body, review
comments, CI log excerpts, repository files the agent reads, GitHub metadata,
and the output of commands and tools it runs. Whether the endpoint forwards
requests to upstream providers, and which ones, depends on the endpoint and its
routing settings. Check its retention, region and provider-routing policy
before enabling it.

## Tenants without LiteLLM / Langfuse

The "Recommended alarm path" above assumes a LiteLLM proxy with Langfuse
traces. Tenants that call a provider directly (`provider_mode: anthropic`) or
through a non-LiteLLM proxy have no pack-side spend telemetry. Set the alarm
where the money is spent:

- a **provider-side spend limit or budget alert** on the API key or workspace
  used only by Autofix (one key per purpose makes the alert attributable);
- the workflow-side signals still apply: the
  `<!-- pack-autofix:budget-exhausted -->` marker, `[autofix]` commit counts,
  and the job's runtime cap (`timeout-minutes: 30`).

## Operator checklist

- [ ] Doppler names enumerated (never paste values into chat or YAML).
- [ ] Langfuse project (or equivalent) receives LiteLLM traces for Autofix model
      aliases used by the caller (`model:` input).
- [ ] Alert threshold set (daily/weekly) appropriate to universe size.
- [ ] `max_successful_fixes` left at `1` unless an operator raises it knowingly.
- [ ] `scripts/lint-autofix-xor.py` green on the consumer repo.

## Non-goals

- Do not copy master's ~2k-line Autofix ledger into the pack.
- Do not route Buro Autofix through Manolii KL or master copy-sync.
