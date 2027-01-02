# Reusable Workflows

Canonical home for AI Starter Pack reusable GitHub Actions workflows. Consumed via:

```yaml
uses: manolii-org/ai-starter-pack/.github/workflows/<name>-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
```

Frozen at v1 (additive=non-breaking; rename/remove/default-change=v2).

**Pin the full commit SHA of a pack release, with the version as a trailing
comment** (`@<sha> # vX.Y.Z`). A tag pin runs whatever the tag points at today,
with your secrets; a SHA cannot be moved. Renovate (via the
`github>Manolii-org/ai-starter-pack` preset) converts remaining tag pins and
proposes each release as one grouped, reviewed PR. `workflow-security-reusable.yml`
enforces SHA pins in your repo. Component tags (`email-capture-vX.Y.Z`,
`feature-controls-vX.Y.Z`) are not pack releases and never move `v1`; see
README § Tag namespaces.

Each pack release's job summary (`release-tag.yml` → *release security diff*)
lists what changed since the previous release in triggers, permissions, secrets
referenced, external `uses:`, event/input expressions inside `run:` and hosts —
read it before approving the grouped Renovate PR.

## Workflow security (`workflow-security-reusable.yml`)

```yaml
jobs:
  workflow-security:
    uses: Manolii-org/ai-starter-pack/.github/workflows/workflow-security-reusable.yml@<sha> # vX.Y.Z
    with:
      pack_ref: <sha> # vX.Y.Z — same commit as the uses: pin
```

Pass `pack_ref` explicitly: the scripts are checked out from that commit, so
they match the workflow you pinned. If `pack_ref` is empty the workflow falls
back to `job.workflow_sha`, and fails loudly if that cannot be resolved —
it never falls back to the pack's default branch.

Fails when any `uses:` in your workflows or composite actions is not pinned to a
full commit SHA — composite actions under `.github/actions/` and every local
action a workflow calls as `uses: ./<dir>`, wherever it lives (`allow_ref` takes newline-separated full-match regexes for
deliberate exceptions), and when actionlint reports errors. zizmor runs as a
ratchet against `zizmor_baseline` (default `config/zizmor-baseline.json`) when
that file exists, and report-only otherwise. Needs no secrets. Scanner
versions and hashes are pinned in `scripts/install-workflow-scanners.sh`.

To create the baseline (Linux x86_64, Python 3.12), use the scripts and
scanners from the **same pack commit** your `uses:` line pins, run from your
repository root:

```bash
PACK_SHA=<the commit SHA in your uses: line>
git clone --quiet https://github.com/Manolii-org/ai-starter-pack.git /tmp/pack
git -C /tmp/pack checkout --quiet "$PACK_SHA"
bash /tmp/pack/scripts/install-workflow-scanners.sh /tmp/pack-bin
python3 /tmp/pack/scripts/workflow-security-ratchet.py \
  --zizmor /tmp/pack-bin/zizmor --write-baseline
git add config/zizmor-baseline.json
```

Copier-rendered repos already have `scripts/workflow-security-ratchet.py`;
they still need the pinned zizmor from `install-workflow-scanners.sh`. Fix
findings rather than baselining them where you can; the baseline may only
shrink afterwards.

## Runner selection — opt into `ubuntu-slim` for light jobs

Every `runs_on` input defaults to `ubuntu-latest` and changing that default is a
v2 (breaking) change, so callers opt in explicitly. For jobs that are short
(<10 min), run no Docker daemon workload (`container:`, `services:`, `docker
build/run`), and need no `sudo` or heavyweight toolchains, pass
`runs_on: ubuntu-slim` — it bills at ~1/3 of ubuntu-latest per minute. The slim
image (>= 20260120) ships `gh`, `jq`, `yq`, Node 24 and cloud CLIs; it runs as
root with no `sudo` binary and enforces a 15-minute execution cap. Keep
`ubuntu-latest` (or a `CI_RUNNER_OVERRIDE`-aware expression) for docker,
sudo, or >10-minute jobs, and for anything that must keep full-toolchain
compatibility without re-verification.

## Deployment control-flow actions

Two step-level composite actions keep product-owned provider commands local while
sharing the receipt and pin-SHA controls introduced in v1.10.0:

```yaml
- id: resolve
  uses: Manolii-org/ai-starter-pack/.github/actions/resolve-held-promote-sha@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
  with:
    sha: ${{ inputs.sha }}

- uses: Manolii-org/ai-starter-pack/.github/actions/emit-deployment-receipt@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
  with:
    emit_when: alias-confirmed
    target_sha: ${{ steps.resolve.outputs.sha }}
    canonical_url: https://held.example.com
    migration_evidence_file: ${{ steps.migrations.outputs.receipt_evidence_file }}
    verify_workflow: .github/workflows/smoke-prod.yml
    verify_result: ${{ steps.smoke.outcome }}
    promote_run_url: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
    repo: ${{ github.repository }}
    rollback_mode: alias-promote
```

`resolve-held-promote-sha` rejects empty/non-40-hex pins and accepts only
`identical` or `behind` from `default-branch...sha`. It never substitutes
`GITHUB_SHA`. `emit-deployment-receipt` requires a final verification enum,
schema-validates against its vendored receipt schema, uploads the artifact for
30 days, then clobbers the `production-receipt` Release asset. Callers need
`permissions: contents: write`; a Release failure fails the calling job.
When known, callers may preserve the non-negative migration backlog count with
`migration_pending`; omitting it leaves the optional receipt field absent.

Database-backed adapters should instead pass `migration_evidence_file`, pointing
to a canonical v2 `migration` object produced by the adapter's existing ledger
check. The action then emits and validates a v2 receipt. It never queries a
database or starts another workflow, so adoption adds no deployment dispatch,
approval, runner job, or duplicate smoke. `migration_pending` and
`migration_evidence_file` are mutually exclusive.

The caller owns ordering: alias/apex confirm, non-job-killing smoke, receipt
action under `always() && !cancelled()`, then the final smoke-failure guard.
For `deploy-succeeded`, call the action only when the real deploy step succeeded;
never emit on a dry run. Complete examples for both modes live at
[`docs/examples/held-promote-receipts.yml`](../../docs/examples/held-promote-receipts.yml).

The `production-receipt` tag and canonical asset are a shared mutable pointer.
**Callers must serialize every invocation for a product** with their existing
promotion `concurrency` group and `cancel-in-progress: false`; a composite action
cannot declare job/workflow concurrency on the caller's behalf. Concurrent
receipt writers are unsupported and may not invoke this action.

## Two Forms

**Standalone:** Self-triggering (`on: push`, `on: pull_request`) — includes full trigger config. Use in a single repository.

**Reusable (`workflow_call`):** Caller owns triggers and path filters. Declare `on: workflow_call:` with explicit inputs/secrets. Caller provides `on:` block + `permissions:` + `secrets:` passing. Zero coupling to caller's trigger shape.

## Provider Wiring

Default: **Governed proxy** (`ANTHROPIC_BASE_URL` + `LITELLM_MASTER_KEY`).
`ANTHROPIC_BASE_URL` is the Messages compatibility wire, not a provider pin.
External consumers can explicitly opt into the existing Anthropic transport.
Assessment maps `provider_mode=proxy` to the supported `direct` runtime mode;
its committed external admission is still required. Proxy mode leaves the
trusted runtime's version-compatible default unset. A restrictive `CLIENT_AI_POLICY` flag alone remains a hold
until the owner declares a compatible route.

Guard-then-wire: Always validate secrets exist before wiring. Use this guard step FIRST:

```yaml
- name: Validate provider secrets
  env:
    PM: ${{ inputs.provider_mode }}
    AK: ${{ secrets.ANTHROPIC_API_KEY }}
    LK: ${{ secrets.LITELLM_MASTER_KEY }}
    PURL: ${{ inputs.litellm_proxy_url }}
  run: |
    if [[ "$PM" == "proxy" ]]; then
      if [[ -z "$LK" ]]; then echo "::error::proxy requires LITELLM_MASTER_KEY"; exit 1; fi
      if [[ -z "$PURL" ]]; then echo "::error::proxy requires litellm_proxy_url"; exit 1; fi
    else
      if [[ -z "$AK" ]]; then echo "::error::anthropic requires ANTHROPIC_API_KEY"; exit 1; fi
    fi
```

Post-guard env wiring:

