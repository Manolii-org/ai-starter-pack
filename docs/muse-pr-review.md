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
4. The separate `muse_fallback` job calls the one Muse fallback,
   `.github/workflows/muse-fallback-review-reusable.yml`, which:
   - checks out the trusted `workflow_sha`;
   - installs the official Muse CLI before any credential is present, through
     the framework's one installer, `scripts/ci/install-muse-cli.sh` (see
     [Installer](#installer));
   - runs `scripts/ci/muse_review_worker.py fallback --pr N --head SHA`.

   The Muse key is only in that job, never next to the Codex credentials.
5. The fallback re-reads the PR and proceeds only while it is an open,
   non-draft, same-repository PR whose live head is still the handed-off head
   and that carries no hold label (re-read live, so a label added after
   admission still stops the diff leaving GitHub). The hold labels are
   `skip-ai-review` plus the `hold_labels` of the repository's
   `.github/codex-automation.json` on its default branch (for example
   `human-merge`, `security-remediation`), the same holds the Codex lane obeys.
   With no policy file only `skip-ai-review` holds; a policy the worker cannot
   read, or whose `hold_labels` is not a short list of label names, stops the
   run before the diff is fetched. When that policy sets `allowed_bases`, the
   PR's live base branch must be one of them, so a retarget to another branch
   at the same commit is skipped too; a malformed `allowed_bases` stops the
   run, and a policy without it leaves the base unrestricted. Muse always reads
   the standard `.github/codex-automation.json`: a repository whose hosted Codex
   worker uses another `policy_path` must keep the holds and bases it wants Muse
   to obey in the standard file too. `allowed_bases` is the hosted worker's
   admission list, so a caller that admits PRs itself, such as an inline Codex
   review that also covers stacked PRs, passes `base_scope: caller`: Muse then
   trusts that caller's base admission and skips the policy's `allowed_bases`
   check (hold labels, the live head, and the admitted base commit are still
   checked, and `caller` requires a non-empty `base_sha` so the comparison
   the diff is fetched against is the one the caller admitted — a retarget
   to another branch at the same commit still passes). When the caller handed
   off the base commit Codex admitted (`base_sha`), the PR's live base must
   still be that commit: a PR retargeted since admission is skipped, not
   reviewed against the old comparison.
6. It skips a comparison that already has a published Muse review, including
   one a maintainer has dismissed. Each review records the exact
   `base...head` it covered on a line the worker renders
   (`<!-- muse-pr-review-comparison BASE...HEAD -->`), and only a review with
   one such record counts. A newer base tip also qualifies if GitHub confirms
   a forward move and an unchanged merge base with the head. That check only sees published reviews: if Muse runs
   but publishing fails, a retry runs (and pays for) the model again. It also
   skips a diff over 400 KB.
7. It reads the diff through the API, from the `base...head` comparison of the
   fixed head commit against the admitted base commit (or, without one, the
   base commit the PR pointed at when the run started, never the moving branch
   name), so the diff Muse reviews is exactly the comparison its review
   records. It passes the diff to `muse exec` as delimited, untrusted data:
   - no tools: `--preset empty` with shell and writes disabled;
   - one model step;
   - the native `--output-schema`;
   - an empty workspace.

   PR code is never checked out or executed.
8. The verdict is decided in code: any P0/P1 finding, or a `blocking` answer,
   blocks.

   A clean answer must also show its work, or it is not a review. Its summary
   must describe the change (a stub such as "Placeholder" does not), and its
   `reviewed` list must name every changed file with a note on what was checked
   (at least 40 of them in a larger diff). A path that `git` quotes inside its
   header — one with control or non-ASCII characters — or one longer than 250
   characters is never required: it cannot be named in a note, and a smaller
   diff of only such paths is treated as already complete. Otherwise Muse is
   asked once more, inside the same time limit and only when at least 60
   seconds of that limit remain. If the second answer falls short too, nothing
   is posted, the run warns, and the head has no Muse coverage. A blocking
   answer is always published. This check rejects empty and incomplete answers;
   it cannot prove that a note is true.
9. Before publishing, the fallback re-checks the live PR the same way: head,
   hold labels, allowed base branch and admitted base. Any change publishes nothing.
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

## Calling it from a repository's own Codex review

Some repositories run their Codex review inline in their own
`codex-pr-review.yml` rather than through the trusted worker. They call the
same fallback, pinned by full commit SHA, from a job that runs after the
Codex job:

```yaml
  review:
    outputs:
      codex_rc: ${{ steps.scan.outputs.rc }}   # the Codex CLI exit code
    # ... the existing Codex review, which uploads its redacted output

  muse_fallback:
    needs: review
    # A clean or skipped Codex run starts no runner here at all.
    if: >-
      always() && needs.review.outputs.codex_rc != '' &&
      needs.review.outputs.codex_rc != '0' && vars.MUSE_FALLBACK_ENABLED != 'false'
    permissions:
      contents: read
      pull-requests: write
    uses: Manolii-org/ai-starter-pack/.github/workflows/muse-fallback-review-reusable.yml@<sha> # vX.Y.Z
    with:
      pr_number: ${{ github.event.pull_request.number }}
      head_sha: ${{ github.event.pull_request.head.sha }}
      codex_rc: ${{ needs.review.outputs.codex_rc }}
      codex_output_artifact: codex-pr-review-${{ github.run_id }}
      key_doppler_project: <project>
      key_doppler_config: <config>
    secrets:
      MUSE_KEY_DOPPLER_TOKEN: ${{ secrets.<read-only token for that config> }}
```

- **Decide.** A credential-free job reads only the last 16 KB of the caller's
  already-redacted Codex output (`muse_review_worker.py classify`), and of that
  only the CLI's own terminal error diagnostic (an `ERROR:` line that is the
  last non-empty line, after removing the CLI's own `tokens used` usage footer,
  which it prints after the error when the turn had already reported usage).
  Review text that discusses authentication or quotas
  never counts, nor does an `ERROR:`-looking line followed by any other output.
  Muse stands in only for the Codex CLI's own error exit (code 1, which writes
  the CLI's `Error:` diagnostic last) whose error names a usage, plan or rate
  limit (`codex_quota`) or a refused sign-in (`codex_auth`: an HTTP 401 status,
  failed or required authentication, a missing or expired login, or a rejected
  API key; a path or message that merely contains `401` or `unauthorized`
  does not count). Pass the raw CLI
  exit code. A crash or signal kill (128+, such as 137), a timeout (124), any
  other code, a withheld or missing output, or a clean run never hands off:
  their output can end in the model's own review text.
