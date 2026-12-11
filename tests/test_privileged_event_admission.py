"""Prompt-injection regression: privileged jobs on attacker-reachable events need admission.

Anyone can comment or open an issue on this public repo, and a fork's CI run
can trigger ``workflow_run``. A workflow on those events must not hand a
secret, or a write-scoped agent, to a run that an outside author started.

The policy below is static and fails closed. For every workflow triggered by
``issue_comment``, ``issues``, ``pull_request_review``,
``pull_request_review_comment``, ``workflow_run`` or ``pull_request_target``,
each *privileged* job must be admitted by itself or by a required successful
upstream job whose outputs gate it:

* privileged = references a secret other than ``GITHUB_TOKEN``, calls a
  reusable workflow with secrets, or holds a write permission while running an
  agent (a known agent action, the autofix execution reusable, or a Codex or
  Claude worker script);
* comment, review and issue events require an ``author_association``
  allowlist limited to OWNER, MEMBER and COLLABORATOR, or an ``actor_id`` /
  ``[bot]`` actor allowlist, in the admitting job's ``if:``;
* ``workflow_run`` requires an enforcing head repository ID check in the
  admitting job's shell steps or in the trusted Python source it runs;
* ``pull_request_target`` must never check out the PR head;
* ``secrets: inherit`` is refused on these events.

The synthetic fixtures at the end prove the check fails on a violating
workflow, so a future edit cannot silently weaken it.
"""
from __future__ import annotations

import ast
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
TRUSTED_SCRIPT = re.compile(r"trusted/(scripts/[\w./-]+\.py)")
NEEDS_OUTPUT = re.compile(r"needs\.([\w-]+)\.outputs\.")
STATUS_CHECK = re.compile(r"\b(?:always|cancelled|failure|success)\s*\(")
HEAD_REPO_ENV = re.compile(r"\$\{\{\s*github\.event\.workflow_run\.head_repository\.id(?:\s*\|\|\s*'')?\s*\}\}")
OWNER_REPO_ENV = re.compile(r"\$\{\{\s*github\.event\.repository\.id\s*\}\}")
SHELL_REPO_GUARD = re.compile(
    r'^[ \t]*if \[\[ -z "\$(?P<head>\w+)" \|\| "\$(?P=head)" != "\$(?P<owner>\w+)" \]\]; then\n'
    r"(?P<body>.*?)^[ \t]*fi[ \t]*$", re.MULTILINE | re.DOTALL,
)
PYTHON_REPO_MISMATCH = re.compile(
    r"\(\w+\.get\('head_repository'\) or \{\}\)\.get\('id'\) != repository\.get\('id'\)"
    r"|not _id_matches\(_mapping\(\w+\.get\('head_repository'\)\)\.get\('id'\), repo_id\)"
)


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


def _trusted_sources(rel: str, root: Path):
    path = root / rel
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    yield text
    for mod in re.findall(r"^\s*(?:import|from)\s+([A-Za-z_]\w*)", text, re.MULTILINE):
        sibling = path.parent / f"{mod}.py"
        if sibling.is_file():
            yield sibling.read_text(encoding="utf-8", errors="replace")


def _python_rejects_head_mismatch(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.If) or not any(isinstance(stmt, ast.Raise) for stmt in node.body):
            continue
        condition = node.test
        alternatives = (
            condition.values if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.Or)
            else [condition]
        )
        if any(PYTHON_REPO_MISMATCH.fullmatch(ast.unparse(term)) for term in alternatives):
            return True
    return False