```yaml
env:
  ANTHROPIC_API_KEY: ${{ inputs.provider_mode == 'proxy' && secrets.LITELLM_MASTER_KEY || secrets.ANTHROPIC_API_KEY }}
  ANTHROPIC_BASE_URL: ${{ inputs.provider_mode == 'proxy' && inputs.litellm_proxy_url || '' }}
```

## Input/Secret Matrix

Generated in the pack repository from each reusable's `workflow_call` schema
by `python3 scripts/gen-reusable-matrix.py`, a maintainer tool that is not
rendered into instances; `tests/test_reusable_matrix.py` fails the pack's CI
when it drifts. Pack maintainers edit the workflow, then regenerate — never this
table.


<!-- reusable-matrix:begin (generated by scripts/gen-reusable-matrix.py; do not edit) -->

| Workflow | Inputs (`name=default: type`; type shown when not string; `(req)` = required) | Secrets | Outputs |
|----------|--------|---------|---------|
| **autonomous-testing-readiness-reusable** | `declarations_path` (req), `pack_ref` (req), `require_state=designed`, `release_evidence_max_age_hours=24: number`, `product_revision=''`, `runs_on=ubuntu-latest`, `python_version=3.12` | none | `report` |
| **backup-kernel-validate-reusable** | `manifest_path` (req), `pack_ref=''` | none | none |
| **ci-reusable** | `runs_on=ubuntu-latest`, `node_version=24`, `package_manager=npm`, `pnpm_version=''`, `install_command=''`, `lint_command=npx eslint .`, `typecheck_command=npx tsc --noEmit`, `test_command=npm test -- --coverage`, `test_timeout_minutes=15: number`, `build_command=npm run build`, `build_timeout_minutes=15: number`, `audit_command=''`, `skip_lint=false: boolean`, `skip_typecheck=false: boolean`, `skip_test=false: boolean`, `skip_build=false: boolean`, `skip_security_audit=false: boolean` | none | none |
| **claude-md-contract-reusable** | `runs_on=ubuntu-latest`, `python_version=3.12`, `require_contract=false: boolean` | none | none |
| **codex-automation-request-reusable** | none | none | none |
| **codex-automation-worker-reusable** | `pack_sha` (req), `policy_path=.github/codex-automation.json`, `enabled: boolean` (req), `publish=false: boolean`, `review_independence=false: boolean` | `CODEX_AUTOMATION_DOPPLER_TOKEN` (req), `CODEX_AUTOMATION_PUBLISH_TOKEN` | `muse_fallback`, `muse_pr_number`, `muse_head_sha`, `muse_base_sha` |
| **complexity-advisory-reusable** | `runs_on=ubuntu-latest`, `python_version=3.12`, `extensions=py,ts,tsx,js,jsx`, `paths_ignore=''`, `ccn_threshold=10: number`, `max_annotations=10: number`, `pack_ref=''` | none | `activation`, `findings` |
| **coverage-ratchet-reusable** | `runs_on=ubuntu-latest`, `node_version=''`, `python_version=''`, `setup_command=''`, `install_command=npm ci`, `coverage_command` (req), `metric_command` (req), `baseline_file=.ci/coverage-baseline.txt`, `mode=enforce`, `require_baseline=false: boolean`, `fail_on_inert=false: boolean`, `auto_commit_baseline=false: boolean`, `cache_path=''`, `cache_key=''`, `timeout_minutes=30: number`, `job_timeout_minutes=65: number` | `GH_PAT` | `activation` |
| **e2e-playwright-reusable** | `runs_on=ubuntu-latest`, `node_version=24`, `workdir=.`, `install_command=npm ci`, `build_command=''`, `browsers=chromium`, `playwright_args_json=[]`, `test_env=''`, `artifact_name=''`, `artifact_paths=playwright-report/\ntest-results/\ne2e-artifacts/`, `retention_days=14: number`, `timeout_minutes=30: number`, `job_timeout_minutes=90: number`, `pack_ref=v1`, `classify_results=test-results/`, `fail_on_inert=false: boolean`, `journey_evidence_mode=off`, `expected_journeys=[]` | `E2E_TEST_USER_EMAIL`, `E2E_TEST_USER_PASSWORD`, `VERCEL_BYPASS_SECRET` | `journeys_verified`, `activation`, `test_failure_class`, `autofix_eligible`, `retryable` |
| **email-quality-reusable** | `pack_ref` (req), `profile_path=config/email-quality.json`, `sender_path` (req) | `UNSPAM_API_TOKEN` (req), `SENDER_TOKEN` | none |
| **fast-tier-reusable** | `gates` (req), `budget_minutes=5: number`, `job_timeout_minutes=15: number`, `runs_on=ubuntu-latest`, `max_parallel=10: number`, `checkout_fetch_depth=0: number` | none | `verdict`, `breakdown` |
| **integration-admission-reusable** | `config_path=config/integration-admission.json`, `component_map_path=config/component-map.json`, `base_sha` (req), `head_sha` (req), `installation_id` (req), `accepted_producer` (req), `pack_ref=''`, `evidence_bundle_json=[]`, `authenticated_evidence_json=[]`, `revoked_runs_json=[]`, `execution_environment=''`, `runs_on=ubuntu-latest`, `shadow=true: boolean`, `report_only=false: boolean`, `timeout_minutes=15: number` | none | `plan`, `verdict`, `full_validation_required` |
| **migration-run-gate-reusable** | `db_image` (req), `db_ports_json` (req), `db_env_json` (req), `db_options=''`, `migrations_env_json` (req), `workdir=.`, `adapter=alembic`, `python_version=3.12`, `runs_on=ubuntu-latest`, `install_command` (req), `setup_command=''`, `run_prefix=''`, `downgrade_steps=1`, `alembic_check=false: boolean`, `url_env_var=ALEMBIC_DATABASE_URL` | none | none |
| **muse-fallback-review-reusable** | `pr_number` (req), `head_sha` (req), `base_sha=''`, `base_scope=policy`, `codex_unavailable=false: boolean`, `codex_rc=''`, `codex_output_artifact=''`, `codex_output_file=codex-review-out.txt`, `key_doppler_project=''`, `key_doppler_config=''`, `model=''`, `runs_on="ubuntu-24.04"`, `pack_repository=Manolii-org/ai-starter-pack`, `pack_ref=''` | `MUSE_CODE_SUBSCRIPTION_KEY`, `MUSE_KEY_DOPPLER_TOKEN` | `selected`, `reason`, `reviewed` |
| **outcome-check-reusable** | `outcome` (req), `operation` (req), `summary` (req), `head_sha=''` | none | none |
| **pr-assessment-reusable** | `provider_mode=proxy`, `litellm_proxy_url=''`, `model=''`, `runs_on=ubuntu-latest`, `pack_ref=v1`, `trusted_sync_author_id=215220684: number`, `jev_judge_shadow=off`, `jev_entity=''` | `ANTHROPIC_API_KEY`, `LITELLM_MASTER_KEY`, `JEV_TYPESAFE_API_KEY` | none |
| **pr-autofix-execution-reusable** | `provider_mode=proxy`, `litellm_proxy_url=''`, `model=''`, `runs_on=ubuntu-latest`, `max_successful_fixes=1`, `trusted_agent_bots=''`, `variant` (req), `skip=''`, `pr_number=''`, `head_ref=''`, `head_sha=''`, `trigger_workflow=''`, `trigger_run_url=''`, `allowed_bots=''` | `ANTHROPIC_API_KEY`, `LITELLM_MASTER_KEY`, `GH_AUTOMATION_APP_PRIVATE_KEY`, `GH_PAT`, `MN_GH_AUTOMATION_TOKEN`, `LLM_API_KEY`, `CODEX_SUBSCRIPTION_AUTH_JSON`, `MUSE_CODE_SUBSCRIPTION_KEY`, `OPENROUTER_API_KEY` | `activation`, `publication`, `published_sha` |
| **pr-autofix-loop-reusable** | `provider_mode=proxy`, `litellm_proxy_url=''`, `model=''`, `runs_on=ubuntu-latest`, `max_successful_fixes=1`, `trusted_agent_bots=''` | `ANTHROPIC_API_KEY`, `LITELLM_MASTER_KEY`, `GH_AUTOMATION_APP_PRIVATE_KEY`, `GH_PAT`, `CODEX_SUBSCRIPTION_AUTH_JSON`, `MUSE_CODE_SUBSCRIPTION_KEY`, `OPENROUTER_API_KEY` | `published_sha`, `publication`, `activation` |
| **pr-ownership-sweep-reusable** | `pack_ref` (req), `branch_prefixes=claude/,codex/,cursor/,devin/,managed/,muse/,amp/`, `owner_hours=4: number`, `park_days=7: number`, `close_days=30: number`, `apply=false: boolean`, `runs_on=ubuntu-latest` | none | none |
| **pre-production-tier-reusable** | `gates` (req), `budget_minutes=45: number`, `job_timeout_minutes=60: number`, `runs_on=ubuntu-latest`, `max_parallel=4: number`, `environment=''`, `checkout_fetch_depth=0: number`, `open_issue_on_failure=false: boolean` | `GATE_SECRETS` | `verdict`, `breakdown` |
| **production-approval-watch-reusable** | `pack_ref` (req), `workflows` (req), `environment=''`, `approvers=''`, `notify_after_minutes=30: number`, `sweep_superseded=false: boolean`, `apply=false: boolean`, `runs_on=ubuntu-latest` | none | none |
| **restore-drill-reusable** | `resource_group` (req), `sql_server` (req), `source_database` (req), `sanity_queries=SELECT COUNT(*) AS table_count FROM INFORMATION_SCHEMA.TABLES`, `db_auth=sql-auth`, `sqlcmd_version=1.9.0`, `sqlcmd_sha256=b896bac71cf6ad8feca125bb42be61999116d8566a078ed475893372ccf8c0f2`, `timeout_minutes=45: number`, `runs_on=ubuntu-latest` | `DRILL_SQL_USER`, `DRILL_SQL_PASSWORD`, `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | none |
| **secret-scan-reusable** | `runs_on=ubuntu-latest`, `node_version=24`, `python_version=3.12`, `require_gitleaks_license=false: boolean`, `npm_audit_omit_dev=false: boolean`, `gitleaks_version=8.30.0`, `fail_on_inert=false: boolean`, `engine=gitleaks`, `trufflehog_version=3.95.5`, `trufflehog_sha256=8d151a19465973bec226be5992a2a11b053f4ab92c77861f642089892ae9aa58`, `trufflehog_only_verified=true: boolean`, `trufflehog_report_unchecked=false: boolean`, `osv_scanner=off` | `GITLEAKS_LICENSE` | `npm_audit_activation`, `pip_audit_activation` |
| **skill-quality-reusable** | `pack_ref` (req), `scan_mode=changed`, `runs_on=ubuntu-slim`, `python_version=3.12` | none | none |
| **source-qualification-reusable** | `pr: number` (req), `head_sha` (req), `base_sha` (req), `pack_ref` (req), `policy_path=config/source-qualification.json` | none | `source_qualified` |
| **static-review-reusable** | `runs_on=ubuntu-latest`, `node_version=24`, `python_version=3.14`, `semgrep_runs_on=''`, `semgrep_config=p/default p/secrets p/owasp-top-ten`, `semgrep_local_rules=''` | none | none |
| **tier-gate-summary-reusable** | `gate_name` (req), `tier=fast`, `applies: boolean` (req), `skip_reason=no files in scope changed`, `command=''`, `runs_on=ubuntu-latest`, `working_directory=.`, `timeout_minutes=10: number`, `setup_command=''`, `checkout_fetch_depth=0: number` | none | `verdict`, `applied` |
| **ui-smoke-reusable** | `base_url` (req), `routes=''`, `profile=default`, `config_path=config/qa.json`, `pack_ref=v1`, `playwright_version=1.63.0`, `axe_core_version=4.10.3`, `node_version=22`, `runs_on=ubuntu-latest`, `timeout_minutes=10: number`, `artifact_name=''` | `VERCEL_BYPASS_SECRET` | `status` |
| **workflow-security-reusable** | `zizmor_baseline=config/zizmor-baseline.json`, `allow_ref=''`, `pack_ref=''`, `runs_on=ubuntu-latest`, `changed_only=false: boolean` | none | none |

<!-- reusable-matrix:end -->

**Notes:**
- `GITHUB_TOKEN` auto-injected by workflow_call (never declare).
- Secrets are optional unless the matrix marks them `(req)` (callers gate optional ones with conditionals).
- `node_version` / `python_version` parameterized; defaults are CI best-practice.
- Path filtering is the caller's: put `paths` / `paths-ignore` under the caller's event, e.g. `on.pull_request.paths` or `on.push.paths-ignore` (static-review has no `paths_ignore` input). Exception: `pr-assessment-reusable` callers must not path-filter, or a `converted_to_draft` event can fail to cancel an in-flight assessment.
- Proxy mode accepts any Anthropic-compatible endpoint (e.g. an OpenRouter base URL); `LITELLM_MASTER_KEY` is just the proxy key slot — see `docs/autofix-cost-alarms.md` § Proxy mode without LiteLLM.
- Concurrency is the **caller's** responsibility — reusables declare none (a reusable-level concurrency block resolves the caller's github.workflow and self-cancels the caller run).

## Caller Examples

### Anthropic Mode

```yaml
name: CI

