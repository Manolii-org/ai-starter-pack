"""Prompt-injection regression: privileged jobs on attacker-reachable events need admission.

Anyone can comment or open an issue on this public repo, and a fork's CI run
can trigger ``workflow_run``. A workflow on those events must not hand a
secret, or a write-scoped agent, to a run that an outside author started.

The policy below is static and fails closed. For every workflow triggered by
``discussion_comment``, ``issue_comment``, ``issues``, ``pull_request_review``,
``pull_request_review_comment``, ``workflow_run`` or ``pull_request_target``,
each *privileged* job must be admitted by itself or by a required successful
upstream job whose outputs gate it:

* privileged = references a secret other than ``GITHUB_TOKEN``, calls a
  reusable workflow with secrets, or grants a write permission to a local
  reusable or a known agent action or worker script;
* comment, review and issue events require an ``author_association``
  allowlist limited to OWNER, MEMBER and COLLABORATOR, or an ``actor_id`` /
  ``[bot]`` actor allowlist, in the admitting job's ``if:``;
* ``workflow_run`` requires an enforcing head repository ID check in the
  admitting job's shell steps or in the trusted Python source it runs;
* ``pull_request_target`` must never check out the PR head, including through
  local reusable workflows;
* ``secrets: inherit`` is refused along local call chains reached by these events.

The synthetic fixtures at the end prove the check fails on a violating
workflow, so a future edit cannot silently weaken it.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

COMMENT_AUTHOR = {
    "discussion_comment": "comment",
    "issue_comment": "comment",
    "pull_request_review": "review",
    "pull_request_review_comment": "comment",
}
COMMENT_EVENTS = {*COMMENT_AUTHOR, "issues"}
RUN_EVENTS = {"workflow_run"}
TARGET_EVENTS = {"pull_request_target"}
UNTRUSTED_EVENTS = COMMENT_EVENTS | RUN_EVENTS | TARGET_EVENTS

AGENT_USES = re.compile(r"(anthropics/claude-code-action|openai/codex-action|pr-autofix-execution-reusable\.yml)")
AGENT_RUN = re.compile(r"(codex_[a-z_]*worker\.py|claude_[a-z_]*worker\.py|\bclaude\s+-p\b|\bcodex\s+exec\b)")
ASSOC_ALLOWLIST = re.compile(
    r"""contains\(\s*fromJSON\(\s*'\[\s*("(OWNER|MEMBER|COLLABORATOR)"\s*,?\s*)+\]'\s*\)"""
    r"\s*,\s*github\.event\.(?P<author>comment|review|issue)\.author_association\s*\)"
)
ACTOR_ALLOWLIST = re.compile(
    r"github\.actor_id\s*==\s*'\d+'|github\.actor\s*==\s*'[\w.-]+\[bot\]'"
    r"""|contains\(\s*fromJSON\(\s*(?:vars\.AUTOFIX_TRUSTED_REVIEWER_IDS\s*\|\|\s*)?'\[(?:\s*"\d+"\s*,?)+\]'"""
    r"\s*\)\s*,\s*github\.actor_id\s*\)"
)
EVENT_COMPARISON = re.compile(r"github\.event_name\s*(==|!=)\s*'(\w+)'")
EVENT_LIST = re.compile(r"""contains\(\s*fromJSON\(\s*'(\[(?:\s*"\w+"\s*,?)+\])'\s*\)\s*,\s*github\.event_name\s*\)""")
CONDITION_TOKEN = re.compile(r"'(?:''|[^'])*'|[()]|&&|\|\|")
ACTIONS_EXPRESSION = re.compile(r"\$\{\{((?:'(?:''|[^'])*'|[^'}]|\}(?!\}))*?)\}\}")
SECRET_REFERENCE = re.compile(
    r"'(?:''|[^'])*'|(?<![.\w-])(?P<context>secrets)\b"
    r"(?:\s*\.\s*(?P<dot>[A-Za-z0-9_]+)|\s*\[\s*'(?P<indexed>[A-Za-z0-9_]+)'\s*\]|\s*\[)?", re.IGNORECASE,
)
PR_HEAD_REFERENCE = re.compile(
    r"\bgithub\.(?:head_ref|event\.pull_request\.(?:merge_commit_sha|head\.(?:sha|ref|repo\.(?:full_name|clone_url|ssh_url))))\b"
    r"|\brefs/pull/(?:\d+|\$\{\{[^}\n]+\}\})/(?:head|merge)\b",
    re.IGNORECASE,
)
EXPRESSION_PROPERTY = re.compile(r"\[\s*'([A-Za-z_]\w*)'\s*\]")
ACTION_ENV_REFERENCE = re.compile(r"\benv(?:\.([A-Za-z_]\w*)|\[\s*'([A-Za-z_]\w*)'\s*\])", re.IGNORECASE)
ACTION_INPUT_REFERENCE = re.compile(r"\binputs(?:\.([\w-]+)|\[\s*'([\w-]+)'\s*\])", re.IGNORECASE)
LOCAL_WORKFLOW = re.compile(r"[.$]/(\.github/workflows/[\w.-]+\.ya?ml)")
GIT_CHECKOUT_COMMAND = re.compile(r"^[ \t]*git[ \t]+(?:checkout|switch|clone)\b[^\n]*", re.MULTILINE)
GH_CHECKOUT_COMMAND = re.compile(
    r"(?:^|[;&|])[ \t]*gh(?:[ \t]+(?:-R|--repo)(?:=|[ \t]+)\S+)?[ \t]+pr[ \t]+checkout\b",
    re.MULTILINE,
)
PRINTED_HEREDOC = re.compile(
    r"^[ \t]*cat[ \t]+<<-?[ \t]*(?P<quote>['\"])(?P<delimiter>[A-Za-z_]\w*)(?P=quote)[ \t]*\n"
    r".*?^[\t]*(?P=delimiter)[ \t]*$", re.MULTILINE | re.DOTALL,
)
SHELL_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
TRUSTED_SCRIPT = re.compile(r"python3 -I trusted/(scripts/ci/[\w-]+\.py)\s+(prepare|run|recover|publish)")
NEEDS_OUTPUT = re.compile(r"needs\.([\w-]+)\.outputs\.")
STEP_OUTPUT = re.compile(r"\$\{\{\s*steps\.([\w-]+)\.outputs\.([\w-]+)\s*\}\}")
OUTPUT_COMPARISON = re.compile(r"((?:steps|needs)\.[\w-]+\.outputs\.[\w-]+)\s*(==|!=)\s*'([^']*)'")
STATUS_CHECK = re.compile(r"\b(?:always|cancelled|failure|success)\s*\(", re.IGNORECASE)
HEAD_REPO_ENV = re.compile(r"\$\{\{\s*github\.event\.workflow_run\.head_repository\.id(?:\s*\|\|\s*'')?\s*\}\}")
OWNER_REPO_ENV = re.compile(r"\$\{\{\s*github\.event\.repository\.id\s*\}\}")
SHELL_REPO_GUARD = re.compile(
    r'^(?P<indent>[ \t]*)if \[\[ -z "\$(?P<head>\w+)" \|\| "\$(?P=head)" != "\$(?P<owner>\w+)" \]\]; then\n'
    r"(?P<body>.*?)^[ \t]*fi[ \t]*$", re.MULTILINE | re.DOTALL,
)
SHELL_REJECTION_EXIT = re.compile(
    r'^(?P<indent>[ \t]*)echo "skip=true" >> "\$GITHUB_OUTPUT"\n'
    r'(?:^(?P=indent)echo [^\n]+\n)*^(?P=indent)exit 0[ \t]*$', re.MULTILINE,
)
SHELL_EARLY_END = re.compile(r"(?:^|[;&|])[ \t]*(?:exit|return|exec)\b", re.MULTILINE)
EVENT_SHELL_GATE = re.compile(r'^if \[\[ "\$(\w+)" == "workflow_run" \]\]; then$', re.M)
SHELL_SKIP_GATE = re.compile(
    r'(?:set -euo pipefail\n)?if \[\[ ([^\n]+) \]\]; then\n\s*echo "skip=true" >> "\$GITHUB_OUTPUT"'
    r'\nelse\n\s*echo "skip=false" >> "\$GITHUB_OUTPUT"\nfi'
)
PYTHON_REPO_MISMATCH = re.compile(
    r"\(\w+\.get\('head_repository'\) or \{\}\)\.get\('id'\) != repository\.get\('id'\)"
    r"|not _id_matches\(_mapping\(\w+\.get\('head_repository'\)\)\.get\('id'\), repo_id\)"
)
PYTHON_PRODUCER_REPO = "(run.get('head_repository') or {}).get('id') == repository.get('id')"
PYTHON_READS = {
    "GitHub", "Incomplete", "Path", "RequestRefused", "any", "argparse.ArgumentParser", "bool",
    "expected.casefold", "int", "isinstance", "json.loads", "len", "list", "os.environ.get",
    "parser.add_argument", "parser.parse_args", "path.is_absolute", "path.is_file", "path.is_symlink",
    "print", "re.fullmatch", "request['path'].rsplit", "SHA.fullmatch", "signal.signal", "str", "tuple", "type",
    "value.casefold", "WORKFLOW_PATH.rsplit",
}
PYTHON_METADATA = {"LANES", "event", "expected", "incoming", "repository", "request", "run", "value", "workflow"}


def _triggers(doc: dict) -> set[str]:
    on = doc.get(True, doc.get("on"))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    return set(on or {})


def _write_scopes(perms) -> frozenset[str]:
    if perms == "write-all":
        return frozenset({"*"})
    return frozenset(scope for scope, access in perms.items() if access == "write") if isinstance(perms, dict) else frozenset()


def _has_secret(value) -> bool:
    if isinstance(value, str):
        return any(
            match["context"] and (match["dot"] or match["indexed"] or "").upper() != "GITHUB_TOKEN"
            for expression in ACTIONS_EXPRESSION.findall(value)
            for match in SECRET_REFERENCE.finditer(expression)
        )
    if isinstance(value, dict):
        return any(_has_secret(item) for item in value.values())
    return isinstance(value, list) and any(_has_secret(item) for item in value)


def _runs_agent(step: dict) -> bool:
    return bool(AGENT_USES.search(str(step.get("uses", ""))) or AGENT_RUN.search(str(step.get("run", ""))))


def _job_env(doc: dict, job: dict) -> dict:
    return {**(doc.get("env") or {}), **(job.get("env") or {})}


def _local_callee(job: dict, root: Path, ancestors: frozenset[Path]) -> Path | None:
    if match := LOCAL_WORKFLOW.fullmatch(str(job.get("uses", ""))):
        path = (root / match[1]).resolve()
        if path not in ancestors and path.is_relative_to(root.resolve()) and path.is_file():
            return path
    return None


def _workflow_jobs(doc: dict, job: dict, root: Path, ancestors: frozenset[Path] = frozenset(),
                   caller_write: frozenset[str] | None = None):
    """Traverse local jobs with the write-permission ceiling of each call."""
    perms = job.get("permissions", doc.get("permissions"))
    write = _write_scopes(perms)
    if caller_write is not None:
        if perms is None or "*" in write:
            write = caller_write
        elif "*" not in caller_write:
            write &= caller_write
    yield doc, job, bool(write), bool(ancestors)
    if callee := _local_callee(job, root, ancestors):
        workflow = _load(callee)
        for child in (workflow.get("jobs") or {}).values():
            if isinstance(child, dict):
                yield from _workflow_jobs(workflow, child, root, ancestors | {callee}, write)


def _privilege(doc: dict, job: dict, root: Path = ROOT) -> tuple[bool, bool]:
    privileged = inherits = False
    for workflow, member, write, called in _workflow_jobs(doc, job, root):
        steps = member.get("steps") or []
        inherits |= member.get("secrets") == "inherit"
        privileged |= (_has_secret(member) or bool(steps and _has_secret(_job_env(workflow, member)))
                       or bool(member.get("uses") and member.get("secrets"))
                       or write and (called or _runs_agent(member) or any(_runs_agent(step) for step in steps)))
    return privileged, inherits


def _operation_body(statements: list[ast.stmt], operation: str) -> list[ast.stmt]:
    """Follow the command dispatch used by the trusted workers' main functions."""
    body = []
    for stmt in statements:
        test = stmt.test if isinstance(stmt, ast.If) else None
        if (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
                and ast.unparse(test.left) in {"command", "args.operation"}
                and isinstance(test.comparators[0], ast.Constant)):
            selected = stmt.body if test.comparators[0].value == operation else stmt.orelse
            body.extend(_operation_body(selected, operation))
        else:
            body.append(stmt)
        if body and isinstance(body[-1], (ast.Return, ast.Raise)):
            break
    return body


def _python_rejects_head_mismatch(node: ast.If, producer: ast.FunctionDef | None) -> bool:
    if len(node.body) != 1 or not isinstance(node.body[0], ast.Raise):
        return False
    condition = node.test
    alternatives = (
        condition.values if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.Or)
        else [condition]
    )
    if any(PYTHON_REPO_MISMATCH.fullmatch(ast.unparse(term)) for term in alternatives):
        return True
    if (ast.unparse(condition) != "not validate_producer(run, workflow, repository)"
            or not producer or len(producer.body) != 1 or not isinstance(producer.body[0], ast.Return)):
        return False
    binding = producer.body[0].value
    return (isinstance(binding, ast.Call) and ast.unparse(binding.func) == "bool"
            and len(binding.args) == 1 and isinstance(binding.args[0], ast.BoolOp)
            and isinstance(binding.args[0].op, ast.And)
            and any(ast.unparse(term) == PYTHON_PRODUCER_REPO for term in binding.args[0].values))


def _supported_python_read(call: ast.Call, entry: str) -> bool:
    name = ast.unparse(call.func)
    if name in PYTHON_READS:
        return True
    if name == "github.json":
        return len(call.args) == 1 and not call.keywords and not isinstance(call.args[0], ast.Starred)
    if name == "path.mkdir" and entry == "_state_dir":
        return not call.args and all(keyword.arg in {"mode", "exist_ok"} for keyword in call.keywords)
    if not isinstance(call.func, ast.Attribute):
        return False
    receiver = call.func.value
    if call.func.attr == "get":
        return (ast.unparse(receiver) in PYTHON_METADATA
                or isinstance(receiver, ast.BoolOp) and isinstance(receiver.op, ast.Or)
                or isinstance(receiver, ast.Call) and ast.unparse(receiver.func) == "_mapping")
    return (call.func.attr == "read_text" and isinstance(receiver, ast.Call)
            and ast.unparse(receiver.func) in {"Path", "_policy_path"})


def _python_admission(path: Path, operation: str, entry: str, seen: frozenset[tuple[Path, str]]) -> bool | None:
    """Recognize a rejecting guard, a read-only function, or an unproven path."""
    key = (path, entry)
    if key in seen or not path.is_file():
        return False
    module = ast.parse(path.read_text(encoding="utf-8"))
    functions = {node.name: node for node in module.body if isinstance(node, ast.FunctionDef)}
    if entry not in functions:
        return False
    modules = {
        alias.asname or alias.name: path.with_name(f"{alias.name}.py")
        for node in module.body if isinstance(node, ast.Import)
        for alias in node.names if alias.name.isidentifier()
    }
    automation_prepare = path.name == "codex_automation_worker.py" and operation == "prepare"
    reports_opt_out = automation_prepare and "main" in functions and any(
        ast.unparse(stmt) == "_output(needed='true' if target else 'false')"
        for stmt in _operation_body(functions["main"].body, operation)
    )

    def call_status(expression: ast.Call) -> bool | None:
        arguments = (*expression.args, *(keyword.value for keyword in expression.keywords))
        if not all(only_reads(argument) for argument in arguments) or not only_reads(expression.func):
            return False
        call = expression.func
        if isinstance(call, ast.Name) and call.id in functions:
            return _python_admission(path, operation, call.id, seen | {key})
        elif isinstance(call, ast.Attribute) and isinstance(call.value, ast.Name):
            sibling = modules.get(call.value.id)
            if sibling and sibling.is_file():
                return _python_admission(sibling, operation, call.attr, seen | {key})
        return None if _supported_python_read(expression, entry) else False

    def only_reads(node: ast.AST, refusal: bool = False) -> bool:
        for part in ast.walk(node):
            if isinstance(part, (ast.Import, ast.ImportFrom, ast.Delete, ast.Global, ast.Nonlocal)):
                return False
            if isinstance(part, (ast.Attribute, ast.Subscript)) and isinstance(part.ctx, ast.Store):
                return False
            if isinstance(part, ast.Call) and not (refusal and ast.unparse(part) == "_output(needed='false')"):
                if call_status(part) is not None:
                    return False
        return True

    def scan(body: list[ast.stmt]) -> bool | None:
        may_return_early = False
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.If) and _python_rejects_head_mismatch(node, functions.get("validate_producer")):
                return not may_return_early and only_reads(node)
            if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
                selected = node.body if node.test.value else node.orelse
                result = scan(selected)
                if result is not None:
                    return result and not may_return_early
                if selected and isinstance(selected[-1], (ast.Return, ast.Raise)):
                    return None
                may_return_early |= any(isinstance(part, ast.Return) for stmt in selected for part in ast.walk(stmt))
                continue
            if isinstance(node, ast.Try) and not node.finalbody and not node.orelse:
                for handler in node.handlers:
                    terminal = handler.body[-1]
                    rejects = isinstance(terminal, ast.Raise) or (
                        automation_prepare and entry == "main" and isinstance(terminal, ast.Return)
                        and any(ast.unparse(stmt) == "_output(needed='false')" for stmt in handler.body)
                    )
                    if not rejects or not only_reads(handler, refusal=True):
                        return False
                result = scan(node.body)
                if result is not None:
                    return result and not may_return_early
                may_return_early |= any(isinstance(part, ast.Return) for stmt in node.body for part in ast.walk(stmt))
                continue
            value = getattr(node, "value", None)
            if isinstance(value, ast.Call) and isinstance(node, (ast.Assign, ast.Expr, ast.Return)):
                if isinstance(node, ast.Assign) and not all(only_reads(target) for target in node.targets):
                    return False
                result = call_status(value)
                if result is not None:
                    return result and not may_return_early
            elif not only_reads(node):
                return False
            if isinstance(node, (ast.Return, ast.Raise)):
                return None
            declines_disabled_worker = (
                reports_opt_out and entry == "prepare" and ast.unparse(node) == "if not enabled():\n    return None"
            )
            if not declines_disabled_worker:
                may_return_early |= any(isinstance(part, ast.Return) for part in ast.walk(node))
        return None

    body = functions[entry].body
    return scan(_operation_body(body, operation) if entry == "main" else body)


def _shell_repo_guard(command: str, env: dict) -> bool:
    for match in SHELL_REPO_GUARD.finditer(command):
        body = [line.strip() for line in match["body"].splitlines()]
        rejection = ['echo "skip=true" >> "$GITHUB_OUTPUT"', "exit 0"]
        earlier = command[:match.start()]
        if SHELL_EARLY_END.search(SHELL_REJECTION_EXIT.sub("", earlier)):
            continue
        if match["indent"]:
            top_level = [line for line in earlier.splitlines() if line and not line[0].isspace()]
            outer = EVENT_SHELL_GATE.fullmatch(top_level[-1]) if top_level else None
            if not outer or not re.fullmatch(r"\$\{\{\s*github\.event_name\s*\}\}", str(env.get(outer[1], ""))):
                continue
        if (HEAD_REPO_ENV.fullmatch(str(env.get(match["head"], "")))
                and OWNER_REPO_ENV.fullmatch(str(env.get(match["owner"], "")))
                and all(line.startswith("echo ") for line in body[:-1])
                and [line for line in body if line in rejection] == rejection):
            return True
    return False


def _condition(item: dict) -> str:
    return str(item.get("if", "")).strip().removeprefix("${{").removesuffix("}}").strip()


def _admitting_dependencies(job: dict) -> set[str]:
    needs = job.get("needs") or []
    declared = {needs} if isinstance(needs, str) else set(needs)
    condition = _condition(job)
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


def _condition_parts(condition: str) -> tuple[str, list[str]]:
    """Split a Boolean expression outside quoted strings and parentheses."""
    condition = condition.strip()
    depth = 0
    wrapped = condition.startswith("(")
    operators = []
    for token in CONDITION_TOKEN.finditer(condition):
        value = token.group()
        if value == "(":
            depth += 1
        elif value == ")":
            depth -= 1
            if depth == 0 and token.end() < len(condition):
                wrapped = False
        elif depth == 0 and value in {"&&", "||"}:
            operators.append(token)
    if wrapped and depth == 0 and condition.endswith(")"):
        return _condition_parts(condition[1:-1])
    if not operators:
        return "", [condition]
    operator = "||" if any(token.group() == "||" for token in operators) else "&&"
    parts, start = [], 0
    for token in operators:
        if token.group() == operator:
            parts.append(condition[start:token.start()])
            start = token.end()
    return operator, parts + [condition[start:]]


def _known_output(reference: str, outputs: dict[str, tuple[str, ...]], skipped: set[str]) -> tuple[str, ...]:
    scope, name, _, _ = reference.split(".")
    return ("",) if scope == "steps" and name in skipped else outputs.get(reference, ())


def _requires_success(condition: str) -> bool:
    if not STATUS_CHECK.search(condition):
        return True  # GitHub adds success() to conditions without a status function.

    def requires_explicit_success(part: str) -> bool:
        operator, terms = _condition_parts(part)
        if operator == "&&":
            return any(requires_explicit_success(term) for term in terms)
        if operator == "||":
            return all(requires_explicit_success(term) for term in terms)
        return re.fullmatch(r"success\s*\(\s*\)", terms[0], re.IGNORECASE) is not None

    return requires_explicit_success(condition)


def _rejects_workflow_run(condition: str, outputs: dict[str, tuple[str, ...]], skipped: set[str]) -> bool:
    """Prove the condition is false using only the known values on rejection."""
    operator, parts = _condition_parts(condition)
    if operator == "||":
        return all(_rejects_workflow_run(part, outputs, skipped) for part in parts)
    if operator == "&&":
        return any(_rejects_workflow_run(part, outputs, skipped) for part in parts)
    predicate = parts[0]
    if match := OUTPUT_COMPARISON.fullmatch(predicate):
        reference, comparison, expected = match.groups()
        known = _known_output(reference, outputs, skipped)
        return bool(known) and all((value.casefold() == expected.casefold()) != (comparison == "==") for value in known)
    if match := EVENT_COMPARISON.fullmatch(predicate):
        comparison, event = match.groups()
        return (event.casefold() == "workflow_run") != (comparison == "==")
    return predicate.casefold() == "false"


def _aggregates_rejection(command: str, env: dict, outputs: dict[str, tuple[str, ...]]) -> bool:
    """Recognize the shell preflight's OR of explicit skip outputs."""
    gate = SHELL_SKIP_GATE.fullmatch(command)
    if not gate:
        return False
    for clause in gate[1].split(" || "):
        if assignment := re.fullmatch(r'"\$(\w+)" == "true"', clause):
            ref = STEP_OUTPUT.fullmatch(str(env.get(assignment[1], "")))
            if ref and outputs.get(f"steps.{ref[1]}.outputs.{ref[2]}") == ("true",):
                return True
    return False


def _repo_rejection(doc: dict, job: dict, root: Path) -> dict[str, tuple[str, ...]] | None:
    """Return outputs on rejection after proving no earlier or ungated step uses privilege."""
    effective_env = _job_env(doc, job)
    if _has_secret(effective_env) or job.get("uses"):
        return None
    write = bool(_write_scopes(job.get("permissions", doc.get("permissions"))))
    outputs: dict[str, tuple[str, ...]] = {}
    skipped: set[str] = set()
    guarded = False
    for step in job.get("steps") or []:
        step_id = step.get("id", "")
        condition = _condition(step)
        possible = outputs if _requires_success(condition) else {key: (*values, "") for key, values in outputs.items()}
        if _rejects_workflow_run(condition, possible, skipped):
            skipped.add(step_id)
            continue
        command = str(step.get("run", "")).strip()
        env = {**effective_env, **(step.get("env") or {})}
        if _has_secret(step):
            return None
        always_runs = condition in {"", "True", "true", "github.event_name == 'workflow_run'"}
        if always_runs and not step.get("continue-on-error"):
            if not _runs_agent(step) and _shell_repo_guard(command, env):
                guarded = True
                outputs[f"steps.{step_id}.outputs.skip"] = ("true",)
                continue
            if match := TRUSTED_SCRIPT.fullmatch(command):
                script, operation = match.groups()
                if _python_admission(root / script, operation, "main", frozenset()) is True:
                    guarded = True
                    if operation == "prepare":
                        # A rejected worker may write false or stop before emitting an output.
                        outputs[f"steps.{step_id}.outputs.needed"] = ("false", "")
                    continue
            if _aggregates_rejection(command, env, outputs):
                outputs[f"steps.{step_id}.outputs.skip"] = ("true",)
        if write and _runs_agent(step):
            return None
    if not guarded:
        return None
    known = {}
    for name, expression in (job.get("outputs") or {}).items():
        if match := STEP_OUTPUT.fullmatch(str(expression)):
            value = _known_output(f"steps.{match[1]}.outputs.{match[2]}", outputs, skipped)
            if value:
                known[name] = (*value, "") if job.get("continue-on-error") else value
    return known


def _workflow_run_admitted(doc: dict, jobs: dict, name: str, root: Path) -> bool:
    job = jobs[name]
    known = {}
    for dependency in _admitting_dependencies(job):
        if dependency in jobs and (outputs := _repo_rejection(doc, jobs[dependency], root)) is not None:
            known.update({f"needs.{dependency}.outputs.{output}": value for output, value in outputs.items()})
    return _rejects_workflow_run(_condition(job), known, set()) or _repo_rejection(doc, job, root) is not None


def _comment_author(doc: dict, event: str) -> str | None:
    if event == "issues":
        triggers = doc.get(True, doc.get("on"))
        config = triggers.get(event) if isinstance(triggers, dict) else None
        # Only the opener's event binds the issue author to the triggering actor.
        return "issue" if isinstance(config, dict) and config.get("types") == ["opened"] else None
    return COMMENT_AUTHOR.get(event)


def _may_admit_untrusted_actor(condition: str, event: str, author: str | None) -> bool:
    operator, parts = _condition_parts(condition)
    if operator == "||":
        return any(_may_admit_untrusted_actor(part, event, author) for part in parts)
    if operator == "&&":
        return all(_may_admit_untrusted_actor(part, event, author) for part in parts)
    predicate = parts[0]
    if predicate.lower() == "false" or ACTOR_ALLOWLIST.fullmatch(predicate):
        return False
    if (association := ASSOC_ALLOWLIST.fullmatch(predicate)) and association["author"] == author:
        return False
    if match := EVENT_COMPARISON.fullmatch(predicate):
        comparison, named_event = match.groups()
        return (event.casefold() == named_event.casefold()) == (comparison == "==")
    if match := EVENT_LIST.fullmatch(predicate):
        return event.casefold() in {name.casefold() for name in json.loads(match.group(1))}
    # An unknown predicate could be satisfied by an untrusted actor.
    return True


def _checks_out_pr_head(
    doc: dict, job: dict, root: Path, head_inputs: frozenset[str] = frozenset(),
    ancestors: frozenset[Path] = frozenset(),
) -> bool:
    def uses_head(value) -> bool:
        value = EXPRESSION_PROPERTY.sub(r".\1", str(value))
        return bool(PR_HEAD_REFERENCE.search(value) or any(
            (dot or indexed).casefold() in head_inputs for dot, indexed in ACTION_INPUT_REFERENCE.findall(value)
        ))

    if path := _local_callee(job, root, ancestors):
        reusable = _load(path)
        forwarded = frozenset(name.casefold() for name, value in (job.get("with") or {}).items() if uses_head(value))
        return any(
            _checks_out_pr_head(reusable, child, root, forwarded, ancestors | {path})
            for child in (reusable.get("jobs") or {}).values() if isinstance(child, dict)
        )
    for step in job.get("steps") or []:
        inputs = step.get("with") or {}
        env = {**_job_env(doc, job), **(step.get("env") or {})}
        command_text = PRINTED_HEREDOC.sub("", str(step.get("run", "")))
        if GH_CHECKOUT_COMMAND.search(command_text):
            return True
        if str(step.get("uses", "")).casefold().startswith("actions/checkout@"):
            for key in ("ref", "repository"):
                value = str(inputs.get(key, ""))
                if uses_head(value) or any(
                    uses_head(env.get(dot or indexed, "")) for dot, indexed in ACTION_ENV_REFERENCE.findall(value)
                ):
                    return True
        for command in GIT_CHECKOUT_COMMAND.findall(command_text):
            if uses_head(command) or any(
                uses_head(env.get(braced or plain, "")) for braced, plain in SHELL_VARIABLE.findall(command)
            ):
                return True
    return False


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
        privileged, inherits = _privilege(doc, job, root)
        if inherits:
            found.append(f"{label}:{name}: `secrets: inherit` on {sorted(events)}")
        if events & TARGET_EVENTS and _checks_out_pr_head(doc, job, root):
            found.append(f"{label}:{name}: pull_request_target checks out the PR head")
        if not privileged:
            continue
        admitters = _admitters(jobs, name)
        unguarded = [
            event for event in sorted(events & COMMENT_EVENTS)
            if all(_may_admit_untrusted_actor(
                _condition(a),
                event,
                _comment_author(doc, event),
            ) for a in admitters)
        ]
        if unguarded:
            found.append(f"{label}:{name}: privileged on {unguarded} without an author/actor allowlist")
        if events & RUN_EVENTS and not _workflow_run_admitted(doc, jobs, name, root):
            found.append(f"{label}:{name}: privileged on workflow_run without a same-repository head check")
    return found


def _load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _workflow_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.iterdir() if path.is_file() and path.suffix in {".yml", ".yaml"})