def _has_same_repo_check(job: dict, root: Path) -> bool:
    for step in job.get("steps") or []:
        command = str(step.get("run", ""))
        env = {**(job.get("env") or {}), **(step.get("env") or {})}
        for match in SHELL_REPO_GUARD.finditer(command):
            body = [line.strip() for line in match["body"].splitlines()]
            rejection = ['echo "skip=true" >> "$GITHUB_OUTPUT"', "exit 0"]
            if (HEAD_REPO_ENV.fullmatch(str(env.get(match["head"], "")))
                    and OWNER_REPO_ENV.fullmatch(str(env.get(match["owner"], "")))
                    and [line for line in body if line in rejection] == rejection):
                return True
        for rel in TRUSTED_SCRIPT.findall(command):
            if any(_python_rejects_head_mismatch(source) for source in _trusted_sources(rel, root)):
                return True
    return False


def _admitting_dependencies(job: dict) -> set[str]:
    needs = job.get("needs") or []
    declared = {needs} if isinstance(needs, str) else set(needs)
    condition = str(job.get("if", "")).strip().removeprefix("${{").removesuffix("}}").strip()
    if "||" in condition:
        return set()
    candidates = declared.intersection(NEEDS_OUTPUT.findall(condition))
    if not STATUS_CHECK.search(condition):
        # GitHub Actions adds success() when the expression has no status function.
        return candidates
    clauses = {clause.strip() for clause in condition.split("&&")}
    return {
        name for name in candidates
        if "success()" in clauses or any(
            re.fullmatch(rf"needs\.{re.escape(name)}\.result\s*==\s*'success'", clause)
            for clause in clauses
        )
    }


def _admitters(jobs: dict, name: str) -> list[dict]:
    """The job itself plus every upstream job whose outputs gate it (transitively)."""
    seen, order, todo = set(), [], [name]
    while todo:
        current = todo.pop()
        if current in seen or current not in jobs:
            continue
        seen.add(current)
        order.append(jobs[current])
        todo.extend(_admitting_dependencies(jobs[current]))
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


@pytest.mark.parametrize("fixture,needle", [
    (SECRET_ON_COMMENT, "author/actor allowlist"),
    (WRITE_AGENT_ON_REVIEW, "author/actor allowlist"),
    (SECRET_ON_FORK_WORKFLOW_RUN, "same-repository head check"),
    (INHERIT_ON_ISSUES, "secrets: inherit"),
    (PRT_HEAD_CHECKOUT, "checks out the PR head"),
], ids=["secret-on-comment", "write-agent-on-review", "fork-workflow-run", "inherit-on-issues", "prt-head-checkout"])
def test_synthetic_violations_are_refused(fixture: str, needle: str, tmp_path: Path) -> None:
    found = violations(yaml.safe_load(fixture), tmp_path)
    assert any(needle in v for v in found), found


def test_admitted_fixture_passes(tmp_path: Path) -> None:
    assert violations(yaml.safe_load(ADMITTED_ON_COMMENT), tmp_path) == []


def test_reference_to_head_repository_does_not_admit_a_job(tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_FORK_WORKFLOW_RUN)
    workflow["jobs"]["gate"]["steps"][0]["env"] = {
        "WR_HEAD_REPO_ID": "${{ github.event.workflow_run.head_repository.id }}",
        "REPO_ID": "${{ github.event.repository.id }}",
    }
    assert any("same-repository head check" in violation for violation in violations(workflow, tmp_path))


def test_skipped_preflight_cannot_admit_a_job(tmp_path: Path) -> None:
    workflow = yaml.safe_load(ADMITTED_ON_COMMENT)
    agent = workflow["jobs"]["agent"]
    agent["if"] = "always() && needs.preflight.outputs.skip != 'true'"
    assert any("author/actor allowlist" in violation for violation in violations(workflow, tmp_path))
    agent["if"] += " && needs.preflight.result == 'success'"
    assert violations(workflow, tmp_path) == []


def test_any_member_of_an_untrusted_association_breaks_the_allowlist(tmp_path: Path) -> None:
    widened = ADMITTED_ON_COMMENT.replace('"COLLABORATOR"', '"COLLABORATOR","CONTRIBUTOR"')
    assert violations(yaml.safe_load(widened), tmp_path)