on:
  push:
    branches: [main, develop]
  pull_request:
    branches: [main, develop]

permissions:
  contents: read

jobs:
  ci:
    uses: manolii-org/ai-starter-pack/.github/workflows/ci-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      runs_on: ubuntu-latest
      node_version: '24'
```

### Proxy Mode

The deterministic draft/skip-label scan behavior described below is pending a
reviewed release containing that implementation. The caller example remains
pinned to v1.25.1, whose classifier skips drafts and `skip-ai-review` PRs; its
dependent SAST job therefore skips too. Copying that historical example does
not provide the newer scan guarantee. After publication, update both the
workflow `uses` pin and matching `pack_ref` to the same supporting immutable
release before relying on the behavior below.

Callers of `pr-assessment-reusable` must include `ready_for_review`,
`converted_to_draft` and `edited` in `on.pull_request.types`. Deterministic
`classify` runs on `pull_request`, including drafts, without model credentials.
Every observed nonempty diff selects the existing full SAST scan after classify
success. Unknown paths stay conservative; AI-review skip labels, mechanical
titles and trusted sync exclusions apply only to optional model routing.

`review-routing` retains the existing model classifier, credentials and provider
validation behind an explicit non-draft guard. Specialists, broad agents and
Judge also require non-draft status, classify success and review-routing
success. A model routing denial does not block deterministic source scans.
Ready events enable optional review; converted-to-draft events keep source
qualification running. Edited events refresh metadata-based review scope.

Set workflow-level `concurrency` with `cancel-in-progress: true` so older runs
are superseded. Do not add caller `paths` or `paths-ignore`: those filters also
apply to `converted_to_draft` and can prevent the latest event from occupying
the concurrency group. `workflow_dispatch` remains unsupported: classify does
not run without a pull-request payload. Unchanged ready-verdict reuse is not
implemented; it requires separately qualified provenance.

```yaml
name: PR Assessment

on:
  pull_request:
    branches: [main]
    types: [opened, synchronize, reopened, ready_for_review, converted_to_draft, edited]

concurrency:
  group: pr-assessment-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read
  pull-requests: write

jobs:
  assessment:
    uses: manolii-org/ai-starter-pack/.github/workflows/pr-assessment-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      provider_mode: proxy
      litellm_proxy_url: ${{ vars.LITELLM_PROXY_URL }}
      pack_ref: 321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1 — keep identical to the uses: pin
    secrets:
      LITELLM_MASTER_KEY: ${{ secrets.LITELLM_MASTER_KEY }}
