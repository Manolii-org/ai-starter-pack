# GitHub Actions secrets contract

Platform-scope standard for how GitHub Actions secrets reach a repository when
Doppler is the source of truth. It exists to make a repo's secrets design
machine-checked at the point of change, instead of rediscovered from live state
by whichever agent touches it next.

Audience: agents and humans changing Doppler syncs, Doppler secrets, GitHub
Actions secrets or workflows that read secrets.

## Why

On 2026-12-19/20 an agent built a Doppler reference layer for one repo from
"every secret any workflow reads". That pulled production-environment keys
toward repo scope, against the repo's own earlier hardening. The design was
documented, and a pointer to it existed, but neither was read before Doppler was
written to, and a runbook that contradicted the live state was dismissed as
"stale". The reference implementations below encode the intended design; this
contract adds a check that fails when workflows and the declared design
disagree, and a guard that makes an agent run that check before it writes.

## Rules

1. **Doppler is the source of truth.** Repo-level GitHub Actions secrets hold only
   (a) door keys (bootstrap tokens an owner pastes by hand) and (b) a per-repo
   allowlist of low-blast-radius CI keys.
2. **Production and runtime keys live only on gated GitHub Environments**,
   synced from the runtime config, never at repo level.
3. **Exactly one repo-level Doppler to Actions sync per repo**, and its source is
   a **filtered reference config**. That config contains only
   `${project.config.KEY}` references (or literals with a note) for the repo's
   `repo`-class keys. Never attach a full runtime config to repo scope.
4. **Doppler facts to remember.**
   - One repo-level Actions sync per repo per integration. A second attempt fails
     with "There is already an existing integration for this setup".
   - Syncs are listable: `GET /v3/integrations` returns each integration with a
     `syncs` array. `GET /v3/integrations/integration` and any `/syncs` list path
     return no syncs or 404, which is not evidence that no sync exists. Check the
     right endpoint before concluding anything about sync state.
   - References cannot chain. Point a reference at the terminal literal.
   - A sync never deletes GitHub secrets it did not push. Orphans must be pruned
     deliberately.
   - Each sync writes `DOPPLER_PROJECT`, `DOPPLER_CONFIG` and `DOPPLER_ENVIRONMENT`
     into the target. Names only; this is the one documented exception to
     "exactly the declared keys".
5. **When a repo doc contradicts observed state, treat the doc as the design and
   ask the owner before acting.** Do not label it stale and proceed.

Reference implementations: Manolii `master` (filtered config `master-gha/prd`)
and Buro `bcp-core` (`docs/doppler-structure.md` section 4a and its
`lint-workflow-secrets.py`; filtered config `bcp-core/gha`). Buro `buromaster`
uses `buromaster-gha/prd`. Read the repo's own design doc first; this standard
does not replace it.

## Manifest: `config/gha-secrets.yaml`

One per repo. Schema: `schemas/gha-secrets.schema.json`. Starter:
`templates/gha-secrets/gha-secrets.yaml`. Names and references only, never values.

```yaml
version: 1
repo: owner/name
contract_doc: docs/secrets.md          # the repo's human design doc
doppler:
  workplace: your-workplace-slug       # registry slug, never a display name
  repo_sync: {project: your-repo-gha, config: prd}   # null if the repo has no sync
secrets:
  GH_TOKEN:          {class: repo, source: "${project.config.KEY}", purpose: "..."}
  DOPPLER_TOKEN_CI:  {class: door-key, source: manual, purpose: "bootstrap read token"}
  PROD_DATABASE_URL: {class: environment, environments: [production], source: "runtime-project/prd"}
  SOME_LEGACY:       {class: manual, source: manual, purpose: "why it is not in Doppler"}
```

| Class | Where it lives | `source` | Extra requirements |
|---|---|---|---|
| `repo` | Repo level, delivered by the `repo_sync` broker | A fully qualified Doppler reference `${project.config.KEY}`, or `literal` with a `note` saying why | `doppler.repo_sync` must not be null |
| `door-key` | Repo level, pasted by an owner, bootstrap only | `manual` | none |
| `manual` | Repo level, not in Doppler | `manual` | `purpose` states why it is not in Doppler |
| `environment` | Only on the listed GitHub Environments, never repo level | Free text naming the runtime config | `environments`: non-empty list of environment names |

Anything else, including an unknown class, is a violation.

## Checker: `scripts/check_gha_secret_contract.py`

Standard library plus PyYAML.

**Offline (default).** No credentials; run it in CI.

```bash
python3 scripts/check_gha_secret_contract.py            # exit 1 on a violation
python3 scripts/check_gha_secret_contract.py --strict   # warnings fail too
```

It reads `.github/workflows/**` and `.github/actions/**` and fails with
`path:line: error: [rule] message` when:

- a secret is read (`secrets.X`, `secrets['X']`, a reusable-workflow `secrets:`
  passthrough value such as `${{ secrets.X }}`) but is not declared
  (`undeclared-secret`). `GITHUB_TOKEN` is excluded. A name that a reusable
  workflow itself declares under `on.workflow_call.secrets` is an interface
  name; it is exempt there and is checked where the caller reads it.
