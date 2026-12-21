#!/usr/bin/env python3
"""Warn-only complexity advisory for pull requests.

Measures cyclomatic complexity (Lizard CCN) of every function in the files a
pull request adds or modifies, on the head version and on the merge-base
version, and reports functions the change made worse:

* a NEW function whose CCN is >= the threshold,
* a function whose CCN INCREASED and is now >= the threshold,
* any function that crossed into the >= 25 or >= 50 band.

This tool never fails a job. Every error path prints a ``::warning::`` and the
process exits 0. Source under test is only parsed, never executed, and every
value taken from the repository (paths, function names) is escaped before it
reaches a workflow command or Markdown.

Run by ``.github/workflows/complexity-advisory-reusable.yml``; usable locally::

    python3 scripts/ci/complexity_advisory.py --base-ref=origin/main --head=HEAD
"""
from __future__ import annotations

import argparse
import fnmatch
import html
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass

DEFAULT_EXTENSIONS = "py,ts,tsx,js,jsx"
DEFAULT_THRESHOLD = 10
TAIL_BAND = 25
EXTREME_BAND = 50
MAX_FILES = 300
MAX_FILE_BYTES = 512 * 1024
MAX_TABLE_ROWS = 100
# GitHub renders at most ten warning annotations per step.
DEFAULT_MAX_ANNOTATIONS = 10
HARD_MAX_ANNOTATIONS = 10
GIT_TIMEOUT = 60
SKIP_MODES = {"120000", "160000"}  # symlinks and submodules carry no source

# Lizard reads ">=" as one comparison token, so a TypeScript annotation whose
# generic closes straight onto an assignment (``x:Record<K,V>={...}``) never
# closes, and the rest of the file is counted as one function. Inserting a
# space before "=" fixes the parse without moving any line.
_TS_GENERIC_BODY = r"[^<>;=(){}\n]*"
_TS_GENERIC_ASSIGN = re.compile(
    rf"(:\s*[\w.$]+<{_TS_GENERIC_BODY}(?:<{_TS_GENERIC_BODY}>{_TS_GENERIC_BODY})*>)=(?!=)"
)
_REF_PATTERN = re.compile(r"^[A-Za-z0-9._/][A-Za-z0-9._/@^~-]*$")


class AdvisoryError(Exception):
    """A recoverable problem reported as a warning; never a job failure."""


@dataclass(frozen=True)
class Fn:
    name: str
    long_name: str
    ccn: int
    nloc: int
    line: int


@dataclass(frozen=True)
class Change:
    path: str
    base_path: str
    base_blob: str | None  # None = file is new
    head_blob: str


@dataclass(frozen=True)
class Finding:
    path: str
    name: str
    line: int
    before: int | None  # None = new function
    after: int
    reasons: tuple[str, ...]


# ── source preparation ────────────────────────────────────────────────────────

def normalize_typescript(source: str) -> str:
    """Space out ``Name<...>=`` annotations so Lizard closes the generic."""
    return _TS_GENERIC_ASSIGN.sub(r"\1 =", source)


def prepare_source(path: str, source: str) -> str:
    return normalize_typescript(source) if path.endswith((".ts", ".tsx")) else source


def measure(path: str, source: str) -> list[Fn]:
    """Measure every function in ``source``; ``path`` selects the language."""
    if not source.strip():
        return []
    import lizard  # lazy: the pure helpers stay importable without it

    # Lizard picks the language from the file name; a synthetic name keeps odd
    # characters in a repository path (newlines, brackets) from defeating it.
    name = "source" + path[path.rfind("."):].lower()
    result = lizard.analyze_file.analyze_source_code(name, prepare_source(path, source))
    return [
        Fn(f.name, f.long_name, int(f.cyclomatic_complexity), int(f.nloc), int(f.start_line))
        for f in result.function_list
    ]


# ── input parsing ─────────────────────────────────────────────────────────────

def parse_extensions(text: str) -> tuple[str, ...]:
    items = (part.strip().lstrip(".").lower() for part in re.split(r"[,\s]+", text or ""))
    return tuple(f".{item}" for item in items if item)


def parse_globs(text: str) -> list[str]:
    parts = (part.strip() for part in re.split(r"[\n,]", text or ""))
    return [part.replace("**", "*") for part in parts if part]