```

### pr-assessment: adopting in a repo with no `.claude/` payload

The four runner scripts read prompts off disk — `run-pr-classifier.py` reads
`.claude/agents/pr-classifier.md`, `run-broad-agents.py` reads the three broad
agents, `run-specialists.py` reads one `SKILL.md` per routed specialist.
`run-judge.py` needs no prompt file (its system prompt is inline).

You do **not** have to vendor any of that. Each runner job probes the workspace
first and hydrates only what is missing, from this pack at `pack_ref`:

| Caller state | What happens |
|---|---|
| Ships all 15 runtime files (e.g. a Copier-rendered instance) | Nothing is fetched — probe reports "no hydration" and the pack is never checked out |
| Ships some (a customised agent prompt, say) | Only the absent files are taken from the pack; **caller-owned copies always win** |
| Ships none (a repo adopting the pipeline cold) | All 15 are hydrated |

So adopting the pipeline in a repo that has no `.claude/` tree at all is a
**one-file change** — just the caller above. Because the pack checkout is
conditional on the probe, an unreachable or mistyped `pack_ref` cannot break a
repo that needs no hydration.

`pack_ref` retains its legacy `v1` default for old readers. Release publication
leaves that existing alias unchanged; it no longer upgrades callers implicitly.
**For ordinary callers, pass the same full commit SHA as your `uses:` pin**
so prompts and workflow are immutable and advance together through the
consumer's owning gates:

```yaml
    with:
      pack_ref: 321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1 — keep identical to the uses: pin
```

#### Opt-in Jev shadow exception

`jev_judge_shadow` stays `off` by default.
Its existing key-bearing checkout gate accepts release tags and rejects a raw
SHA `pack_ref`, so the ordinary SHA example does not enable shadow receipts.
For a separately authorised opt-in, the owning adoption agent must automatically
prepare a full patch release tag such as `pack_ref: v1.25.1` paired with the
executable workflow's full SHA. It must verify that the immutable `vX.Y.Z` tag
resolves to the same commit as that `uses:` SHA before advancing the adoption PR
through its owning gates. For the example above, `v1.25.1` resolves to
`321810f558463b2363d3372d669efcd3ea8283ec`. Hold a mismatched pair. Retained
major/minor aliases are unsuitable for this adoption contract even though the
legacy gate accepts their shape. A provenance-verified raw-SHA path is not
implemented in this gate; its key policy and opt-in controls remain unchanged.

The hydration list lives in the workflow-level `ASSESSMENT_RUNTIME_FILES` env.
`tests/test_hydrate_assessment.py` derives the required set from the runners
themselves (`BROAD_AGENTS`, `_VALID_SKILLS`) and fails if the two drift apart.

## Renovate Config

Auto-bump reusable-workflow pins via this custom manager:

```json
{
  "customManagers": [
    {
      "customType": "regex",
      "description": "Bump manolii-org/ai-starter-pack reusable-workflow pins",
      "managerFilePatterns": ["/^\\.github/workflows/.*\\.ya?ml$/"],
      "matchStrings": ["manolii-org/ai-starter-pack/\\.github/workflows/[\\w-]+\\.yml@(?<currentValue>[\\w.-]+)"],
      "depNameTemplate": "manolii-org/ai-starter-pack",
      "datasourceTemplate": "github-tags"
    }
  ]
}
```

Tag strategy: new immutable annotated `vX.Y.Z` tags and retained existing
aliases. `release-tag.yml` never creates, patches or force-moves `v1`, `v2` or
any other major alias, and never overwrites an existing release tag. An alias
write could activate code in consumers that have not qualified that source.
Consumer automation prepares a grouped PR using matching full commit SHA pins
for executable `uses:` and `pack_ref` inputs. Existing aliases and version-tag
readers remain supported without changing the release dispatch interface or
adding a routine operator action. Publication is not consumer qualification.

The v2 line changes the Playwright and secret-scan Node defaults from 22 to 24;
`ci-reusable` already used 24. All three retain explicit `node_version` overrides.
See [Node runtime support](../../docs/node-runtime-support.md) for the release,
supported Node 22 overrides, library floors and pinned consumer qualification.

## Decision Log

| Decision | Rationale |
|----------|-----------|
| **Explicit secrets over `secrets: inherit`** | Self-documenting; callers explicitly pass only required secrets. Reduces risk of unintended exposure. |
| **Conditionally-required secrets** | `required: false` + guard step. Allows optional features (e.g., Gitleaks premium) without forcing secrets everywhere. |
| **Provider mode omitted on non-AI workflows** | ci, secret-scan, static-review have no AI calls. Additive for future. |
| **`litellm_proxy_url` as input, not secret** | URL is non-sensitive (endpoint address); secret is the key. Simplifies config. |
| **Path filtering belongs to the caller** | Callers own event-level path filters (`on.pull_request.paths`, `on.push.paths-ignore`, …); no reusable takes a `paths_ignore` input. |
| **Tag v1 alias** | Major version signals API stability. Patch releases (v1.0.1, v1.1.0) are additive non-breaking. Rename/remove/default-change requires v2. |

## CI Tiering (fast / pre-production)

Canonical convention: [`manolii-org/master:docs/cicd-tiering.md`](https://github.com/manolii-org/master/blob/main/docs/cicd-tiering.md).
These three workflows are its building blocks. Read the convention before wiring them —
the value is in the *classification rule*, not the YAML.

| Workflow | Blocks | Natural triggers |
|---|---|---|
| `fast-tier-reusable.yml` | merge into the integration branch | `pull_request`, `merge_group` |
| `pre-production-tier-reusable.yml` | promotion to production | `push` to integration branch, `schedule`, `deployment_status` |
| `tier-gate-summary-reusable.yml` | — (single-gate primitive) | whatever the caller needs |

**Name exactly one required status check per tier** in branch protection — the
aggregate job. For a *called* workflow the status GitHub reports is
`<your caller job name> / <reusable job name>`, so with the caller example
below (`jobs.fast-tier:`) the string to enter is **`fast-tier / fast-tier`**,
not the bare `fast-tier`. Entering the bare name gives you a required check
that never reports — the exact permanent-pending deadlock this paragraph warns
about.

Never list individual gates as required either: a renamed or removed gate then
leaves a required check that can never report, and every PR blocks forever.

### The skip-vs-pass rule

All three emit one of three verdicts — `pass`, `skip`, `fail` — and a `skip`
is always rendered as a green check whose summary states in words that
**nothing was verified**. That is deliberate. GitHub offers no built-in way
to say "this gate correctly did not apply" that is visually distinct from
"this gate passed", so selectivity silently reads as assurance.

The consequence for callers: compute `applies` with **change detection inside
the workflow** (`dorny/paths-filter`, or `git diff --name-only`), *not* with a
workflow-level `paths:` filter. A `paths:` filter prevents the run from being
created at all, which is the one state these workflows cannot annotate.

### Caller permissions are mandatory, and failing them is silent

A reusable workflow may only **retain or reduce** the caller's `GITHUB_TOKEN`
permissions — never elevate them. `pre-production-tier-reusable.yml`'s
`aggregate` job requests `issues: write` (for `open_issue_on_failure`), so a
caller **must** grant it:

```yaml
permissions:
  contents: read
  issues: write     # required by pre-production-tier-reusable.yml
