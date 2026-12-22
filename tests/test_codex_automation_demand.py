"""Demand shaping: opt-in `skip_paths` holds before consent, custody or model work."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
import codex_automation_worker as worker

TARGET = {"repository": "example/automation", "pull_request": 7, "base_sha": "b" * 40,
          "head_sha": "a" * 40, "operation": "assessment", "request_run_id": 11,
          "request_run_attempt": 1, "request_workflow_id": 5, "request_artifact_id": 9,
          "head_ref": "feature"}
REASON = {"state": "held", "reason": "demand_skipped_paths"}


class Github:
    """Serves one PR and its file listing; records every route requested."""

    token = "fixture"
    repository = TARGET["repository"]

    def __init__(self, files, *, changed=None, head=TARGET["head_sha"], fail=False):
        self.files = [f if isinstance(f, dict) else {"filename": f} for f in files]
        self.changed = len(self.files) if changed is None else changed
        self.head, self.fail, self.routes = head, fail, []

    def json(self, route, **_kwargs):
        self.routes.append(route)
        if self.fail:
            raise worker.Incomplete("github_capability_refused")
        if route == f"/pulls/{TARGET['pull_request']}":
            return {"head": {"sha": self.head}, "base": {"sha": TARGET["base_sha"]},
                    "changed_files": self.changed}
        prefix = f"/pulls/{TARGET['pull_request']}/files?per_page=100&page="
        assert route.startswith(prefix), route
        page = int(route[len(prefix):])
        return self.files[(page - 1) * 100:page * 100]


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Execute with a policy; consent is the first step after the early holds."""
    events = []

    def consent(repo, role):
        events.append(("consent", role))
        raise worker.profiles.ProfileError("automation_consent_missing")

    monkeypatch.setattr(worker.profiles, "select_automation", consent)
    monkeypatch.setattr(worker.custody, "claim", lambda *a, **k: events.append(("claim",)))

    def go(github, **policy):
        path = tmp_path / "policy.json"
        path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), **policy}))
        monkeypatch.setattr(worker, "CONFIG", path)
        monkeypatch.delenv("REVIEW_PROVIDER_FAILOVER_ENABLED", raising=False)
        events.clear()
        result, rows = worker.execute(github, dict(TARGET), tmp_path, run_id=31, run_attempt=1,
                                      workflow_sha="c" * 40)
        return result, rows, list(events)

    return go


def proceeded(result, events):
    """The run went on to consent (blocked there by the fixture): nothing was skipped."""
    return events == [("consent", "assessment")] and result["state"] == "blocked_credentials"


def test_all_paths_matching_skips_with_a_fixed_reason_and_no_model_work(run):
    github = Github(["docs/a.md", "docs/deep/b.png", "README.md"])
    result, rows, events = run(github, skip_paths=["docs/**", "**/*.md"])
    assert result == REASON and rows == [] and events == []


def test_skip_paths_off_unless_the_policy_opts_in(run):
    for policy in ({}, {"skip_paths": []}):
        github = Github(["docs/a.md"])
        result, _, events = run(github, **policy)
        assert proceeded(result, events) and github.routes == []


def test_one_non_matching_path_is_assessed(run):
    github = Github(["docs/a.md", "src/app.py"])
    result, _, events = run(github, skip_paths=["docs/**", "**/*.md"])
    assert proceeded(result, events)


def test_rename_out_of_a_skipped_tree_is_assessed(run):
    github = Github([{"filename": "docs/moved.md", "previous_filename": "src/app.py"}])
    result, _, events = run(github, skip_paths=["docs/**"])
    assert proceeded(result, events)


@pytest.mark.parametrize("make", [
    # More files changed than the listing returned (a short or truncated listing).
    lambda: Github(["docs/a.md"] * 100, changed=101),
    lambda: Github(["docs/a.md"], changed=2),
    # Listing at the 3000-file cap cannot be proven complete.
    lambda: Github(["docs/a.md"] * 3000),
    # Head moved since admission, or the API refuses.
    lambda: Github(["docs/a.md"], head="d" * 40),
    lambda: Github(["docs/a.md"], fail=True),
    # No files at all, or an unusable row.
    lambda: Github([], changed=0),
    lambda: Github([{"name": "docs/a.md"}]),
], ids=["short", "undercount", "cap", "moved-head", "api-error", "empty", "bad-row"])
def test_partial_or_unverifiable_listing_never_skips(run, make):
    result, _, events = run(make(), skip_paths=["docs/**"])
    assert proceeded(result, events)


