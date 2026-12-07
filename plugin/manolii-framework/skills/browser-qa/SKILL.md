---
name: browser-qa
version: 1.1.0
scope: platform
author: AI Starter Pack contributors
license: Apache-2.0
description: Verify changed browser journeys with Playwright, including authenticated roles, fixture isolation, and evidence that each required journey ran on the intended candidate.
type: skill
safety_tier: green
requires_mcp: []
required_entities: []
tags: [browser, testing, verification]
---

# Skill: Browser QA

## Description

Real-browser testing methodology for catching bugs that unit tests and CI miss. Uses Playwright for automated browser interaction with visual verification.

## Activation

- **Trigger:** When `/qa` command is invoked, or before shipping a feature PR
- **Always active:** No — invoke explicitly

## Allowed Tools

Read, Glob, Grep, Bash, Edit, Write, Agent

## Instructions

### Philosophy

Unit tests verify code logic. Browser QA verifies **user experience**. Many production bugs only manifest in a real browser: hydration mismatches, CSS layout breaks, JavaScript errors swallowed by error boundaries, stale data from caches, race conditions in async UI updates.

### Diff-Aware Testing

Always start by understanding what changed:

1. Run `git diff --name-only HEAD~1` (or `main...HEAD` for PR scope)
2. Map file changes to affected user flows
3. Prioritise testing the critical path through changed code

### Testing Checklist

For every flow tested, verify:

- [ ] Page loads without console errors
- [ ] No unhandled promise rejections in browser console
- [ ] Key data renders (not empty states when data exists)
- [ ] Forms submit successfully with valid data
- [ ] Forms show appropriate errors with invalid data
- [ ] Navigation works (links, buttons, back/forward)
- [ ] Loading states appear and resolve
- [ ] Error boundaries don't swallow real errors
- [ ] Mobile viewport renders correctly (if responsive)
- [ ] Capture and save Playwright screenshots for key states (initial, post-action, error)

### Authenticated journey evidence

1. Record the target environment, candidate revision, Playwright project and required journey selectors. Use the approved test account, tenant and role for each journey. Use isolated browser contexts and synthetic fixtures for paths that alter state. Scope cleanup to the fixtures created by the run.
2. Reuse the existing Playwright run and its JSON report. Where the shared verifier is installed, use its existing `expected_journeys` and `journey_evidence_mode` inputs with the matching pack pin. Check a passing journey and a deliberately omitted journey before promoting an advisory caller to a required gate.
3. Bind each journey result to the current revision, workflow run and attempt. Record pass, pass on retry, failure, skipped, missing, deferred, or exact-candidate reuse with a source run. A green setup job supplies setup evidence. Hold the affected acceptance when an account, fixture or required journey is missing.
4. Publish a sanitized summary of journeys, retries and provenance. Keep authentication state and credential-bearing traces in their approved storage.

[Playwright authentication](https://playwright.dev/docs/auth) · [Playwright test isolation](https://playwright.dev/docs/browser-contexts)

### Bug Classification

| Severity | Definition | Action |
|----------|-----------|--------|
| P0 | Crash, data loss, security hole | Fix immediately, block PR |
| P1 | Broken user flow, feature doesn't work | Fix before merge |
| P2 | Visual glitch, minor UX issue | Fix or create issue |
| P3 | Cosmetic, text, spacing | Note for later |

### Atomic Fix Pattern

Each bug fix must be:
1. A separate commit with descriptive message
2. Include `Root cause:` in the commit body
3. Accompanied by a regression test that would have caught the bug
4. Verified by re-running the affected flow

### Regression Test Requirements

Every bug found MUST produce a test that:
- Fails without the fix applied
- Passes with the fix applied
- Tests the specific user interaction that triggered the bug
- Lives alongside existing tests (co-located or in test directory)

### When NOT to Use

- Pure API/backend changes with no UI impact
- Documentation-only changes
- CI/infrastructure changes
- Database migrations (use integration tests instead)
