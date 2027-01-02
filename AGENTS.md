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
<!-- Generated from platform/framework/skills/adaptable-development/SKILL.md; policy 1.0.3; sha256 f48398988f0db87dcb90b9b2a586cea11e13b941748ca83541e0fc903f28e7c1. -->

# Adaptable development and design fidelity

Build the current approved feature so likely changes stay local. Scale preparation and verification to the impact of the work; keep trivial unrelated edits proportionate.

Treat a supplied approved design as the visual acceptance contract. Match it pixel by pixel at its reference viewports and states. Reuse must support that appearance. A material visual departure requires a compelling, evidenced reason and explicit resolution of any conflict with the approved experience.

Inspect and build on existing components, modules and contracts. Share implementations when their meaning and behaviour match; keep genuine product and industry differences explicit.

Give expected variation an appropriate home: scoped themes and tokens for presentation; content/templates for wording, assets, prompts and communications; validated configuration for supported options; domain modules for differing business rules; adapters for providers.

Preserve stable identifiers, existing defaults, configuration precedence, stored data and consumer contracts. Existing fallback or error behaviour must not change incidentally during structural work. Respect product, tenant, ownership and data boundaries.

Prefer small, understandable boundaries. Introduce packages, generic engines or infrastructure when concrete reuse and lifecycle needs justify them.

For design handoffs, new features and substantial redesigns, read the installed `design-feature-adoption` skill first. Reconcile approved intent, map real dependencies, identify shared versus variable behaviour, and verify visual fidelity and functionality.

For existing-app refactoring or staged cutovers, including retiring old paths, read the installed `compatibility-improvement` skill first. Establish the baseline, map affected consumers and verify that journeys, outputs and in-flight work remain compatible.

For material changes to shared boundaries, exercise one representative variation with proportionate existing tooling. Briefly record customisation locations, evidence, limitations and deferred work. Proceed through the authorised stage using the repository's current release rules.

Own authorised delivery through actionable feedback, CI repair, independent current-head review, protected merge and requested post-merge checks. Keep one owner and original commitments. On qualified hosts, use native queued continuation; pause external waits, retain a checkpoint and accepted wake, and bound unchanged recovery. Preserve permissions, budgets and human holds. Verify actual actions and outcomes; notification delivery alone is insufficient. Report unavailable continuation as infrastructure. Use installed `autonomy-follow-through` for detailed host rules.

<!-- ai-starter-pack:development-policy:end -->

# AGENTS.md — Multi-Agent Routing

This document defines how AI agents interact with this repository.

## Agent Types

| Agent | Access Level | Purpose |
|-------|-------------|---------|
| **Claude Code (primary)** | Full read/write | Development, debugging, implementation |
| **CodeRabbit** | PR read | Automated code review on pull requests |
| **Gemini Code Review** | PR read | Secondary automated code review |
| **Sub-agents** | Scoped per definition | Parallel task execution (see `.claude/agents/`) |
| **memory-protocol** | `.ai/memory/` JSONL files | Read/write memory with correct formatting (haiku) |
| **session-retrospective** | `.ai/memory/retrospectives/` | Stop-hook capture; `failure_class` taxonomy; KL-optional |
| **insight-miner** | `.ai/memory/` JSONL files | Surface patterns and promotion candidates (sonnet) |
| **pr-classifier** | PR diff (read) | Triages PR diff → routing manifest for skills/agents (haiku) |
| **diff-reflex** | Uncommitted diff (read) | Lightning pre-commit self-review — CRITICAL issues only (sonnet) |
| **review-internal** | Repo files (read) | Code review for own-repo PRs — correctness + OWASP Top 10 (haiku) |
| **architecture-impact** | Codebase (read) | Downstream caller count, god-node detection, breaking change risk (sonnet) |
| **ci-fixer** | CI logs + diff (read-only) | CI failure diagnosis and scoped fix proposal — propose-only (sonnet) |
| **security-deep-dive** | Codebase (read) | SAST finding triage with true-positive likelihood scoring (sonnet) |
| **systems-consistency** | Deploy surface (read) | Cross-file deployment invariant checks (sonnet) |
| **judge** | Candidates + GitHub | Final PR review filter — 4-gate, only agent that posts to GitHub (sonnet) |
| **orchestrator** | Scoped per task | Multi-step DAG coordinator for parallel sub-agent tasks (sonnet) |

## Tool Routing

Agents use tools in this priority order:

1. **HTTP MCP servers** (preferred — work in web sessions)
   - GitHub MCP, Context7, Vercel MCP
   - Configured in `.mcp.json`

2. **Stdio MCP servers** (fallback — require local process)
   - Neon, Sentry, Stripe, etc.
   - Add to `.mcp.json` when needed

