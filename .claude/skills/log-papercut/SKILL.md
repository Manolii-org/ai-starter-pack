---
name: log-papercut
version: 1.0.0
description: "Capture small agent-friction papercuts — missing tools, wrong defaults, flaky workflows, unclear instructions — as redacted structured signals so framework fixes are evidence-led. Use when a correction or workaround reveals a repeatable framework problem; not for ordinary task errors."
type: skill
safety_tier: green
requires_mcp: []
allowed-tools:
  - Bash
tags:
  - framework
  - telemetry
  - continuous-improvement
---

# Log papercut

Capture one small friction signal, then return to the primary task. Do not turn this into a process review.

Use this when the session exposes a repeatable framework papercut: a correction from the user, a missing tool, an unclear instruction, an unnecessary approval loop, a flaky command, or a default that creates avoidable work. Do not use it for ordinary application bugs, one-off environment failures already tracked in CI, secrets incidents, or dissatisfaction with a product decision.

## Procedure

1. Summarise the friction in one neutral sentence. Keep it under 500 characters.
2. Remove secrets, credentials, client names, private data, prompts and file contents. Include only the mechanism and recovery shape.
3. Choose the narrowest category: `missing-tool`, `bad-instructions`, `permission`, `flaky-tool`, `wrong-default`, `missing-context`, `slow-workflow`, or `other`.
4. Run:

```bash
python3 "${CLAUDE_PLUGIN_ROOT:-.}/scripts/log-papercut.py" \
  --category <category> \
  --surface <devin|claude|cursor|codex|openhands> \
  --summary '<one-sentence papercut>' \
  --frequency <once|repeat|every-session> \
  --impact <cosmetic|minor|material|blocking>
```

   Add `--skill <name>` or `--command <name>` when the friction belongs to one. Add `--context '<short recovery note>'` only when it is non-sensitive and needed to reproduce or prioritise the issue.

   Use the consumer repository as the working directory so `.ai/papercuts.jsonl` stays local to that repository. When the skill is loaded outside a plugin installation and `${CLAUDE_PLUGIN_ROOT}` is unset, the fallback expects the consumer/framework checkout to contain the shipped script at `scripts/log-papercut.py`.

5. Treat a mesh failure as non-blocking. The script keeps a local redacted spill in `.ai/papercuts.jsonl` and exits successfully so the primary task continues.
6. Reply with one line only: what was captured and whether it went to mesh or local spill. Do not paste the whole event.

## Boundaries

- Never capture credential values, bearer tokens, customer data, prompts, file contents, stack traces containing paths to private data, or verbatim user messages.
- Never interrupt a user solely to ask permission for this metadata capture; if the content cannot be made safe in one sentence, do not capture it.
- Do not create issues or KL notes here. Stop after capture: `/doctor` owns session-dysfunction diagnosis, `/reflect` owns eval-failure reflection and skill-patch proposals, `insight-miner` owns cross-session pattern aggregation, and fixed tool/workflow traps belong in `docs/tool-traps.md`.
