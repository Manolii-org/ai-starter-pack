<!-- agent-validation:begin -->

## Validate candidates in the coding session

Before the first edit, inspect the integration branch, owning instructions,
guarded paths, generators and affected callers. Keep required CI names,
fork isolation, secret scanning and production approvals intact.

Before pushing a candidate, run:

```bash
python3 scripts/agent-check.py --provision --provider codex
```

Use your actual provider (`claude`, `cursor`, `codex`, `devin` or `amp`).
Keep owner `config/agent-checks.json` aligned with CI/toolchains.
Missing tools or failed installs mean incomplete validation. Run explicitly
until this host has a hook-execution receipt; files alone prove no hook ran.

Keep intermediate commits local when the task does not need a remote preview,
an independent review or an explicit checkpoint. Validate the affected candidate
against its owning integration base, then batch fixes into one push. Run focused
tests after edits and add regression tests for recurring defects.
`agent-check` exposes `AGENT_CHECK_BASE` to check commands. When the validator
supplies it, the value is the resolved commit of the selected integration ref;
an explicit `--base` overrides an inherited value, while an inherited exact event
base is otherwise preserved. One precedence exception: a check's own configured
`env.AGENT_CHECK_BASE` always wins for that check, `--base` included, because
check configuration applies over the supplied environment. The validator adds it
only to check execution and cache identity, not to dependency setup provisioning.
Independently review settled diffs,
contracts, generated files and seams once at required scope/tier. Open ready only
with a passing exact-head `agent-check` receipt, no expected pushes and no
multi-repo/provider iteration. Else draft until final-head Fast Tier + secret scan
pass. Run draft-skipped lanes on `ready_for_review`; honor owner feature/release lanes.

Local receipts are reusable only for matching inputs, commands and tools;
they grant no merge or protected-path authority. Run any additional owning
preflight/review gate. Classify recurring infrastructure failures separately
from source defects. Fix CI or tooling you can change (workflows, scripts,
retries, timeouts, caches) in a scoped infrastructure change through the normal
review and merge gates, instead of re-pushing product code; escalate only what
needs access you lack. The originating task owns the PR through review and
merge. A qualified wake re-reads the current head and collects failed checks and
unresolved findings once. Batch the repair locally, then validate and publish
that head once. If a handoff is necessary, require an accepted continuation
receipt before a second owner acts. Recheck the candidate when its base or
inputs change. Measure time to first green and merge, pushes per PR, and total
agent, workspace and CI cost.

Reusable results also bind the effective execution environment without recording
its values. Keep the ignored private cache key and dependency state local; do
not upload them. Candidates containing symlinks still run their checks, but
cannot reuse or save a cached PASS based only on Git's link text. Tracked files
with Git filter attributes block local validation before selection or cache reuse;
filtered working files require a raw-input adapter to validate their actual bytes.

Declared dependency readiness binds regular file bytes rather than relying on
timestamps. Tool-cache exclusions stay excluded. Unsafe/external links, special
files and bounded-scan limits disable setup/PASS reuse; fresh provisioning and
checks still run. The cache walker never reads file bytes or directory entries
outside the owning repository. Dependency identities use the private cache key
and remain in local evidence.

Ignored dotenv identities share the dependency walk's entry and byte ceilings
across the selected working directories. Exhaustion is recorded as an unknown
(`null`) dotenv identity, disables PASS reuse and still permits fresh checks.
File payloads are streamed and oversized files are refused before reading.
Text-only attributes on a proven LF checkout need no filtered Git comparison;
explicit EOL, ident, encoding and global CRLF conversions remain checked.

The portable `READY_IDENTITY_CONTRACT` is `agent-ready-content/v3`; its hash
domain separates earlier readiness evidence without changing receipt schemas,
the CLI or the optional private-key call interface.

Directory membership and physical identity are checked again after each subtree.
Directory timestamps detect drift during a walk but never enter the persisted
directory digest. Cached and freshly executed PASS results both recheck source,
declared dependencies, dotenv and tool identities before publication. These are
bounded repeated observations, not an atomic filesystem snapshot: concurrent
writes that occur after an observation or fully reverse between observations
cannot be ruled out. Observable changes fail closed.