3. **CLI tools** (last resort)
   - `git`, `gh`, `npm`/`pnpm`, `curl`
   - Via Bash tool

Claude Code may record `InstructionsLoaded` receipts (`docs/instruction-load-observability.md`).
Codex and Cursor do not emit that host event; do not invent one.

## Security Boundaries

### Allowed
- Read any file in the repository
- Edit/write files in the repository
- Run build, test, lint, typecheck commands
- Access configured MCP servers
- Create branches and push to feature branches
- Create pull requests

### Denied
- Direct push to `main`/`master` branches
- `rm -rf /` or recursive deletion of root paths
- `git push --force` (use `--force-with-lease` if needed)
- `git reset --hard` without explicit user approval
- `git clean -f` without explicit user approval
- `git branch -D` without explicit user approval
- Hardcoding secrets in any file
- Skipping git hooks (`--no-verify`)
- Disabling required checks, secret scanning or tenant boundaries as an incidental workflow change

Authorized workflow changes may be implemented, validated, independently reviewed
and merged autonomously. Existing task and merge authorization persists; the file
being a workflow does not require another human approval. Respect remote branch
protection and fix actionable findings before merging.

**This repository is PUBLIC** — enforced by `registry-lint.py` (CI):
- Content under `registry/<universe>/`, `registry/repo/`, or
  `registry/personal/` beyond `scope.yaml` (universe content lives in
  per-org private mirrors; see docs/registry.md § Public-repo boundary)
- Private-repo slugs or infrastructure identifiers anywhere in the repo
  (PACK-SURFACE check; ratchet allowlist `registry/pack-surface-allowlist.txt`)
- Customer data, internal URLs/hostnames, or credentials anywhere — ever.
  Committing to this repo publishes to the world permanently, history
  included.

### Database Rules
- No direct production database access without explicit approval
- All queries must be parameterized (no string interpolation)
- Migrations require rollback plans
- Use explicit timeouts on all external calls (`AbortSignal.timeout()` in JS/TS, `timeout` in Bash/curl, `asyncio.timeout()` in Python)

## CI cost (GitHub Actions minutes)

See `docs/ci-cost-conventions.md`. Deterministic source classification and SAST
run on drafts without model credentials. Optional review routing, specialists,
broad agents and Judge remain explicitly non-draft. Require classification
success before SAST or optional work; model reviews also require routing success.
Autofix is not draft-gated. Do not add `paths` / `paths-ignore` on PR
Assessment (`converted_to_draft` is filtered too and cannot cancel in-flight
LLM/SAST). Do not add unfiltered browser/`supabase start` PR workflows;
extract `gh run list` wait loops to `scripts/ci/` with a fake-`gh` test.

## Sub-Agent Invocation

Sub-agents are defined in `.claude/agents/` and invoked via the Agent tool:

```markdown
# Example: Spawn diff-reflex for pre-commit check
Agent(subagent_type="diff-reflex", model="sonnet",
  description="Pre-commit self-review",
  prompt="Review this diff for CRITICAL issues only:\n\n<git diff HEAD>")
```

### PR Assessment Pipeline

The full PR review pipeline runs automatically via `.github/workflows/pr-assessment.yml`:

```
pr-classifier → [specialist skills in parallel] → [broad agents if depth=broad] → judge
```

Trigger it manually for any staged diff:
```bash
python3 scripts/run-pr-classifier.py --diff <(git diff HEAD) --title "PR title"
```

### Parallel Execution
Multiple sub-agents can run in parallel for comprehensive verification:

```markdown
Spawn IN PARALLEL:
1. diff-reflex — flag CRITICAL issues in the diff
2. review-internal — full review for correctness + security
3. architecture-impact — check breaking change risk
Wait for all results. Block commit if any CRITICAL or ERROR findings.
```

## Review Integration

During an ongoing delivery task, a request to report the new head SHA is a
progress update. Continue review, repair, merge and requested post-merge checks.
A push or migration rename does not transfer ownership. Preserve unfinished
commitments and verify a real wake or accepted durable handoff before claiming
background monitoring. Honor explicit stop, handoff and implementation-only
instructions. See `docs/agent-release-experience.md` for the target release
contract; owning deployment controls remain in force until qualified adoption.

For authorized agent-managed work, review publication format alone must not add a
human gate. Apply `.claude/skills/autonomy-follow-through/review-evidence.md`:
verified current-head independent automated review can satisfy review without a
formal Approve click; empty acknowledgements and incomplete reviews cannot.
Preserve required checks, findings, explicit human holds and native merge queues.


### CodeRabbit
- Automatically reviews all PRs
- Comments are actionable — address or reply explaining why not
- Use `/pr-resolve` to address review comments

### Gemini
- Secondary review perspective
- Focus on logic errors and edge cases

### Human Reviewers
- Always highest priority
- Address all human review comments before bot comments
