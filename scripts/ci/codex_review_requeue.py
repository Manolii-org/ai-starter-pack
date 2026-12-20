"""Plan pre-start-only requeues of trusted Codex review attempts.

A trusted worker receipt may be re-requested only when the attempt was refused
before any provider request (capacity or session admission), on an open,
non-draft, unheld pull request whose head has not moved. Every other state
keeps the worker's existing no-retry latch. This module only reports: it never
re-runs a model, re-runs a workflow or edits a pull request. Re-requesting is a
separate owner decision about which identity may emit a new review request.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from collections import Counter
from pathlib import Path

PRE_START_REASONS = frozenset({"profile_capacity_exhausted", "profile_session_busy"})
HOLD_LABELS = frozenset({"skip-ai-review", "human-merge", "do-not-merge"})
LANES = ("code", "security")
DEFAULT_BUDGET = 10
MAX_PULLS = 100


def enabled(environ=None):
    """Kill switch: only the literal string ``true`` turns the scan on."""
    return (environ if environ is not None else os.environ).get("REVIEW_REQUEUE_ENABLED") == "true"


def _pull_skip(pr, hold_labels):
    if pr.get("state") != "open":
        return "closed"
    if pr.get("draft"):
        return "draft"
    labels = {(item or {}).get("name") for item in pr.get("labels") or []}
    if labels & hold_labels:
        return "held"
    return None


def _receipt_skip(receipt, pr):
    if receipt.get("head_sha") != (pr.get("head") or {}).get("sha"):
        return "head_moved"
    if receipt.get("state") != "blocked_quota" or receipt.get("reason") not in PRE_START_REASONS:
        return "not_pre_start_refusal"
    if receipt.get("provider_invocation_started") is not False:
        return "provider_may_have_started"
    if receipt.get("successful_provider_turns") != 0:
        return "provider_may_have_started"
    return None


def classify(receipt, pr, *, hold_labels=HOLD_LABELS):
    """Return ``requeue`` or the reason this lane must not be re-requested."""
    if receipt is None:
        return "no_receipt"
    return _pull_skip(pr, hold_labels) or _receipt_skip(receipt, pr) or "requeue"


def plan(decisions, *, budget):
    """Apply one per-wake budget; overflow is deferred with a single escalation."""
    eligible = [key for key, decision in decisions if decision == "requeue"]
    skipped = Counter(decision for _, decision in decisions if decision != "requeue")
    return {
        "requeue": eligible[:budget],
        "deferred": eligible[budget:],
        "escalations": 1 if len(eligible) > budget else 0,
        "skipped": dict(skipped),
    }


def render(result, *, mode):
    lines = [f"## Codex review requeue plan ({mode})", ""]
    for number, lane in result["requeue"]:
        lines.append(f"- eligible: #{number} {lane}")
    for number, lane in result["deferred"]:
        lines.append(f"- deferred (budget): #{number} {lane}")
    if result["escalations"]:
        lines.append("")
        lines.append("Budget exhausted: one escalation for this wake; deferred lanes wait for the next.")
    if result["skipped"]:
        lines.append("")
        lines.append("Skipped: " + ", ".join(f"{k}={v}" for k, v in sorted(result["skipped"].items())))
    lines.append("")
    lines.append("No review was re-requested: report mode only.")
    return "\n".join(lines) + "\n"


def latest_receipt(github, worker, pr, lane, repository, workflow):
    """Newest authenticated trusted receipt for the PR's current head, or None."""
    name = f"codex-trusted-{pr['number']}-{lane}-{pr['head']['sha']}"
    artifacts = github.pages(
        "/actions/artifacts?" + urllib.parse.urlencode({"name": name}), "artifacts"
    )
    for artifact in sorted(artifacts, key=lambda item: item.get("id", 0), reverse=True):
        receipt = _authenticated(github, worker, artifact, name, pr, lane, repository, workflow)
        if receipt is not None:
            return receipt
    return None


def _authenticated(github, worker, artifact, name, pr, lane, repository, workflow):
    owner = artifact.get("workflow_run") or {}
    if artifact.get("name") != name or artifact.get("expired") or not owner.get("id"):
        return None
    run = github.json(f"/actions/runs/{int(owner['id'])}")
    if not worker.validate_producer(run, workflow, repository) or owner.get("head_sha") != run["head_sha"]:
        return None
    try:
        target = worker.identity(pr, github.repository, lane)
        return worker.read_receipt(
            github.archive(artifact["id"]), target, worker.policy_hash(),
            run_id=run["id"], workflow_sha=run["head_sha"],
        )
    except worker.Incomplete:
        return None


def scan(github, worker):
    repository = github.json("")
    workflow = github.json("/actions/workflows/codex-review-worker.yml")
    pulls = github.pages("/pulls?state=open&per_page=100")[:MAX_PULLS]
    decisions = []
    for pr in pulls:
        for lane in LANES:
            skip = _pull_skip(pr, HOLD_LABELS)
            receipt = None if skip else latest_receipt(github, worker, pr, lane, repository, workflow)
            decisions.append(((pr["number"], lane), skip or classify(receipt, pr)))
    return decisions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["report"])
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)
    if not enabled():
        print("REVIEW_REQUEUE_ENABLED is not 'true'; nothing scanned.")
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import codex_review_worker as worker

    github = worker.GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    result = plan(scan(github, worker), budget=max(0, args.budget))
    text = render(result, mode=args.operation)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    print(json.dumps({key: result[key] for key in ("requeue", "deferred", "escalations")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