Execution and explicit-layout installation take an advisory lock for the local
checkout (the checkout directory on POSIX; a state lock file byte-lock on
Windows). An overlapping invocation holds before it can replace or
remove another run's receipt. Separate worktrees continue independently.
Setup runs with `UV_LINK_MODE=copy`, so Python environments in two checkouts
never share files through uv's cache. A recipe's own `env` can override it.
Planning remains read-only. Cached and fresh passes both require any local
recovery journal to be complete when the receipt is published.

The explicit-layout installer and validator share a 32 MiB recovery journal
limit. The installer checks the largest possible journal before replacing any
managed files. Keep an older oversized journal private and have the checkout
owner verify its status and installed file state before archiving a completed
record. Keep prepared records in place until the owner reconciles the install.

Install only on an isolated task branch. The installer preserves the owner's
integration `base` and optional `protected_branches`, including the current
recipe when a replacement is supplied. Policy sync keeps every previously
managed Claude instruction surface current and preserves other owner prose.

This block is generated from `docs/agent-validation.md` by
`python3 scripts/sync-agent-validation.py`; `--check` detects surface drift.

<!-- agent-validation:end -->

<!-- ai-starter-pack:development-policy:begin -->

@.claude/skills/adaptable-development/SKILL.md

<!-- ai-starter-pack:development-policy:end -->

# {PROJECT_NAME}

> **Auto-generated from [AI Starter Pack](./README-STARTER-PACK.md)** — customize all `{PLACEHOLDER}` sections below.

## Stack

{List frameworks, database, ORM, and key dependencies with versions. Example:}

- Runtime: Node.js 20
- Framework: {Next.js 15 | Express | Fastify | etc.}
- Language: TypeScript 5.x
- Database: {PostgreSQL (Neon) | Supabase | SQLite | etc.}
- ORM: {Drizzle | Prisma | Knex | etc.}
- Testing: {Vitest | Jest}
- Package Manager: {pnpm | npm}

## First Session Setup

If `.ai/setup-complete` does not exist in this project, run `python3 scripts/first-run-setup.py` before doing anything else.

Setup configures four optional features:
- **OSS model routing** — routes haiku/sonnet tasks to open-source models (saves 60–80% on API costs)
- **Langfuse OTEL telemetry** — cost/latency tracking dashboard
- **Browserbase cloud browser automation** — external-site scraping and form automation
- **Remote memory backend** — KL-compatible MCP server for persistent cross-session memory (v3.x multi-tenant model: tenant_id + project closure tables + mcp_apps registry)

After setup completes, re-read this file — your configuration choices may add steps to this document.

## Architecture

{Describe directory structure, key patterns, and data flow. Example:}

```text
src/
  app/           # Next.js app router
  lib/           # Shared utilities and business logic
  components/    # React components
  types/         # TypeScript type definitions
  db/            # Database schema, migrations, queries
```

**Key patterns:**
- {Server actions for mutations}
- {API routes for webhooks and external integrations}
- {Background jobs via Inngest/BullMQ/etc.}

## Commands

```bash
# Development
{pnpm dev}                    # Start dev server

# Validation
{pnpm typecheck}              # TypeScript check
{pnpm lint}                   # ESLint
{pnpm test}                   # Run tests
{pnpm build}                  # Production build

# Database
{pnpm db:generate}            # Generate migrations
{pnpm db:migrate}             # Apply migrations
{pnpm db:studio}              # Database UI
```

## Critical Rules

> These rules are non-negotiable. See `.claude/persistent-instructions.md` for the full list.

1. Never hardcode credentials — all secrets from environment variables
2. Validate all input at API boundaries with Zod
3. Run affected deterministic checks while iterating and the owning candidate validation before publication; reuse only matching complete receipts
4. Use `AbortSignal.timeout()` for all external HTTP calls
5. Fix root causes, not symptoms — every fix needs a `Root cause:` explanation
6. Every API route needs a security marker: `// PUBLIC:`, `// USER:`, `// ADMIN:`, `// WEBHOOK:`
7. Follow `docs/ci-cost-conventions.md` for GitHub Actions minutes: run deterministic PR source qualification on drafts and keep optional model reviews non-draft (keep `ready_for_review` and `converted_to_draft`); Autofix is not draft-gated; path-filter non-required browser/`supabase start` PR workflows; do not add `on.paths` to internally detect-gated e2e that might become required; extract `gh run list` wait loops to `scripts/ci/` with a fake-`gh` test; put shared `concurrency:` on the job that holds the lock, not a detect-only workflow
8. {Add project-specific rules here}