```

Two things make this a trap rather than an inconvenience:

1. **It is required even with `open_issue_on_failure: false`.** Job
   permissions resolve when the run graph is built, long before any step
   reads the input.
2. **The failure is invisible.** The run dies instantly as
   `startup_failure` — no jobs, no check run, no annotation, and
   `GET /actions/runs/{id}/logs` returns 404. There is nothing to read that
   says why.

`fast-tier-reusable.yml` and `tier-gate-summary-reusable.yml` need only
`contents: read`. If you scope permissions per job rather than workflow-wide,
put the grant on the job that has the `uses:` — `permissions` is one of the
few keys allowed on a reusable-workflow caller job.

This is verified by `tests/test_tier_reusables.py`, which fails if any tier
reusable starts requesting a permission the self-test caller does not grant.

### Fail-closed guarantees

Both tier workflows run a `validate` job **before** any gate, and the aggregate
refuses to report `pass` unless it succeeded. Every rule below closes a path by
which the required check could go green having verified nothing:

| Rejected | Why it would otherwise fail open |
|---|---|
| `gates: []` | 0 expected and 0 actual verdicts — the count check passes and the tier reports `pass` with no gate having run |
| a gate object missing `applies` | absent key is falsy in the matrix expression, so the gate records a green `skip` instead of running |
| `applies` that is not a JSON boolean | `"true"` (quoted) is truthy JSON but not a boolean; silently mis-gates |
| `applies: true` with no `command` | a green "pass" that executed nothing |
| gate names colliding after slugification | verdict artifacts overwrite each other, silently losing a verdict |
| a gate that reported no verdict at all | a cancelled or crashed gate job would be counted as passing |

**One thing is deliberately *not* fail-closed-by-output:** the workflow-level
`verdict` output is **empty when the tier fails**, because GitHub does not
propagate `workflow_call` outputs from a failed job. Branch on
`needs.<job>.result == 'failure'` and treat an empty `verdict` as a failure —
never as a pass. Keeping the job green so the string survived would make the
tier fail *open*, which is worse than an awkward output contract.

Every row in that table is covered by a test. `tests/test_tier_reusables.py`
extracts the shipped `validate` and `aggregate` scripts **out of the workflow
YAML** and runs them against fail-open inputs, so the workflow stays the single
source of truth and a regression cannot pass unnoticed. It is not a
restatement: mutate the aggregate's missing-verdict check or the validator's
empty-spec check and the suite goes red.

`tier-reusables-selftest.yml` covers the other direction — it calls all three
reusables by local path ref on any PR that touches them, and asserts the
verdicts and breakdown counts they actually produce. The negatives cannot live
there: a job calling a reusable workflow may not use `continue-on-error`
(callers are restricted to `name`/`uses`/`with`/`secrets`/`needs`/`if`/
`permissions`), so a deliberately-failing tier would turn the run red with no
way to invert it. Hence the split.

**Known limitation — `environment` also gates skipped legs.** It is set at job
level, so a `pre-production` gate with `applies: false` still waits for that
environment's required reviewers before it can report its skip. With
`environment` set, keep every gate `applies: true` and put change-detection
selectivity in the fast tier.

### Two timeouts, and you must set both

`budget_minutes` is **one deadline shared by setup and the gate command**. A
`Start the budget clock` step stamps `now + budget_minutes` before checkout;
`Setup` and `Run gate` each compute what is LEFT of it and wrap their command
in `timeout`. Exceeding it exits `124` with an error naming the tier
misclassification.

> Earlier revisions put `timeout-minutes: budget_minutes` on each step
> separately, which gave a gate with a setup step **twice** its advertised
> ceiling. If you copy this pattern elsewhere, share one deadline — per-step
> timeouts do not compose into a wall-clock budget.

`job_timeout_minutes` is the **outer job** ceiling. It is the backstop, and it
still bounds checkout, which the budget clock covers but cannot `timeout`-wrap
(checkout is an action, not a shell command).

**`budget_minutes` is per GATE, not per TIER.** The convention's fast-tier
budget is a ceiling on the whole tier's *measured p90*; this input bounds one
gate. They coincide only in a single matrix wave. With more gates than
`max_parallel` the matrix serialises, each wave restarts the per-gate clock,
and worst-case tier settle time is `ceil(gates / max_parallel) x
budget_minutes`. Keep `gates <= max_parallel` for the fast tier, or size
against that product. A tier-wide deadline is deliberately not enforced —
matrix legs cannot share a start timestamp without an extra coordinating job.

**Runner requirement.** Budget enforcement needs GNU `timeout` (or `gtimeout`,
the Homebrew coreutils name on macOS). `runs_on` is a free-form label, so both
tier workflows probe for it and **fail closed** if neither is present — an
unenforced budget presented as enforced is exactly what this convention exists
to prevent. Linux runners have it; on macOS add `brew install coreutils`, and
Windows `timeout` has unrelated semantics and is not accepted.

**Reserved `GATE_SECRETS` keys.** `GATE_DEADLINE`, `GATE_SETUP`,
`GATE_COMMAND`, and anything prefixed `GITHUB_` / `RUNNER_` are rejected. The
export step appends to `$GITHUB_ENV` *after* the budget clock is stamped, so a
`GATE_DEADLINE=` entry would silently replace the shared deadline — a future
value restores the 2×-budget bug, a past value fails every gate instantly.

They are **separate inputs, not derived** — GitHub Actions expressions have no
arithmetic operators, so a computed `budget_minutes + N` fails while evaluating
`timeout-minutes` and breaks every caller before a single gate runs.

**Raising one without the other is the footgun.** A pre-production caller who
sets `budget_minutes: 90` for a long migration or load gate but leaves
`job_timeout_minutes` at its 60 default will have the whole matrix leg killed
at 60 minutes, before the step timeout it configured can ever apply. Raise both:

```yaml
with:
  budget_minutes: 90
  job_timeout_minutes: 100   # budget + headroom for checkout/setup
```

### Caller example — fast tier on PRs

```yaml
name: Fast Tier
on:
  pull_request:
    branches: [main]
  merge_group:
concurrency:
  group: fast-tier-${{ github.ref }}
  cancel-in-progress: true
permissions:
  contents: read
jobs:
  detect:
    runs-on: ubuntu-latest
    outputs:
      gates: ${{ steps.build.outputs.gates }}
    steps:
      - uses: actions/checkout@df4cb1c069e1874edd31b4311f1884172cec0e10 # v6
        with: { fetch-depth: 0, persist-credentials: false }
      - id: changed
        uses: dorny/paths-filter@de90cc6fb38fc0963ad72b210f1f284cd68cea36 # v3
        with:
          filters: |
            py:  ['**/*.py']
            sql: ['migrations/**']
      - id: build
        env:
          PY:  ${{ steps.changed.outputs.py }}
          SQL: ${{ steps.changed.outputs.sql }}
        run: |
          python3 - <<'EOF' >> "$GITHUB_OUTPUT"
          import json, os
          gates = [
            {"name": "lint", "applies": os.environ["PY"] == "true",
             "command": "ruff check .",
             "skip_reason": "no Python changed"},
            {"name": "migration-safety", "applies": os.environ["SQL"] == "true",
             "command": "python3 scripts/check-migrations.py",
             "skip_reason": "no files under migrations/ changed"},
          ]
          print("gates=" + json.dumps(gates))
          EOF
  fast-tier:
    needs: detect
    uses: manolii-org/ai-starter-pack/.github/workflows/fast-tier-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      gates: ${{ needs.detect.outputs.gates }}
      budget_minutes: 5
```

### Caller example — pre-production tier after merge

```yaml
name: Pre-Production Gate
on:
  push:
    branches: [main]
  schedule: [{ cron: '0 9 * * 1' }]
  workflow_dispatch:
permissions:
  contents: read
  issues: write
jobs:
  pre-production-tier:
    uses: manolii-org/ai-starter-pack/.github/workflows/pre-production-tier-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      gates: >-
        [{"name":"e2e","applies":true,"command":"pnpm test:e2e"},
         {"name":"mutation","applies":true,"command":"pnpm test:mutation"}]
      environment: staging
      open_issue_on_failure: true
    secrets:
      GATE_SECRETS: ${{ secrets.STAGING_ENV }}
```

Your promotion workflow then gates on this via `workflow_run`, exactly as
`bcp-core` and `impaktful_3.0` already do.

## Backup Kernel (WS-2 scaffold)

`backup-kernel-validate-reusable.yml` — validate-only entry point for the backup
kernel (`kernel/backup/`): kernel script syntax, provenance-hash integrity, and
tenant-manifest validation against `kernel/backup/manifest/backup-tenant.schema.json`.
Requires no secrets and touches no databases or storage. The dump/drill reusable
workflows land with the WS-2 cutover (gated on the Manolii Resilience Platform
Phase-1 exit) — see `kernel/backup/README.md`.

```yaml
jobs:
  validate-backup-manifest:
    uses: manolii-org/ai-starter-pack/.github/workflows/backup-kernel-validate-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      manifest_path: config/backup-tenant.yaml
      pack_ref: 321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1 — keep identical to the `uses:` pin
