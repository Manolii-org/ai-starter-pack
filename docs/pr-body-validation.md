# PR-body validation before publishing

PR-body rules (trailers, evidence blocks, required headings) usually fail only in
CI, after a push. `scripts/pr-body-check.py` runs the owner's own validators on a
drafted body first, so the body can be fixed in the same round.

## Opt in

Add `pr_body_validators` to `config/agent-checks.json`. Each entry has a unique
`id` and an argv `command` that contains `{body}` exactly once:

```json
"pr_body_validators": [
  {"id": "routing-trailer",
   "command": ["python3", "scripts/lint-agent-routing.py", "--check-pr-body", "{body}"]}
]
```

`agent-check.py` accepts and ignores the key; only `pr-body-check.py` reads it.
Validators run without a shell from the repository root, with a 120-second
timeout each.

## Run

Draft the body at `.ai/pr-body.md` (or pass `--body PATH`), then:

```bash
python3 scripts/pr-body-check.py
```

- No validators, or no drafted body: `PR-BODY-CHECK-SKIPPED`, exit 0.
- `--require-body` turns a missing body into a failure.
- Any failing or missing validator: `PR-BODY-CHECK-FAILED`, exit 1.

This is local feedback. It does not replace the repository's CI body checks,
and a pass is not a review or merge receipt.
