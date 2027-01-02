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
