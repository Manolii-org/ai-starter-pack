#!/usr/bin/env python3
"""SKILL.md quality pre-gate.

Static heuristic linter — checks SKILL.md files for activation signals before
expensive evals run. Ported from Tessl skill-optimizer methodology
(progressive-disclosure validation, orphan reference detection, routing-clarity
checks). No LLM call, no network.

Usage:
    python3 scripts/skill-lint.py                      # lint discovered skills and commands
    python3 scripts/skill-lint.py <path>               # lint one skill or command file
    python3 scripts/skill-lint.py --root <repo>        # lint a consumer repository checkout
    python3 scripts/skill-lint.py --staged             # lint files staged in git
    python3 scripts/skill-lint.py --json               # machine-readable output

Exit codes:
    0 = all skills pass
    1 = at least one warning (non-blocking)
    2 = at least one error (blocks pre-commit)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_GLOB = ".claude/skills/*/SKILL.md"
PLUGIN_SKILLS_GLOB = "skills/*/SKILL.md"
COMMANDS_GLOB = ".claude/commands/*.md"
PLUGIN_COMMANDS_GLOB = "commands/*.md"

WORD_WARN = 500
WORD_HIGH = 800
WORD_ERROR = 1500  # Hard error only at extreme bloat; 500-1500 are warnings.
COMMAND_LINE_WARN = 500
# Current pack description distribution (2026-12-11): p50=158, p90=232,
# p95=270 chars; 400 preserves normal routing detail while catching outliers.
DESCRIPTION_WARN = 400

# Frontmatter keys whose value must be a YAML list of tool names, not a
# comma-separated scalar string. A naive `split(",")` on the scalar form yields
# items with leading spaces ("Edit", " Write"), so the canonical, unambiguous
# form is a YAML block list (one "- Tool" per line) or a flow list ([A, B]).
# This closes the bug class where `disallowed-tools: Edit, Write, NotebookEdit`
# shipped as a scalar string (PR #1677, hand-fixed in #1692).
_TOOL_LIST_KEYS = ("tools", "allowed-tools", "disallowed-tools")

# Bare-link anti-patterns: progressive disclosure requires "when X" / "if Y"
# next to a link, not "for more details" / "see X".
BARE_LINK_PATTERNS = [
    re.compile(r"for more (details?|info(?:rmation)?|context)", re.IGNORECASE),
    re.compile(r"see (?:the )?(?:above|below|relevant)", re.IGNORECASE),
    re.compile(r"\bsee \[[^\]]+\]\([^)]+\)\s*\.", re.IGNORECASE),  # "See [X](y)." with no condition
]



def _skill_glob(root: Path) -> str:
    if (root / ".claude" / "skills").is_dir():
        return SKILLS_GLOB
    return PLUGIN_SKILLS_GLOB


def _command_glob(root: Path) -> str:
    if (root / ".claude" / "commands").is_dir():
        return COMMANDS_GLOB
    return PLUGIN_COMMANDS_GLOB


def _is_command_path(path: Path, root: Path | None = None) -> bool:
    root = root or REPO_ROOT
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = path.as_posix()
    return (
        (rel.startswith((".claude/commands/", "commands/")) or "/commands/" in rel)
        and rel.endswith(".md")
        and not rel.endswith("SKILL.md")
    )


@dataclass
class Finding:
    path: str
    severity: str  # "error" | "warning" | "info"
    rule: str
    message: str


@dataclass
class SkillReport:
    path: str
    score: int = 0
    max_score: int = 0
    findings: list[Finding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not any(f.severity == "error" for f in self.findings)


def parse_frontmatter(text: str) -> tuple[dict | None, str]:
    """Return (frontmatter dict, body). frontmatter is None if missing/malformed.

    This intentionally small parser is not a YAML implementation, but it must
    understand the scalar forms this repository actually uses. In particular,
    routing descriptions are often YAML folded/literal blocks; treating those
    as `>` or `|` would bypass the length and routing-signal rules.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return None, text
    fm_lines = lines[1:end]
    body = "\n".join(lines[end + 1:])
    fm: dict = {}

    def folded(parts: list[str]) -> str:
        out: list[str] = []
        paragraph: list[str] = []
        for part in parts:
            stripped = part.strip()
            if stripped:
                paragraph.append(stripped)
            else:
                if paragraph:
                    out.append(" ".join(paragraph))
                    paragraph = []
                out.append("")
        if paragraph:
            out.append(" ".join(paragraph))
        return "\n".join(out).strip()

    idx = 0
    while idx < len(fm_lines):
        line = fm_lines[idx]
        if not line.strip() or line.lstrip().startswith("#") or line[:1] in (" ", "\t", "-") or ":" not in line:
            idx += 1
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if val in {">", ">-", ">+", "|", "|-", "|+"}:
            parts: list[str] = []
            idx += 1
            while idx < len(fm_lines) and (not fm_lines[idx].strip() or fm_lines[idx][:1] in (" ", "\t")):
                parts.append(fm_lines[idx])
                idx += 1
            fm[key] = folded(parts) if val.startswith(">") else "\n".join(part.strip() for part in parts).strip()
            continue
        if len(val) >= 2 and val[0] in "\"'" and val[-1] != val[0]:
            quote = val[0]
            pieces = [val[1:]]
            idx += 1
            while idx < len(fm_lines):
                piece = fm_lines[idx].strip()
                if piece.endswith(quote):
                    pieces.append(piece[:-1])
                    break
                pieces.append(piece)
                idx += 1
            fm[key] = " ".join(part for part in pieces if part).strip()
        elif len(val) >= 2 and val[0] in "\"'" and val[-1] == val[0]:
            fm[key] = val[1:-1]
        else:
            fm[key] = val
        idx += 1
    return fm, body


