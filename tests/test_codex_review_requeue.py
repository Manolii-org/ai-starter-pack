"""Pre-start-only quota requeue planning (report mode; never re-runs a model)."""

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
SPEC = importlib.util.spec_from_file_location(
    "review_requeue", ROOT / "scripts/ci/codex_review_requeue.py"
)
requeue = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(requeue)

HEAD = "a" * 40
PR = {
    "number": 7,
    "state": "open",
    "draft": False,
    "labels": [],
    "head": {"sha": HEAD},
}
RECEIPT = {
    "pull_request": 7,
    "lane": "code",
    "head_sha": HEAD,
    "state": "blocked_quota",
    "reason": "profile_capacity_exhausted",
    "provider_invocation_started": False,
    "successful_provider_turns": 0,
}


def test_pre_start_capacity_refusal_on_unchanged_head_is_requeued():
    assert requeue.classify(RECEIPT, PR) == "requeue"


def test_admission_refusal_is_also_pre_start():
    receipt = {**RECEIPT, "reason": "profile_session_busy"}
    assert requeue.classify(receipt, PR) == "requeue"


def test_post_start_subscription_quota_is_never_requeued():
    # The broker reports subscription_quota_exhausted only after a provider
    # request; the worker records the attempt as started.
    receipt = {**RECEIPT, "reason": "blocked_quota", "provider_invocation_started": True}
    assert requeue.classify(receipt, PR) == "not_pre_start_refusal"
    started = {**RECEIPT, "provider_invocation_started": True}
    assert requeue.classify(started, PR) == "provider_may_have_started"


@pytest.mark.parametrize("started,turns", [(None, 0), (True, 0), (False, 1), (False, None)])
def test_unknown_or_started_inference_is_never_requeued(started, turns):
    receipt = {**RECEIPT, "provider_invocation_started": started, "successful_provider_turns": turns}
    assert requeue.classify(receipt, PR) == "provider_may_have_started"


def test_moved_head_is_never_requeued():
    pr = {**PR, "head": {"sha": "b" * 40}}
    assert requeue.classify(RECEIPT, pr) == "head_moved"


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"draft": True}, "draft"),
        ({"state": "closed"}, "closed"),
        ({"labels": [{"name": "human-merge"}]}, "held"),
        ({"labels": [{"name": "skip-ai-review"}]}, "held"),
    ],
)
def test_drafts_closed_and_held_prs_are_skipped(change, expected):
    assert requeue.classify(RECEIPT, {**PR, **change}) == expected


@pytest.mark.parametrize("state", ["completed", "exempt", "failed_scan", "blocked_credentials"])
def test_other_states_are_not_requeued(state):
    assert requeue.classify({**RECEIPT, "state": state}, PR) == "not_pre_start_refusal"


def test_missing_receipt_is_not_requeued():
    assert requeue.classify(None, PR) == "no_receipt"


def test_budget_exhaustion_produces_exactly_one_escalation():
    decisions = [((n, "code"), "requeue") for n in range(1, 6)]
    result = requeue.plan(decisions, budget=2)
    assert result["requeue"] == [(1, "code"), (2, "code")]
    assert result["deferred"] == [(3, "code"), (4, "code"), (5, "code")]
    assert result["escalations"] == 1


def test_within_budget_has_no_escalation_and_counts_skips():
    decisions = [((1, "code"), "requeue"), ((2, "code"), "draft"), ((3, "security"), "draft")]
    result = requeue.plan(decisions, budget=5)
    assert result["requeue"] == [(1, "code")]
    assert result["deferred"] == []
    assert result["escalations"] == 0
    assert result["skipped"] == {"draft": 2}


def test_kill_switch_defaults_off(monkeypatch):
    monkeypatch.delenv("REVIEW_REQUEUE_ENABLED", raising=False)
    assert requeue.enabled() is False
    monkeypatch.setenv("REVIEW_REQUEUE_ENABLED", "true")
    assert requeue.enabled() is True
    monkeypatch.setenv("REVIEW_REQUEUE_ENABLED", "1")
    assert requeue.enabled() is False


def test_report_never_mutates():
    result = requeue.plan([((1, "code"), "requeue")], budget=1)
    text = requeue.render(result, mode="report")
    assert "#1 code" in text
    assert "No review was re-requested" in text


def _worker_fixtures():
    spec = importlib.util.spec_from_file_location(
        "worker_fixtures", ROOT / "tests/test_codex_review_worker.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("started,expected", [(False, "requeue"), (True, "provider_may_have_started")])
def test_scan_reads_only_authenticated_receipts_for_the_current_head(monkeypatch, started, expected):
    fx = _worker_fixtures()
    for name, value in {
        "GITHUB_RUN_ID": "30",
        "GITHUB_WORKFLOW_SHA": fx.CONTROLLER,
        "CODEX_REQUEST_RUN_ID": "3",
    }.items():
        monkeypatch.setenv(name, value)
    github = fx.FakeGitHub()
    github.data["/pulls?state=open&per_page=100"] = [{**fx.PR, "labels": []}]
    refused = fx.worker.receipt_for(
        fx.TARGET, "blocked_quota", "profile_capacity_exhausted",
        "sha256:" + "d" * 64, provider_invocation_started=started,
    )
    fx.add_artifact(github, refused)
    decisions = dict(requeue.scan(github, fx.worker))
    assert decisions[(1, "code")] == expected
    assert decisions[(1, "security")] == "no_receipt"
