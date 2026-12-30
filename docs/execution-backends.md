# Execution backends: terminology and wiring rules

This framework runs three execution systems that share vocabulary. Adding a
fourth (an interactive orb, a persistent reserve computer, or a disposable
sandbox job driven by your own orchestrator) must not blur them. The terms
below are reserved. Use the replacement terms for any new backend.

## Reserved terms

| Term | Reserved meaning | Use instead for new backends |
| --- | --- | --- |
| sandbox | A router vendor-cloud session: subscription billing, `share_with` sharing rule, router receipts | "orb" for an interactive agent machine, "reserve computer" for a persistent VM, "sandbox job" for a disposable run driven by your code |
| runner | A GitHub Actions self-hosted machine, addressed by `runs-on` labels and per-entity tenant labels | Never call an orb or VM a runner. It cannot take `runs-on` work |
| worker | The managed-CLI lane. Guarantee: workspace write access with no ambient GitHub token, no usage-priced API key, and no custom base URL | "job" or "session" for anything else. Orb work receives creator GitHub auth by design and never inherits this guarantee or its receipts |
| executor | Three live meanings: a per-finding choice, the vendored CLI executor, and the schema `suggested_executor` enum | Name the choice, the binary, or the field. Never bare "executor" for a backend |
| lane | Router lane, managed lane, or cost tier | Say which one, or use "execution backend" for the platform |
| adapter | A router clock. More than one clock adapter fails closed until an atomic claim exists | "Dispatch program" for self-hosted orb hosting, "driver" for your own SDK code |
| hosted | GitHub-hosted in runner vocabulary | "Amp-hosted", "self-hosted", and "GitHub-hosted" are three categories. Always qualify |
| reserve | Own-infrastructure last resort on the entity runner | A persistent VM on your own infrastructure may be a reserve computer. A vendor sandbox job is never reserve |

## Execution backend record

Record these values in handoff provenance (the open v3
`authenticated_provenance` object), never as new top-level fields. The v1/v2
schemas are closed (`additionalProperties: false`) and `suggested_executor`
is a closed enum.

- `execution_backend`: `amp-hosted`, `amp-self-hosted:<provider>`,
  `sprites-reserve-computer`, `vercel-sandbox-job`, `e2b-sandbox-job`, or
  `fly-runner`.
- `backend_size`: provider size or shape string.
- meter readings: billed minutes, memory, or CPU time, per backend meter.

## Wiring rules for any new backend

1. One router clock only. A new schedule, automation, or webhook that starts
   work registers in `config/automation-registry.yaml` outside the router.
   Vendor apps never act as the router clock.
2. Router providers are defined in code (`scripts/sandbox_router.py`), not
   YAML alone. A backend joins the router only with a create function, a
   session-id extractor, a closure path, and a reconciler matcher. Until
   then it runs as its own lane beside the router.
3. Reviewer independence: every authoring origin maps to its actual
   authoring provider in `scripts/ci/review_independence.py` (for example,
   `codex` maps to `codex`). Self-review is prevented by `reviewers()`
   excluding the author from the order, never by falsifying an origin
   mapping. An unmapped origin resolves to `unknown`, which the advisory
   lane holds only when `REVIEW_PROVIDER_FAILOVER_ENABLED=true`; that gate
   defaults to `false`, so an unknown origin does not hold by default.
4. Billing is a closed allowlist (`config/autonomy-billing-policy.yaml`).
   Each new meter shape needs a billing route, a budget line and spawn cap
   (`config/autonomy-executor-policy.yaml`), and cost alarms before it
   spends. The router allowance floor has no meaning on metered backends;
   define floor semantics per backend or exempt explicitly.
5. Secret-bearing packets never enter a vendor sandbox. Only a reserve
   computer on own infrastructure may take one, and only when the packet
   allows it. Restricted data goes to no model on any backend.
6. The local agent-check private cache key (`.ai/agent-checks/`) stays
   local. It is git-ignored and must also be excluded from orb snapshots,
   VM checkpoints, forks, and golden images.
7. Entity isolation applies to backends exactly as to runners: per-entity
   credentials, per-entity bills, and no shared secret scope across
   entities. Check the hosting platform's secret precedence before running
   entity work there.
8. Pack-surface discipline: public templates carry generic terms and
   placeholders only. Entity slugs, orgs, and project identifiers never
   enter template files.