## Framework Rules

{Framework-specific conventions. Examples:}

- {Next.js: Use server components by default, client only when needed}
- {Next.js: Server actions for mutations, API routes for webhooks}
- {Drizzle: Explicit column selection, no `SELECT *` in user-facing queries}
- {Add your framework rules here}

## Known Gotchas

{Framework interaction issues, deployment constraints, common pitfalls. Examples:}

- {Neon: Connection pool limit is 10 — use pooled connection string}
- {Vercel: Serverless function timeout is 300s on Pro plan}
- {Next.js 15: `headers()` and `cookies()` are now async}
- {Add your gotchas here}

## Environments & Data

{One row per environment. An agent landing here with no other context must be able to answer "which database does staging use?" from this table alone. Example:}

| Env | Git ref | Platform | Database | Notes |
|---|---|---|---|---|
| prod | `main` | {Vercel project `x` \| Fly app `y`} | {Neon branch `main` \| Supabase ref `…`} | {promotion gate?} |
| staging | {`develop`} | {Vercel preview} | {persistent branch `staging`} | {sync mechanism} |
| preview | {PR branches} | {per-PR preview} | {ephemeral branch per PR} | {created/deleted by which workflow} |

**Branching model:** {one sentence: how DB branches map to git branches, and which workflow maintains the mapping}
**Footguns:** {e.g. never test against the prod URL; pooled vs session connection strings}

## Secrets

{Names only — never values. Example:}

- **Doppler project:** `{project-name}`, configs: `{prd, dev}`
- **Bootstrap:** {how a session loads secrets — hook, script, or `doppler run`}
- **Exceptions:** {secrets NOT in Doppler, e.g. `DATABASE_URL` via a platform integration}
- If this repo belongs to a larger ecosystem, its orchestrator repo documents the full secrets topology — link it here.
- **GitHub Actions secrets:** if `config/gha-secrets.yaml` exists, read `docs/gha-secrets-contract.md` before changing a Doppler sync, a Doppler secret or a GitHub Actions secret, and run `python3 scripts/check_gha_secret_contract.py --ack <owner/repo>` first (the change-time guard blocks the write otherwise).

## Quality Gate

Before every PR: follow `docs/pre-pr-quality-gate.md`. Six checks: diff self-review, doc↔code verification, tests for changed files, adversarial security tests, rewrite diffing, and config source-of-truth validation. Skipping this gate is the largest source of avoidable review cycles.

QA lanes (finalise gate at push/PR, `ui-smoke` on affected routes, preview/production smoke, launch personas): `docs/qa-framework.md`. Keep `config/agent-checks.json` recipes aligned with CI — the finalise gate runs them automatically.

## Skills

**Always invoke:**
- `conventions` — project coding standards
- `self-code-review` — review settled diffs before publication; use affected deterministic checks at checkpoints

**PR Assessment (invoked automatically by pr-classifier):**
- `test-adequacy` — flags changed functions with no test update
- `docs-fact-check` — verifies doc claims against actual code
- `migration-safety` — SQL migration safety (NOT NULL, transactions, rollbacks)
- `security-boundary-test` — adversarial test requirements for auth/isolation changes
- `shell-security` — curl timeouts, errexit guards, secret-passing patterns
- `scope-adherence` — flags off-scope files and single-call abstractions
- `config-completeness` — sibling parameter consistency in config/fly.toml/routing JSON
- `operational-readiness` — pre-ship checklist for infra/cron/alerting completeness
- `oss-model-compat` — validates OSS model compatibility for config changes

**Available:**
- `defense-in-depth` — security review patterns
- `database-optimization` — query performance patterns
- `test-driven-development` — TDD workflow
- `verification-before-completion` — task completion gates
- `browser-qa` — browser-based QA testing
- `exploratory-bug-bash` — advisory AI exploratory testing (tester-army/e2e) with planted-bug calibration; findings confirmed only by a deterministic test
- `python-error-handling` — Python diff review: bare-except, version compat, argparse
- `analytics` — weekly telemetry aggregation: tool usage, error rates, activity
- `curator` — skill lifecycle management: stale detection, overlap analysis
- `assess-model` — Model Change Protocol: 15-item checklist before adding/removing/re-routing any AI model
- `completeness-check` — invariant verification for multi-phase projects (advisory PASS/FAIL)
- `phase-gate` — gate before advancing a project phase (advisory PASS/FAIL)
- `systematic-debugging` — reproduce, isolate, identify, fix, verify
- `root-cause-tracing` — trace an error back to its originating cause
- `tool-design` — designing tool interfaces for AI agents
- `mcp-builder` — building Model Context Protocol servers
- {Add project-specific skills}