```

## pr-autofix-loop-reusable

Thin caller for review-comment Autofix. **Keep `runs_on` at `ubuntu-latest`**
(hosted control-plane). See `docs/fly-runner-setup.md`.

Caller owns triggers and concurrency, and selects its entity's approved provider.
The existing anthropic/proxy executor is excluded when a verified retained-session
claim is present. Never change provider just to resume a blocked native owner.

`activation` remains the legacy execution-file signal, not successful handling. Additive
`publication` and `published_sha` outputs report verified controller publication.
The editor uses read-only code credentials. Publication requires a token minted
by the configured App, or `GH_PAT` when the App is unset. Without an eligible
publication token, the publisher retains Git objects for seven days and reports
`publication_credential_unavailable`.
New-head CI/review/merge and the parent outcome require separate verification.
See [custody and publication](../../docs/pr-autofix-loop-policy.md). The public
caller delegates to `pr-autofix-execution-reusable.yml` at the same framework
commit. Copy installations must adopt both workflow files atomically. The existing
caller lock covers editing and isolated publication; the additive nested job
names require review if consumer policies bind individual check names. The
internal workflow is an implementation detail; retain the public caller API.

An owner can set `GH_AUTOMATION_APP_ID` and supply the matching
`GH_AUTOMATION_APP_PRIVATE_KEY` to opt in to a repository-scoped publisher.
The publisher mints one installation token after its admission checks and
requests only Contents write permission. A mint failure holds publication
and keeps the candidate with its owner. An App-only caller can omit `GH_PAT`.

**Optional `workflow_run`:** The reusable supports `workflow_run` triggers to retry
failed CI (e.g., when Static Review, PR Assessment, or Secret Scan workflows fail)
for both `pull_request` and `pull_request_target` source runs. Autofix will only
run on Pull Requests, not scheduled runs or other workflow_run events. A
`pull_request_target` run can have an empty `pull_requests` array even for a
same-repo PR; the resolver then uses the run's same-repository `head_branch` /
`head_sha` metadata, requires exactly one matching open same-owner PR, and
revalidates the live PR head before execution.

**Native review routing:** Approved native Codex/CodeRabbit bot events are admitted
directly using immutable IDs; optional `AUTOFIX_TRUSTED_REVIEWER_IDS` replaces the
JSON string-array policy. Include `edited` review/comment types for updated
findings. The built-in-token relay is presentation-only and cannot trigger a
new issue-comment workflow. It needs no PAT. See the event policy above; original
owner custody remains mandatory.

**Legacy relay format compatibility:** Autofix processes comments starting with `**[@` posted by
`github-actions[bot]` (typically relayed by `bot-review-relay.yml`). The pack owns
relay transport — do **not** install `manolii-org/master` `auto-address-review.yml`
on the same repo alongside pack Autofix (creates duplicate processing).
Enforce with `python3 scripts/lint-autofix-xor.py`.

**Per-PR budget:** `max_successful_fixes` (default `1`) skips after that many
successful `[autofix]` commits. Cost alarms: `docs/autofix-cost-alarms.md`.
Action pin: immutable SHA (`# v1.0.185`), not `@beta`.

```yaml
name: PR Autofix Loop
on:
  issue_comment:
    types: [created]
  pull_request_review:
    types: [submitted]
  pull_request_review_comment:
    types: [created]
  workflow_run:
    workflows: [Static Review, PR Assessment, Secret Scan, CI]
    types: [completed]

# workflow_run payloads carry no pull_request/issue context — fall through to
# the completed run's PR number or head branch, else its run id, so completions
# for different PRs do not share a group. pull_request_target metadata often
# leaves pull_requests empty while still carrying the PR head_branch. Never
# cancel in progress: every PR comment
# (review bots, deploy bots, the relay) starts this workflow, and with
# cancel-in-progress a comment the reusable then skips would cancel an agent
# mid-fix. Queued runs re-check the loop-break and budget gates when they start.
concurrency:
  group: pr-autofix-${{ github.event.pull_request.number || github.event.issue.number || github.event.workflow_run.pull_requests[0].number || github.event.workflow_run.head_branch || format('run-{0}', github.event.workflow_run.id) || github.run_id }}
  cancel-in-progress: false

permissions:
  contents: write
  pull-requests: write
  issues: write

jobs:
  autofix:
    uses: Manolii-org/ai-starter-pack/.github/workflows/pr-autofix-loop-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      provider_mode: proxy
      litellm_proxy_url: ${{ vars.LITELLM_PROXY_URL }}
      model: sonnet
      runs_on: ubuntu-latest
      max_successful_fixes: "1"
    secrets:
      LITELLM_MASTER_KEY: ${{ secrets.LITELLM_MASTER_KEY }}
      GH_PAT: ${{ secrets.GH_PAT }}
```

Product repos that deliberately keep Autofix off (e.g. Buro `bcp-core` ADR-0006)
should not add this caller.

**Agent-step contract.** The pinned `anthropics/claude-code-action` (v1) takes
`prompt` and `claude_args`; the reusable passes `--allowedTools` and `--model`.
Releases before this fix passed v0
inputs that the action ignored, so Autofix never ran — after upgrading it
pushes `[autofix]` commits and spends tokens. A dispatched agent step that
produces no `execution_file` fails the job; skips (loop-break, budget,
`skip-ai-review`, bot actors other than the relay, actors without write
access) stay green.

**Model (lean by default).** The agent always runs with an explicit model:
the reusable's `model` input, or the standalone's repository variable
`AUTOFIX_MODEL`; when unset, `tier-2-agentic-pro` through a proxy and
`claude-sonnet-5-5` with a direct Anthropic key (ADR-0002). Before the run,
Autofix (v1.25.1+) reads the proxy's `/v1/models` list. If `tier-2-agentic-pro` is not
listed (a proxy deployed from a template older than v1.25.0) or the list is
unreachable, it uses `tier-2-agentic` and logs a notice instead of failing.
Releases up to
v1.23.0 fell back to the Claude Code CLI default (Opus), the most expensive
option, which a proxy usually cannot serve.
- `tier-2-agentic-pro` is the pack LiteLLM alias for MiniMax M3 (open
  weights, PRC-origin, hosted on Fireworks; $0.30/$1.20 per MTok;
  `data_sensitivity_max: internal`). With the default, proxy-mode Autofix
  sends PR context (diff, review text, CI log excerpts) there. Repositories
  whose code is above `internal`, or that must stay with Anthropic, must set
  a model explicitly.
- v1.24.0 defaulted to `tier-2-agentic`. On a proxy that maps that alias to
  Kimi K3 ($3/$15), that default cost more per token than Sonnet 5.5; if you
  pinned `tier-2-agentic` deliberately, check what your proxy serves.
- `tier-1-fast` is the budget override on proxies that map it to a
  DeepSeek V4.x Flash model (about a sixth of M3's price). It also passed the
  acceptance probe, so set it when cost matters more than headroom on
  multi-file fixes.
- Other Anthropic-compatible proxies (for example OpenRouter) do not know
  pack aliases: set the model to an id that proxy routes.
- The direct-key default stays `claude-sonnet-5-5` for repositories that
  choose direct mode. The pack will not move it, or any proxy alias, to an
  Anthropic API model such as `claude-haiku-5-5` (ADR-0002, 2026-10-29); for
  lean runs, use proxy mode with an open-weights model.

**PRs pushed by coding agents (opt-in).** Devin, Codex cloud tasks and Cursor
Cloud Agents push as GitHub App bots, and Autofix skips bot actors by
default, so their CI failures are not fixed. List those bots in the
reusable's `trusted_agent_bots` input (standalone: repository variable
`AUTOFIX_TRUSTED_AGENT_BOTS`), comma-separated. Copy each login from the
"triggered by" actor of a failed CI run on such a PR, for example
`devin-ai-integration[bot]`. A listed bot is allowed only on the CI-failure
(`workflow_run`) path and only for same-repository heads; its comments and
reviews still reach Autofix only through the review relay. Matching follows
the action's `allowed_bots` (case-insensitive, `[bot]` optional). `*` and
anything that is not a plain login are dropped before the list reaches the
action, so they are never honoured. The per-PR fix budget still applies, so Autofix pushes at
most `max_successful_fixes` commits on top of the agent's own.

**Instruction-surface hardening.** Before the agent runs, the checkout is
pinned to the PR head SHA and `.claude/`, `.mcp.json`, `.claude.json`,
`.gitmodules`, `.ripgreprc`, `.husky/`, `CLAUDE.md`, `CLAUDE.local.md` and
`AGENTS.md` (root and nested) are restored from the PR base SHA, so a PR
cannot change the agent's instructions, settings, hooks configuration or MCP
servers. A trusted pre-commit hook outside the checkout refuses `[autofix]`
commits that touch those paths (it replaces the repository's own git hooks
for agent commits), and a final step fails the job if one was pushed anyway.
Code at the PR head — tests, scripts and anything the base hooks call — still
runs, as it must for Autofix to run the PR's own checks.

**Activation (v1.23.0+).** Workflow output `activation` is `active` when the
agent step ran and its execution file was verified, and `skipped` when a gate declined the event. It is empty when
the job did not run (the event failed the job `if:`) or failed before the
agent step. Autofix has no inert state, so there is no `fail_on_inert` input:
a missing credential, or an agent step with no execution file, fails the job.
See `docs/workflow-outcome-convention.md` § Activation contract.


## bot-review-relay

Portable relay for github-actions[bot] review comments from a master copy or external
source. Hosted control-plane like `pr-autofix-loop-reusable.yml`, but defaults to
**`ubuntu-slim`** — the relay's jobs are seconds-long API calls, so they take the
slim 1-CPU image's ~3x cheaper floor instead of ubuntu-latest's (billing-floor
sweep). See `docs/fly-runner-setup.md`.

Relayed comments are accepted by Autofix when they start with `**[@` — the pack
handles the integration. Do **not** install the master `auto-address-review.yml`
on the same repository.

## migration-run-gate (v1.17.0+)

Reusable job that runs REAL migrations against a throwaway DB service
container — apply, downgrade-N, re-apply, single-head assertion. Pairs with
`validate-database-migrations` (graph check): that one proves the revision
graph is sound, this one proves the migrations actually execute.

```yaml
jobs:
  migration-run:
    uses: Manolii-org/ai-starter-pack/.github/workflows/migration-run-gate-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      db_image: mcr.microsoft.com/mssql/server:2022-latest
      db_ports_json: '["1433:1433"]'
      db_env_json: '{"ACCEPT_EULA":"Y","MSSQL_SA_PASSWORD":"<ci-throwaway-pw>"}'
      migrations_env_json: >-
        {"MODE":"UAT","TESTING":"1",
         "ALEMBIC_DATABASE_URL":"mssql+pyodbc://sa:<ci-throwaway-pw>@localhost:1433/master?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes"}
      install_command: pip install uv && uv sync --dev
      setup_command: <install msodbcsql18 — see header comment in the reusable>
      run_prefix: uv run
      downgrade_steps: "1"
```

Postgres is identical shape with `postgres:16`, `pg_isready` health options,
and a `postgresql://` URL. The `ALEMBIC_DATABASE_URL` convention is the
recommended env override in each instance's `alembic/env.py` — it makes the
same var usable for local dev without secrets-manager access.

## e2e-playwright (v1.18.0+)

Reusable job that runs a repo's Playwright suite in PR CI and uploads the
HTML report, test-results (traces/failure screenshots), and the conventional
`e2e-artifacts/` journey screenshots — always, pass or fail. The suite's own
`playwright.config.ts` `webServer` block starts the app (or point
`PLAYWRIGHT_BASE_URL` at a remote env via `test_env` — dotenv-style
`KEY=VALUE` lines, e.g. `test_env: PLAYWRIGHT_BASE_URL=https://staging.example.com`).

```yaml
jobs:
  e2e:
    uses: Manolii-org/ai-starter-pack/.github/workflows/e2e-playwright-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      playwright_args_json: '["--grep", "@smoke"]'
      pack_ref: 321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1 — keep identical to the uses: pin
    secrets:
      E2E_TEST_USER_EMAIL: ${{ secrets.E2E_TEST_USER_EMAIL }}
      E2E_TEST_USER_PASSWORD: ${{ secrets.E2E_TEST_USER_PASSWORD }}
```

Convention: specs write verification screenshots to `e2e-artifacts/*.png`
with `page.screenshot(...)` so every PR carries visual evidence, not just
failures. Credentials travel via `secrets:` (GitHub forbids the secrets
context inside `with:`); `test_env` carries NON-secret env only.
`artifact_paths` are relative to `workdir`. Full input list in the file
header.

To verify named journeys in the same run, set `journey_evidence_mode: advisory`
and supply `expected_journeys`, for example
`[{"project":"smoke","file":"login.spec.ts","title":"Sign in"}]`.
Selectors match exact report fields. Use an empty project name for Playwright's
unnamed default project. A selector with a title must match exactly one test.
A project or file selector requires at least one passing test in that scope.

Include the built-in JSON reporter alongside the current reporters, for
example `--reporter=html,github,json`, and set `pack_ref` to the workflow's
commit SHA. In this mode the workflow assigns a private
`PLAYWRIGHT_JSON_OUTPUT_FILE` for the current invocation. Use the default
JSON reporter output options so it honors that path. The raw report is
removed before artifact upload.

Once qualified, switch to `journey_evidence_mode: required` to fail when the
`journeys_verified` output would be false. This verification supplements the
Playwright exit status. For product-owned workflows,
`verify-playwright-journeys` can read one or more explicitly supplied reports
from the current job without starting another browser.

Failure classification (v1.20.0+, advisory): every run ends with a
`test_failure_class` — `none`, `product`, `test-defect`, `environment`,
`external-dependency` or `unclassified` — in the step summary,
`test-results/test-failure-class.json` and the workflow outputs
`test_failure_class` / `autofix_eligible` / `retryable`. It reads JSON
reports under `classify_results` (default `test-results/`; add
`['json', { outputFile: 'test-results/results.json' }]` to the config's CI
reporters for per-test precision) and otherwise parses the captured reporter
stdout. The classifier is loaded from the pack at `pack_ref` (default: the moving
`v1` alias — set it to the same commit SHA as your `uses:` pin). It never changes the job conclusion. Downstream automation should
retry `retryable == 'true'`, hand `autofix_eligible == 'true'` to code
fixers, and escalate `environment` to whoever owns the secret/seed/config.

Activation (v1.23.0+): the `activation` output is `active` when Playwright
executed at least one test, `inert` when it executed none (every test skipped,
for example because `E2E_TEST_USER_*` secrets are absent, or no test matched
`--grep`), and `unknown` when no reporter summary is readable (a JSON-only
reporter). An inert run emits `::warning::e2e-playwright INERT …` and still
passes unless the caller sets `fail_on_inert: true` (default `false` in v1).
See `docs/workflow-outcome-convention.md` § Activation contract.

## ui-smoke (v1.24.0+)

Runs the pack's `scripts/qa/ui-smoke.mjs` — the same script the agent
finalise gate runs locally — against a deployed URL: HTTP status,
runtime/console errors, broken same-origin assets, mobile overflow /
missing responsive viewport, and serious/critical axe violations at 375px
and 1280px; `profile: launch` adds a slow-3G + 4x CPU mobile budget. It
installs only `playwright` + `axe-core` into a temp prefix (Chromium cached)
and never installs or builds the app, so a run takes about 2-3 minutes.
Routes come from the caller's `config/qa.json` `ui_smoke` section
(`routes` input overrides). Full model: `docs/qa-framework.md`.

```yaml
on: deployment_status
jobs:
  ui-smoke:
    if: github.event.deployment_status.state == 'success'
    uses: Manolii-org/ai-starter-pack/.github/workflows/ui-smoke-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      base_url: ${{ github.event.deployment_status.environment_url }}
      pack_ref: 321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1 — keep identical to the uses: pin
    secrets:
      VERCEL_BYPASS_SECRET: ${{ secrets.VERCEL_BYPASS_SECRET }}
```

The same caller on `schedule` with the production URL is the production
synthetic monitor. The bypass secret is sent only to the base URL's origin.
Output `status` is `passed`, `failed` or `unavailable`.

## classify-playwright-failures action (v1.20.0+)

The same classifier as a composite action for repos that run Playwright
inline rather than through the reusable. Wire it `if: always()` after the
test step; it always exits 0.

```yaml
      - name: Classify Playwright failures
        if: ${{ always() }}
        uses: Manolii-org/ai-starter-pack/.github/actions/classify-playwright-failures@<sha> # vX.Y.Z
        with:
          results: test-results            # JSON-reporter files/dirs
          test-logs: ${{ runner.temp }}/pw.log   # optional: tee'd stdout fallback
          logs: ${{ runner.temp }}/pre-test.log  # optional: health-check / setup evidence
          job-status: ${{ job.status }}
```

Vocabulary and rules live in `scripts/lib/failure_class.py`
(`TEST_FAILURE_CLASSES`, `classify_test_failure_text`); `environment`,
`external-dependency` and `unclassified` mean the same as in the session
`failure_class` taxonomy. Unmatched evidence stays `unclassified` — the
classifier never guesses.

## coverage-ratchet (v1.19.0+)

Reusable coverage gate: runs the suite, extracts a float metric, compares
against an in-repo baseline file. Below baseline = fail in `enforce` mode,
warn in `report` mode.

**Absent baseline = INERT.** The run passes, emits
`::warning::coverage-ratchet INERT: no baseline at <path>; this required check
cannot fail`, prints the measured number to seed with, and sets the workflow
output `activation=inert` (`active` once a baseline is compared). A required
check bound to an inert ratchet can never fail. Set `require_baseline: true`
(or its activation-contract name `fail_on_inert: true`; opt-in in v1, planned
default in v2) to fail instead; a default-branch push
that seeds the baseline via `auto_commit_baseline` is exempt (and that run
fails if the seeding step cannot write the baseline).

**Check name.** The called job id is `coverage` and has no `name:`, so the
reported check is `<caller job name> / coverage`, where the caller job name
is its `name:` when set and its job id otherwise — `coverage / coverage` with
the caller below. Bind required checks to that full string, not bare
`coverage`.

```yaml
jobs:
  coverage:
    uses: Manolii-org/ai-starter-pack/.github/workflows/coverage-ratchet-reusable.yml@321810f558463b2363d3372d669efcd3ea8283ec # v1.25.1
    with:
      node_version: '22'
      install_command: npm ci --ignore-scripts
      coverage_command: npm run test:coverage -- --coverage.reporter=json-summary
      metric_command: node -e "console.log(require('./coverage/coverage-summary.json').total.lines.pct)"
      baseline_file: .ci/coverage-baseline.txt
```

`setup_command` is the escape hatch for toolchains node/python don't cover
(e.g. Go from the hosted toolcache). `auto_commit_baseline` raises (or first
seeds) the baseline on default-branch pushes via a signed gh-api commit. The
only permission that matters is a write-capable `GH_PAT` secret
(`contents: write` on the repository): the reusable's `permissions: contents:
read` caps `github.token`, a caller's `permissions:` block cannot raise it,
and the step fails without `GH_PAT`.

## complexity-advisory (unreleased)

Warn-only advisory for pull requests: measures the cyclomatic complexity
(Lizard CCN) of every function in the files a PR adds or modifies, on the head
version **and** the merge-base version, and reports what the change made
worse. There is no enforce mode: findings, handled errors and slow steps never
fail the job. Every step has its own timeout, and the limits sum to less than
the 25-minute job timeout. Every step after the event gate and the pack-revision
lookup (two shell one-liners) also continues on error, so a slow checkout,
install or measurement ends the run `inert`. A runner failure, or a timeout in
one of those two one-liners, can still turn the check red.

Reported (per function, matched by Lizard's long name, so the parameter list is
part of the identity):

- a **new** function with CCN >= `ccn_threshold` (default 10);
- a function whose CCN **increased** and is now >= `ccn_threshold`;
- any function that **crossed into** the >= 25 or >= 50 band, whatever the
  threshold.

A function that only kept or lowered its CCN is silent, so touching an
already-complex function without making it worse costs nothing. Same-named
duplicates are paired by rank and an extra copy is never called new while a
twin exists (fewer warnings, never more). A function whose parameter list
changed keeps its baseline when its short name is unique on both sides; an
overload is never guessed at. Before `.ts`/`.tsx` are measured, an unspaced
generic assignment (`x:Record<K,V>={...}`) is spaced out so Lizard does not
merge the functions that follow it; no line moves.

Findings go to the job summary (worst first, up to 100 rows) and to
`::warning file=...,line=...::` annotations, capped by `max_annotations`
(default and hard maximum 10, the most GitHub renders per step; a notice points
to the summary when more were found). The summary lists at most 100 findings
and states how many it omitted. Paths and function names are
escaped before they reach a workflow command or Markdown.

**Activation.** `activation` is `active` when the measurement ran and `inert`
when nothing could be (the event is not a `pull_request`, the script was not
checked out at the pinned revision, Lizard is missing, a step timed out, or
there is no merge base with the base branch: use a full-history checkout). `active` does not
promise that a file was measured: selected files over 512 KiB are skipped with
a note, so a run can be `active` with `findings=0`. Every inert run emits `::warning::complexity-advisory INERT: ...`
and still passes (`docs/workflow-outcome-convention.md`). `findings` is the
number of functions reported.

**Safety.** Needs no secrets and only `contents: read`. It runs on
`pull_request` only (a `pull_request_target`, `push`, `schedule`,
`workflow_dispatch` or `merge_group` event is inert), so a fork PR runs with a
read-only token. Lizard parses the PR's source and never executes it, files over
512 KiB and symlinks are skipped, and the tooling runs with `python3 -I` so the
PR's working directory is never on `sys.path`. Lizard 1.26.1 and its two
dependencies install from `config/complexity-advisory-requirements.txt` by
hash. The script comes from the pack commit pinned in your `uses:` line
(`pack_ref`, falling back to `job.workflow_sha`).

**Check name.** The called job id is `advisory` with no `name:`, so the check is
`<caller job name> / advisory` (`complexity / advisory` below). Do not bind it
as a required check: it is warn-only, and it fails only on a runner failure
or a timeout or shell error in the `Event gate` or `Resolve pack revision`
step.

```yaml
jobs:
  complexity:
    if: github.event_name == 'pull_request'
    uses: Manolii-org/ai-starter-pack/.github/workflows/complexity-advisory-reusable.yml@<sha> # vX.Y.Z
    with:
      pack_ref: <sha> # vX.Y.Z — same commit as the uses: pin
      # Optional: extensions: 'py,ts,tsx', ccn_threshold: 12, python_version: '3.12'
      paths_ignore: |
        *.test.ts
        tests/**
```

Inputs: `extensions` (default `py,ts,tsx,js,jsx`), `paths_ignore` (newline or
comma separated globs; `*` also matches `/`, so `tests/**` skips the tree),
`ccn_threshold`, `max_annotations`, `python_version` (default `3.12`),
`runs_on` (`ubuntu-slim` is enough) and `pack_ref`. The measuring logic is
`scripts/ci/complexity_advisory.py`; run it locally in a checkout with
`pip install lizard==1.26.1` and
`python3 scripts/ci/complexity_advisory.py --base-ref=origin/main --head=HEAD`.

## restore-drill (v1.19.0+)

Scheduled Azure SQL restore drill: `az sql db restore` (point-in-time) into
a throwaway database on the same server, runs SELECT-only sanity queries,
uploads `results.jsonl` + `report.json` (90d), and deletes the drill DB in
an `if: always()` teardown — pass or fail. Caller owns `on:` (weekly
schedule recommended).

## check-branch-protection.py (v1.19.0+)

Contract-side auditor for `deployment-contracts.yaml`: reads each repo's
`protected_branches` and `required_checks` (repo-level, with per-lane
overrides), queries `repos/{r}/branches/{b}/protection` via `gh api`, and
fails (or warns without a PAT) when the live required contexts don't cover
the contract. `--emit-fixes DIR` writes ready-to-run `gh api -X PUT`
payloads that preserve the branch's existing protection settings — it
never applies changes itself.

## check-guarded-paths (v1.17.0+)

Step-level composite action enforcing `.ai/guards.json` at merge time —
diffs `base...head`, fails when a block-mode guard's paths changed without a
`guard-ok:<id>` PR label or `Guarded-Path: <id>` commit trailer. See
[`docs/guarded-paths.md`](../../docs/guarded-paths.md) for the taxonomy and a
ready-to-paste caller job.

## Coordinated release proposal validation

`.github/actions/validate-release-manifest` validates the version 1 immutable
subject against `schemas/release-manifest.v1.schema.json` and its independently
retained expected ID. It grants no execution authority. Generic activation-only
continuation and Git admission CAS helpers live beside it; provider approval
binding remains an explicit qualification gate. See
[`docs/coordinated-releases.md`](../../docs/coordinated-releases.md) for the
ownership, legacy/shadow rollout and recovery contracts. Pin a reviewed immutable
release containing this action; existing products are not automatically adopted.

## Registry + contract schemas and validators

- `schemas/automation-registry.schema.json` + `scripts/validate-automation-registry.py`
- `schemas/deployment-contract.schema.json` + `scripts/check-deployment-contract.py`

Instance-owned config validated nightly in the control repo: every scheduled
automation registered with owner + risk tier, and every product repo's lane
model diffed against its real workflows (trigger branch, required jobs,
rollback, concurrency group). Both scripts support `--mode local` (sibling
checkouts) and `--mode github` (`gh api`).
