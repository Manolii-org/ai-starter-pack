---
name: retry-safe-writes
version: 1.0.0
scope: platform
author: AI Starter Pack contributors
license: Apache-2.0
description: Design or verify retries for writes, jobs, webhooks, and provider calls when a timeout, crash, duplicate request, or lost acknowledgement can leave the outcome uncertain.
type: skill
safety_tier: green
requires_mcp: []
required_entities: []
tags: [idempotency, reliability, verification]
---

# Retry-safe writes

Use the owning contract for the operation, caller, scope, affected data and permitted effects. Identify where the effect commits, what acknowledges it and where the authoritative state or receipt can be read.

1. **Keep one logical operation identifiable.** Reuse its stable key and request identity across retries, restarts and worker handoffs. Bind the key to the owner scope, action and meaningful input. Return the original outcome for a matching completed request. Reject a conflicting request that reuses the key. Check provider key retention before relying on replay.
2. **Resolve uncertainty before repeating the effect.** Distinguish a definite failure before commit, a pending operation, a confirmed effect and an unknown result. Read back the durable state or receipt using the original identifier. When readback is inconclusive, replay only through a contract that guarantees the same scoped effect. Otherwise record the unknown outcome and hold the dependent transition.
3. **Resume from durable progress.** Keep pending work and completion evidence across process or source lifecycle changes. Use the owning concurrency control so overlapping attempts cannot both claim the same effect. Couple a local state change and its delivery record transactionally where the system supports it. Use provider-side idempotency for a remote effect and resume from its recorded outcome.
4. **Bound and verify recovery.** Retry transient failures under the owning attempt and time budgets. Honor provider retry timing, and keep terminal failures visible. Where reversal is authorized, make it a separate auditable operation linked to the original effect. Exercise lost acknowledgements, competing attempts and restart after commit with isolated fixtures. Verify one effective change, original receipt reuse and readable state for any unfinished work.

Record the operation and scope, durable state, observed effect or unknown result, and any remaining decision. Keep request payloads and credentials out of shared evidence.

[Stripe idempotency](https://docs.stripe.com/api/idempotent_requests) · [Azure retry pattern](https://learn.microsoft.com/azure/architecture/patterns/retry) · [Temporal activity definitions](https://docs.temporal.io/activity-definition)
