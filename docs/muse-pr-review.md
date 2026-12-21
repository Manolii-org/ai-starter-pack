# Muse Code fallback review

PR review is one function: the Codex review lane. Codex reviews each ready pull
request first. When the Codex subscription is low on capacity, the same trusted
worker hands that head's code review to Muse Code, which reviews it on a
tenant-owned Muse Code subscription and posts one formal review for that head
commit. An auto-merge gate can count that review as its qualifying review
through `scripts/ci/muse_review_leg.py`. It is never labelled or counted as a
Codex review.

## How it runs

1. `Codex PR Review (advisory)` requests the review exactly as before. Muse
   adds no request workflow, trigger or admission of its own. It inherits the
   Codex lane's switches, the non-draft and same-repository checks, and the
   `skip-ai-review` opt-out.
2. The default-branch `Codex Trusted Review Worker`
   (`.github/workflows/codex-review-worker.yml`, run name
   `Codex Trusted Review [pr=N sha=<head>]`) runs Codex for the admitted head.
3. Only if the code lane ends `blocked_quota` because the Codex account is low
   does the worker hand off. That covers:
   - a usage window at the admission ceiling;
   - a reached spend control or rate limit;
   - quota exhausted mid-run.

   A busy session, missing credentials, a scan failure or the security lane
   never hand off. The trusted Codex step publishes the hand-off as job outputs
   (`muse_fallback`, `pr_number`, `head_sha`; `codex_review_worker.result_outputs`).
4. The separate `muse_fallback` job then:
   - checks out the trusted `workflow_sha`;
   - installs the official Muse CLI before any credential is present, through
     the framework's one installer, `scripts/ci/install-muse-cli.sh` (see
     [Installer](#installer));
   - runs `scripts/ci/muse_review_worker.py fallback --pr N --head SHA`.

   The Muse key is only in that job, never next to the Codex credentials.
5. The fallback re-reads the PR and proceeds only while it is an open,
   non-draft, same-repository PR whose live head is still the handed-off head.
6. It skips a head that already has a published Muse review, including one a
   maintainer has dismissed. That check only sees published reviews: if Muse
   runs but publishing fails, a retry runs (and pays for) the model again. It
   also skips a diff over 400 KB.
7. It reads the diff through the API, from the `base...head` comparison of the
   fixed head commit against the base branch as it stands now, and passes it to
   `muse exec` as delimited, untrusted data:
   - no tools: `--preset empty` with shell and writes disabled;
   - one model step;
   - the native `--output-schema`;
   - an empty workspace.

   PR code is never checked out or executed.
8. The verdict is decided in code: any P0/P1 finding, or a `blocking` answer,
   blocks.
9. Before publishing, the fallback re-checks the live head.
10. It posts one review on that commit:
    - `COMMENT` when clean;
    - `REQUEST_CHANGES` when blocking.
11. Only after that, and only while the same head is still live, it dismisses
    its own earlier request-changes reviews on superseded heads. A run that
    skips because this head already has a Muse review does the same cleanup. A
    run that ends without a verdict for this head (oversized diff, model error,
    moved head) leaves the older veto in place; a failed run shows red in the
    Actions tab.

The `Codex review coverage` check still reports that Codex did not review the
head; the Muse review is what the auto-merge gate counts.

## Turning it on

| Setting | Kind | Required | Purpose |
|---|---|---|---|
| `MUSE_FALLBACK_ENABLED` | variable | yes, `true` | Lets Muse stand in when Codex is low; the fallback job is skipped (no runner minutes) otherwise |
| `MUSE_CODE_SUBSCRIPTION_KEY` | secret | yes | Tenant-owned Muse Code subscription key |
| `MUSE_REVIEW_MODEL` | variable | no | `muse-spark-1.3` (default), `muse-ember-1.1` or `muse-wonder-1.0` |
| `MUSE_REVIEW_RUNNER` | variable | no | JSON runner label; defaults to `"ubuntu-24.04"` |

The Codex review lane must already be enabled; the fallback only runs from the
default branch, inside its worker. After merging the pack update, set the
variable and secret.

The fallback follows each organisation's subscription policy. An organisation
pinned to one subscription leaves `MUSE_FALLBACK_ENABLED` unset. Buro Built, for
example, is Codex-only (`required_provider: codex` in master's
`config/managed-cli-providers.yaml`). In every other organisation that
consumes the pack, such as Manolii and CPDcheck, the same workflow,
installer and verdict leg arrive through `copier update`. Only the variable
and the tenant's own secret differ.

## Installer

`scripts/ci/install-muse-cli.sh` is the only Muse CLI installer in the
framework. It:

- drops every credential before it downloads anything;
- downloads one exact Muse release binary (`MUSE_VERSION`) and stops unless its
  sha256 equals the reviewed digest for the runner's architecture. No
  installer or launcher script runs, and `install.sh` is never used;
- uses the same release and digests as every other workflow that installs
  Muse, such as the `actions-runner-fleet` Codex review fallback, so every
  organisation runs one reviewed Muse version;
- sets `MUSE_NO_AUTO_UPDATE=1`, which the worker passes through to `muse`, so
  the binary is not replaced during the run;
- runs its `muse --version` check with `env -i` and a scratch `HOME`; the
  probe therefore does not inherit the Actions command-file variables
  (`GITHUB_ENV`, `GITHUB_OUTPUT`, `GITHUB_PATH`, etc.) and runs against a
  separate `HOME` that the script removes on exit.

A download that does not match fails closed, with `does not match its pinned
sha256`, and installs nothing. To move to a new release, take the version and
per-architecture digests from Meta's official release manifest, review the
release, and update the script and its synced copies in one change. The pinned
version must stay at or above the worker's minimum Muse CLI version.

## Trust model

The leg trusts a review only when all of these hold:

- the author is `github-actions[bot]` (type `Bot`, id `41898282`);
- `commit_id` equals the head being gated;
- the body carries:
  - `<!-- muse-pr-review:v1 -->`;
  - exactly one typed publication line naming the same head;
  - for a clean verdict, the exact line
    `Muse Code found no blocking issues on this commit.`

The publisher renders every line of model text on a single flattened line, with:

- comment markers escaped;
- code fences broken;
- mentions defused.

So model output cannot forge the marker, the publication line or the clean line.

`muse_review_leg.py --head-sha <sha>` reads the PR reviews JSON on stdin and
prints one verdict:

- `block`: a trusted Muse review on the head requests changes or publishes a
  blocking verdict;
- `satisfy`: a trusted, well-formed clean review on the head;
- `none`: anything else, including malformed input.

A Muse review is its own reviewer. It never uses, imitates or satisfies a Codex
or CodeRabbit marker, phrase or identity, and their evidence never satisfies it.

Other workflows in the same repository can also post as `github-actions[bot]`.
Changing a workflow is therefore part of the trust boundary. Gates should keep
requiring resolved review threads for workflow-path changes.
