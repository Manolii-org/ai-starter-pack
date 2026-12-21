"""Production approval watch: notice once per waiting run; cancel only verified superseded waiting runs."""

import argparse
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("approval_watch", ROOT / "scripts/ci/production_approval_watch.py")
watch = importlib.util.module_from_spec(SPEC)
sys.modules["approval_watch"] = watch
SPEC.loader.exec_module(watch)

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)


def stamp(delta):
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(run_id, sha, *, age=timedelta(hours=2), branch="main", workflow_url=""):
    return {"id": run_id, "head_sha": sha, "head_branch": branch, "created_at": stamp(age),
            "updated_at": stamp(age), "html_url": workflow_url or f"https://example.invalid/runs/{run_id}"}


def pending(env="production", waited=timedelta(hours=2)):
    return [{"environment": {"name": env}, "wait_timer_started_at": stamp(waited)}]


class FakeGitHub:
    def __init__(self, runs, pending_by_run, compare=None, issues=(), comments=(), status=None):
        self.runs, self.pending_by_run = runs, pending_by_run
        self.compare = compare or {}
        self.issues, self.comments = list(issues), list(comments)
        self.status = status or {}
        self.writes, self.reads = [], []

    def call(self, route, *, method="GET", data=None):
        if method != "GET":
            self.writes.append((method, route, data))
            if route == "/issues":
                return {"number": 77}
            return {}
        if route.endswith("/pending_deployments"):
            return self.pending_by_run[int(route.split("/")[3])]
        if route.startswith("/compare/"):
            return {"status": self.compare.get(route.removeprefix("/compare/"), "diverged")}
        if route.startswith("/actions/runs/"):
            return {"status": self.status.get(int(route.split("/")[3]), "waiting")}
        raise AssertionError(route)

    def pages(self, route, key=None, limit=500):
        self.reads.append(route)
        if route.startswith("/actions/workflows/"):
            return self.runs.get(route.split("/")[3], [])
        if route.startswith("/issues?"):
            return self.issues
        if "/comments?since=" in route:
            return self.comments
        raise AssertionError(route)


def args(**change):
    base = {"workflows": "deploy.yml", "environment": "production", "approvers": "owner-a,owner-b",
            "notify_after_minutes": 30, "sweep_superseded": False, "apply": False}
    return argparse.Namespace(**{**base, **change})


def test_report_mode_lists_waiting_runs_and_writes_nothing():
    gh = FakeGitHub({"deploy.yml": [run(1, "a" * 40)]}, {1: pending()})
    entries, due, superseded = watch.watch(gh, args(), NOW)
    assert [e["run_id"] for e in entries] == [1] and [e["run_id"] for e in due] == [1]
    assert superseded == [] and gh.writes == []
    assert "Report mode" in watch.render(entries, due, superseded, apply=False, now=NOW)


def test_apply_posts_one_notice_mentioning_approvers_and_creates_the_issue():
    gh = FakeGitHub({"deploy.yml": [run(1, "a" * 40)]}, {1: pending()})
    watch.watch(gh, args(apply=True), NOW)
    posts = [w for w in gh.writes if w[1].endswith("/comments")]
    assert len(posts) == 1 and "@owner-a @owner-b" in posts[0][2]["body"]
    assert "run=1 -->" in posts[0][2]["body"]
    assert any(w[1] == "/issues" for w in gh.writes)


def test_already_notified_run_is_not_noticed_again():
    issue = {"number": 9, "body": watch.MARKER}
    comment = {"body": "<!-- production-approval-watch:v1 run=1 -->\nold"}
    gh = FakeGitHub({"deploy.yml": [run(1, "a" * 40)]}, {1: pending()}, issues=[issue], comments=[comment])
    _, due, _ = watch.watch(gh, args(apply=True), NOW)
    assert due == [] and gh.writes == []


def test_run_inside_grace_period_is_not_due():
    gh = FakeGitHub({"deploy.yml": [run(1, "a" * 40, age=timedelta(minutes=5))]},
                    {1: pending(waited=timedelta(minutes=5))})
    _, due, _ = watch.watch(gh, args(apply=True), NOW)
    assert due == [] and gh.writes == []