REPO_WORKFLOWS = _workflow_files(WORKFLOWS)


@pytest.mark.parametrize("path", REPO_WORKFLOWS, ids=lambda p: p.name)
def test_repo_workflows_admit_privileged_jobs(path: Path) -> None:
    assert violations(_load(path), ROOT, path.name) == []


def test_policy_covers_the_known_privileged_workflows() -> None:
    """Guard against the classifier silently matching nothing."""
    covered = {
        p.name
        for p in REPO_WORKFLOWS
        if _triggers(_load(p)) & UNTRUSTED_EVENTS
        and any(_privilege(_load(p), j)[0] for j in (_load(p).get("jobs") or {}).values() if isinstance(j, dict))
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


def test_unused_review_worker_guard_does_not_admit_automation(tmp_path: Path) -> None:
    scripts = Path("scripts/ci")
    (tmp_path / scripts).mkdir(parents=True)
    for name in (
        "codex_automation_worker.py", "codex_automation_request.py", "codex_automation_hosted.py", "codex_review_worker.py",
        "codex_automation_context.py",
    ):
        (tmp_path / scripts / name).write_bytes((ROOT / scripts / name).read_bytes())
    workflow = _load(WORKFLOWS / "codex-automation-worker.yml")
    assert violations(workflow, tmp_path) == []
    admission = tmp_path / scripts / "codex_automation_request.py"
    source = admission.read_text(encoding="utf-8")
    guard = '        or not _id_matches(_mapping(run.get("head_repository")).get("id"), repo_id)\n'
    assert guard in source
    admission.write_text(source.replace(guard, "", 1), encoding="utf-8")
    assert any("same-repository head check" in found for found in violations(workflow, tmp_path))


@pytest.mark.parametrize("mutation", ["unreachable", "late", "early-return"])
def test_python_admission_precedes_privilege(mutation: str, tmp_path: Path) -> None:
    scripts = Path("scripts/ci")
    (tmp_path / scripts).mkdir(parents=True)
    for name in ("codex_automation_worker.py", "codex_automation_request.py", "codex_automation_hosted.py",
                 "codex_automation_context.py"):
        (tmp_path / scripts / name).write_bytes((ROOT / scripts / name).read_bytes())
    workflow = _load(WORKFLOWS / "codex-automation-worker.yml")
    assert violations(workflow, tmp_path) == []
    worker = tmp_path / scripts / "codex_automation_worker.py"
    source = worker.read_text(encoding="utf-8")
    call = "    target = requests_.admit(github, event, allowed_bases=tuple(config[\"allowed_bases\"]),\n"
    assert call in source
    changes = {
        "unreachable": f"    if False:\n    {call}",
        "late": f'    github.json("/example", method="POST")\n{call}',
        "early-return": f'    if event.get("cached"):\n        return {{}}\n{call}',
    }
    changed = changes[mutation]
    worker.write_text(source.replace(call, changed, 1), encoding="utf-8")
    assert any("same-repository head check" in found for found in violations(workflow, tmp_path))


@pytest.mark.parametrize("variant", ["disabled", "late", "ignores-rejection", "early-success", "failed-step"])
def test_workflow_run_rejection_must_gate_privileged_work(variant: str, tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_FORK_WORKFLOW_RUN)
    gate = workflow["jobs"]["gate"]
    gate["outputs"] = {"skip": "${{ steps.g.outputs.skip }}"}
    guard = gate["steps"][0]
    guard["env"] = {
        "WR_HEAD_REPO_ID": "${{ github.event.workflow_run.head_repository.id }}",
        "REPO_ID": "${{ github.event.repository.id }}",
    }
    guard["run"] = (
        'if [[ -z "$WR_HEAD_REPO_ID" || "$WR_HEAD_REPO_ID" != "$REPO_ID" ]]; then\n'
        '  echo "skip=true" >> "$GITHUB_OUTPUT"\n'
        '  exit 0\n'
        'fi\n'
        'echo "skip=false" >> "$GITHUB_OUTPUT"\n'
    )
    fix = workflow["jobs"]["fix"]
    fix["if"] = "needs.gate.outputs.skip != 'true'"
    assert violations(workflow, tmp_path) == []
    if variant == "disabled":
        guard["if"] = False
    elif variant == "late":
        gate["steps"].insert(0, {"run": "echo go", "env": {"KEY": "${{ secrets.ANTHROPIC_API_KEY }}"}})
    elif variant == "early-success":
        guard["run"] = "exit 0\n" + guard["run"]
    elif variant == "failed-step":
        gate["steps"].insert(0, {"run": "exit 1"})
        consumer = {
            "run": "echo go",
            "if": "always() && steps.g.outputs.skip == 'false'",
            "env": {"KEY": "${{ secrets.ANTHROPIC_API_KEY }}"},
        }
        gate["steps"].append(consumer)
        assert violations(workflow, tmp_path) == []
        consumer["if"] = "always() && steps.g.outputs.skip != 'true'"
    else:
        fix["if"] = "needs.gate.outputs.skip != ''"
    assert any("same-repository head check" in found for found in violations(workflow, tmp_path))


@pytest.mark.parametrize("secret_reference", ["secrets['ANTHROPIC_API_KEY']", "secrets[vars.MODEL_SECRET_NAME]"])
def test_indexed_secret_requires_admission(secret_reference: str, tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT.replace("secrets.ANTHROPIC_API_KEY", secret_reference))
    assert any("author/actor allowlist" in violation for violation in violations(workflow, tmp_path))


@pytest.mark.parametrize("secret_reference", ["secrets.GITHUB_TOKEN", "secrets['github_token']"])
def test_builtin_token_alone_does_not_make_a_job_privileged(secret_reference: str, tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT.replace("secrets.ANTHROPIC_API_KEY", secret_reference))
    assert violations(workflow, tmp_path) == []


def test_workflow_environment_secret_requires_admission(tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT)
    workflow["env"] = workflow["jobs"]["agent"]["steps"][0].pop("env")
    assert any("author/actor allowlist" in found for found in violations(workflow, tmp_path))
    workflow["env"]["KEY"] = "${{ secrets.GITHUB_TOKEN }}"
    assert violations(workflow, tmp_path) == []


def test_whole_secret_context_requires_admission(tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT)
    step = workflow["jobs"]["agent"]["steps"][0]
    step["env"]["KEY"] = "${{ toJSON(secrets) }}"
    assert any("author/actor allowlist" in found for found in violations(workflow, tmp_path))
    step["env"]["KEY"] = "${{ 'toJSON(secrets)' }}"
    assert violations(workflow, tmp_path) == []


def test_discussion_comments_require_admission(tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT.replace("on: issue_comment", "on: discussion_comment"))
    assert any("author/actor allowlist" in found for found in violations(workflow, tmp_path))
    admitted = yaml.safe_load(ADMITTED_ON_COMMENT.replace("on: issue_comment", "on: discussion_comment"))
    assert violations(admitted, tmp_path) == []


def test_comment_calls_detect_write_access_and_inherited_secrets(tmp_path: Path) -> None:
    caller = yaml.safe_load("""
on: issue_comment
jobs:
  run:
    uses: $/.github/workflows/outer.yml
    permissions:
      contents: write
""")
    directory = tmp_path / ".github" / "workflows"
    directory.mkdir(parents=True)
    outer = directory / "outer.yml"
    outer.write_text("""
on: workflow_call
jobs:
  relay:
    uses: ./.github/workflows/publisher.yml
""", encoding="utf-8")
    (directory / "publisher.yml").write_text("""
on: workflow_call
jobs:
  publish:
    runs-on: ubuntu-latest
    steps:
      - run: echo publish
""", encoding="utf-8")
    assert any("author/actor allowlist" in found for found in violations(caller, tmp_path))
    relay = _load(outer)
    relay["jobs"]["relay"]["permissions"] = {"contents": "read"}
    outer.write_text(yaml.safe_dump(relay), encoding="utf-8")
    assert violations(caller, tmp_path) == []
    job = caller["jobs"]["run"]
    job["if"] = "github.actor_id == '41898282'"
    job["secrets"] = {"APPROVAL": "${{ secrets.ANTHROPIC_API_KEY }}"}
    relay["jobs"]["relay"]["secrets"] = {"APPROVAL": "${{ secrets.APPROVAL }}"}
    outer.write_text(yaml.safe_dump(relay), encoding="utf-8")
    assert violations(caller, tmp_path) == []
    relay["jobs"]["relay"]["secrets"] = "inherit"
    outer.write_text(yaml.safe_dump(relay), encoding="utf-8")
    assert any("secrets: inherit" in found for found in violations(caller, tmp_path))


def test_yaml_workflows_are_checked_for_admission(tmp_path: Path) -> None:
    path = tmp_path / "secret-on-comment.yaml"
    path.write_text(SECRET_ON_COMMENT, encoding="utf-8")
    assert _workflow_files(tmp_path) == [path]
    assert any("author/actor allowlist" in violation for violation in violations(_load(path), tmp_path))


@pytest.mark.parametrize("inputs", [
    {"repository": "${{ github.event.pull_request.head.repo.full_name }}", "ref": "${{ github.head_ref }}"},
    {"repository": "${{ github.event.pull_request.head.repo.full_name }}"},
    {"ref": "${{ github.head_ref }}"},
    {"ref": "${{ github.event.pull_request['head']['sha'] }}"},
    {"ref": "refs/pull/${{ github.event.pull_request.number }}/merge"},
])
def test_pull_request_target_refuses_alternate_head_checkouts(inputs: dict, tmp_path: Path) -> None:
    workflow = yaml.safe_load(PRT_HEAD_CHECKOUT)
    workflow["jobs"]["build"]["steps"][0]["with"] = inputs
    assert any("checks out the PR head" in violation for violation in violations(workflow, tmp_path))


def test_pull_request_head_metadata_is_allowed_without_checkout(tmp_path: Path) -> None:
    workflow = yaml.safe_load(PRT_HEAD_CHECKOUT)
    workflow["jobs"]["build"]["steps"] = [{
        "run": 'printf "%s\\n" "$HEAD_SHA"',
        "env": {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"},
    }]
    assert violations(workflow, tmp_path) == []
    workflow["jobs"]["build"]["steps"] = [{"run": 'git checkout "${{ github.event.pull_request.head.sha }}"'}]
    assert any("checks out the PR head" in violation for violation in violations(workflow, tmp_path))
    workflow["jobs"]["build"]["steps"] = [{
        "run": 'git checkout "${HEAD_SHA}"',
        "env": {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"},
    }]
    assert any("checks out the PR head" in violation for violation in violations(workflow, tmp_path))
    workflow["jobs"]["build"]["steps"] = [{
        "uses": "actions/checkout@0000000000000000000000000000000000000000",
        "with": {"ref": "${{ env.HEAD_SHA }}"},
        "env": {"HEAD_SHA": "${{ github.event.pull_request.head.sha }}"},
    }]
    assert any("checks out the PR head" in violation for violation in violations(workflow, tmp_path))


def test_pull_request_target_refuses_github_cli_checkout(tmp_path: Path) -> None:
    workflow = yaml.safe_load(PRT_HEAD_CHECKOUT)
    command = 'gh pr checkout "${{ github.event.pull_request.number }}"'
    workflow["jobs"]["build"]["steps"] = [{"run": command}]
    assert any("checks out the PR head" in found for found in violations(workflow, tmp_path))
    workflow["jobs"]["build"]["steps"][0]["run"] = f"cat <<'USAGE'\n{command}\nUSAGE\n"
    assert violations(workflow, tmp_path) == []


@pytest.mark.parametrize("prefix", [".", "$"])
@pytest.mark.parametrize("checkout_ref", [
    "refs/heads/main",
    "${{ github.event.pull_request.head.sha }}",
    "${{ inputs['revision'] }}",
])
def test_pull_request_target_checks_local_reusables_transitively(prefix: str, checkout_ref: str, tmp_path: Path) -> None:
    workflow = yaml.safe_load("""
on: pull_request_target
jobs:
  inspect:
    uses: ./.github/workflows/outer.yaml
    with:
      requested: ${{ github.event.pull_request.head.sha }}
    secrets:
      APPROVAL: ${{ secrets.ANTHROPIC_API_KEY }}
""")
    workflow["jobs"]["inspect"]["uses"] = f"{prefix}/.github/workflows/outer.yaml"
    directory = tmp_path / ".github" / "workflows"
    directory.mkdir(parents=True)
    (directory / "outer.yaml").write_text("""
on:
  workflow_call:
    inputs:
      requested:
        type: string
    secrets:
      APPROVAL: {}
jobs:
  forward:
    uses: ./.github/workflows/inner.yml
    with:
      revision: ${{ inputs.requested }}
    secrets:
      APPROVAL: ${{ secrets.APPROVAL }}
""", encoding="utf-8")
    inner = yaml.safe_load("""
on:
  workflow_call:
    inputs:
      revision:
        type: string
    secrets:
      APPROVAL: {}
jobs:
  checkout:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@0000000000000000000000000000000000000000
""")
    inner["jobs"]["checkout"]["steps"][0]["with"] = {"ref": checkout_ref}
    (directory / "inner.yml").write_text(yaml.safe_dump(inner), encoding="utf-8")
    found = violations(workflow, tmp_path)
    assert found == ([] if checkout_ref == "refs/heads/main" else [
        "<fixture>:inspect: pull_request_target checks out the PR head",
    ])


def test_author_allowlist_is_required_on_each_branch(tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT)
    job = workflow["jobs"]["agent"]
    job["if"] = "github.actor_id == '41898282'"
    assert violations(workflow, tmp_path) == []
    job["if"] = f"github.event_name == 'issue_comment' || {job['if']}"
    assert any("author/actor allowlist" in violation for violation in violations(workflow, tmp_path))


@pytest.mark.parametrize("selector", [
    "github.event_name == 'ISSUE_COMMENT'",
    "contains(fromJSON('[\"ISSUE_COMMENT\"]'), github.event_name)",
])
def test_event_selectors_follow_actions_case_rules(selector: str, tmp_path: Path) -> None:
    workflow = yaml.safe_load(SECRET_ON_COMMENT)
    workflow["jobs"]["agent"]["if"] = selector
    assert any("author/actor allowlist" in found for found in violations(workflow, tmp_path))


def test_negated_association_allowlist_is_refused(tmp_path: Path) -> None:
    workflow = yaml.safe_load(ADMITTED_ON_COMMENT)
    preflight = workflow["jobs"]["preflight"]
    preflight["if"] = f"!({preflight['if']})"
    assert any("author/actor allowlist" in violation for violation in violations(workflow, tmp_path))


@pytest.mark.parametrize(("event", "author"), [
    ("issue_comment", "comment"),
    ("pull_request_review", "review"),
    ("pull_request_review_comment", "comment"),
    ("issues", "issue"),
])
def test_association_must_belong_to_the_triggering_author(event: str, author: str, tmp_path: Path) -> None:
    workflow = yaml.safe_load(ADMITTED_ON_COMMENT)
    workflow[True] = {event: {"types": ["opened"]}} if event == "issues" else event
    preflight = workflow["jobs"]["preflight"]
    valid = preflight["if"].replace(".comment.", f".{author}.")
    preflight["if"] = valid
    assert violations(workflow, tmp_path) == []
    for unrelated in {"review", "issue", "comment"} - {author}:
        preflight["if"] = valid.replace(f".{author}.", f".{unrelated}.")
        assert any("author/actor allowlist" in violation for violation in violations(workflow, tmp_path))
    if event == "issues":
        workflow[True][event]["types"].append("edited")
        preflight["if"] = valid
        assert any("author/actor allowlist" in violation for violation in violations(workflow, tmp_path))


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
