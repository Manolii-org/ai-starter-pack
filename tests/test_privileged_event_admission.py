"""Prompt-injection regression: privileged jobs on attacker-reachable events need admission.

Anyone can comment or open an issue on this public repo, and a fork's CI run
can trigger ``workflow_run``. A workflow on those events must not hand a
secret, or a write-scoped agent, to a run that an outside author started.

The policy below is static and fails closed. For every workflow triggered by
``issue_comment``, ``issues``, ``pull_request_review``,
``pull_request_review_comment``, ``workflow_run`` or ``pull_request_target``,
each *privileged* job must be admitted by itself or by an upstream job whose
outputs gate it:

* privileged = references a secret other than ``GITHUB_TOKEN``, calls a
  reusable workflow with secrets, or holds a write permission while running an
  agent (a known agent action, the autofix execution reusable, or a Codex or
  Claude worker script);
* comment, review and issue events require an ``author_association``
  allowlist limited to OWNER, MEMBER and COLLABORATOR, or an ``actor_id`` /
  ``[bot]`` actor allowlist, in the admitting job's ``if:``;
* ``workflow_run`` requires a same-repository head check (``head_repository``,
  ``head.repo.full_name`` or ``isCrossRepository``) in the admitting job's
  steps or in the trusted script those steps run (and its local imports);
* ``pull_request_target`` must never check out the PR head;
* ``secrets: inherit`` is refused on these events.

The synthetic fixtures at the end prove the check fails on a violating
workflow, so a future edit cannot silently weaken it.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

COMMENT_EVENTS = {"issue_comment", "issues", "pull_request_review", "pull_request_review_comment"}
RUN_EVENTS = {"workflow_run"}
TARGET_EVENTS = {"pull_request_target"}
UNTRUSTED_EVENTS = COMMENT_EVENTS | RUN_EVENTS | TARGET_EVENTS

AGENT_USES = re.compile(r"(anthropics/claude-code-action|openai/codex-action|pr-autofix-execution-reusable\.yml)")
AGENT_RUN = re.compile(r"(codex_[a-z_]*worker\.py|claude_[a-z_]*worker\.py|\bclaude\s+-p\b|\bcodex\s+exec\b)")
ASSOC_ALLOWLIST = re.compile(r"""fromJSON\(\s*'\[\s*("(OWNER|MEMBER|COLLABORATOR)"\s*,?\s*)+\]'\s*\)\s*,\s*github\.event\.[a-z_.]*author_association""")
ACTOR_ALLOWLIST = re.compile(r"(github\.actor_id\s*==\s*'\d+'|github\.actor_id\)|github\.actor\s*==\s*'[\w.-]+\[bot\]'|endsWith\(github\.actor,\s*'\[bot\]'\))")
SAME_REPO = re.compile(r"(head_repository|head\.repo\.full_name|isCrossRepository|headRepository)")
TRUSTED_SCRIPT = re.compile(r"trusted/(scripts/[\w./-]+\.py)")
NEEDS_OUTPUT = re.compile(r"needs\.([\w-]+)\.outputs\.")
# GitHub Actions evaluates `if:` even when an upstream job is skipped (its
# outputs are empty strings). A gate that combines an unconditional positive
# (``always()``/``success()``/``failure()``/``cancelled()``) with a
# ``needs.X.outputs.Y != 'literal'`` comparison evaluates to TRUE when the
# upstream is skipped, so the upstream's allowlist does not actually admit
# execution. Void the upstream credit whenever one of those keywords appears
# anywhere in the gate.
ALWAYS_KEYWORD = re.compile(r"\b(always|success|failure|cancelled)\(\)")


def _triggers(doc: dict) -> set[str]:
    on = doc.get(True, doc.get("on"))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    return set(on or {})


def _perms_write(perms) -> bool:
    if perms == "write-all":
        return True
    return isinstance(perms, dict) and any(v == "write" for v in perms.values())


def _text(value) -> str:
    return yaml.safe_dump(value, sort_keys=True) if value is not None else ""


def _secrets(job: dict) -> set[str]:
    return set(re.findall(r"secrets\.([A-Za-z0-9_]+)", _text(job))) - {"GITHUB_TOKEN"}


def _runs_agent(job: dict) -> bool:
    if AGENT_USES.search(str(job.get("uses", ""))):
        return True
    for step in job.get("steps") or []:
        if AGENT_USES.search(str(step.get("uses", ""))) or AGENT_RUN.search(str(step.get("run", ""))):
            return True
    return False


def _privileged(doc: dict, job: dict) -> bool:
    if _secrets(job) or (job.get("uses") and job.get("secrets")):
        return True
    perms = job.get("permissions", doc.get("permissions"))
    return _perms_write(perms) and _runs_agent(job)


def _script_text(rel: str, root: Path, depth: int = 1) -> str:
    path = root / rel
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    if depth:
        for mod in re.findall(r"^\s*(?:import|from)\s+([A-Za-z_]\w*)", text, re.MULTILINE):
            sibling = path.parent / f"{mod}.py"
            if sibling.is_file():
                text += sibling.read_text(encoding="utf-8", errors="replace")
    return text


def _has_same_repo_check(job: dict, root: Path) -> bool:
    steps = job.get("steps") or []
    body = _text(steps) + _text(job.get("env"))
    if SAME_REPO.search(body):
        return True
    return any(SAME_REPO.search(_script_text(rel, root)) for rel in TRUSTED_SCRIPT.findall(body))


def _admitters(jobs: dict, name: str) -> list[dict]:
    """The job itself plus every upstream job whose outputs gate it (transitively).

    An upstream credited by a downstream gate that combines an
    ever-evaluating positive keyword (``always()``/``success()``/
    ``failure()``/``cancelled()``) with the upstream output does NOT
    actually admit execution: when GitHub skips the upstream, its outputs
    are empty strings and a comparison like ``needs.X.outputs.Y != 'true'``
    is still true, so the gated job runs without admission. Void those
    credits so the privileged job is judged on its own gate.
    """
    seen, order, todo = set(), [], [name]
    while todo:
        current = todo.pop()
        if current in seen or current not in jobs:
            continue
        seen.add(current)
        order.append(jobs[current])
        gate = str(jobs[current].get("if", ""))
        upstream_used = NEEDS_OUTPUT.findall(gate)
        if upstream_used and ALWAYS_KEYWORD.search(gate):
            continue
        todo.extend(upstream_used)
    return order


def violations(doc: dict, root: Path = ROOT, label: str = "<fixture>") -> list[str]:
    events = _triggers(doc) & UNTRUSTED_EVENTS
    if not events:
        return []
    jobs = doc.get("jobs") or {}
    found = []
    for name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        if job.get("secrets") == "inherit":
            found.append(f"{label}:{name}: `secrets: inherit` on {sorted(events)}")
        if events & TARGET_EVENTS and re.search(r"github\.event\.pull_request\.head\.(sha|ref)", _text(job.get("steps"))):
            found.append(f"{label}:{name}: pull_request_target checks out the PR head")
        if not _privileged(doc, job):
            continue
        admitters = _admitters(jobs, name)
        if events & COMMENT_EVENTS and not any(
            ASSOC_ALLOWLIST.search(str(a.get("if", ""))) or ACTOR_ALLOWLIST.search(str(a.get("if", "")))
            for a in admitters
        ):
            found.append(f"{label}:{name}: privileged on {sorted(events & COMMENT_EVENTS)} without an author/actor allowlist")
        if events & RUN_EVENTS and not any(_has_same_repo_check(a, root) for a in admitters):
            found.append(f"{label}:{name}: privileged on workflow_run without a same-repository head check")
    return found


def _load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


REPO_WORKFLOWS = sorted(WORKFLOWS.glob("*.yml"))


@pytest.mark.parametrize("path", REPO_WORKFLOWS, ids=lambda p: p.name)
def test_repo_workflows_admit_privileged_jobs(path: Path) -> None:
    assert violations(_load(path), ROOT, path.name) == []


def test_policy_covers_the_known_privileged_workflows() -> None:
    """Guard against the classifier silently matching nothing."""
    covered = {
        p.name
        for p in REPO_WORKFLOWS
        if _triggers(_load(p)) & UNTRUSTED_EVENTS
        and any(_privileged(_load(p), j) for j in (_load(p).get("jobs") or {}).values() if isinstance(j, dict))
    }
    assert {"pr-autofix-loop.yml", "codex-automation-worker.yml"} <= covered


# --- synthetic fixtures: each must be refused ------------------------------

SECRET_ON_COMMENT = """
on: issue_comment
permissions: {}
jobs:
  agent:
    runs-on: ubuntu-latest
    steps:
      - run: echo go
        env:
          KEY: ${{ secrets.ANTHROPIC_API_KEY }}