## Sub-Agents

**PR Assessment Pipeline:**
- `pr-classifier` — triages PR diff → routing manifest (haiku)
- `diff-reflex` — lightning CRITICAL-only pre-commit check (sonnet)
- `review-internal` — full code review for own-repo PRs (haiku)
- `architecture-impact` — downstream caller count + breaking change risk (sonnet)
- `ci-fixer` — CI failure diagnosis, propose-only (sonnet)
- `security-deep-dive` — SAST triage with true-positive scoring (sonnet)
- `systems-consistency` — cross-file deployment invariants (sonnet)
- `judge` — 4-gate filter, only agent that posts to GitHub (sonnet)
- `orchestrator` — multi-step DAG coordinator (sonnet)

**Available:**
- `performance-auditor` — bundle and query performance
- `deployment-verifier` — post-deploy health checks
- `incident-diagnostician` — production error triage
- `main-thread-executor` — Sonnet executor with quick-critic / work-critic sub-agent dispatch for quality gating (the native `advisor()` tool is disabled)
- `codex-adversarial` — governed adversarial review via the LiteLLM `sonnet` route
- `context-loader` — deep project memory synthesis from local .ai/memory/
- `infra` — infrastructure deploys, secrets health, worker management
- `prompt-hardener` — eval loop → winning prompt variant promotion → GitHub PR
- `test-hardener` — mutation-testing survivor elimination → test generation → PR
- `secrets-handler` — restricted-tier router for credential-bearing tool/MCP responses; returns sanitised summaries (sonnet, restricted_us_oss_ok clearance)
- `memory-keeper` — maintains the committed `.ai/memory/` knowledge base after significant sessions (haiku)
- Session retrospectives — `scripts/session-retrospective.py` (Stop: local JSONL under `.ai/memory/retrospectives/`; SessionStart `--mode inject`; PreCompact staging). Canonical memory path is `.ai/memory/` (`scripts/migrate-memory-path.sh` for `.claude/memory/` legacy).
- {Add project-specific agents}

## Commands

**Development:**
- `/tdd` — test-driven development loop (red → green → refactor)
- `/doctor` — session dysfunction detector, proposes CLAUDE.md rules
- `/drift-check` — agent routing lint + hook health + stale checkpoint detection
- `/reflect` — eval failure reflection and skill patch proposals
- `/watch-pr` — persistent PR monitoring loop (CI + reviews + conflicts)
- `/sprint-fan-out` — decompose goal into parallel worktree-isolated tasks
- `/investigate` — read-only multi-repo diagnosis, never mutates
- `/retro` — sprint retrospective from events.jsonl
- `/freeze` / `/guard` / `/unfreeze` — path guard management
- `/careful` — pre-action risk checklist for irreversible operations
- `/design-shotgun` — generate 4 UI mockup variants
- `/browse` — browser automation (Browserbase external, Playwright localhost)
- `/graphify` — codebase graph queries (call chains, god nodes)

## Knowledge Layer v3.x — Multi-Tenant Model

If your project uses the KL remote memory backend, these patterns apply (P0 Foundation, 2026-05-17):

- **`entity` parameter** — required on every `kl_*` call; maps to a Supabase project. Never use `tenant_id` directly.
- **`project_slug`** — logical isolation key for realm hierarchy (closure tables, migration 00059). Projects may have parent-child relationships traversable via `kl_get_project_tree`.
- **`mcp_app_id`** — your app should register in `mcp_apps` (migration 00065) with a namespace + capability manifest. Controls which data your app may read/write.
- **Bi-temporal facts** — use `kl_get_facts_at(entity, project_slug, as_of)` for point-in-time snapshots; `kl_assert_fact` for current truth.
- **New tools**: `kl_get_project_tree`, `kl_get_unclassified`, `kl_describe_schema`, `kl_list_tables`.
- **Immutable audit** — regulated entity writes use `audit_log_immutable` (append-only RLS, migration 00066).

See your platform's knowledge-layer access guide for full setup instructions.

## Persistent Instructions

See `.claude/persistent-instructions.md` for constraints that must survive context compression.
