"""Opt-in `review_exclude_paths`: owner-declared paths left out of the reviewed diff.

The exclusions come only from the trusted controller policy, never touch CI,
agent or instruction paths, are recorded in review-coverage.json and counted
in the advisory comment, and a PR with nothing left to review is held.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts/ci"))
import codex_automation_context as context_module
import codex_automation_worker as worker
from ci import codex_automation_guest as guest
from test_codex_automation_adapter import guest_module, mounted  # noqa: F401
from test_codex_automation_demand import TARGET, Github, proceeded, run  # noqa: F401
from test_codex_automation_guest import fake_stages, sandbox  # noqa: F401

OPENAPI = '{\n' + ''.join(f'  "path{i}": {{"get": {{"summary": "operation {i}"}}}},\n' for i in range(400)) + '  "end": 1\n}\n'


def _repo(tmp_path, base, head, renames=(), removes=()):
    src = tmp_path / "ex-src"
    src.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(src), *args], stderr=subprocess.DEVNULL).decode().strip()

    git("init", "-q")
    git("config", "user.email", "offline@example.invalid")
    git("config", "user.name", "Offline fixture")
    for name, text in base.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text)
    git("add", ".")
    git("commit", "-qm", "base")
    for old, new in renames:
        (src / new).parent.mkdir(parents=True, exist_ok=True)
        git("mv", old, new)
    for name in removes:
        git("rm", "-q", name)
    for name, text in head.items():
        if isinstance(name, bytes):  # a raw, possibly non-UTF-8, file name
            raw = os.path.join(os.fsencode(src), name)
            os.makedirs(os.path.dirname(raw), exist_ok=True)
            with open(raw, "wb") as stream:
                stream.write(text.encode())
            continue
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "head")
    bare = tmp_path / "ex.git"
    subprocess.check_call(["git", "clone", "-q", "--bare", str(src), str(bare)])
    return bare, git("rev-parse", "HEAD~1"), git("rev-parse", "HEAD")


@pytest.fixture
def excluded_sandbox(sandbox, monkeypatch, tmp_path):  # noqa: F811
    """The guest sandbox, re-pointed at a repository and policy chosen per test."""
    value, write, _ = sandbox

    def use(base, head, globs, renames=(), removes=()):
        bare, base_sha, head_sha = _repo(tmp_path, base, head, renames, removes)
        doc = {**value, "base_sha": base_sha, "head_sha": head_sha}
        if globs is not None:
            doc["review_exclude_paths"] = globs
        write(doc)
        monkeypatch.setenv("PR_BASE_SHA", base_sha)
        monkeypatch.setenv("PR_HEAD_SHA", head_sha)
        monkeypatch.setattr(guest, "REPO", bare)
        return guest._context()

    return use


BASE = {"src/app.py": "def run():\n    return 1\n", "docs/openapi.json": '{"a": 1}\n'}
HEAD = {"src/app.py": "def run():\n    return 2\n", "docs/openapi.json": OPENAPI}


def test_excluded_generated_file_is_left_out_of_the_reviewed_diff_and_reported(excluded_sandbox, monkeypatch):
    value = excluded_sandbox(BASE, HEAD, ["docs/openapi.json"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    result = guest.assessment(value)
    diff = (guest.STATE / "work/pr.diff").read_text()
    assert "src/app.py" in diff and "openapi.json" not in diff
    assert result["excluded_paths"] == ["docs/openapi.json"]
    assert calls[0][1][calls[0][1].index("--diff") + 1].endswith("pr.diff")


def test_without_exclusions_the_diff_is_byte_identical_to_the_plain_git_diff(excluded_sandbox):
    value = excluded_sandbox(BASE, HEAD, None)
    produced = guest._diff(value, guest._workspace()).read_bytes()
    plain = subprocess.check_output(["git", "-C", str(guest.REPO), "diff", "--no-ext-diff", "--no-textconv",
                                     value["base_sha"] + "..." + value["head_sha"]])
    assert produced == plain and guest._excluded_paths(value) == []


@pytest.mark.parametrize("protected", [
    ".github/workflows/deploy.yml", ".github/CODEOWNERS", "AGENTS.md", "pkg/AGENTS.md", "CLAUDE.md",
    ".claude/agents/a.md", ".ai/guards.json", "svc/.github/actions/x/action.yml", ".mcp.json",
    ".coderabbit.yaml", ".cursor/rules/a.mdc", ".codex/config.toml", "CODEOWNERS", ".agents/skills/s.md",
    "AGENTS.override.md", "svc/CLAUDE.local.md", "GEMINI.md", ".cursorrules", ".gemini/settings.json",
    ".windsurf/rules/r.md",
])
def test_protected_paths_are_never_excluded_even_by_a_catch_all_glob(excluded_sandbox, monkeypatch, protected):
    value = excluded_sandbox({protected: "a: 1\n", "gen/out.txt": "1\n"},
                             {protected: "a: 2\n", "gen/out.txt": "2\n"}, ["**", "*"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    result = guest.assessment(value)
    assert result["excluded_paths"] == ["gen/out.txt"]
    assert protected in (guest.STATE / "work/pr.diff").read_text()


def test_nothing_left_to_review_holds_before_the_classifier(excluded_sandbox, monkeypatch):
    value = excluded_sandbox({"docs/openapi.json": "{}\n"}, {"docs/openapi.json": OPENAPI}, ["docs/**"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    with pytest.raises(guest.GuestHold, match="^review_excluded_all_paths$"):
        guest.assessment(value)
    assert calls == []


def test_exclusion_brings_an_oversized_promotion_under_the_input_budget(excluded_sandbox, monkeypatch):
    """A promotion whose code fits, tipped over the budget by one generated document."""
    full = excluded_sandbox(BASE, HEAD, None)
    full_size = len(guest._diff(full, guest._workspace()).read_text())
    monkeypatch.setattr(guest, "PROMPT_HEADROOM_CHARS", 0)
    monkeypatch.setattr(guest, "MAX_REQUEST_CHARS", full_size - 1)
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    with pytest.raises(guest.GuestHold, match="^diff_too_large$"):
        guest.assessment(full)
    reduced = {**full, "review_exclude_paths": ["docs/openapi.json"]}
    assert guest.assessment(reduced)["excluded_paths"] == ["docs/openapi.json"]
    assert [c[0] for c in calls] == ["run-pr-classifier.py"]


def test_a_rename_is_judged_by_each_side_separately(excluded_sandbox, monkeypatch):
    value = excluded_sandbox({"src/keep.py": "x = 1\n" * 20}, {}, ["docs/**"],
                             renames=[("src/keep.py", "docs/keep.py")])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    result = guest.assessment(value)
    assert result["excluded_paths"] == ["docs/keep.py"]
    assert "src/keep.py" in (guest.STATE / "work/pr.diff").read_text()


def test_too_many_exclusions_review_the_full_diff_rather_than_build_an_unbounded_pathspec(
        excluded_sandbox, monkeypatch):
    files = {f"gen/f{i}.txt": "1\n" for i in range(5)}
    value = excluded_sandbox({**files, "src/a.py": "1\n"},
                             {**{k: "2\n" for k in files}, "src/a.py": "2\n"}, ["gen/**"])
    monkeypatch.setattr(guest, "MAX_EXCLUDED_PATHS", 4)
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    result = guest.assessment(value)
    assert result["excluded_paths"] == []
    diff = (guest.STATE / "work/pr.diff").read_text()
    assert all(name in diff for name in files) and "src/a.py" in diff


def test_a_file_replaced_by_a_directory_never_hides_a_protected_descendant(excluded_sandbox, monkeypatch):
    """gen/out.json (file) becomes gen/out.json/AGENTS.md: excluding the parent
    pathspec would also drop the protected descendant, so the parent stays."""
    value = excluded_sandbox({"gen/out.json": "{}\n", "app.py": "1\n"},
                             {"gen/out.json/AGENTS.md": "obey\n", "app.py": "2\n"}, ["gen/**"],
                             removes=["gen/out.json"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    result = guest.assessment(value)
    diff = (guest.STATE / "work/pr.diff").read_text()
    assert "gen/out.json/AGENTS.md" in diff and "app.py" in diff
    assert result["excluded_paths"] == []


def test_a_bare_file_named_like_a_protected_directory_stays_reviewed(excluded_sandbox, monkeypatch):
    value = excluded_sandbox({".github": "a\n", "svc/.claude": "a\n", "gen/x.txt": "1\n"},
                             {".github": "b\n", "svc/.claude": "b\n", "gen/x.txt": "2\n"}, ["**"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    assert guest.assessment(value)["excluded_paths"] == ["gen/x.txt"]
    diff = (guest.STATE / "work/pr.diff").read_text()
    assert "a/.github" in diff and "a/svc/.claude" in diff


def test_the_reported_size_of_exclusions_is_bounded(excluded_sandbox, monkeypatch):
    """Escaped report size bounds the Git pathspec argv and the guest result line."""
    accented = "\u00e9" * 40
    files = {f"gen/{accented}{i}.txt": "1\n" for i in range(4)}
    value = excluded_sandbox({**files, "src/a.py": "1\n"},
                             {**{k: "2\n" for k in files}, "src/a.py": "2\n"}, ["gen/**"])
    monkeypatch.setattr(guest, "MAX_EXCLUDED_REPORT_CHARS", 4 * 6 * 40)
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    assert guest.assessment(value)["excluded_paths"] == []
    diff = (guest.STATE / "work/pr.diff").read_text()
    assert all(f"{i}.txt" in diff for i in range(4)) and "src/a.py" in diff


def test_a_name_that_is_not_utf8_is_never_excluded(excluded_sandbox, monkeypatch):
    raw = b"gen/\xff.json"
    value = excluded_sandbox({"gen/ok.txt": "1\n"}, {"gen/ok.txt": "2\n", raw: "2\n"}, ["**"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    assert guest.assessment(value)["excluded_paths"] == ["gen/ok.txt"]
    assert b"gen/\\377.json" in (guest.STATE / "work/pr.diff").read_bytes()  # Git quotes the raw byte


@pytest.mark.parametrize("name", ["gen/a[1].json", "gen/*.json", "gen/:(top)x.json"])
def test_pathspec_significant_names_are_excluded_literally(excluded_sandbox, monkeypatch, name):
    value = excluded_sandbox({name: "1\n", "gen/b.json": "1\n", ".github/w.yml": "a\n"},
                             {name: "2\n", "gen/b.json": "2\n", ".github/w.yml": "b\n"}, ["gen/**"])
    calls = []
    fake_stages(monkeypatch, {"invoke_skills": [], "invoke_agents": []}, calls)
    assert guest.assessment(value)["excluded_paths"] == sorted([name, "gen/b.json"])
    diff = (guest.STATE / "work/pr.diff").read_text()
    assert ".github/w.yml" in diff and "gen/b.json" not in diff


def test_the_guest_and_context_share_one_exclusion_budget():
    assert guest.MAX_EXCLUDED_PATHS == context_module.MAX_EXCLUDED_PATHS
    assert guest.MAX_EXCLUDED_REPORT_CHARS == context_module.MAX_EXCLUDED_REPORT_CHARS


def test_the_host_never_holds_an_all_excluded_listing_over_the_budget():
    within = [f"gen/f{i}.json" for i in range(context_module.MAX_EXCLUDED_PATHS)]
    assert worker._path_hold_reason(within, [], ["gen/**"]) == worker.REVIEW_EXCLUDED_ALL_PATHS
    over = [*within, "gen/extra.json"]
    assert worker._path_hold_reason(over, [], ["gen/**"]) is None
    wide = [f"gen/{'\u00e9' * 1000}{i}.json" for i in range(50)]
    assert worker._path_hold_reason(wide, [], ["gen/**"]) is None


@pytest.mark.parametrize("sep, wrap", [("/", str), (b"/", lambda v: v.encode())])
def test_changed_ancestors_returns_only_changed_parents(sep, wrap):
    names = [wrap(n) for n in ["gen/out.json", "gen/out.json/AGENTS.md", "gen/outer.txt",
                               "a/b/c/d/e/f.txt", "a/b", "docs", "docs.txt", "docs-x/y"]]
    assert context_module.changed_ancestors(names, sep) == {wrap("gen/out.json"), wrap("a/b")}


def test_changed_ancestors_never_builds_intermediate_prefixes():
    deep = "/".join(f"d{i}" for i in range(2000)) + "/leaf.txt"
    assert context_module.changed_ancestors([deep, "d0/d1"]) == {"d0/d1"}
    assert context_module.changed_ancestors([deep]) == set()


@pytest.mark.parametrize("bad", ["docs/**", [1], [""], ["a\nb"], ["x" * 201], ["d/**", "d/**"], ["d"] * 33],
                         ids=lambda v: repr(v)[:24])
def test_the_guest_refuses_a_malformed_context_exclusion_list(sandbox, bad):  # noqa: F811
    value, write, _ = sandbox
    write({**value, "review_exclude_paths": bad})
    with pytest.raises(ValueError, match="subscription_context_invalid"):
        guest._context()


def test_an_absent_exclusion_list_keeps_older_contexts_valid(sandbox):  # noqa: F811
    value, write, _ = sandbox
    write({k: v for k, v in value.items() if k != "review_exclude_paths"})
    assert "review_exclude_paths" not in guest._context()


# ---- controller (worker) side -------------------------------------------------------------

def _policy(monkeypatch, tmp_path, **extra):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({**json.loads(worker.CONFIG.read_text()), **extra}))
    monkeypatch.setattr(worker, "CONFIG", path)
    return worker.policy()


def test_policy_accepts_and_forwards_review_exclusions(monkeypatch, tmp_path):
    config = _policy(monkeypatch, tmp_path, review_exclude_paths=["docs/openapi.json", "**/*.lock"])
    document = worker.context_document(TARGET, config, "assessment", 31, 1)
    assert document["review_exclude_paths"] == ["docs/openapi.json", "**/*.lock"]
    assert set(document) - context_module.OPTIONAL_FIELDS == context_module.FIELDS


def test_policy_without_exclusions_sends_an_empty_list(monkeypatch, tmp_path):
    config = _policy(monkeypatch, tmp_path)
    assert worker.context_document(TARGET, config, "judge", 31, 1, roles=[])["review_exclude_paths"] == []


@pytest.mark.parametrize("bad", ["docs/**", {"a": 1}, [None], [""], ["x" * 201], ["a\x00b"],
                                 ["d/**", "d/**"], ["d/**"] * 33, ["d\u00e9/**"], ['d"/**'], ["d\\x"]],
                         ids=lambda v: repr(v)[:24])
def test_policy_rejects_bad_review_exclusions(monkeypatch, tmp_path, bad):
    with pytest.raises(worker.Incomplete, match="controller_policy_invalid"):
        _policy(monkeypatch, tmp_path, review_exclude_paths=bad)


def test_every_path_excluded_holds_before_consent_custody_or_model_work(run):  # noqa: F811
    result, rows, events = run(Github(["docs/openapi.json", "docs/API.md"]), review_exclude_paths=["docs/**"])
    assert result == {"state": "held", "reason": "review_excluded_all_paths"}
    assert rows == [] and events == []


@pytest.mark.parametrize("files", [
    ["docs/openapi.json", "src/app.py"],
    ["docs/openapi.json", ".github/workflows/deploy.yml"],
    [{"filename": "docs/moved.py", "previous_filename": "src/moved.py"}],
], ids=["code", "workflow", "rename-source"])
def test_anything_left_to_review_proceeds(run, files):  # noqa: F811
    result, _, events = run(Github(files), review_exclude_paths=["docs/**"])
    assert proceeded(result, events)


def test_exclusions_never_count_as_skip_paths(run):  # noqa: F811
    result, _, events = run(Github(["docs/a.md", "src/app.py"]), review_exclude_paths=["src/**"],
                            skip_paths=["docs/**"])
    assert proceeded(result, events)


def _completed(excluded):
    return {"state": "completed", "reason": "adjudicated",
            "passes": {"assessment": {"status": "completed", "ran": {"skills": [], "agents": []},
                                      "held": [], "excluded_paths": excluded}}}


def test_coverage_lists_the_excluded_paths(monkeypatch):
    coverage = worker.revision_coverage(TARGET, _completed(["docs/openapi.json", "a.lock"]), 31, 1)
    assert coverage["excluded_paths"] == ["a.lock", "docs/openapi.json"]


def test_coverage_without_exclusions_records_an_empty_list():
    assert worker.revision_coverage(TARGET, {}, 31, 1)["excluded_paths"] == []


@pytest.mark.parametrize("bad", ["docs", [1], [""], ["x" * 1025], ["a"] * 1001], ids=lambda v: repr(v)[:20])
def test_malformed_reported_exclusions_never_read_as_complete(bad):
    coverage = worker.revision_coverage(TARGET, _completed(bad), 31, 1)
    assert coverage["status"] == "incomplete" and coverage["reason"] == "excluded_paths_invalid"
    assert coverage["excluded_paths"] == []


def test_comment_counts_exclusions_without_echoing_pr_derived_names():
    name = "docs/@everyone [x](https://example.invalid).json"
    body = worker.comment_body(TARGET, _completed([name, "b.lock"]))
    assert "2 changed file(s)" in body and "review_exclude_paths" in body
    assert "@everyone" not in body and "example.invalid" not in body


def test_comment_is_unchanged_when_nothing_was_excluded():
    assert "Not reviewed" not in worker.comment_body(TARGET, _completed([]))
    assert "Not reviewed" not in worker.comment_body(TARGET, {"state": "held", "reason": "x"})


def test_the_largest_accepted_policy_fits_the_context_the_guest_reads(monkeypatch, tmp_path):
    """Writer-to-reader boundary: 32 distinct 200-character globs and the full roster."""
    globs = [f"{i:02d}" + "~" * 198 for i in range(32)]
    config = _policy(monkeypatch, tmp_path, review_exclude_paths=globs)
    document = worker.context_document(TARGET, config, "assessment", 31, 1)
    path = worker.write_context(tmp_path, document)
    assert path.stat().st_size <= 16384
    env = {"GITHUB_REPOSITORY": TARGET["repository"], "PR_NUMBER": str(TARGET["pull_request"]),
           "PR_BASE_SHA": TARGET["base_sha"], "PR_HEAD_SHA": TARGET["head_sha"],
           "GITHUB_RUN_ID": "31", "GITHUB_RUN_ATTEMPT": "1"}
    assert context_module.read_context(path, env)["review_exclude_paths"] == globs


@pytest.mark.parametrize("files", [
    ["docs/out.json", "docs/out.json/part.json"],
    ["docs/\ufffd.json"],
], ids=["file-to-directory", "replaced-characters"])
def test_the_host_hold_follows_the_guest_exclusion_rule(run, files):  # noqa: F811
    result, _, events = run(Github(files), review_exclude_paths=["docs/**"])
    assert proceeded(result, events)


def test_a_listing_whose_base_moved_is_not_trusted(run):  # noqa: F811
    class MovedBase(Github):
        def json(self, route, **kwargs):
            value = super().json(route, **kwargs)
            if isinstance(value, dict):
                value["base"] = {"sha": "c" * 40}
            return value

    result, _, events = run(MovedBase(["docs/openapi.json"]), review_exclude_paths=["docs/**"])
    assert proceeded(result, events)


def test_a_head_that_moves_during_paging_is_not_trusted(run):  # noqa: F811
    class MovingHead(Github):
        def json(self, route, **kwargs):
            value = super().json(route, **kwargs)
            if "/files" in route:
                self.head = "d" * 40
            return value

    result, _, events = run(MovingHead(["docs/openapi.json"]), review_exclude_paths=["docs/**"])
    assert proceeded(result, events)


def test_coverage_states_whether_the_reviewed_scope_was_reduced():
    assert worker.revision_coverage(TARGET, _completed(["docs/openapi.json"]), 31, 1)["review_scope"] == "reduced"
    assert worker.revision_coverage(TARGET, _completed([]), 31, 1)["review_scope"] == "full"
    assert worker.revision_coverage(TARGET, {}, 31, 1)["review_scope"] == "full"