"""

WRITE_AGENT_ON_REVIEW = """
on: pull_request_review
permissions:
  contents: write
jobs:
  agent:
    if: github.event.review.state == 'commented'
    runs-on: ubuntu-latest
    steps:
      - uses: anthropics/claude-code-action@0000000000000000000000000000000000000000
"""

SECRET_ON_FORK_WORKFLOW_RUN = """
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
jobs:
  gate:
    runs-on: ubuntu-latest
    outputs:
      ok: ${{ steps.g.outputs.ok }}
    steps:
      - id: g
        run: echo ok=true >> "$GITHUB_OUTPUT"
  fix:
    needs: gate
    if: needs.gate.outputs.ok == 'true'
    uses: ./.github/workflows/pr-autofix-execution-reusable.yml
    secrets:
      ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
"""

INHERIT_ON_ISSUES = """
on: issues
jobs:
  call:
    uses: ./.github/workflows/x.yml
    secrets: inherit
"""

PRT_HEAD_CHECKOUT = """
on: pull_request_target
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@0000000000000000000000000000000000000000
        with:
          ref: ${{ github.event.pull_request.head.sha }}
"""

ADMITTED_ON_COMMENT = """
on: issue_comment
jobs:
  preflight:
    if: contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), github.event.comment.author_association)
    runs-on: ubuntu-latest
    outputs:
      skip: ${{ steps.g.outputs.skip }}
    steps:
      - id: g
        run: echo skip=false >> "$GITHUB_OUTPUT"
  agent:
    needs: preflight
    if: needs.preflight.outputs.skip != 'true'
    runs-on: ubuntu-latest
    steps:
      - run: echo go
        env:
          KEY: ${{ secrets.ANTHROPIC_API_KEY }}