- an `environment`-class secret is read by a job with no `environment:`
  (`environment-secret-without-environment`) or by one outside the listed
  environments (`environment-secret-wrong-environment`). `environment:` may be a
  string or a mapping with `name`; an expression is checked against the string
  literals it contains.
- a manifest rule is broken: an unknown class, a `repo` entry without a Doppler
  reference (`repo-class-without-reference`), a `manual` entry without a purpose, an
  `environment` entry without environments, and similar.

Warnings (not failures unless `--strict`): `secrets: inherit` on a reusable
workflow call, a dynamic `secrets[...]` index or whole-context use, an
environment-class read outside a job (composite actions), a dynamically computed
environment, and a declared secret no workflow reads.

**Online (`--doppler`).** Scheduled, names only. Reads `DOPPLER_TOKEN` from the
environment and sends it only to `https://api.doppler.com`. Without a token it
prints a skip message and exits 0 (`--require-online` makes that a failure).

- The `repo_sync` config holds exactly the `repo`-class keys and nothing else
  (the three `DOPPLER_*` keys Doppler injects are ignored).
- Every `repo`-class reference points at a key that exists.
- `GET /v3/integrations` shows exactly one repo-level Actions sync for the repo,
  sourced from the declared `repo_sync` config (zero when `repo_sync` is null).
  Sync repository identity is read tolerantly because Doppler does not document it
  for every integration; a GitHub sync that exposes no repository identity is
  reported as a warning, never guessed.
- `--doppler-resolve` also checks that each broker key has a computed value. That
  is the one mode that reads values: they stay in process memory, are tested for
  presence and are never printed or written.

**Ack and override (for the guard).**

```bash
python3 scripts/check_gha_secret_contract.py --ack owner/name
python3 scripts/check_gha_secret_contract.py --override owner/name --reason "owner authorised: ..."
```

`--ack` runs the offline check (and the online one with `--doppler`); only if it
passes does it write `.ai/sessions/gha-contract-ack.json`
(`{repo, manifest_sha256, at}`). `--override` appends an audited row to
`.ai/bypass-log.jsonl`. Both files are git-ignored session state.

## Change-time guard: `scripts/gha_secrets_guard.py`

A PreToolUse hook in its own module and its own hook entry
(`.claude/settings.json`, matcher `Bash|mcp__.*`; shipped in the plugin's
`hooks.json`). It does not alter the model-routing or path guards. It blocks:

- Doppler sync create, delete and update, and secret update and delete: MCP
  `syncs_create|delete|update`, `secrets_update|delete`; REST
  `api.doppler.com/v3/configs/config/syncs` and `/v3/configs/config/secrets` with
  a write method; `doppler secrets set|delete|upload`.
- GitHub Actions secret writes: `gh secret set|delete|remove`, and `gh api` or
  `curl` write methods against `.../actions/secrets/...` or
  `.../environments/<env>/secrets/...`.

unless, for the target repo, a fresh ack exists (default 8 hours, set by
`GHA_CONTRACT_ACK_TTL_HOURS`) whose `manifest_sha256` still matches the manifest
(so editing the manifest after the ack invalidates it), or an owner-authorised
override is recorded. Every use of an override is logged again as
`pretool/gha-secrets-contract-bypass`. The block message names this document and
the ack command and never echoes the command line (it may hold a value).

The target repo is the explicit `-R` or API path repo when present, else the
checkout's git origin. A Doppler write has no repo in its call, so it is held to
the checkout you run it from. To ack another repo, run the checker with
`--repo-root` pointing at that checkout; that ack is bound to time but cannot be
re-hashed from here.

Settings:

| Variable | Default | Effect |
|---|---|---|
| `GHA_SECRETS_GUARD_MODE` | `block` | `warn` prints the message to stderr and never blocks |
| `GHA_SECRETS_GUARD_REQUIRE_MANIFEST` | unset | In a repo with no `config/gha-secrets.yaml` the guard only warns, so an unadopted repo is not wedged; set `1` to block there too |

Limits, stated plainly: command-shape inspection is a tripwire, not a security
boundary. It cannot see interpreter writes (`python3 -c ...`), variable-built URLs
or another tool's API client. It is not run when no repository root resolves,
which includes a session whose project root sits above its repos (project hooks
do not load there at all). Pair it with the offline check in CI and the Doppler
markers below.

## Doppler-side markers

- Runtime project descriptions: "Runtime config - never attach a repo-level
  GitHub Actions sync; see `<repo>/config/gha-secrets.yaml`".
- Broker config: a note on each key naming the manifest.

## Adopting in a repo

1. Read the repo's own secrets design doc. Where it and the live state disagree,
   stop and ask the owner (rule 5).
2. Copy `templates/gha-secrets/gha-secrets.yaml` to `config/gha-secrets.yaml` and
   declare every secret the workflows read, with the correct class.
3. Run the offline check until clean and add it to the repo's CI (a Fast Tier
   job or any step that runs `python3 scripts/check_gha_secret_contract.py`).
4. Schedule `--doppler` with a read-scoped `DOPPLER_TOKEN`.
5. Add the Doppler-side markers.

Before changing a Doppler sync, a Doppler secret or a GitHub Actions secret:
run the offline check, then `--ack`.