def test_other_environment_is_ignored():
    gh = FakeGitHub({"deploy.yml": [run(1, "a" * 40)]}, {1: pending(env="staging")})
    entries, _, _ = watch.watch(gh, args(), NOW)
    assert entries == []


def superseding_fixture(status, run_status=None):
    old, new = "a" * 40, "b" * 40
    runs = {"deploy.yml": [run(1, old, age=timedelta(hours=5)), run(2, new, age=timedelta(hours=1))]}
    pend = {1: pending(waited=timedelta(hours=5)), 2: pending(waited=timedelta(hours=1))}
    return FakeGitHub(runs, pend, compare={f"{old}...{new}": status}, status=run_status)


@pytest.mark.parametrize("changed", [1, 2])
def test_sweep_does_not_cancel_when_either_run_stopped_waiting(changed):
    gh = superseding_fixture("ahead", run_status={changed: "in_progress"})
    _, _, superseded = watch.watch(gh, args(sweep_superseded=True, apply=True, approvers=""), NOW)
    assert len(superseded) == 1 and not [w for w in gh.writes if w[1].endswith("/cancel")]


def test_untrusted_branch_and_environment_cannot_break_out_or_mention():
    entry = {"run_id": 7, "workflow": "deploy.yml", "branch": "x`@victim`", "sha": "a" * 40,
             "since": NOW - timedelta(hours=1), "environments": ["prod`@x"],
             "url": "javascript:alert(1)"}
    text = watch.notice_text(entry, [], NOW)
    assert "on `x??victim?`" in text and "in `prod??x`" in text
    assert "@" not in text and "javascript" not in text


def test_notice_dedupe_reads_only_recent_comments():
    issue = {"number": 9, "body": watch.MARKER}
    gh = FakeGitHub({"deploy.yml": [run(1, "a" * 40)]}, {1: pending()}, issues=[issue])
    watch.watch(gh, args(), NOW)
    since = (NOW - timedelta(days=watch.NOTICE_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert f"/issues/9/comments?since={since}" in gh.reads


@pytest.mark.parametrize("status", ["ahead", "identical"])
def test_sweep_cancels_only_the_older_waiting_run_when_contained(status):
    gh = superseding_fixture(status)
    _, _, superseded = watch.watch(gh, args(sweep_superseded=True, apply=True, approvers=""), NOW)
    assert [(o["run_id"], n["run_id"]) for o, n in superseded] == [(1, 2)]
    cancels = [w for w in gh.writes if w[1].endswith("/cancel")]
    assert cancels == [("POST", "/actions/runs/1/cancel", None)]


@pytest.mark.parametrize("status", ["diverged", "behind"])
def test_sweep_keeps_runs_the_newer_one_does_not_contain(status):
    gh = superseding_fixture(status)
    _, _, superseded = watch.watch(gh, args(sweep_superseded=True, apply=True), NOW)
    assert superseded == [] and not [w for w in gh.writes if w[1].endswith("/cancel")]


def test_sweep_in_report_mode_cancels_nothing():
    gh = superseding_fixture("ahead")
    _, _, superseded = watch.watch(gh, args(sweep_superseded=True), NOW)
    assert len(superseded) == 1 and gh.writes == []


def test_runs_on_different_branches_or_environments_never_supersede():
    one = {"run_id": 1, "workflow": "deploy.yml", "branch": "main", "sha": "a", "created": NOW, "environments": ["production"]}
    two = {**one, "run_id": 2, "branch": "hotfix", "sha": "b", "created": NOW + timedelta(minutes=1)}
    three = {**one, "run_id": 3, "environments": ["prod-eu"], "sha": "c", "created": NOW + timedelta(minutes=2)}
    assert watch.superseded_candidates([one, two, three]) == []


@pytest.mark.parametrize("value,what", [("../x.yml", "workflow file"), ("deploy.sh", "workflow file")])
def test_unsafe_workflow_names_are_rejected(value, what):
    with pytest.raises(SystemExit, match=what):
        watch.split_list(value, watch.SAFE_WORKFLOW, what)


def test_unsafe_approver_login_is_rejected():
    with pytest.raises(SystemExit, match="approver login"):
        watch.split_list("ok-user,bad user", watch.SAFE_LOGIN, "approver login")