"""

# Combining an unconditional-positive keyword (``always()``) with the
# upstream's output voids admission: when the association allowlist skips
# ``preflight`` its output is empty, ``needs.preflight.outputs.skip != 'true'``
# is true, and ``always() && true`` is true, so the secret-bearing job runs
# with no upstream gate ever applied. Before tightening, the lint considered
# ``preflight`` a valid admitter because its ``if:`` matched
# ``ASSOC_ALLOWLIST``; the credit was structurally wrong.
SKIPPED_PREFLIGHT_BYPASS = """
on: issue_comment
jobs:
  preflight:
    if: contains(fromJSON('["OWNER","MEMBER","COLLABORATOR"]'), github.event.comment.author_association)
    runs-on: ubuntu-latest
    outputs:
      skip: ${{ steps.g.outputs.skip }}
    steps:
      - id: g
        run: echo skip=false >> "$GITHUB_OUTPUT"
  agent:
    needs: preflight
    if: always() && needs.preflight.outputs.skip != 'true'
    runs-on: ubuntu-latest
    steps:
      - run: echo go
        env:
          KEY: ${{ secrets.ANTHROPIC_API_KEY }}
"""


@pytest.mark.parametrize("fixture,needle", [
    (SECRET_ON_COMMENT, "author/actor allowlist"),
    (WRITE_AGENT_ON_REVIEW, "author/actor allowlist"),
    (SECRET_ON_FORK_WORKFLOW_RUN, "same-repository head check"),
    (INHERIT_ON_ISSUES, "secrets: inherit"),
    (PRT_HEAD_CHECKOUT, "checks out the PR head"),
    (SKIPPED_PREFLIGHT_BYPASS, "author/actor allowlist"),
], ids=[
    "secret-on-comment",
    "write-agent-on-review",
    "fork-workflow-run",
    "inherit-on-issues",
    "prt-head-checkout",
    "skipped-preflight-bypass",
])
def test_synthetic_violations_are_refused(fixture: str, needle: str, tmp_path: Path) -> None:
    found = violations(yaml.safe_load(fixture), tmp_path)
    assert any(needle in v for v in found), found


def test_admitted_fixture_passes(tmp_path: Path) -> None:
    assert violations(yaml.safe_load(ADMITTED_ON_COMMENT), tmp_path) == []


def test_any_member_of_an_untrusted_association_breaks_the_allowlist(tmp_path: Path) -> None:
    widened = ADMITTED_ON_COMMENT.replace('"COLLABORATOR"', '"COLLABORATOR","CONTRIBUTOR"')
    assert violations(yaml.safe_load(widened), tmp_path)
