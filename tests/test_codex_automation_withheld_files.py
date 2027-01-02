"""Files the credential screen refuses are left out so the rest can be reviewed.

The screen refuses a whole request for one line, so a single test fixture used
to stop every review of a PR. Nothing the screen refuses may be sent, every
file left out is reported, and such a review is never complete or clean.
"""

import importlib.util
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts/ci"))
import codex_automation_worker as worker
from ci import codex_automation_guest as guest
from test_codex_automation_adapter import mounted  # noqa: F401
from test_codex_automation_demand import TARGET
from test_codex_automation_guest import fake_stages, sandbox  # noqa: F401
from test_codex_automation_review_exclusions import excluded_sandbox  # noqa: F401
from test_codex_automation_worker import _runner_temp, harness  # noqa: F401

# Written without the mark, so that this file's own diff passes the screen.
FIXTURE = "export const password@ = 'not-a-real-value';\n".replace("@", "")
LOOKUP = "import os\ntoken@ = os.environ.get('GH_TOKEN')\n".replace("@", "")
CODE = {"src/app.py": "def run():\n    return 1\n"}
CHANGED = {"src/app.py": "def run():\n    return 2\n"}


@pytest.fixture
def assess(excluded_sandbox, monkeypatch):  # noqa: F811
    """Run the assessment pass on one change; return its result and the reviewed diff."""
    def run(base, head, globs=None, **changes):
        value = excluded_sandbox(base, head, globs, **changes)
        calls = []
        fake_stages(monkeypatch, {"invoke_skills": ["scope-adherence"], "invoke_agents": []}, calls)
        result = guest.assessment(value)
        sent = {args[args.index("--diff") + 1] for _script, args in calls}
        assert sent == {str(guest.STATE / "work/pr.diff")}  # Every stage reads the same diff.
        return result, (guest.STATE / "work/pr.diff").read_bytes()
    return run


def full_diff():
    value = guest._context()
    return subprocess.check_output(["git", "-C", str(guest.REPO), "diff", value["base_sha"] + "..." + value["head_sha"]])


def test_a_refused_file_is_left_out_and_the_rest_is_reviewed(assess):
    result, diff = assess(CODE, {**CHANGED, "tests/login.test.ts": FIXTURE})
    assert result["withheld_paths"] == ["tests/login.test.ts"] and result["excluded_paths"] == []
    assert b"src/app.py" in diff and b"login.test.ts" not in diff and b"not-a-real-value" not in diff
    assert guest._credential_screen()(diff)


def test_the_reviewed_diff_is_unchanged_when_nothing_is_refused(assess):
    result, diff = assess(CODE, {**CHANGED, "src/auth.py": LOOKUP})
    assert result["withheld_paths"] == []
    assert diff == full_diff() and b"src/auth.py" in diff  # The lookup is proved from the candidate's Git objects.


def test_removing_a_refused_line_also_withholds_the_file(assess):
    result, diff = assess({**CODE, "tests/login.test.ts": FIXTURE}, {**CHANGED, "tests/login.test.ts": "export {};\n"})
    assert result["withheld_paths"] == ["tests/login.test.ts"] and b"not-a-real-value" not in diff


def test_each_side_of_a_rename_is_judged_separately(assess):
    lines = "".join(f"export const n{i} = {i};\n" for i in range(30))
    result, diff = assess({"src/old.ts": lines}, {"src/new.ts": lines + FIXTURE}, renames=[("src/old.ts", "src/new.ts")])
    assert result["withheld_paths"] == ["src/new.ts"]
    assert b"a/src/old.ts" in diff and b"new.ts" not in diff


def test_owner_exclusions_are_reported_apart_from_withheld_files(assess):
    result, diff = assess(CODE, {**CHANGED, "docs/api.ts": FIXTURE, "tests/a.ts": FIXTURE}, ["docs/**"])
    assert (result["excluded_paths"], result["withheld_paths"]) == (["docs/api.ts"], ["tests/a.ts"])
    assert b"api.ts" not in diff and b"tests/a.ts" not in diff and b"src/app.py" in diff


@pytest.mark.parametrize("head,removes", [
    ({"tests/login.test.ts": FIXTURE}, ()),
    ({**CHANGED, b"tests/\xff.ts": FIXTURE}, ()),
    ({**CHANGED, "gen/out/page.ts": "export {};\n"}, ("gen/out",)),
], ids=["nothing-left", "unnameable", "parent-of-another-change"])
def test_the_full_diff_stays_when_a_refused_file_cannot_be_left_out(assess, head, removes):
    """The stages then refuse it, as they did before."""
    base = {**CODE, "gen/out": FIXTURE} if removes else CODE
    result, diff = assess(base, head, removes=removes)
    assert result["withheld_paths"] == []
    assert diff == full_diff() and not guest._credential_screen()(diff)


