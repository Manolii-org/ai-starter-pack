---
name: evaluate-ai-product-changes
version: 1.0.0
scope: platform
author: AI Starter Pack contributors
license: Apache-2.0
description: Evaluate a product change to an AI prompt, decision, classifier, output format, or fallback against representative cases and the current baseline.
type: skill
safety_tier: green
requires_mcp: []
required_entities: []
tags: [ai, evaluation, verification]
---

# Evaluate AI product changes

Start with the affected product decision, the owning acceptance criteria and the latest accepted baseline. Reuse the existing evaluation harness and approved fixtures.

1. Record the baseline and candidate prompt, model, data and tool configuration. Identify intended changes, existing guarantees and failure behavior. Fix the acceptance thresholds and the required groups of cases before assessing candidate results.
2. Cover typical cases, ambiguous and mixed inputs, unsupported inputs, and unavailable or invalid model output. Include representative recent failures when they can be sanitized. Preserve the fixture identifiers and expected fallback. Keep sensitive fixtures in their owning environment.
3. Run the two revisions on the same cases with equivalent settings and budget. Check deterministic constraints first, such as schema, permitted values, preserved amounts and fallback. Use a calibrated rubric and representative human judgments for subjective outcomes. Use repeated runs where variation affects the decision and retain the observed variance.
4. Report selected, completed, skipped and failed cases for each required group. Show baseline and candidate results, new regressions and cases needing adjudication. Preserve a regression observed during an incomplete run. Hold promotion and baseline replacement while required coverage, thresholds or adjudication are missing.
5. Keep one evidence record with the revision and fixture identities, acceptance criteria, coverage, regressions and next decision. Follow the owning release and rollback controls.

[OpenAI evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)
