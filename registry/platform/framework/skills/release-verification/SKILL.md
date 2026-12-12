---
name: release-verification
version: 1.1.0
scope: platform
author: AI Starter Pack contributors
license: Apache-2.0
description: Verify actual deployment and product acceptance after a merge, promotion or cutover. Use for skipped deploy jobs, TestFlight processing and tester-group availability, or iOS device acceptance.
type: skill
safety_tier: green
requires_mcp: []
required_entities: []
tags: [deployment, operations, verification]
---

# Release verification

Use the owning release runbook to identify the target environment, expected candidate, required deployment jobs and acceptance checks.

1. Record the expected source SHA and image, artifact or plan identity. Read the trusted run ID and attempt, relevant jobs and actual outcomes. Classify each as applied, verified no change, skipped, failed, pending, or unknown. A successful workflow summary or approved plan cannot attest to apply. For a no-change plan, locate prior deployment evidence or independently read back the expected running state.
2. Read the deployed identity from the owning runtime when exposed and bind it to the expected candidate. Distinguish what the source declares, what was executed and what is live. Treat a generic health response as evidence only for that probe.
3. Verify the current phase through its normal entry points. Follow the runbook's route, data, compatibility and rollback checks. Use only an approved synthetic fixture and account for write-capable acceptance. If unavailable, finish read-only checks, name the missing fixture or decision and hold the dependent transition. Preserve production approvals and owning environment boundaries.
4. Record one concise result with repository, environment, release/source identity, run/attempt and job evidence, observed deployment identity, acceptance results and outstanding commitments. Close only after the required outcome is verified. Retry on a material event, an approved bounded health recheck or an explicit operator decision.

## iOS beta distribution

- Start with the owning app, bundle ID, environment and signing profile. Bind the source SHA and CI artifact or EAS build ID to the app version and build number. Check the signed release candidate's environment and entitlements where the acceptance path depends on them.
- Read back the matching build in App Store Connect using the owning team's approved access. Record upload and processing separately, then confirm assignment to the intended internal group and account eligibility. Check the build's distribution status and any remaining processing or compliance action before retrying. Reuse an existing processed build when the approved action is distribution.
- Verify installation and changed journeys on an eligible device when required. Identify the installed app version and build on the device and bind evidence to the relevant device, OS and journey. Label simulator, browser fallback and signed-device evidence with their actual platform and build. If the device or approved test account is unavailable, record the missing evidence and hold device acceptance. Check Universal Links, notification routing or other native entry points on a signed device when they are in scope.
- Record App Store Connect build ID or version and build number, target group, processing and distribution status, device acceptance evidence and any remaining gate. Keep external beta, App Review and production release in their owning approval lanes.

[Apple build uploads](https://developer.apple.com/help/app-store-connect/manage-builds/upload-builds), [Apple build statuses](https://developer.apple.com/help/app-store-connect/reference/app-uploads/app-build-statuses), [Apple internal testers](https://developer.apple.com/help/app-store-connect/test-a-beta-version/add-internal-testers) and [Expo TestFlight submission](https://docs.expo.dev/submit/testflight/).