def test_listing_is_paginated_and_complete_across_pages(run):
    github = Github([f"docs/f{i}.md" for i in range(250)])
    result, _, events = run(github, skip_paths=["docs/**"])
    assert result == REASON and events == []
    assert [r.rsplit("=", 1)[-1] for r in github.routes[1:-1]] == ["1", "2", "3"]
    assert github.routes[-1] == "/pulls/7"  # re-read: the comparison did not move


def test_renovate_patch_key_is_not_supported_and_changes_nothing(run):
    github = Github(["package.json"])
    result, _, events = run(github, skip_renovate_patch=True)
    assert proceeded(result, events) and github.routes == []


@pytest.mark.parametrize("glob,path,expected", [
    ("docs/**", "docs", False), ("docs/**", "docs/a.md", True), ("docs/**", "docs/x/y/z.png", True), ("docs/**", "src/docs/a.md", False),
    ("docs/**", "docsx/a.md", False), ("**/*.md", "README.md", True), ("**/*.md", "a/b/c.md", True),
    ("**/*.md", "a/b/c.mdx", False), ("*.md", "a/b.md", False), ("*.md", "b.md", True),
    ("docs/?.md", "docs/a.md", True), ("docs/?.md", "docs/ab.md", False), ("docs/?.md", "docs//.md", False),
    ("a.b", "axb", False), ("**/a/**", "x/a/y", True), ("**/a/**", "x/b/y", False),
])
def test_glob_semantics(glob, path, expected):
    assert worker.glob_matches(glob, path) is expected


def test_matching_is_linear_on_adversarial_names():
    import time
    started = time.monotonic()
    assert worker.glob_matches("*-*-*-*-*-*-*-*.md", "-" * 1000 + "x") is False
    assert worker.glob_matches("**/**/**/**/**/**/**/**/x", "/".join(["a"] * 500)) is False
    assert time.monotonic() - started < 2


def test_policy_accepts_valid_skip_paths(monkeypatch, tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), "skip_paths": ["docs/**"] * 32}))
    monkeypatch.setattr(worker, "CONFIG", path)
    assert worker.policy()["skip_paths"] == ["docs/**"] * 32


@pytest.mark.parametrize("bad", [
    "docs/**", {"a": 1}, [1], [None], [["docs"]], [""], ["x" * 201], ["a\x00b"], ["a\nb"], ["a\rb"],
    ["docs/**"] * 33,
], ids=lambda v: repr(v)[:30])
def test_policy_rejects_bad_skip_paths(monkeypatch, tmp_path, bad):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), "skip_paths": bad}))
    monkeypatch.setattr(worker, "CONFIG", path)
    with pytest.raises(worker.Incomplete, match="controller_policy_invalid"):
        worker.policy()


def test_policy_boundaries_are_accepted(monkeypatch, tmp_path):
    path = tmp_path / "policy.json"
    for good in (["x"], ["x" * 200], ["**/" * 60], ["docs/**"] * 32):
        path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), "skip_paths": good}))
        monkeypatch.setattr(worker, "CONFIG", path)
        assert worker.policy()["skip_paths"] == good


def test_skip_paths_keep_their_original_glob_rule(monkeypatch, tmp_path):
    """The printable-ASCII rule is for review_exclude_paths only: non-ASCII,
    quote and backslash globs that skip_paths always accepted stay valid."""
    path = tmp_path / "policy.json"
    good = ["donn\u00e9es/**", 'a"b', "a\\b"]
    path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), "skip_paths": good}))
    monkeypatch.setattr(worker, "CONFIG", path)
    assert worker.policy()["skip_paths"] == good


def test_demand_check_is_not_part_of_pre_admission_policy_read():
    """policy() stays a pure local read: it never receives a GitHub client."""
    import inspect
    assert "github" not in inspect.signature(worker.policy).parameters
    assert "demand_hold" not in inspect.getsource(worker.policy)
    assert "demand_hold" not in inspect.getsource(worker.prepare)
