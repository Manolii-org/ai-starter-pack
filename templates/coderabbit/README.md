# CodeRabbit standard

CodeRabbit is a credit-limited second opinion. Required CI, Codex review and the
PR-assessment judge carry routine review, so CodeRabbit is spent where it adds the most.

## Profiles

| Profile | File | Use when |
|---|---|---|
| `opt-in` | `opt-in.yaml` | Default for every organization and for repositories without a PR-assessment judge. |
| `judge` | `judge-base.yaml` plus the repository's review labels and path instructions | The repository runs `pr-assessment.yml` and applies its review labels through the owning automation. |

`opt-in` settings:
- `auto_review.enabled: false` with `labels: ["coderabbit-review"]`. A ready PR is reviewed
  only when it carries the label. A positive label starts a review even while automatic review
  is off; negative-only labels never opt a PR in.
- `auto_incremental_review: false`. Later pushes do not trigger a re-review. Batch fixes,
  then comment `@coderabbitai review` once.
- `drafts: false`, `review_status: false` (no skip-notice comments), `commit_status: true`.

`judge-base.yaml` enables review for ready PRs and skips mechanical sync and dependency
titles. When the judge covers agent PRs labelled `cr-skip`, apply
`reviews.auto_review.labels: ["!cr-skip"]` with the repository's binding.

## Organization default

CodeRabbit applies the `.coderabbit.yaml` in a repository named exactly `coderabbit` to every
repository in the organization that has no file of its own. It outranks dashboard repository
settings, and a repository file replaces it (no merge unless `inheritance: true`).

1. Create a private repository `<org>/coderabbit`.
2. Add `opt-in.yaml` as its `.coderabbit.yaml`.
3. Make sure the CodeRabbit app is installed on that repository.

New repositories then start on `opt-in` with no further setup. Give a repository its own
file only when it has a PR-assessment judge or a recorded reason to differ.

## Using opt-in

- Add `coderabbit-review` to a ready PR when the change is risky (authentication, data,
  payments, migrations, shared contracts) or a second opinion is wanted.
- Draft PRs are never reviewed; mark the PR ready first.