def is_selected(path: str, extensions: tuple[str, ...], ignore: list[str]) -> bool:
    if not path.lower().endswith(extensions):
        return False
    return not any(fnmatch.fnmatchcase(path, pattern) for pattern in ignore)


def parse_threshold(text: str) -> tuple[int, str | None]:
    try:
        value = int(float(str(text).strip()))
    except (ValueError, OverflowError):
        return DEFAULT_THRESHOLD, f"ccn_threshold '{text}' is not a number; using {DEFAULT_THRESHOLD}"
    if value < 1:
        return DEFAULT_THRESHOLD, f"ccn_threshold {value} is below 1; using {DEFAULT_THRESHOLD}"
    return value, None


def clamp_annotations(value: int) -> int:
    return max(0, min(value, HARD_MAX_ANNOTATIONS))


# ── git ───────────────────────────────────────────────────────────────────────

def git(*args: str) -> bytes:
    try:
        proc = subprocess.run(
            ["git", *args], capture_output=True, timeout=GIT_TIMEOUT, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdvisoryError(f"git {args[0]} did not run: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[:1]
        raise AdvisoryError(f"git {args[0]} failed: {detail[0] if detail else proc.returncode}")
    return proc.stdout


def check_ref(ref: str) -> str:
    if not _REF_PATTERN.fullmatch(ref or ""):
        raise AdvisoryError("a git ref argument is empty or has an unsupported form")
    return ref


def merge_base(candidates: list[str], head: str) -> str:
    """First candidate base that shares history with ``head``."""
    for candidate in candidates:
        if not candidate:
            continue
        try:
            out = git("merge-base", check_ref(candidate), check_ref(head))
        except AdvisoryError:
            continue
        sha = out.decode().strip()
        if sha:
            return sha
    raise AdvisoryError("no merge base with the base branch (shallow clone? use fetch-depth: 0)")


def parse_raw_diff(data: bytes) -> list[Change]:
    """Parse ``git diff --raw -z -M`` output into added/modified/renamed files."""
    tokens = data.decode("utf-8", "replace").split("\0")
    changes: list[Change] = []
    index = 0
    while index < len(tokens) and tokens[index].startswith(":"):
        meta = tokens[index][1:].split(" ")
        status = meta[4][:1]
        width = 2 if status in "RC" else 1
        paths = tokens[index + 1 : index + 1 + width]
        index += 1 + width
        change = _to_change(meta, status, paths)
        if change:
            changes.append(change)
    return changes


def _to_change(meta: list[str], status: str, paths: list[str]) -> Change | None:
    old_mode, new_mode, old_sha, new_sha = meta[0], meta[1], meta[2], meta[3]
    if status not in "AMR" or new_mode in SKIP_MODES or len(paths) < 1:
        return None
    new_file = status == "A" or old_mode == "000000"
    return Change(
        path=paths[-1],
        base_path=paths[0],
        base_blob=None if new_file or old_mode in SKIP_MODES else old_sha,
        head_blob=new_sha,
    )


def changed_files(base: str, head: str) -> list[Change]:
    raw = git("diff", "--raw", "-z", "-M", "--no-abbrev", "--no-ext-diff", "--no-textconv",
              "--diff-filter=AMR", check_ref(base), check_ref(head))
    return parse_raw_diff(raw)


def read_blob(sha: str | None) -> str:
    if not sha:
        return ""
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise AdvisoryError("unexpected object id in diff output")
    size = int(git("cat-file", "-s", sha).decode().strip() or 0)
    if size > MAX_FILE_BYTES:
        raise AdvisoryError(f"file is {size} bytes (limit {MAX_FILE_BYTES})")
    return git("cat-file", "blob", sha).decode("utf-8", "replace")


# ── comparison ────────────────────────────────────────────────────────────────

def band(ccn: int) -> int:
    if ccn >= EXTREME_BAND:
        return EXTREME_BAND
    return TAIL_BAND if ccn >= TAIL_BAND else 0


def _group(functions: list[Fn], key: str) -> dict[str, list[Fn]]:
    groups: dict[str, list[Fn]] = defaultdict(list)
    for fn in functions:
        groups[getattr(fn, key)].append(fn)
    for members in groups.values():
        members.sort(key=lambda f: (-f.ccn, f.line))
    return groups


def _renamed_signature(head_group: list[Fn], base_short: dict[str, list[Fn]],
                       head_short: dict[str, list[Fn]], head_long: set[str]) -> list[Fn]:
    """Baseline for a function whose parameter list changed.

    Only when the short name is unique on both sides and the old signature is
    gone from the head, so overloads are never guessed at."""
    name = head_group[0].name
    candidates = base_short.get(name, [])
    unique_head = len(head_short.get(name, [])) == 1
    if unique_head and len(candidates) == 1 and candidates[0].long_name not in head_long:
        return candidates
    return []


def _prior(baseline: list[Fn], rank: int) -> Fn | None:
    """Pair duplicates by rank; extras compare to the worst existing twin.

    Same-named duplicates cannot be told apart, so an extra copy is never
    called new while a twin already exists (conservative: fewer warnings)."""
    if not baseline:
        return None
    return baseline[rank] if rank < len(baseline) else baseline[0]


def judge(path: str, fn: Fn, before: Fn | None, threshold: int) -> Finding | None:
    reasons: list[str] = []
    old = before.ccn if before else None
    if fn.ccn >= threshold and (old is None or fn.ccn > old):
        reasons.append(f"new at CCN >= {threshold}" if old is None else f"increased from {old}")
    crossed = band(fn.ccn) > band(old or 0)
    if crossed:
        reasons.append(f"crossed into CCN >= {band(fn.ccn)}")
    if not reasons:
        return None
    return Finding(path, fn.long_name, fn.line, old, fn.ccn, tuple(reasons))


def compare_functions(path: str, head: list[Fn], base: list[Fn], threshold: int) -> list[Finding]:
    base_long = _group(base, "long_name")
    base_short = _group(base, "name")
    head_groups = _group(head, "long_name")
    head_short = _group(head, "name")
    head_long = set(head_groups)
    findings: list[Finding] = []
    for long_name, group in head_groups.items():
        baseline = base_long.get(long_name) or _renamed_signature(group, base_short, head_short, head_long)
        for rank, fn in enumerate(group):
            found = judge(path, fn, _prior(baseline, rank), threshold)
            if found:
                findings.append(found)
    return findings


def sort_findings(findings: list[Finding]) -> list[Finding]:
    return sorted(findings, key=lambda f: (-f.after, -(f.after - (f.before or 0)), f.path, f.line))


# ── reporting ─────────────────────────────────────────────────────────────────

def escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def md_cell(text: str) -> str:
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    escaped = html.escape(clean, quote=True)
    return re.sub(r"([\\|`*_\[\]~!])", r"\\\1", escaped)


def annotation(finding: Finding, threshold: int) -> str:
    message = (f"complexity-advisory: {finding.name} has CCN {finding.after}: "
               f"{'; '.join(finding.reasons)}. Advisory only, threshold {threshold}.")
    return (f"::warning file={escape_property(finding.path)},line={finding.line}"
            f"::{escape_data(message)}")


def emit_annotations(findings: list[Finding], threshold: int, cap: int) -> list[str]:
    lines = [annotation(f, threshold) for f in findings[:cap]]
    if len(findings) > cap:
        lines.append(f"::notice::complexity-advisory: {len(findings) - cap} more finding(s) "
                     "are listed in the job summary only.")
    return lines


def render_table(findings: list[Finding]) -> list[str]:
    rows = ["| Function | File | Line | CCN | Was | Why |", "|---|---|---:|---:|---:|---|"]
    for f in findings[:MAX_TABLE_ROWS]:
        was = "new" if f.before is None else str(f.before)
        rows.append(f"| {md_cell(f.name)} | {md_cell(f.path)} | {f.line} | {f.after} | {was} "
                    f"| {md_cell('; '.join(f.reasons))} |")
    if len(findings) > MAX_TABLE_ROWS:
        rows.append(f"\n{len(findings) - MAX_TABLE_ROWS} more finding(s) not shown.")
    return rows


def render_summary(findings: list[Finding], stats: dict, notes: list[str], threshold: int) -> str:
    out = ["## Complexity advisory (warn-only)", ""]
    out.append(f"Measured {stats['measured']} changed file(s) with Lizard CCN on the head and "
               f"merge-base versions; threshold CCN >= {threshold}. This check never fails.")
    out.append("")
    if findings:
        out += render_table(findings)
    elif stats["measured"]:
        out.append("No new or worsened complex functions in the changed files.")
    out += [""] + [f"- {md_cell(note)}" for note in notes]
    return "\n".join(out) + "\n"


def write_summary(text: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        sys.stdout.write(text)
        return
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(text)


def write_outputs(activation: str, count: int) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(f"activation={activation}\nfindings={count}\n")


# ── orchestration ─────────────────────────────────────────────────────────────

def measure_change(change: Change) -> tuple[list[Fn], list[Fn]] | str:
    """Head and base functions for one file, or a note on why it was skipped."""
    try:
        head = measure(change.path, read_blob(change.head_blob))
        base = measure(change.base_path, read_blob(change.base_blob))
    except AdvisoryError as exc:
        return f"skipped {change.path}: {exc}"
    except Exception as exc:  # noqa: BLE001 - one unparsable file must not hide the rest
        return f"skipped {change.path}: {type(exc).__name__} while measuring"
    return head, base


def analyse(changes: list[Change], threshold: int, deadline: float) -> tuple[list[Finding], dict, list[str]]:
    findings: list[Finding] = []
    notes: list[str] = []
    stats = {"measured": 0}
    for change in changes[:MAX_FILES]:
        if time.monotonic() > deadline:
            notes.append("time budget reached; remaining files were not measured")
            break
        result = measure_change(change)
        if isinstance(result, str):
            notes.append(result)
            continue
        stats["measured"] += 1
        findings += compare_functions(change.path, result[0], result[1], threshold)
    if len(changes) > MAX_FILES:
        notes.append(f"{len(changes) - MAX_FILES} changed file(s) beyond the first {MAX_FILES} were not measured")
    return sort_findings(findings), stats, notes


def _whole_number(text: str) -> int:
    """Accept `2` and `2.5` alike: workflow `number` inputs may arrive as floats."""
    return int(float(text))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-ref", default="", help="base branch ref, e.g. origin/main")
    parser.add_argument("--base-sha", default="", help="fallback base commit (PR base sha)")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--extensions", default=DEFAULT_EXTENSIONS)
    parser.add_argument("--paths-ignore", default="")
    parser.add_argument("--ccn-threshold", default=str(DEFAULT_THRESHOLD))
    parser.add_argument("--max-annotations", type=_whole_number, default=DEFAULT_MAX_ANNOTATIONS)
    parser.add_argument("--time-budget", type=float, default=300.0)
    return parser


def run(args: argparse.Namespace) -> int:
    threshold, problem = parse_threshold(args.ccn_threshold)
    notes = [problem] if problem else []
    try:
        import lizard  # noqa: F401
    except ImportError:
        raise AdvisoryError("lizard is not installed; nothing was measured") from None
    base = merge_base([args.base_ref, args.base_sha], args.head)
    extensions = parse_extensions(args.extensions) or parse_extensions(DEFAULT_EXTENSIONS)
    ignore = parse_globs(args.paths_ignore)
    selected = [c for c in changed_files(base, args.head) if is_selected(c.path, extensions, ignore)]
    deadline = time.monotonic() + args.time_budget
    findings, stats, more = analyse(selected, threshold, deadline)
    for line in emit_annotations(findings, threshold, clamp_annotations(args.max_annotations)):
        print(line)
    write_summary(render_summary(findings, stats, notes + more, threshold))
    write_outputs("active", len(findings))
    return 0


def fail_soft(message: str) -> int:
    """Report a tool error as a warning and an inert run; never a failure."""
    print(f"::warning::complexity-advisory INERT: {escape_data(message)}")
    write_summary(f"## Complexity advisory (warn-only)\n\nINERT: {md_cell(message)}\n")
    write_outputs("inert", 0)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit:
        return fail_soft("invalid arguments")
    try:
        return run(args)
    except AdvisoryError as exc:
        return fail_soft(str(exc))
    except Exception as exc:  # noqa: BLE001 - advisory: an unexpected bug must still exit 0
        return fail_soft(f"unexpected {type(exc).__name__}")


if __name__ == "__main__":
    sys.exit(main())
