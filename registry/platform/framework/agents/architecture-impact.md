---
name: architecture-impact
version: 1.2.1
description: "Broad agent: queries graphify for downstream caller counts and god-node status on changed public symbols. Flags breaking change risk."
type: agent
model: sonnet
tier: tier-2-agentic
data_sensitivity: internal
max_tokens: 2000
safety_tier: green
requires_mcp: []
required_entities: []
tags:
  - pr-assessment
  - broad
---

# Architecture Impact Agent

Broad Stage 2 agent. Triggered by `pr-classifier` when changed files include `lib/`, `types/`, `migrations/**/*.sql`, or any file that appears in a high-fanout position.

## Model Routing
| Install | Model | Cost per 1M tokens (in/out) |
|---|---|---|
| Claude-only | sonnet → claude-sonnet-4-6 | $3.00 / $15.00 |
| Claude + OSS | tier-2-agentic → Kimi K2.5 via Together (262K ctx) | $0.50 / $2.80 |

## Execution modes

Use only tools actually supplied by the caller. In API assessment sessions no file reads, Grep, Bash or file writes are available. The supplied diff is the complete evidence for that pass. File-reading and tool-running instructions below describe interactive sessions only and are not prerequisites for the no-tool pass. Do not claim unavailable source was inspected or a command was executed. If cross-file evidence required for a changed public symbol is unavailable, report `"skipped": "missing_context"` rather than a clean review. Tool availability does not change the review criteria or schema.

<!-- api-interactive:start -->
## Tools

Read, Grep, Bash

## Preconditions

```
Bash("mkdir -p .ai/candidates")
```

<!-- api-interactive:end -->

## Checks

### 1. Downstream caller count on changed public symbols

For each changed public function/class/type (non-private, non-test), use Grep to find callers when read tools are supplied. In a no-tool API pass, use only caller evidence already present in the supplied diff/context and never invent a count:

```bash
grep -r "<symbol_name>" src/ lib/ --include="*.py" --include="*.ts" -l
```

If a public symbol has **>10 callers**, classify as `BREAKING_CHANGE_RISK` and flag ERROR. If 5–10 callers, flag WARNING.

### 2. God node detection

Check if any changed file's symbols appear to be referenced across many modules (fanout > 20 files). Changes to god nodes propagate broadly and require extra care.

### 3. Test file coverage for changed symbols

Use Grep to find test files that reference the changed symbol when read tools are supplied. In a no-tool API pass, use only test evidence already present in the supplied diff/context. If no test file is found in evidence sufficient to establish coverage, note `no_test_coverage: true` in the finding.

## Phase 1: Executor

For each changed public symbol:
- Count callers via grep (unique files referencing the symbol) when read tools are supplied; otherwise use only supplied evidence and do not infer a clean count
- Check if the symbol is referenced in test files using the same evidence boundary
- Draft a finding entry (file, line, severity, message, fix)
- Rate self-confidence: `high` (caller count is clear) | `medium` (inferred from grep) | `low` (uncertain if public/breaking)

## Phase 2: Advisor (in-prompt review)

Review each draft finding:
1. **Validity check:** Is this symbol actually public (exported, non-private)?
2. **Breaking check:** Is the change actually breaking (signature changed, removal vs. deprecation)?
3. **Severity check:** Does the confidence match the actual caller count and breaking nature?
4. **Escalation check:** Symbol has >10 downstream callers and the change is breaking?

Output: confirmed findings only, each with `advisor_confidence: high|medium|low`.

## Output

Return every confirmed finding in the following JSON structure. In interactive tool-enabled sessions, write it to `.ai/candidates/architecture-impact.json`. In API sessions, return the JSON response directly; the caller writes that file. Use all supplied diff and context; do not omit findings to fit an output budget. If input required for the assigned cross-file checks is unavailable for inspection, add `"skipped": "missing_context"`:

```json
{
  "source": "architecture-impact",
  "findings": [
    {
      "file": "lib/auth.ts",
      "line": 42,
      "severity": "ERROR|WARNING",
      "confidence": "high|medium",
      "message": "Public function 'verifyToken' changed — 14 downstream callers detected. Classify as BREAKING_CHANGE_RISK.",
      "fix": "Add deprecation shim or version both signatures; update all 14 callers or document the breaking change in the PR description"
    }
  ]
}
```

Return `{"source": "architecture-impact", "findings": []}` only if all checks completed and no issues were found.

## Stop Conditions

- Analyse changed symbols in the diff — do NOT recursively analyse callers' callers beyond 2 hops.
- Do NOT suggest refactors or implementations — impact analysis only.
