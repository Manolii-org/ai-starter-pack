"""Ownership-keyed agent PR sweep: label-only, never closes or comments."""

import argparse
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ownership", ROOT / "scripts/ci/pr_ownership_sweep.py")
sweep = importlib.util.module_from_spec(SPEC)
sys.modules["ownership"] = sweep
SPEC.loader.exec_module(sweep)

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
AUTHOR = 101


def stamp(delta):
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(**change):
    base = {"number": 5, "draft": False, "labels": [], "user": {"id": AUTHOR}, "body": "Summary",
            "created_at": stamp(timedelta(hours=6)), "head": {"ref": "codex/fix"}}
    return {**base, **change}


def classify(item, *, owned=False, idle=timedelta(0)):
    return sweep.classify(item, owned=owned, last_activity=NOW - idle, now=NOW,
                          owner_hours=4, park_days=7, close_days=30)


def test_ready_pr_without_owner_after_grace_needs_owner():
    assert classify(pr())[0] == "needs_owner"


def test_ready_pr_inside_grace_is_left_alone():
    assert classify(pr(created_at=stamp(timedelta(hours=1))))[0] == "grace"


def test_owned_pr_is_not_labelled_and_stale_label_is_cleared():
    assert classify(pr(), owned=True)[0] == "owned"
    labelled = pr(labels=[{"name": "needs-owner"}])
    assert classify(labelled, owned=True)[0] == "clear_needs_owner"
    assert sweep.label_changes(labelled, "clear_needs_owner") == ([], ["needs-owner"])


@pytest.mark.parametrize("days,action", [(2, "active_draft"), (8, "park"), (31, "close_candidate")])
def test_draft_idle_thresholds(days, action):
    assert classify(pr(draft=True), idle=timedelta(days=days))[0] == action


def test_close_candidate_is_only_parked_never_closed():
    add, remove = sweep.label_changes(pr(draft=True), "close_candidate")
    assert (add, remove) == (["parked"], [])


def test_label_writes_are_idempotent():
    assert sweep.label_changes(pr(labels=[{"name": "needs-owner"}]), "needs_owner") == ([], [])


@pytest.mark.parametrize(
    "writer,text,owned",
    [
        (AUTHOR, "<!-- follow-through-owner:v1 -->\nX-Follow-Through-Owner: session", True),
        (sweep.ACTIONS_BOT_ID, "<!-- follow-through-owner:v1 -->", True),
        (999, "<!-- follow-through-owner:v1 -->", False),
        (AUTHOR, "quoted <!-- follow-through-owner:v1 -->", False),
    ],
)
def test_only_author_or_actions_bot_can_declare_owner(writer, text, owned):
    comments = [{"body": text, "user": {"id": writer}}]
    assert sweep.has_owner(pr(), comments) is owned


def test_owner_in_pr_body_counts():
    assert sweep.has_owner(pr(body="<!-- follow-through-owner:v1 -->\nowner"), []) is True


class FakeGitHub:
    def __init__(self, pulls):
        self.pulls, self.writes = pulls, []

    def pages(self, route, limit=200):
        if route.startswith("/pulls?"):
            return self.pulls
        return []

    def call(self, route, *, method="GET", data=None):
        self.writes.append((method, route, data))
        return {}


def args(**change):
    base = {"prefixes": "claude/,codex/", "owner_hours": 4, "park_days": 7, "close_days": 30, "apply": False}
    return argparse.Namespace(**{**base, **change})


def test_report_mode_never_writes_and_skips_human_branches():
    github = FakeGitHub([pr(), pr(number=6, head={"ref": "feature/human"})])
    results = sweep.sweep(github, args(), NOW)
    assert [row["number"] for row in results] == [5]
    assert github.writes == []
    assert "Report mode" in sweep.render(results, apply=False)


def test_apply_mode_only_labels():
    github = FakeGitHub([pr()])
    sweep.sweep(github, args(apply=True), NOW)
    methods = {(method, route) for method, route, _ in github.writes}
    assert methods == {("POST", "/labels"), ("POST", "/issues/5/labels")}
    assert all("comments" not in route and method != "PATCH" for method, route, _ in github.writes)