def test_the_full_diff_stays_when_the_rest_is_still_refused(assess, monkeypatch):
    monkeypatch.setattr(guest, "_credential_screen", lambda: lambda raw: raw.count(b"diff --git ") == 1 and b"a.ts" not in raw)
    result, diff = assess(CODE, {**CHANGED, "src/a.ts": "1\n", "src/b.ts": "1\n"})
    assert result["withheld_paths"] == [] and diff == full_diff()


@pytest.mark.parametrize("limit,value", [("MAX_EXCLUDED_PATHS", 1), ("MAX_EXCLUDED_PATH_CHARS", 5)])
def test_the_full_diff_stays_beyond_the_reporting_limits(assess, monkeypatch, limit, value):
    monkeypatch.setattr(guest, limit, value)
    result, diff = assess(CODE, {**CHANGED, "tests/login.test.ts": FIXTURE})
    assert result["withheld_paths"] == [] and diff == full_diff()


def test_the_classifier_admits_what_remains(excluded_sandbox):  # noqa: F811
    """The real stage message, not only the guest's copy of the check."""
    value = excluded_sandbox(CODE, {**CHANGED, "tests/login.test.ts": FIXTURE}, None)
    spec = importlib.util.spec_from_file_location("_withheld_policy", guest.ROOT / "scripts/lib/agent_capabilities.py")
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)

    def send(diff):
        request = {"messages": [{"role": "user", "content": policy.review_message("<untrusted_diff>\n", diff, "\n</untrusted_diff>")}]}
        return policy.admit_review_wire(json.dumps(request).encode(), proved_value=request)

    reduced, excluded, withheld = guest._review_diff(value, guest._workspace())
    assert (excluded, withheld) == ([], [b"tests/login.test.ts"])
    assert send(reduced.read_text())
    with pytest.raises(policy.ReviewInputError):
        send(full_diff().decode())


def completed(withheld, publication=(), excluded=()):
    binding = {key: TARGET[key] for key in ("repository", "pull_request", "base_sha", "head_sha")}
    binding.update(controller_run_id=31, controller_run_attempt=1)
    return {"state": "completed", "reason": "adjudicated", "publication": list(publication), "passes": {
        "assessment": {"status": "completed", "ran": {"skills": ["scope-adherence"], "agents": []}, "held": [],
                       "excluded_paths": list(excluded), "withheld_paths": withheld},
        "judge": {"status": "completed", "coverage": {
            "binding": binding, "completed_roles": ["scope-adherence"], "adjudicated": True}}}}


def test_a_review_with_withheld_files_is_never_complete():
    whole = worker.revision_coverage(TARGET, completed([]), 31, 1)
    assert (whole["status"], whole["review_scope"], whole["withheld_paths"]) == ("complete", "full", [])
    partial = worker.revision_coverage(TARGET, completed(["tests/b.ts", "tests/a.ts"]), 31, 1)
    assert (partial["status"], partial["reason"], partial["review_scope"]) == ("incomplete", "paths_withheld", "reduced")
    assert partial["withheld_paths"] == ["tests/a.ts", "tests/b.ts"] and partial["missing_roles"] == []


def test_an_earlier_reason_for_incomplete_coverage_is_kept():
    result = completed(["tests/a.ts"])
    result["passes"]["judge"]["coverage"]["completed_roles"] = []
    assert worker.revision_coverage(TARGET, result, 31, 1)["reason"] == "roles_incomplete"


@pytest.mark.parametrize("bad", ["tests", [1], [""], None], ids=repr)
def test_a_malformed_report_never_reads_as_complete_or_clean(bad):
    result = completed(bad, [{"action": "no_findings"}])
    coverage = worker.revision_coverage(TARGET, result, 31, 1)
    assert (coverage["status"], coverage["reason"]) == ("incomplete", "withheld_paths_invalid")
    assert "no surviving findings" not in worker.comment_body(TARGET, result)


@pytest.mark.parametrize("item", [{"action": "no_findings"}, {"action": "review", "event": "APPROVE", "surviving": []}],
                         ids=["no-findings", "approve"])