def _rel(path: Path) -> str:
    """Repo-relative display path, falling back to the raw path when the file is
    outside REPO_ROOT (keeps the linter from crashing on an out-of-tree path)."""
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _frontmatter_lines(text: str) -> list[str] | None:
    """Return the raw lines between the opening/closing `---`, or None."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return None
    return lines[1:end]


def validate_tool_key_shapes(text: str) -> list[Finding]:
    """Validate the value SHAPE of tool-list frontmatter keys.

    Returns findings (path is filled in by the caller). The canonical form is a
    YAML list:

        disallowed-tools:
          - Edit
          - Write

    or a flow list ``[Edit, Write]``. A comma-separated *scalar*
    (``disallowed-tools: Edit, Write``) is an ERROR — it is ambiguous and only
    matches if every consumer trims whitespace. A lone inline scalar
    (``tools: Read``) is a WARNING (prefer a list for consistency).
    """
    fm_lines = _frontmatter_lines(text)
    findings: list[Finding] = []
    if fm_lines is None:
        return findings
    for idx, line in enumerate(fm_lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in line:
            continue
        # Only consider top-level keys (no leading indentation), so nested
        # mapping keys named like a tool key are not misread.
        if line[:1] in (" ", "\t", "-"):
            continue
        key, _, val = line.partition(":")
        if key.strip() not in _TOOL_LIST_KEYS:
            continue
        key = key.strip()
        # Strip a trailing YAML inline comment (whitespace + '#') so
        # `tools: [Read, Write] # note` is not misread as a comma-string.
        val = re.sub(r"\s+#.*$", "", val).strip()
        if val:
            quoted = len(val) >= 2 and val[0] in "\"'" and val[-1] == val[0]
            inner = val[1:-1] if quoted else val
            # A genuine flow list must be UNQUOTED [...]; a quoted "[A, B]" is a
            # scalar string, not a list, and must NOT be accepted.
            if not quoted and inner.startswith("[") and inner.endswith("]"):
                continue
            if "," in inner:
                findings.append(Finding("", "error", "tool-list-comma-string",
                    f"'{key}: {val}' is a comma-separated string; use a YAML block "
                    f"list (one '- Tool' per line) or an unquoted flow list '[A, B]' "
                    f"so each tool is an unambiguous list item"))
            else:
                findings.append(Finding("", "warning", "tool-list-inline-scalar",
                    f"'{key}: {val}' is an inline scalar; prefer a YAML list "
                    f"('- {inner}') for consistency with other skills/commands"))
        else:
            # Empty inline value → expect indented '- item' block-list lines below.
            has_items = False
            bundled_item = None
            for nxt in fm_lines[idx + 1:]:
                s = nxt.strip()
                if not s or s.startswith("#"):
                    continue  # skip blank/comment lines
                if nxt[:1] not in (" ", "\t", "-"):
                    break  # next top-level key
                if s.startswith("- "):
                    has_items = True
                    item = re.sub(r"\s+#.*$", "", s[2:]).strip().strip("\"'")
                    if "," in item:
                        bundled_item = item  # one '- A, B' bundles multiple tools
            if bundled_item is not None:
                findings.append(Finding("", "error", "tool-list-comma-item",
                    f"'{key}:' has a block item '- {bundled_item}' bundling multiple "
                    f"tools via comma; put each tool on its own '- Tool' line"))
            elif not has_items:
                findings.append(Finding("", "warning", "tool-list-empty",
                    f"'{key}:' has no inline value and no list items below it"))
    return findings


_STEP_RE = re.compile(r"(?m)^\s{0,3}(\d+)[.)]\s+")
_PROCEDURE_HEADING_RE = re.compile(
    r"(?mi)^#{1,4}\s+(?:workflow|procedure|steps|runbook|implementation|operating procedure)\b"
)
_VERIFY_RE = re.compile(r"\b(?:verify|validate|check|confirm|expected|assert|test|smoke|evidence)\b", re.IGNORECASE)
_COMMAND_RE = re.compile(
    r"(?:```|`[^`]*(?:python3?|bash|sh|npm|pnpm|pytest|curl|git|gh|flyctl|vercel|supabase|docker)[^`]*`|^\s*\$\s+\S+)",
    re.IGNORECASE | re.MULTILINE,
)
_ERROR_TABLE_RE = re.compile(
    r"(?mi)^\|[^\n]*(?:error|failure|symptom|problem)[^\n]*(?:recovery|resolution|fix|action|mitigation)[^\n]*\|\s*\n\s*\|?\s*:?-{3,}"
)


def _step_blocks(body: str) -> list[tuple[str, str]]:
    matches = list(_STEP_RE.finditer(body))
    blocks = []
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        blocks.append((match.group(1), body[match.start():end]))
    return blocks


def procedure_findings(body: str) -> list[Finding]:
    """Warning-only procedural completeness heuristics for skills and commands."""
    findings: list[Finding] = []
    blocks = _step_blocks(body)
    if not blocks:
        if _PROCEDURE_HEADING_RE.search(body):
            findings.append(Finding("", "warning", "numbered-steps-missing",
                "Procedure/workflow section has no numbered steps; use numbered steps so each action is checkable"))
        return findings

    missing_verify = []
    missing_command = []
    for number, block in blocks:
        if not _VERIFY_RE.search(block):
            missing_verify.append(number)
        if not _COMMAND_RE.search(block):
            missing_command.append(number)
    if missing_verify:
        findings.append(Finding("", "warning", "step-verification-missing",
            f"Numbered steps lack an explicit verification/expected-result signal: {', '.join(missing_verify[:5])}"
            + (f" (+{len(missing_verify) - 5} more)" if len(missing_verify) > 5 else "")))
    if missing_command:
        findings.append(Finding("", "warning", "step-command-missing",
            f"Numbered steps lack a concrete command or code block: {', '.join(missing_command[:5])}"
            + (f" (+{len(missing_command) - 5} more)" if len(missing_command) > 5 else "")))
    if not _ERROR_TABLE_RE.search(body):
        findings.append(Finding("", "warning", "error-recovery-table-missing",
            "Numbered procedure has no error/failure recovery table (columns such as Error | Recovery | Action)"))
    return findings


def lint_skill(path: Path) -> SkillReport:
    rep = SkillReport(path=_rel(path))
    if not path.exists():
        rep.findings.append(Finding(rep.path, "error", "missing", "SKILL.md does not exist"))
        return rep

    text = path.read_text()
    fm, body = parse_frontmatter(text)

    # Rule 1: frontmatter present (error)
    rep.max_score += 1
    if fm is None:
        rep.findings.append(Finding(rep.path, "error", "frontmatter-missing",
            "Missing or malformed frontmatter (must open and close with `---`)"))
    else:
        rep.score += 1

    # Rule 2: required keys (error if missing name/description)
    rep.max_score += 1
    if fm is not None:
        missing = [k for k in ("name", "description") if not fm.get(k)]
        if missing:
            rep.findings.append(Finding(rep.path, "error", "frontmatter-incomplete",
                f"Missing required frontmatter keys: {', '.join(missing)}"))
        else:
            rep.score += 1

    # Rule 3: description must carry routing signal. Claude Code's skill
    # router matches on the `description` field, so it must (a) exist,
    # (b) be substantive (>30 chars), and (c) not just restate the name.
    # We accept any well-formed description — imperative ("Checks X"),
    # noun-phrase ("Unified log fetching..."), or "Use when..." — they all
    # work. We only flag truly broken descriptions.
    rep.max_score += 1
    desc = (fm.get("description", "") if fm else "").strip().strip('"\'')
    name = (fm.get("name", "") if fm else "").strip().strip('"\'')
    desc_clean = re.sub(r"[^a-z0-9 ]+", " ", desc.lower()).strip()
    name_clean = re.sub(r"[^a-z0-9 ]+", " ", name.lower()).strip().replace("-", " ")
    if not desc:
        rep.findings.append(Finding(rep.path, "warning", "no-description",
            "Description is empty — Claude Code's skill router cannot match this skill"))
    elif len(desc) < 30:
        rep.findings.append(Finding(rep.path, "warning", "description-too-short",
            f"Description is {len(desc)} chars — likely too sparse for reliable routing"))
    elif desc_clean in {name_clean, name_clean.replace(" ", "")}:
        rep.findings.append(Finding(rep.path, "warning", "description-restates-name",
            "Description just restates the skill name — add a verb phrase or 'Use when…' clause"))
    elif len(desc) > DESCRIPTION_WARN:
        rep.findings.append(Finding(rep.path, "warning", "description-too-long",
            f"Description is {len(desc)} chars (>{DESCRIPTION_WARN}); trim to preserve routing signal density"))
    else:
        rep.score += 1

    # Rule 4: body word count. Hard error only at extreme bloat (>1500);
    # 500–1500 are warnings — splitting can hurt recall (agent must open
    # another file), so leave the call to humans.
    rep.max_score += 1
    word_count = len(body.split())
    if word_count > WORD_ERROR:
        rep.findings.append(Finding(rep.path, "error", "body-too-long",
            f"Body is {word_count} words (>{WORD_ERROR}); extreme bloat — split required"))
    elif word_count > WORD_HIGH:
        rep.findings.append(Finding(rep.path, "warning", "body-very-long",
            f"Body is {word_count} words (>{WORD_HIGH}); review whether progressive "
            f"disclosure helps recall — splitting can also hurt"))
    elif word_count > WORD_WARN:
        rep.findings.append(Finding(rep.path, "warning", "body-long",
            f"Body is {word_count} words (>{WORD_WARN}); consider splitting if logic is layered"))
    else:
        rep.score += 1

    # Rule 5: bare-link anti-patterns (warning)
    rep.max_score += 1
    bare = [p.pattern for p in BARE_LINK_PATTERNS if p.search(body)]
    if bare:
        rep.findings.append(Finding(rep.path, "warning", "bare-link",
            f"Progressive-disclosure violation — links lack routing condition "
            f"('when X', 'if Y'). Pattern hits: {bare[0]!r}"))
    else:
        rep.score += 1

    # Rule 6: orphan reference files in skill dir (warning)
    rep.max_score += 1
    skill_dir = path.parent
    if skill_dir.is_dir() and skill_dir != REPO_ROOT:
        # Broader extension set: catch reference docs, scripts, configs, and
        # frontend source siblings. Heuristic — warning only, never blocks.
        ORPHAN_EXTS = {".md", ".py", ".sh", ".bash", ".json", ".yaml", ".yml",
                       ".sql", ".ts", ".tsx", ".js", ".jsx"}
        siblings = [p for p in skill_dir.rglob("*")
                    if p.is_file() and p != path and p.suffix in ORPHAN_EXTS]
        orphans = []
        for sib in siblings:
            rel = sib.relative_to(skill_dir).as_posix()
            if rel not in body and sib.name not in body:
                orphans.append(rel)
        orphans.sort()  # deterministic output for diff-able reports
        if orphans:
            rep.findings.append(Finding(rep.path, "warning", "orphan-reference",
                f"Files in skill dir not referenced from SKILL.md: {', '.join(orphans[:3])}"
                + (f" (+{len(orphans) - 3} more)" if len(orphans) > 3 else "")))
        else:
            rep.score += 1
    else:
        rep.score += 1  # single-file skill, n/a

    # Rule 7: tool-list frontmatter keys must be YAML lists, not comma strings.
    rep.max_score += 1
    shape_findings = validate_tool_key_shapes(text)
    if shape_findings:
        for f in shape_findings:
            f.path = rep.path
            rep.findings.append(f)
        # Only a comma-string is an error; inline-scalar/empty are warnings and
        # still let the rule's point be awarded.
        if not any(f.severity == "error" for f in shape_findings):
            rep.score += 1
    else:
        rep.score += 1

    # Rule 8: procedural completeness (warning-only). Numbered runbook steps
    # should be executable and checkable without model improvisation.
    rep.max_score += 1
    proc_findings = procedure_findings(body)
    for f in proc_findings:
        f.path = rep.path
        rep.findings.append(f)
    if not proc_findings:
        rep.score += 1

    return rep


def lint_command(path: Path) -> SkillReport:
    """Lint a command markdown file.

    Commands share tool-list frontmatter with skills and also carry executable
    operational prose. These checks extend the original frontmatter-only gate;
    procedural rules are warning-only and never block pre-commit/CI.
    """
    rep = SkillReport(path=_rel(path))
    if not path.exists():
        rep.findings.append(Finding(rep.path, "error", "missing", "file does not exist"))
        return rep

    text = path.read_text()
    fm, body = parse_frontmatter(text)

    rep.max_score += 1
    shape_findings = validate_tool_key_shapes(text)
    for f in shape_findings:
        f.path = rep.path
        rep.findings.append(f)
    if not any(f.severity == "error" for f in shape_findings):
        rep.score += 1

    rep.max_score += 1
    line_count = len(body.splitlines())
    if line_count > COMMAND_LINE_WARN:
        rep.findings.append(Finding(rep.path, "warning", "command-body-too-long",
            f"Command body is {line_count} lines (>{COMMAND_LINE_WARN}); split reference material behind progressive disclosure"))
    else:
        rep.score += 1

    rep.max_score += 1
    desc = (fm.get("description", "") if fm else "").strip().strip('"\'')
    if len(desc) > DESCRIPTION_WARN:
        rep.findings.append(Finding(rep.path, "warning", "description-too-long",
            f"Description is {len(desc)} chars (>{DESCRIPTION_WARN}); trim to preserve routing signal density"))
    else:
        rep.score += 1

    rep.max_score += 1
    proc_findings = procedure_findings(body)
    for f in proc_findings:
        f.path = rep.path
        rep.findings.append(f)
    if not proc_findings:
        rep.score += 1

    return rep


def lint_frontmatter_tools(path: Path) -> SkillReport:
    """Compatibility wrapper for callers of the original command lint gate."""
    if _is_command_path(path):
        return lint_command(path)
    rep = SkillReport(path=_rel(path))
    if not path.exists():
        rep.findings.append(Finding(rep.path, "error", "missing", "file does not exist"))
        return rep
    rep.max_score += 1
    shape_findings = validate_tool_key_shapes(path.read_text())
    for f in shape_findings:
        f.path = rep.path
        rep.findings.append(f)
    if not any(f.severity == "error" for f in shape_findings):
        rep.score += 1
    return rep


def collect_targets(args: argparse.Namespace) -> list[Path]:
    tools_only = getattr(args, "frontmatter_tools_only", False)
    if args.staged:
        out = subprocess.run(
            ["git", "diff", "--cached", "--name-only"],
            capture_output=True, text=True, check=True, cwd=REPO_ROOT,
        ).stdout.splitlines()
        command_re = re.compile(r"(?:^|/)(?:\.claude/)?commands/[^/]+\.md$")
        if tools_only:
            # Commands are not skills but share the tool-list frontmatter keys.
            return [REPO_ROOT / p for p in out
                    if (p.endswith("SKILL.md") or command_re.search(p))
                    and (REPO_ROOT / p).exists()]
        return [REPO_ROOT / p for p in out
                if (p.endswith("SKILL.md") or command_re.search(p))
                and (REPO_ROOT / p).exists()]
    if args.paths:
        return [Path(p) if Path(p).is_absolute() else REPO_ROOT / p for p in args.paths]
    skills = sorted(REPO_ROOT.glob(_skill_glob(REPO_ROOT)))
    commands = sorted(REPO_ROOT.glob(_command_glob(REPO_ROOT)))
    if tools_only:
        return skills + commands
    return skills + commands


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paths", nargs="*", help="Specific SKILL.md or command markdown path(s)")
    ap.add_argument("--root", help="Repository/project root to lint (defaults to the pack plugin root)")
    ap.add_argument("--staged", action="store_true", help="Only lint git-staged skill/command files")
    ap.add_argument("--json", action="store_true", help="Emit JSON report")
    ap.add_argument("--frontmatter-tools-only", action="store_true",
                    help="Validate ONLY tool-list frontmatter shape (also covers .claude/commands/*.md)")
    args = ap.parse_args()

    global REPO_ROOT
    if args.root:
        REPO_ROOT = Path(args.root).resolve()

    targets = collect_targets(args)
    if not targets:
        if args.staged:
            return 0  # nothing staged is fine
        print("[skill-lint] No skill or command files found", file=sys.stderr)
        return 0

    if args.frontmatter_tools_only:
        reports = [lint_frontmatter_tools(p) for p in targets]
    else:
        reports = [lint_command(p) if _is_command_path(p) else lint_skill(p) for p in targets]

    if args.json:
        out = [{
            "path": r.path,
            "score": r.score,
            "max_score": r.max_score,
            "passed": r.passed,
            "findings": [f.__dict__ for f in r.findings],
        } for r in reports]
        print(json.dumps(out, indent=2))
    else:
        any_finding = False
        for r in reports:
            if not r.findings:
                print(f"[skill-lint] OK   {r.path}  ({r.score}/{r.max_score})")
                continue
            any_finding = True
            print(f"[skill-lint] {'FAIL' if not r.passed else 'WARN'} {r.path}  ({r.score}/{r.max_score})")
            for f in r.findings:
                print(f"    {f.severity.upper():7} [{f.rule}] {f.message}")
        if not any_finding:
            print(f"[skill-lint] All {len(reports)} skills passed")

    has_error = any(not r.passed for r in reports)
    has_warning = any(any(f.severity == "warning" for f in r.findings) for r in reports)
    if has_error:
        return 2
    if has_warning:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