- **Review.** The same review as the worker's: pinned installer before any
  credential, one formal head-bound review, counted by `muse_review_leg.py`.
  Before publishing, the worker screens the rendered review and withholds it
  entirely if it may still carry the Muse key: a 40-character fragment of the
  key or of one of its encodings (base64, hex, reversed, ROT13) after
  punctuation and whitespace are removed, or any unbroken 300-character token.
  A withheld review leaves the head without Muse coverage; nothing is posted.
- **Base moves.** A push to the base branch after admission does not cost the
  review: when GitHub reports the live base tip strictly ahead of the admitted
  base commit and the head's merge base is unchanged (so the PR's diff is the
  same), the worker continues and records the admitted comparison. A base that
  absorbed commits the PR carried, a rewritten base, or a failed read stops
  the run.
- **Key.** Pass `MUSE_CODE_SUBSCRIPTION_KEY` as a secret, or a read-only
  Doppler service token with `key_doppler_project`/`key_doppler_config`. The
  worker reads that one secret from the fixed Doppler API host, refuses
  redirects and drops the token from its environment before running Muse.
- **Switch.** Adding the calling job is the opt-in; the example keeps
  `MUSE_FALLBACK_ENABLED=false` as a kill switch. The trusted worker keeps its
  own opt-in (`MUSE_FALLBACK_ENABLED=true`). An organisation pinned to Codex
  only, such as Buro Built, adds no calling job.

## Calling it from the Codex subscription automation

The hosted Codex automation (`codex-automation-worker-reusable.yml`) reports a
head whose review ended `blocked_quota` because the subscription is low
(`subscription_quota_exhausted` or `profile_capacity_exhausted`; a busy
session never counts) as the workflow outputs `muse_fallback`,
`muse_pr_number`, `muse_head_sha` and `muse_base_sha`. The caller hands them
to the same fallback, pinned to the same pack commit as its worker. Muse then
reviews exactly the `base...head` comparison Codex admitted. A repository whose
owner set `review_exclude_paths` gets no hand-off at all: Muse reviews a whole
comparison and would see the paths kept out of model review. A head where the
credential screen refused a file gets none either, because Muse would receive
that file.

The automation hands off in one more case. When the calling job sets
`review_independence: true` under `with:` for `codex-automation-worker-reusable.yml`,
Codex does not review a change whose pull request body or head commit message
names Codex as its author. Only those two texts are read for this. An
`X-Authoring-Provider` trailer wins over `X-Originating-Agent`, and the last one of
the chosen kind wins, so a Codex trailer on an earlier commit alone does not stop
Codex reviewing. A held change goes to Muse only if the repository's policy
file (`.github/codex-automation.json`, unless the caller sets `policy_path`)
lists Muse next:

```json
"review_providers": ["codex", "muse_code"]
```

The default order is `["codex"]`, so without this key the change is held until
another reviewer looks at it.

Muse never reviews a change that it may have written, in either case or when a
repository's own Codex review hands over. The Muse worker reads the authoring
trailers in the pull request body and in every commit message. It posts nothing and
leaves `reviewed` at `false` if one of them names Muse, if an author cannot be
named, or if that history cannot be read completely (for example, 250 commits or
more). The hosted automation also checks authoring trailers before handing over
a held change. Muse requires distinct commits matching the PR count and head.
Before posting, it checks the current body and count again. An unrelated edit
to the description does not prevent publication.