def test_the_comment_withholds_a_clean_verdict_and_counts_the_files(item):
    name = "tests/@everyone.ts"
    body = worker.comment_body(TARGET, completed([name], [item]))
    assert "Clean verdict withheld" in body and "credential screen" in body and "1 changed file(s)" in body
    assert "APPROVE" not in body and "no surviving findings" not in body and "everyone" not in body


@pytest.mark.parametrize("event,verdict", [("REQUEST_CHANGES", "REQUEST_CHANGES (1 finding(s))"),
                                           ("APPROVE", "Clean verdict withheld")])
def test_the_comment_still_reports_findings_from_the_reviewed_files(event, verdict):
    finding = {"file": "src/app.py", "line": 2, "message": "wrong result"}
    item = {"action": "review", "event": event, "surviving": [finding]}
    body = worker.comment_body(TARGET, completed(["tests/a.ts"], [item], ["docs/api.json"]))
    assert verdict in body and "wrong result" in body
    assert "review_exclude_paths" in body and "credential screen" in body


def test_a_partly_judged_review_with_refused_files_says_both():
    finding = {"file": "src/app.py", "line": 2, "message": "wrong result"}
    item = {"action": "review", "event": "REQUEST_CHANGES", "surviving": [finding]}
    result = completed(["tests/a.ts"], [item])
    result["passes"]["judge"]["coverage"]["adjudicated"] = False
    body = worker.comment_body(TARGET, result)
    assert "1 changed file(s)" in body
    assert body.index("REQUEST_CHANGES (1 finding(s))") < body.index("**Partial review:**") < body.index("wrong result")


def test_a_full_review_keeps_its_verdict():
    clean = worker.comment_body(TARGET, completed([], [{"action": "no_findings"}]))
    approved = worker.comment_body(TARGET, completed([], [{"action": "review", "event": "APPROVE", "surviving": []}]))
    assert "no surviving findings" in clean and "APPROVE (0 finding(s))" in approved
    assert "withheld" not in clean + approved


@pytest.mark.parametrize("error", [guest.GuestHold("stage_failed:run-specialists.py"), OSError("disk")], ids=["hold", "error"])
def test_a_stopped_assessment_still_reports_what_was_refused(excluded_sandbox, monkeypatch, capsys, error):  # noqa: F811
    excluded_sandbox(CODE, {**CHANGED, "docs/api.ts": "x\n", "tests/login.test.ts": FIXTURE}, ["docs/**"])

    def stop(*_args):
        raise error
    monkeypatch.setattr(guest, "_run", stop)
    assert guest.main() == 3
    held = json.loads(capsys.readouterr().out)
    assert (held["status"], held["withheld_paths"]) == ("held", ["tests/login.test.ts"])
    assert held["excluded_paths"] == ["docs/api.ts"]


@pytest.fixture
def handed_over(harness, monkeypatch):  # noqa: F811
    """Run out of quota in one pass and say whether Muse gets the head."""
    run, _, outputs, terminal = harness

    def execute(role, **assessment):
        outputs["assessment"].update(assessment)

        @contextmanager
        def session(_assignment, _repo, current, **_kwargs):
            terminal["value"] = "subscription_quota_exhausted" if current == role else None
            yield {"fixture": True}, {}
        result, _ = run(session=session)
        assert (result["state"], result["reason"]) == ("blocked_quota", "subscription_quota_exhausted")
        with monkeypatch.context() as patch:
            patch.setattr(worker, "policy", lambda: {"review_exclude_paths": []})
            return bool(worker.run_muse_handoff(TARGET, result))
    return execute


@pytest.mark.parametrize("role", ["assessment", "judge"])
def test_muse_never_receives_a_head_with_refused_files(handed_over, role):
    """Muse fetches the whole comparison, so it would receive the refused files."""
    assert handed_over(role, withheld_paths=["tests/login.test.ts"]) is False


@pytest.mark.parametrize("role", ["assessment", "judge"])
def test_muse_still_stands_in_when_nothing_was_refused(handed_over, role):
    assert handed_over(role, withheld_paths=[]) is True


def test_an_assessment_that_does_not_say_what_was_refused_is_not_handed_over(handed_over):
    assert handed_over("assessment") is False


def test_muse_stands_in_when_no_assessment_ran():
    low = {"state": "blocked_quota", "reason": "profile_capacity_exhausted"}
    assert worker.muse_handoff(TARGET, {**low, "passes": {}}) and worker.muse_handoff(TARGET, low)
