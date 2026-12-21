# Muse Code PR review

Muse Code reviews each ready pull request on a tenant-owned Muse Code
subscription and posts one formal review per head commit. An auto-merge gate
can count that review as its qualifying review through
`scripts/ci/muse_review_leg.py`.

## How it runs

1. `Muse PR Review` (`.github/workflows/muse-pr-review.yml`) runs on
   `pull_request` for non-draft PRs. It holds no credentials and only echoes a
   request.
2. When it completes, the default-branch `Muse Trusted Review Worker`
   (`.github/workflows/muse-review-worker.yml`) checks out the trusted
   `workflow_sha`, installs the official Muse CLI before any credential is
   present, then runs `scripts/ci/muse_review_worker.py run`.
3. The worker admits only:
   - the exact request workflow;
   - a same-repository head (fork PRs are skipped);
   - exactly one open, non-draft PR whose live head still equals the requested
     head.
4. It skips a head that already has a Muse review, so each head gets at most one
   paid run. It also skips a diff over 400 KB.
5. It reads the head commit's diff through the API, from the immutable
   `base...head` comparison, and passes it to `muse exec` as delimited,
   untrusted data:
   - no tools: `--preset empty` with shell and writes disabled;
   - one model step;
   - the native `--output-schema`;
   - an empty workspace.

   PR code is never checked out or executed.
6. The verdict is decided in code: any P0/P1 finding, or a `blocking` answer,
   blocks.
7. Before publishing, the worker re-checks the live head.
8. It posts one review on that commit:
   - `COMMENT` when clean;
   - `REQUEST_CHANGES` when blocking.
9. Only after that, and only while the same head is still live, it dismisses
   its own earlier request-changes reviews on superseded heads. A run that
   skips because this head already has a Muse review does the same cleanup. A
   run that ends without a verdict for this head (oversized diff, model error,
   moved head) leaves the older veto in place; a failed run shows red in the
   Actions tab.

## Turning it on

| Setting | Kind | Required | Purpose |
|---|---|---|---|
| `MUSE_REVIEW_ENABLED` | variable | yes, `true` | Opt-in; both workflows are skipped (no runner minutes) otherwise |
| `MUSE_CODE_SUBSCRIPTION_KEY` | secret | yes | Tenant-owned Muse Code subscription key |
| `MUSE_REVIEW_MODEL` | variable | no | `muse-spark-1.3` (default), `muse-ember-1.1` or `muse-wonder-1.0` |
| `MUSE_REVIEW_RUNNER` | variable | no | JSON runner label; defaults to `"ubuntu-24.04"` |

The worker only runs from the default branch. After merging the pack update,
set the variable and secret. The next ready PR push requests a review.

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