An unrecognized origin such as `X-Originating-Agent: managed-cli` cannot be
named on its own, but an `X-Authoring-Provider` trailer in the same body or commit
message names it: with `X-Authoring-Provider: codex`, the change can go to Muse.

A change with no authoring or origin trailer at all is treated as human, so either
reviewer may review it. The check is only as good as the trailers.

```yaml
  muse_fallback:
    needs: automation   # the job that calls codex-automation-worker-reusable.yml
    if: needs.automation.outputs.muse_fallback == 'true' && vars.MUSE_FALLBACK_ENABLED != 'false'
    permissions:
      contents: read
      pull-requests: write
    uses: Manolii-org/ai-starter-pack/.github/workflows/muse-fallback-review-reusable.yml@<same sha> # vX.Y.Z
    with:
      pr_number: ${{ needs.automation.outputs.muse_pr_number }}
      head_sha: ${{ needs.automation.outputs.muse_head_sha }}
      base_sha: ${{ needs.automation.outputs.muse_base_sha }}
      codex_unavailable: true
    secrets:
      MUSE_CODE_SUBSCRIPTION_KEY: ${{ secrets.MUSE_CODE_SUBSCRIPTION_KEY }}
```

The Muse job runs only when Codex was out of capacity or wrote the change, so a
normal run costs no extra runner. The rendered local `codex-automation-worker.yml` carries the
same job, opt-in with `MUSE_FALLBACK_ENABLED=true`, but only for lost capacity:
that workflow does not pass `REVIEW_PROVIDER_FAILOVER_ENABLED` to its worker
step, so setting the repository variable alone does not turn on the hand-off of
Codex-written changes there.

## Outputs, one run per head, and recovery

- **Outputs.** `selected` and `reason` are the decision only (Muse was
  eligible). `reviewed` is `'true'` only when a Muse review now covers the head,
  published by this run or already present; a skip (no key, oversized diff,
  moved head) or a failure leaves it `'false'` or empty. Evidence of review is
  the formal GitHub review itself, which the merge gate reads; never treat
  `selected` as a completed review.
- **One run per comparison.** The review job's concurrency group is keyed by
  repository, PR and head, shared by every caller. A second caller for the same
  head waits, then skips if the first review covers the same diff. A started run is never
  cancelled.
- **Recovery.** Install, key and provider failures report `reviewed=false`
  without failing the advisory caller. The key step skips a failed install.
  If cleanup of superseded vetoes fails after publication, the job warns
  and retains `reviewed=true`. Check the outstanding reviews.
  To retry, re-run the Muse job itself. A cancelled job after hand-off can be
  retried on the same run. GitHub keeps the
  successful Codex job's outputs, so the hand-off is reused without reopening
  Codex. A run interrupted before it emitted the hand-off leaves that head with
  no Muse review; the Codex claim still fences it, so the next pushed head is
  the recovery path. That head stays unmergeable only where the repository's
  merge gate requires a review leg (Codex or Muse) for the head, as master's
  auto-merge gate does; check each calling repository's gate, because a
  ruleset that requires no review check does not hold the head. A
  run skipped because the PR was retargeted or opted out is not retried; the
  next admitted head starts a fresh comparison.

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
    `Muse Code found no blocking issues on this commit.`;
  - for a clean verdict with no findings, a summary of at least five different
    words. A stub is no evidence, including one an older worker published, so
    a rerun of the fallback reviews that head again.

The publisher renders every line of model text on a single flattened line, with:

- comment markers escaped;
- code fences broken;
- mentions defused.

So model output cannot forge the marker, the publication line, the clean line
or the comparison record.

`muse_review_leg.py --head-sha <sha> [--base-sha <sha>]` reads the PR reviews
JSON on stdin and prints one verdict:

- `block`: a trusted Muse review on the head requests changes or publishes a
  blocking verdict, whatever base it covered;
- `satisfy`: a trusted, well-formed clean review on the head and, when
  `--base-sha` is given, one that covers the live `base...head`
  comparison (`<!-- muse-pr-review-comparison BASE...HEAD -->`);
- `none`: anything else, including malformed input.

Pass the PR's current base commit as `--base-sha`. The exact recorded tip
needs no network read. For a different tip, the CLI uses `--repo owner/name`
(default `GITHUB_REPOSITORY`) and `GH_CI_READ_TOKEN` or `GH_TOKEN` to check
the same forward move and unchanged merge base as the worker. Without that
proof it rejects the old comparison. This ensures a PR retargeted after its
Muse review is not satisfied by a review of the old base. Reviews published
before the comparison record existed do not satisfy a base-bound consumer (fail
closed). Without `--base-sha` the leg is head-bound, as before.

A Muse review is its own reviewer. It never uses, imitates or satisfies a Codex
or CodeRabbit marker, phrase or identity, and their evidence never satisfies it.

Other workflows in the same repository can also post as `github-actions[bot]`.
Changing a workflow is therefore part of the trust boundary. Gates should keep
requiring resolved review threads for workflow-path changes.
