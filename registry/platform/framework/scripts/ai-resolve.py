#!/usr/bin/env python3
"""Resolve ai-manifest.yaml requirements into repo-local agent surfaces.

Reads the consumer repo's ai-manifest.yaml, enforces scope rules fail-closed
(a repo may only require platform/*, <its-own-universe>/*, and repo/personal
assets), then materialises plugin components into the paths agents already
read — materialise-in-place: distribution changes, consumption paths don't.

    skills/<n>/SKILL.md  ->  .claude/skills/<n>/SKILL.md
    agents/*.md          ->  .claude/agents/*.md
    commands/*.md        ->  .claude/commands/*.md

Every materialised file is recorded in .ai/capability-lock.json so
`--check` can detect drift and hand-edited files are never silently clobbered.
Hooks and MCP wiring are reported as advisory output only — they need a
settings.json merge step that is a later-phase concern.

Usage:
    ai-resolve.py [--manifest ai-manifest.yaml] [--registry <path>]
                  [--repo-root .] [--apply [--prune] | --check]

  Default mode is a dry run — prints the plan, writes nothing.
  --apply   materialise the resolved set
  --prune   with --apply, also remove lockfile-tracked files no longer required
  --check   exit 1 if materialised files differ from the registry source

Registry source: a local checkout containing a top-level registry/ dir (the
ai-starter-pack repo works). Remote fetch (github:org/repo@ref) lands in P1.
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import importlib.util
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path



SCOPES = ("platform", "manolii", "buro", "impaktful", "cpdcheck", "repo", "personal")
LOCAL_SCOPES = {"repo", "personal"}
COMPONENT_TARGETS = {
    "skills": ".claude/skills",
    "agents": ".claude/agents",
    "commands": ".claude/commands",
}
# Resolver-owned subtrees — prune/removal may only ever touch paths rooted at
# one of these (e.g. .claude/settings.json is NOT resolver-owned and must
# never be unlinked by a lockfile entry).
OWNED_ROOTS = frozenset(COMPONENT_TARGETS.values())
LOCK_PATH = ".ai/capability-lock.json"
# Lock 'exec' records written by this resolver are tagged full masks
# (EXEC_TAG | mode&0o777). The tag keeps a genuine installed mode of 0 or
# 0o111 distinguishable from a legacy record, which only ever encoded
# any-exec on/off (see _exec_matches).
EXEC_TAG = 0o10000
REQUIRES_RE = re.compile(
    # \Z not $ — `$` also matches before one trailing '\n', which would
    # accept a keep-chomped `|+` plugin name carrying its terminator.
    r"^(platform|manolii|buro|impaktful|cpdcheck|repo|personal)/([a-z0-9][a-z0-9-]*)\Z"
)
SEMVER_REF = re.compile(r"v?\d+(?:\.\d+){0,2}")
# A materialised file that INVOKES a sibling script — the resolver does not
# materialise scripts/, so real invocations can never run in resolver mode.
# Only executable-invocation shapes match (interpreter call or ./exec); a
# bare `scripts/x.py` mention in prose or sample output is not a dependency.
SCRIPT_REF = re.compile(
    # (?<![\w-]) before the alternation — `source`/`exec` must be a command
    # word, not a suffix of `resource`/`outsource`/`oncexec`, and not the
    # tail of hyphenated prose like `open-source` or `re-exec`.
    # The shell set matches _STDIN_EXEC_HEADS — `dash scripts/x.sh` and
    # `ksh scripts/x.sh` execute exactly like `bash` (Devin on
    # vendored-resolver review). `cat` is here too: on its own it only
    # reads (the literal gate drops it), but `cat scripts/x.sh | sh`
    # executes the file's contents. grep/head/tail are the same shape —
    # they only read, so a bare `grep p scripts/x` stays inert, but
    # `eval "$(grep p scripts/x)"` and `grep p scripts/x | sh` run the
    # contents (Codex on #1370).
    # Separators are HORIZONTAL whitespace only — `\s` would let a command
    # word at end of one line join a `scripts/` path at the start of the
    # next (`source\nscripts/x.sh` is not an invocation).
    rb"(?<![\w-])(?:python(?:\d+(?:\.\d+)*)?|bash|dash|ksh|ash|sh|zsh|cat"
    rb"|node|npx|tsx|ts-node|deno"
    rb"|grep|egrep|fgrep|head|tail"
    # `split` reads a file operand the same way — bare reads stay
    # inert via _NONEXEC_HEADS, but `-n K/N` chunk-selects stream
    # the file's bytes to stdout (round-46, verified live).
    rb"|split"
    rb"|ruby|perl|source|exec|bun|bunx|uv[ \t]+run|pipenv[ \t]+run"
    rb"|poetry[ \t]+run|pdm[ \t]+run|hatch[ \t]+run)"
    # Any extension counts — registry-lint permits regular script files
    # without an allowlist, so `bash scripts/setup.bash` is a real
    # invocation (`.bash` was whitelisting-out, Codex on #123).
    # The arg window is quote-aware — a QUOTED `|`/`&`/`;`/backtick is
    # operand text, not a separator (`split --filter="cat | sh"
    # scripts/x.sh` still reaches the path — Devin on #1959, round-47
    # review — verified live).
    rb"[ \t]+(?:\"[^\n\"]*\"|'[^\n']*'|[^\n|&;`])*?"
    rb"scripts/(?:[A-Za-z0-9_.-]+/)"
    rb"*(?:[A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)"
    rb"(?![\w.])"
    # `sudo` — only its shell-mode tail invokes program text: `-s`/
    # `--shell`/`-i`/`--login` run the tail as ONE `$SHELL -c` string,
    # so `sudo -s 'sh x.sh'` and `sudo -s x.sh` execute it (Devin on
    # #130/#1393, round-66 review — verified live via the shell's
    # argv: `-c 'sh scripts/x.sh'`). The flag word must appear inside
    # sudo's own option run — words before it may be sudo operands,
    # but a `--` ends options and turns the rest into literal argv
    # (`sudo -- -s x` execs `-s`, ENOENT — verified live). Non-shell
    # sudo tails keep their inner-keyword handling (`sudo sh x` →
    # dep, `sudo x.sh` → literal argv[0]).
    rb"|(?<![\w-])sudo[ \t]+"
    rb"(?:(?!--[ \t])(?:\"[^\n\"]*\"|'[^\n']*'|[^\s|&;`]+)[ \t]+)*"
    rb"(?:--shell|--login|-[^\s|&;`'\n-]*[si][^\s|&;`'\n-]*)[ \t]+"
    rb"(?:\"[^\n\"]*\"|'[^\n']*'|[^\n|&;`])*?"
    rb"scripts/(?:[A-Za-z0-9_.-]+/)"
    rb"*(?:[A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)"
    rb"(?![\w.])"
    # An interpreter held in a variable — `$PYTHON scripts/setup.py`,
    # `${NODE} scripts/x.js`, `"$PYTHON" scripts/x.py` (the double quotes
    # still expand) — runs the script just as a literal interpreter word
    # does, and the resolver cannot know the variable's value, so it
    # counts as a dependency (Codex on vendored-resolver review). Options
    # — each optionally binding one operand word, since the variable's
    # grammar is unknown (`$PYTHON -X dev scripts/x.py`) — may sit
    # between the head and the path; a loose `[^\n]*?` would turn prose
    # like `$VAR and scripts/x.sh` into an invocation.
    rb"|\"?\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)\"?"
    rb"[ \t]+(?:-[^\s|&;`]*[ \t]+"
    rb"(?:(?:\"[^\n\"]*\"|'[^\n']*'|[^\s|&;`'-][^\s|&;`]*)[ \t]+)?)*"
    rb"scripts/(?:[A-Za-z0-9_.-]+/)"
    rb"*(?:[A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)"
    rb"(?![\w.])"
    rb"|\./scripts/(?:[A-Za-z0-9_.-]+/)"
    rb"*(?:[A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)"
    rb"(?![\w.])"
    # POSIX `.` — the dot builtin sources a file just like `source`. The
    # lookbehind keeps `..`, `foo.` and `./` out; `. ` requires whitespace
    # after the dot, so `./scripts/x.sh` still binds only to the exec alt.
    rb"|(?<![\w./\\-])\.[ \t]+[^\n|&;`]*?scripts/(?:[A-Za-z0-9_.-]+/)"
    rb"*(?:[A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+)"
    rb"(?![\w.])"
    # `python -m scripts.check` — the module form invokes the same file
    # (scripts/check.py, or a package's __init__.py). Extraction maps the
    # dotted module name back to candidate scripts/ paths; a bare
    # `scripts/check.sh` with no invocation word stays a prose mention
    # (can't be told apart from "edit scripts/check.sh" without
    # over-blocking capabilities that merely document the path).
    # Boundary includes `-`: `python -m scripts-tools` is a DIFFERENT
    # module argument, not bare `-m scripts` (consumer review of the vendored resolver).
    rb"|(?<![\w-])python(?:\d+(?:\.\d+)*)?[ \t]+"
    # Interpreter options may precede `-m` — `python -u -m scripts.check`
    # and `python -X dev -m scripts.check` run the module just the same.
    # Each option token may bind the NEXT word as its operand (bare word
    # or quoted string); a token starting with `-` is never an operand,
    # so `-m` itself can't be swallowed.
    rb"(?:-{1,2}[^\s|&;`'\"()\\]+[ \t]+"
    rb"(?:(?:\"[^\n\"]*\"|'[^\n']*'"
    rb"|[^\s|&;`'\"()\\-][^\s|&;`'\"()\\]*)[ \t]+)?)*"
    rb"-m[ \t]+scripts"
    rb"(?:\.(?:[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*))?(?![\w.-])")
# Backticked `scripts/x.py` is NOT an invocation context — prose uses it for
# mentions. A real dependency that no interpreter/./ prefix expresses must be
# declared explicitly: `requires_scripts: [...]` in the file's frontmatter.
SCRIPT_DEP_KEYS = ("requires_scripts",)
# Frontmatter declaring the file's `scripts/x.py` references are CONSUMER-side
# (the consumer repo already owns them, or the file's own setup section has the
# consumer fetch them) — the only exemption that lets an unbundled script
# reference materialise instead of being skipped as an unsatisfiable dep.
CONSUMER_SCRIPT_KEYS = ("consumer_scripts",)
# Path extraction for SCRIPT_REF matches (relative to scripts/) — used to
# distinguish bundled plugin scripts (a real dependency) from
# consumer-repository commands.
SCRIPT_NAME = re.compile(
    rb"scripts/((?:[A-Za-z0-9_.-]+/)"
    rb"*(?:[A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+|[A-Za-z0-9_-]+))"
    rb"(?![\w.])")
# `-m scripts.a.b` extraction — the dotted module resolves to
# scripts/a/b.py or the runnable scripts/a/b/__main__.py (`python -m`
# never executes a bare __init__.py — that file alone is no entry point).
# A bare `python -m scripts` (group 1 None) runs scripts/__main__.py.
MODULE_NAME = re.compile(
    rb"-m[ \t]+scripts(?:\.([A-Za-z0-9_.]+))?(?![\w.-])")
def _cmd_window(src: bytes, start: int) -> bytes:
    """The command region starting at `start` — up to the first UNQUOTED
    shell metacharacter (newline, |, &, ;) or comment. A '#' ends the
    region only at a word start (unquoted and preceded by whitespace) —
    `a#b` and `\"a#b\"` are literal text. Metacharacters inside quotes
    are literal too (a literal newline is legal inside either quote form
    and does NOT end the command); a `backtick` pair is a substitution
    word like `$(...)` — its inner metachars don't end the command,
    inside or outside double quotes. POSIX continuations are joined
    by _join_continuations up front — inside single quotes a backslash
    is literal and never joins."""
    in_s = in_d = esc = False
    out = bytearray()
    i = start
    # `$(...)`, `<(...)`, and `>(...)` are single words — their inner
    # `;`/`|`/`&`/newlines do not end the command (`echo $(printf a;
    # cat)` is one echo invocation whose substitution reads stdin). The
    # body is appended whole via _substitution_spans: its OWN quote and
    # paren tracking keeps a quoted `)` literal (`$(printf ")")`), keeps
    # inner groups balanced (`$( (true); cat)` — Devin Review, round-15)
    # and lets an unclosed opener run to the window's end (fail closed).
    subs = {a: b for a, b in _substitution_spans(src)}
    while i < len(src):
        c = src[i]
        if i in subs and not in_s and not esc:
            out += src[i:subs[i]]
            i = subs[i]
            continue
        if esc:
            esc = False
            if c == 0x0A:
                i += 1
                continue
            out += b"\\" + bytes([c])
        elif in_s:
            if c == 0x27:
                in_s = False
            out.append(c)
        elif in_d:
            if c == 0x5C:
                esc = True
            elif c == 0x60:
                # A backtick pair still expands inside double quotes —
                # include the whole substitution; its inner metachars
                # are literal here and the quote stays open after it.
                # With no closing tick the pair ends where the window
                # starts inside it — the tick is a boundary, not an
                # opener (`cat x` <close> | sh must not swallow the
                # pipe tail into this word).
                j = i + 1
                while j < len(src) and src[j] != 0x60:
                    j += 2 if src[j] == 0x5C else 1
                if j >= len(src):
                    break
                out += src[i:j + 1]
                i = j + 1
                continue
            else:
                if c == 0x22:
                    in_d = False
                out.append(c)
        elif c == 0x22:
            in_d = True
            out.append(c)
        elif c == 0x27:
            in_s = True
            out.append(c)
        elif c == 0x5C:
            esc = True
        elif c == 0x26:  # &
            nxt = src[i + 1] if i + 1 < len(src) else 0
            prev = out[-1] if out else 0
            # `&&` and a bare `&` end the command. `&>`, `>&`, and `<&`
            # are redirections — keep them so the target can be ignored
            # without dropping a later real argument.
            if nxt != 0x26 and (nxt == 0x3E or prev in (0x3E, 0x3C)):
                out.append(c)
                i += 1
                continue
            break
        elif c == 0x7C:  # |
            if out and out[-1] == 0x3E:
                out.append(c)  # `>|` clobber, not a pipe
                i += 1
                continue
            break
        elif c == 0x60:
            # Unquoted backtick substitution — same word treatment as
            # `$(...)`; only `\`` escapes the closer. An unpaired tick
            # ends the region — scanning from inside a pair, its own
            # closer looks like an opener whose body runs to EOF and
            # would drag the next line into this command's window.
            j = i + 1
            while j < len(src) and src[j] != 0x60:
                j += 2 if src[j] == 0x5C else 1
            if j >= len(src):
                break
            out += src[i:j + 1]
            i = j + 1
            continue
        elif c in b"\n;":
            break
        elif c == 0x23 and (not out or out[-1] in b" \t"):
            break
        else:
            out.append(c)
        i += 1
    return bytes(out)


def _join_continuations(src: bytes) -> bytes:
    """POSIX line-continuation join for the whole source: drop
    `\\<newline>` where the shell keeps the command's tokens contiguous —
    after an ODD-length backslash run outside quotes or inside double
    quotes. An even run's final backslash is itself escaped, so the
    newline there still terminates the command — the unconditional
    byte-replace this supersedes fused such separate commands into one
    window. Inside single quotes every backslash is literal, so a
    backslash-newline is NOT a join (`printf 'bash \\'` + newline +
    `scripts/missing.sh'` must not become an invocation). A newline
    inside quotes does not end `_cmd_window`, so an argument after the
    closing quote stays visible without joining the quoted text."""
    out = bytearray()
    in_s = in_d = False
    i = 0
    n = len(src)
    while i < n:
        c = src[i]
        if in_s:
            # No escapes and no line continuation. Joining here turned
            # `printf 'bash \` + newline + `scripts/missing.sh'` into an
            # invocation the shell never runs.
            out.append(c)
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if c == 0x5C:
            j = i
            while j < n and src[j] == 0x5C:
                j += 1
            run = j - i
            nl = src[j:j + 2]
            if run % 2 == 1 and (nl[:1] == b"\n" or nl == b"\r\n"):
                out += b"\\" * (run - 1)
                i = j + (2 if nl == b"\r\n" else 1)
                continue
            out += src[i:j]
            i = j
            continue
        if in_d:
            if c == 0x22:
                in_d = False
        elif c == 0x22:
            in_d = True
        elif c == 0x27:
            in_s = True
        out.append(c)
        i += 1
    return bytes(out)


# Longest match first so `>>`/`&>`/`<<-` etc. win over the single chars.
_REDIR_OPS = (
    b"&>>", b"<<<", b"<<-", b">>", b"<<", b"<>", b">&", b"<&",
    b">|", b"&>", b">", b"<",
)
# Ops whose target is written, an fd word, or a heredoc/here-string
# delimiter — never a file the command READS. `<` and `<>` open the
# target for input, so those targets stay dependencies.
_REDIR_NO_DEP = frozenset(
    (b"&>>", b"<<<", b"<<-", b">>", b"<<", b">&", b"<&", b">|", b"&>",
     b">"))


def _redirection_target_spans(window: bytes) -> list[tuple[int, int]]:
    """Byte spans of words that are shell redirection targets.

    `python scripts/foo.py > scripts/generated.py` invokes foo.py; the
    generated path is not a dependency. An fd prefix (`2>`) is part of
    the operator. A quoted operator (`">"`) is an argument, not a
    redirect."""
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(window)
    in_s = in_d = False
    word_start: int | None = None
    expect_target = False

    def end_word(end: int) -> None:
        nonlocal word_start, expect_target
        if word_start is not None and expect_target and word_start < end:
            spans.append((word_start, end))
        if word_start is not None and expect_target:
            expect_target = False
        word_start = None

    while i < n:
        c = window[i]
        if in_s:
            if word_start is None:
                word_start = i
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if in_d:
            if word_start is None:
                word_start = i
            if c == 0x5C and i + 1 < n:
                i += 2
                continue
            if c == 0x22:
                in_d = False
            i += 1
            continue
        if c == 0x5C and i + 1 < n:
            if word_start is None:
                word_start = i
            i += 2
            continue
        if c in b" \t":
            end_word(i)
            i += 1
            continue
        if c == 0x27:
            if word_start is None:
                word_start = i
            in_s = True
            i += 1
            continue
        if c == 0x22:
            if word_start is None:
                word_start = i
            in_d = True
            i += 1
            continue
        matched = next(
            (op for op in _REDIR_OPS if window.startswith(op, i)), None)
        if matched is not None:
            if (word_start is not None and word_start < i
                    and window[word_start:i].isdigit()):
                word_start = None  # `2>` — fd prefix, not a filename
            else:
                end_word(i)
            i += len(matched)
            expect_target = matched in _REDIR_NO_DEP
            continue
        if word_start is None:
            word_start = i
        i += 1
    end_word(n)
    return spans


# Single-letter interpreter flags that never take an operand. The next
# word stays positional (`python -u scripts/foo.py`, `bash -e scripts/x.sh`).
# `-d` is not here: it is the short form that takes a directory argument
# (`python -m http.server -d scripts/site`).
_BOOL_SHORT: dict[bytes, frozenset[int]] = {
    b"python": frozenset(b"bBEhiIOPqsSuvVx"),
    b"bash": frozenset(b"eEfhimpnuxvs"),
    b"sh": frozenset(b"eEfhimpnuxvs"),
    b"zsh": frozenset(b"eEfhimpnuxvs"),
    b"dash": frozenset(b"eEfhimpnuxvs"),
    b"ksh": frozenset(b"eEfhimpnuxvs"),
    b"ash": frozenset(b"eEfhimpnuxvs"),
}
# Long options that do not take an operand. Anything else in `--opt` or
# `--opt=value` form binds the following word / the text after `=` — that
# path is not an invoked script (`--directory scripts/site`).
_BOOL_LONG = frozenset({
    b"--debug", b"--help", b"--interactive", b"--login", b"--noediting",
    b"--noprofile", b"--norc", b"--posix", b"--quiet", b"--silent",
    b"--verbose", b"--version", b"--yes",
})
_BOOL_LONG_PREFIXES = (b"--allow-", b"--experimental-", b"--no-")


def _shell_words(window: bytes) -> list[tuple[int, int]]:
    """Byte spans of shell words in `window`.

    Quotes and backslash escapes stay inside the word. A redirection
    operator with no surrounding space is part of the adjacent word;
    option classification only cares about words that start with `-`."""
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(window)
    in_s = in_d = False
    word_start: int | None = None

    def end_word(end: int) -> None:
        nonlocal word_start
        if word_start is not None and word_start < end:
            spans.append((word_start, end))
        word_start = None

    while i < n:
        c = window[i]
        if in_s:
            if word_start is None:
                word_start = i
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if in_d:
            if word_start is None:
                word_start = i
            if c == 0x5C and i + 1 < n:
                i += 2
                continue
            if c == 0x22:
                in_d = False
            i += 1
            continue
        if c == 0x5C and i + 1 < n:
            if word_start is None:
                word_start = i
            i += 2
            continue
        if c in b" \t":
            end_word(i)
            i += 1
            continue
        if c == 0x27:
            if word_start is None:
                word_start = i
            in_s = True
            i += 1
            continue
        if c == 0x22:
            if word_start is None:
                word_start = i
            in_d = True
            i += 1
            continue
        if word_start is None:
            word_start = i
        i += 1
    end_word(n)
    return spans


def _quoted_spans(raw: bytes) -> list[tuple[int, int]]:
    """Spans inside quotes of one shell word. `a'bash x'c` — the quoted
    middle is operand text the command parses; an unterminated quote
    spans to the end (the shell reads the rest as quoted — and a
    fail-closed read of it as executable is the safe direction)."""
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(raw)
    q: int | None = None
    start = 0
    while i < n:
        c = raw[i]
        if q is None:
            if c == 0x5C and i + 1 < n:
                i += 2
                continue
            if c in (0x27, 0x22):
                q = c
                start = i + 1
        elif q == 0x27:
            if c == 0x27:
                spans.append((start, i))
                q = None
        else:
            if c == 0x5C and i + 1 < n:
                i += 2
                continue
            if c == 0x22:
                spans.append((start, i))
                q = None
        i += 1
    if q is not None:
        spans.append((start, n))
    return spans


def _mask_parens(src: bytes) -> bytes:
    """Length-preserving copy with UNQUOTED `(`/`)` masked to spaces —
    both are shell metacharacters (substitution bodies, grouping), never
    word content. Lets _shell_words split `$(bash x.sh)` body args."""
    out = bytearray(src)
    in_s = in_d = False
    i = 0
    n = len(src)
    while i < n:
        c = src[i]
        if in_s:
            if c == 0x27:
                in_s = False
        elif in_d:
            if c == 0x5C:
                i += 1
            elif c == 0x22:
                in_d = False
        elif c == 0x5C:
            i += 1
        elif c == 0x22:
            in_d = True
        elif c == 0x27:
            in_s = True
        elif c in (0x28, 0x29):
            out[i] = 0x20
        i += 1
    return bytes(out)


def _word_text(raw: bytes) -> bytes:
    """Shell-unquoted text of one word, for option classification only."""
    out = bytearray()
    i = 0
    n = len(raw)
    in_s = in_d = False
    while i < n:
        c = raw[i]
        if in_s:
            if c == 0x27:
                in_s = False
            else:
                out.append(c)
            i += 1
            continue
        if in_d:
            if c == 0x5C and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if c == 0x22:
                in_d = False
            else:
                out.append(c)
            i += 1
            continue
        if c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = True
        elif c == 0x5C and i + 1 < n:
            out.append(raw[i + 1])
            i += 2
            continue
        else:
            out.append(c)
        i += 1
    return bytes(out)


def _command_key(word: bytes) -> bytes:
    # `_operand_text` cuts at the first UNQUOTED control byte — `sh;` →
    # `sh` — while a quoted separator stays part of the literal name:
    # `"sh;"` names a `sh;` binary (ENOENT), not sh (Devin on #1957,
    # round-34 review — verified live).
    ot = _operand_text(word)
    # Subshell/group glue strips only unquoted — `cat x | (sh)` runs sh.
    while ot and ot[-1:] in b"()":
        pos = len(ot) - 1
        if any(a <= pos < b for a, b in _quoted_spans(ot)):
            break
        ot = ot[:-1]
    base = _word_text(ot).rsplit(b"/", 1)[-1]
    if base.startswith(b"python"):
        return b"python"
    return base


def _long_option_takes_value(text: bytes) -> bool:
    """True when `--opt` (no `=`) binds the following word."""
    if text in _BOOL_LONG:
        return False
    return not text.startswith(_BOOL_LONG_PREFIXES)


_SCRIPT_SUFFIXES = (
    b".py", b".sh", b".ts", b".js", b".mjs", b".cjs", b".rb", b".pl",
)

# Command heads whose arguments can never be executed — an interpreter +
# scripts/ path inside `echo "bash scripts/x.sh"` (or unquoted) only
# prints; it is documentation, not an invocation (Devin on
# vendored-resolver review). Kept to words that print or inspect: `eval`,
# `xargs`, `env`, `sudo`, `command`, `sh -c` DO run their arguments and
# are deliberately absent — and so are `sed` and `awk`: GNU sed's `e`
# command (`sed '1e bash scripts/x.sh'`) and awk's `system()`/`cmd |
# getline` execute text inside their program arguments, so their
# arguments are NOT provably inert (Codex + Devin on vendored-resolver
# review).
_NONEXEC_HEADS = frozenset({
    b"echo", b"printf", b"cat", b"head", b"tail", b"grep", b"egrep",
    b"fgrep", b"less", b"more", b"man", b"wc", b"diff", b"file",
    b"stat", b"ls", b"which", b"type", b"head", b"help",
    # `split` reads its operand — never executes argv text (its
    # `--filter` exec is a downstream-flow question, like cat's `|`).
    b"split",
})
# Nonexec heads that OPEN their operand file — a bundled-file operand is
# a dep regardless of the downstream stream (`sudo cat x` still reads
# x). Emit-only heads (`echo`, `printf`, `ls`, `man`, `type`, `which`,
# `help`) never read the file — their operand is a dep only when the
# emitted bytes reach an interpreter.
_NONEXEC_FILE_READERS = frozenset({
    b"cat", b"diff", b"egrep", b"fgrep", b"file", b"grep", b"head",
    b"less", b"more", b"stat", b"tail", b"wc",
})


def _operand_text(raw: bytes) -> bytes:
    """Operand text of one shell word, cut at the first UNQUOTED
    `<`/`>`/`;`/`|`/`&`/newline/backtick and stripped of leading
    `N<`/`N<>` fd-glue — quoted or escaped separator bytes are literal
    filename text, not operators (Devin on #127, round-17 review).
    A backtick closes the substitution it follows, so a trailing tick
    is never filename text (`x.sh`` — the `` ` `` chars are the sub's
    delimiters, round-21)."""
    n = len(raw)
    i = 0
    while i < n and raw[i:i + 1].isdigit():
        i += 1
    if raw[i:i + 1] == b"<":
        i += 1
        if raw[i:i + 1] == b">":
            i += 1
    else:
        i = 0
    in_s = in_d = esc = False
    j = i
    while j < n:
        c = raw[j]
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            esc = True
        elif in_s:
            if c == 0x27:
                in_s = False
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = not in_d
        elif in_d:
            if c == 0x60:
                if _tick_pair_glues(raw, j):
                    # A tick still substitutes inside "…" — attached
                    # text makes the operand name dynamic.
                    return _word_text(raw)
                break
        elif c in b"<>;|&\n`":
            if c == 0x60 and _tick_pair_glues(raw, j):
                # A NON-EMPTY backtick pair glued to the operand makes
                # its filename dynamic — `x.sh`printf .bak`` opens
                # `x.sh.bak`, not `x.sh` (Devin on #11, round-24
                # review — verified live).
                return _word_text(raw)
            break
        j += 1
    return _word_text(raw[i:j])


def _tick_pair_glues(raw: bytes, j: int) -> bool:
    """True when the ticks at `raw[j:]` make the operand's name dynamic
    — a NON-EMPTY substitution pair (or an unclosed one) attaches its
    output to the filename. EMPTY pairs are pure delimiters and still
    strip (`x.sh`` — the `` ` `` chars are the sub's delimiters,
    round-21)."""
    n = len(raw)
    while j < n and raw[j] == 0x60:
        k = j + 1
        while k < n and raw[k] != 0x60:
            k += 2 if raw[k] == 0x5C else 1
        if k >= n:
            return True   # unclosed — the remainder is sub body
        if k > j + 1:
            return True   # non-empty pair — output joins the name
        j = k + 1         # empty pair — delimiters only; keep scanning
    return j < n          # trailing bytes after empty pairs


def _word_unquoted_tick(raw: bytes) -> bool:
    """True when `raw` holds a backtick outside single quotes — a
    substitution expands inside the operand (`"`x`"` expands; `'x'`
    and `\\`x`` are literal)."""
    in_s = esc = False
    for c in raw:
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            esc = True
        elif c == 0x27:
            in_s = not in_s
        elif c == 0x60:
            return True
    return False


def _in_expand(body: bytes, rp: int) -> bool:
    """True when body[rp] sits inside an executing `$(`/backtick
    substitution — used for UNQUOTED heredoc bodies, where the shell
    parses no quotes at all (`'`/`"` are literal bytes) and only
    substitutions expand (round-19 review). Quotes inside a `$(…)`
    region DO protect its parens in the inner shell grammar —
    `$(printf ')'; sh x)` keeps the substitution open through the
    quoted `)` (Devin on #128/#1382/#1957, round-21 review)."""
    stack: list[int] = []   # open substitutions; >0 = paren depth, 0 = bt
    i = 0
    in_s = in_d = False     # quote state inside the open substitution
    while i < len(body):
        c = body[i]
        if i == rp:
            return bool(stack)
        if in_s:
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if c == 0x5C:
            i += 2
            continue
        if in_d:
            if c == 0x22:
                in_d = False
                i += 1
                continue
            if body[i:i + 2] == b"$(":
                stack.append(1)
                i += 2
                continue
            if c == 0x60:
                if stack and stack[-1] == 0:
                    stack.pop()
                else:
                    stack.append(0)
            i += 1
            continue
        if stack:
            if c == 0x27:
                in_s = True
                i += 1
                continue
            if c == 0x22:
                in_d = True
                i += 1
                continue
        if c == 0x60:
            if stack and stack[-1] == 0:
                stack.pop()
            else:
                stack.append(0)
            i += 1
            continue
        if body[i:i + 2] == b"$(":
            stack.append(1)
            i += 2
            continue
        if stack and stack[-1] > 0:
            if c == 0x28:
                stack[-1] += 1
            elif c == 0x29:
                stack[-1] -= 1
                if stack[-1] == 0:
                    stack.pop()
        i += 1
    return bool(stack)


def _hd_sub_spans(body: bytes) -> list[tuple[int, int]]:
    """`$(` substitution spans inside an UNQUOTED heredoc body — the
    heredoc grammar parses NO outer quotes, so `'`/`"` bytes are literal
    and a `$(` always expands (`'$(bash x)'` still runs x — Devin +
    Codex on #11/#1382, round-24 review — verified live on bash AND
    dash). A quote char only protects parens/quotes INSIDE an open
    substitution (the `_in_expand` quote rule). `<(`/`>(` are NOT
    expanded inside heredoc text and backtick pairs are found by
    _descend_sub's own quote-free scan."""
    spans: list[tuple[int, int]] = []
    stack: list[list] = []   # [start, inner-paren depth]
    i = 0
    n = len(body)
    in_s = in_d = False     # quote state inside the open substitution
    while i < n:
        c = body[i]
        if in_s:
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if c == 0x5C:
            i += 2
            continue
        if in_d:
            if c == 0x22:
                in_d = False
                i += 1
                continue
            if body[i:i + 2] == b"$(":
                stack.append([i, 0])
                i += 2
                continue
            i += 1
            continue
        if stack:
            if c == 0x27:
                in_s = True
                i += 1
                continue
            if c == 0x22:
                in_d = True
                i += 1
                continue
        if c == 0x24 and body[i + 1:i + 2] == b"(":
            stack.append([i, 0])
            i += 2
            continue
        if stack:
            if c == 0x28:
                stack[-1][1] += 1
            elif c == 0x29:
                if stack[-1][1] == 0:
                    s, _depth = stack.pop()
                    spans.append((s, i + 1))
                else:
                    stack[-1][1] -= 1
        i += 1
    for s, _depth in stack:
        spans.append((s, n))
    return spans


# Heads that exec the command in their argv tail but consume the pipe
# themselves — `xargs sh -c 'P'` still runs P as PROGRAM text even though
# the inner command's stdin is /dev/null, not the pipe (Codex on
# #128/#1382, round-20 review). Deliberately NOT in _EXEC_WRAPPERS:
# stdin flow is not delegated to the inner command.
# `find` spawns a command after `-exec`/`-execdir`/`-ok`/`-okdir`
# (`find . -exec sh -c 'P' \;` — Codex on #128, round-25 review);
# `flock FILE CMD…` runs CMD holding the lock (`flock L sh -c 'P'`).
_ARGV_PROGRAM_WRAPPERS = frozenset({b"xargs", b"find", b"flock"})
_ARGV_PROGRAM_WRAPPER_OPTOPS = {
    # Only options that take a SEPARATE operand word. GNU xargs binds
    # `-e`/`-l`/`--eof`/`--replace`/`--max-lines` only as an attached
    # value (`--eof=END`), `--show-limits` takes nothing, and BSD `-J`
    # is followed by replstr but binds the command differently —
    # treating any of them as operand-taking skips the real command
    # head (Codex + CodeRabbit + Devin on #128/#1382/#1957, round-21).
    b"xargs": frozenset({b"-a", b"-d", b"-E", b"-I",
                         b"-L", b"-n", b"-P", b"-R", b"-s",
                         b"--arg-file", b"--delimiter",
                         b"--max-args", b"--max-procs", b"--max-chars"}),
    # `flock`'s operand-taking options — `-c`/`--command` binds the
    # command STRING, `-w`/`--timeout`/`-E`/`--conflict-exit-code`
    # bind values; the remaining flags are boolean (Codex on #128,
    # round-25 review).
    b"flock": frozenset({b"-c", b"-w", b"-E",
                         b"--command", b"--timeout",
                         b"--conflict-exit-code"}),
}
# Terminal modes print and exit BEFORE any wrapped argv — `flock --help
# sh P` shows usage, never runs P (Codex on #1393, round-39 review —
# verified live). Same for xargs/find `--help`/`--version`.
_ARGV_PROGRAM_WRAPPER_TERMINAL = {
    b"xargs": frozenset({b"--help", b"--version"}),
    b"find": frozenset({b"--help", b"--version",
                        b"-help", b"-version"}),
    b"flock": frozenset({b"-h", b"--help",
                         b"-V", b"--version"}),
}
# find primaries that consume the NEXT word as an operand — inside
# `find . -name --help`, `--help` is a PATTERN, not the help action
# (round-40 review — verified live: GNU find prints no usage).
_FIND_ONE_OP = frozenset({
    b"-amin", b"-anewer", b"-atime", b"-cmin", b"-cnewer",
    b"-ctime", b"-fls", b"-fprint", b"-fprint0", b"-fstype",
    b"-gid", b"-group", b"-ilname", b"-iname", b"-inum",
    b"-ipath", b"-iregex", b"-iwholename", b"-links", b"-lname",
    b"-maxdepth", b"-mindepth", b"-mmin", b"-mtime", b"-name",
    b"-newer", b"-path", b"-perm", b"-printf", b"-regex",
    b"-regextype", b"-samefile", b"-size", b"-type", b"-uid",
    b"-used", b"-user", b"-wholename", b"-xtype",
    # `-context` is the SELinux-enabled build's security-context
    # predicate — `find . ! -context --help` reads `--help` as the
    # CONTEXT value where SELinux find accepts it (Codex on #1959,
    # round-43 — over-block-safe elsewhere).
    b"-context",
    # `-files0-from` is a GLOBAL option consuming the NUL-separated
    # path list's filename — `find -files0-from --help -exec …` reads
    # `--help` as the filename, not a terminal word (Codex on #1959,
    # round-42 review — verified live).
    b"-files0-from",
    # `-D` is a PRE-PATH global option with one operand — `find -D
    # --help /dev/null -exec …` consumes `--help` as the debugopts
    # and STILL runs the action (Codex on #1959, round-46 review —
    # verified live). Mid-expression `find . -D x` errors "unknown
    # predicate" (round-42): operand-consuming there only over-
    # blocks, the safe direction.
    b"-D"})
_FIND_TWO_OP = frozenset({b"-fprintf"})
_FIND_ACTION = frozenset({b"-exec", b"-execdir", b"-ok", b"-okdir"})
# find primaries/operators that take NO operand — the scan consumes
# them in place. `-O*` carries its level glued (`-O3`). Anything else
# dash-shaped at expression level is an unknown predicate and aborts
# find before traversal (round-51 — verified live).
_FIND_ZERO_OP = frozenset({
    b"-a", b"-and", b"-d", b"-daystart", b"-delete", b"-depth",
    b"-empty", b"-executable", b"-false", b"-follow",
    b"-ignore_readdir_race", b"-ls", b"-mount", b"-nogroup",
    b"-noignore_readdir_race", b"-noleaf", b"-not", b"-nouser",
    b"-nowarn", b"-o", b"-or", b"-print", b"-print0", b"-prune",
    b"-readable", b"-true", b"-warn", b"-writable", b"-xdev"})
# `-H`/`-L`/`-P`/`-debug` are GLOBAL options — legal only in the
# pre-path option region; inside the expression they are unknown
# predicates and find aborts before traversal (`find . -H -exec …`
# errors — Devin on #12/#1959, round-53 review — verified live).
_FIND_GLOBAL_FLAG = frozenset({b"-H", b"-L", b"-P", b"-debug"})

# GNU long-option tables for the argv wrappers — getopt_long resolves
# any UNAMBIGUOUS prefix, so `xargs --he` IS `--help` and `flock
# --vers` IS `--version` (both terminal); an ambiguous or unknown
# option errors out BEFORE the wrapped argv (`xargs --ver` /
# `xargs -Z` / `flock --ver` print "ambiguous"/"invalid option" and
# exit — Codex on #1959, round-44 review — verified live).
_WRAPPER_LONG = {
    # `--buffer-size`/`--parallel` are NOT xargs options — rejected
    # on findutils 4.8 (Devin on #130/#12, round-45 review, verified
    # live).
    b"xargs": frozenset({
        b"--arg-file", b"--delimiter", b"--eof",
        b"--exit", b"--help", b"--interactive", b"--max-args",
        b"--max-chars", b"--max-lines", b"--max-procs",
        b"--no-run-if-empty", b"--null", b"--open-tty",
        b"--process-slot-var", b"--replace",
        b"--show-limits", b"--verbose", b"--version"}),
    b"flock": frozenset({
        b"--close", b"--command", b"--conflict-exit-code",
        b"--exclusive", b"--fcntl", b"--help", b"--no-fork",
        b"--nonblock", b"--shared", b"--timeout", b"--unlock",
        b"--verbose", b"--version"}),
}
# Long options consuming the NEXT word when `=` is absent;
# `--eof`/`--replace`/`--max-lines` take OPTIONAL args — a separate
# word stays positional (`xargs --eof echo` runs echo — round-44,
# verified live).
_WRAPPER_REQ_LONG = {
    b"xargs": frozenset({
        b"--arg-file", b"--delimiter",
        b"--max-args", b"--max-chars", b"--max-procs",
        b"--process-slot-var"}),
    b"flock": frozenset({
        b"--command", b"--timeout", b"--conflict-exit-code"}),
}
_WRAPPER_OPTARG_LONG = {
    b"xargs": frozenset({b"--eof", b"--max-lines", b"--replace"}),
    b"flock": frozenset(),
}
# Short letters per wrapper (GNU xargs `0a:d:eE:iI:l:L:n:P:prs:txo`,
# util-linux flock) — a REQUIRED-arg letter ends the cluster (the
# rest is its operand, else the next word); an OPTIONAL-arg letter
# ends it the same way but never reaches the next word (`xargs -e
# echo` runs echo). Terminal letters (`flock -h`/`-V`) are
# deliberately ABSENT from the flag set so they fall to the
# exit-before-argv result alongside genuinely unknown letters.
_WRAPPER_REQ_SHORT = {
    # `-E` takes a REQUIRED eof-string operand (`xargs -E END echo`
    # consumes END — CodeRabbit on #130, round-46 review, verified
    # live); only lowercase `-e` is the optional-arg form.
    b"xargs": frozenset({b"a", b"d", b"E", b"I", b"L", b"n", b"P",
                          b"s"}),
    b"flock": frozenset({b"E", b"c", b"w"}),
}
_WRAPPER_OPT_SHORT = {
    b"xargs": frozenset({b"e", b"i", b"l"}),
    b"flock": frozenset(),
}
_WRAPPER_FLAG_SHORT = {
    b"xargs": frozenset({b"0", b"o", b"p", b"r", b"t", b"x"}),
    b"flock": frozenset({b"F", b"e", b"n", b"o", b"s",
                         b"u", b"v", b"x"}),
}


def _wrapper_opt_skip(key: bytes, t: bytes):
    """Words a GNU `xargs`/`flock` option `t` consumes (1 = itself,
    2 = itself + the next word) — or None when the tool exits BEFORE
    the wrapped argv: a unique long-prefix resolving to a terminal
    mode, an ambiguous/unknown option, a `=` operand on a true flag
    (round-44 — verified live: `xargs --ver` and `flock --ver` print
    "option is ambiguous", `xargs -Z` "invalid option"; `xargs
    --eof echo` leaves echo positional)."""
    if t.startswith(b"--"):
        name = t.split(b"=", 1)[0]
        if name in _WRAPPER_LONG[key]:
            resolved = name
        else:
            cands = [o for o in _WRAPPER_LONG[key]
                     if o.startswith(name)]
            if len(cands) != 1:
                return None             # ambiguous/unknown → exits
            resolved = cands[0]
        if resolved in _ARGV_PROGRAM_WRAPPER_TERMINAL[key]:
            return None                 # --help/--version — exits
        if key == b"flock" and resolved == b"--command":
            # `--command` only parses in the command position AFTER
            # the lockfile — before it the option is rejected
            # ("unrecognized option" — Devin on #12, round-45
            # review, verified live).
            return None
        if resolved in _WRAPPER_REQ_LONG[key]:
            return 1 if b"=" in t else 2
        if resolved in _WRAPPER_OPTARG_LONG[key]:
            return 1                    # optional arg — glued only
        if b"=" in t:
            return None                 # flag + `=` → error exit
        return 1
    j = 1
    while j < len(t):
        c = t[j:j + 1]
        if key == b"flock" and c == b"c":
            return None                 # `-c` pre-lockfile exits
        if c in _WRAPPER_REQ_SHORT[key]:
            return 1 if j + 1 < len(t) else 2
        if c in _WRAPPER_OPT_SHORT[key]:
            return 1                    # optional arg — glued only
        if c not in _WRAPPER_FLAG_SHORT[key]:
            return None                 # unknown/terminal letter
        j += 1
    return 1


def _xargs_bad_opt(args: list, i: int) -> bool:
    """True when the xargs option at args[i] aborts on its operand —
    an out-of-range/non-numeric value or a missing word exits before
    the utility runs (round-66 — verified live: `-n sh`/`-n 0`/
    `-n -1`/`-s bad`/`-L bad`/`-lbad`/`--max-lines=bad`/`-P -1`/`-d
    xy` all reject; `-n +2`, `-P 0`, `-d ,`, `-d '\\n'` run). `-n`/`-s`/
    `-L`/`-l` and `--max-args`/`--max-chars`/`--max-lines` need a
    positive count; `-P`/`--max-procs` allows 0; `-d`/`--delimiter`
    needs a single character or a `\\` escape."""
    a = args[i]
    if a.startswith(b"--"):
        name = a.split(b"=", 1)[0]
        if name in _WRAPPER_LONG[b"xargs"]:
            opt = name
        else:
            cands = [o for o in _WRAPPER_LONG[b"xargs"]
                     if o.startswith(name)]
            if len(cands) != 1:
                return False            # ambiguity exits upstream
            opt = cands[0]
        if opt in _WRAPPER_REQ_LONG[b"xargs"]:
            if b"=" in a:
                val = a.split(b"=", 1)[1]
            elif i + 1 < len(args):
                val = args[i + 1]
            else:
                return True             # missing operand aborts
        elif opt in _WRAPPER_OPTARG_LONG[b"xargs"]:
            if b"=" not in a:
                return False            # separate word stays positional
            val = a.split(b"=", 1)[1]
        else:
            return False                # bare flag — no operand
        return _xargs_bad_value(opt, val)
    if a == b"-" or not a.startswith(b"-"):
        return False
    j = 1
    while j < len(a):
        c = a[j:j + 1]
        if c in _WRAPPER_REQ_SHORT[b"xargs"]:
            if j + 1 < len(a):
                val = a[j + 1:]
            elif i + 1 < len(args):
                val = args[i + 1]
            else:
                return True             # missing operand aborts
            return _xargs_bad_value(b"-" + c, val)
        if c in _WRAPPER_OPT_SHORT[b"xargs"]:
            if j + 1 == len(a):
                return False            # separate word is positional
            return _xargs_bad_value(b"-" + c, a[j + 1:])
        if c not in _WRAPPER_FLAG_SHORT[b"xargs"]:
            return False                # unknown letter exits upstream
        j += 1
    return False


def _xargs_bad_value(opt: bytes, val: bytes) -> bool:
    """The operand check itself — `opt` is the resolved option name."""
    if opt in (b"-n", b"--max-args", b"-s", b"--max-chars",
               b"-L", b"--max-lines", b"-l"):
        num = re.fullmatch(rb"([+-]?)([0-9]+)", val)
        # `<1` without int(): the digits are pure [0-9]+, so the value
        # is 0 exactly when they are all `0` — a digit-COUNT check
        # skips Python's ~4300-digit int() limit, which would raise
        # ValueError on `xargs -n <5000 digits>` (the count saturates
        # and xargs still runs — Devin on #130, round-67 review —
        # verified live).
        return (num is None or num.group(1) == b"-"
                or not num.group(2).strip(b"0"))
    if opt in (b"-P", b"--max-procs"):
        num = re.fullmatch(rb"([+-]?)([0-9]+)", val)
        # `-0` is numerically zero — max-procs 0 = "as many as
        # possible", the utility runs (`xargs -P -0` verified live);
        # any other negative aborts.
        return (num is None
                or (num.group(1) == b"-" and num.group(2).strip(b"0")))
    if opt in (b"-d", b"--delimiter"):
        # One literal char, or a GNU escape set: `\[abfnrtv\\]`,
        # `\0`..`\377` octal (1-3 digits), `\x..` hex (0-2 — a bare
        # `\x` IS accepted: the hex prefix alone names no digits and
        # util-linux treats the empty sequence as valid —
        # verified live on util-linux xargs, round-69) —
        # `\q`, `ab`, `\8`, `\e`, `\xZZ` abort ("Invalid escape
        # sequence" — verified live, round-68).
        return (len(val) != 1
                and re.fullmatch(
                    rb"\\(?:[abfnrtv\\]|[0-7]{1,3}|x[0-9a-fA-F]{0,2})",
                    val) is None)
    return False


def _flock_bad_opt(args: list, i: int) -> bool:
    """True when the flock option at args[i] aborts on its operand —
    `-w`/`--timeout` needs a strtod-parseable number (`0.5`, `.5`,
    `+2`, `1e2` run; `nope`, `5x` abort "invalid timeout value"), and
    `-E`/`--conflict-exit-code` an integer in 0-255 (`x`, `5.5`,
    `300`, `-1` all abort — verified live, round-69). A missing
    operand word aborts the same way (`flock -w` at end)."""
    a = args[i]
    if a.startswith(b"--"):
        name = a.split(b"=", 1)[0]
        if name in _WRAPPER_LONG[b"flock"]:
            opt = name
        else:
            cands = [o for o in _WRAPPER_LONG[b"flock"]
                     if o.startswith(name)]
            if len(cands) != 1:
                return False            # ambiguity exits upstream
            opt = cands[0]
        if opt in _WRAPPER_REQ_LONG[b"flock"]:
            if b"=" in a:
                val = a.split(b"=", 1)[1]
            elif i + 1 < len(args):
                val = args[i + 1]
            else:
                return True             # missing operand aborts
            return _flock_bad_value(opt, val)
        return False                    # bare flag — no operand
    if a == b"-" or not a.startswith(b"-"):
        return False
    j = 1
    while j < len(a):
        c = a[j:j + 1]
        if c in _WRAPPER_REQ_SHORT[b"flock"]:
            if j + 1 < len(a):
                val = a[j + 1:]
            elif i + 1 < len(args):
                val = args[i + 1]
            else:
                return True             # missing operand aborts
            return _flock_bad_value(b"-" + c, val)
        j += 1
    return False


def _flock_bad_value(opt: bytes, val: bytes) -> bool:
    """The operand check itself — `opt` is the resolved option name.
    `-c`/`--command` binds a command string, which is never 'bad'."""
    if opt in (b"-w", b"--timeout"):
        # util-linux runs the operand through its strtold wrapper —
        # LEADING whitespace, decimal and `0x` hex floats, and the
        # `inf`/`infinity`/`nan` literals all parse (` 1`, `0x1p2`
        # reach the wrapped command), while trailing junk aborts
        # "invalid timeout value" (`5x`, `1 `, `0x`, `1e` — Devin +
        # CodeRabbit on #132, round-70 review — verified live).
        if re.fullmatch(
                rb"\s*[+-]?(?:"
                rb"(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
                rb"|0[xX](?:[0-9a-fA-F]+\.?[0-9a-fA-F]*|\."
                rb"[0-9a-fA-F]+)(?:[pP][+-]?[0-9]+)?"
                rb"|[iI][nN][fF](?:[iI][nN][iI][tT][yY])?"
                rb"|[nN][aA][nN](?:\([A-Za-z0-9_]*\))?)",
                val) is None:
            return True             # "invalid timeout value"
        text = val.lstrip()
        if re.match(rb"[+-]?[iI][nN][fF]|[+-]?[nN][aA][nN]", text):
            # `inf`/`nan` parse but can't arm a timer — "cannot set
            # up timer" abort (verified live).
            return True
        try:
            num = (float.fromhex(text.decode())
                   if re.match(rb"[+-]?0[xX]", text)
                   else float(text.decode()))
        except (ValueError, OverflowError):
            # `0x1p1024` overflows float.fromhex to OverflowError —
            # the timer can't arm, so the command never runs (Devin
            # on #16/#1961, round-71 review — verified live).
            return True
        # strtold's OWN underflow check: a nonzero literal below the
        # 80-bit long-double range is ERANGE — "invalid timeout" →
        # abort — `1e-9999`/`0x1p-16446` die while `1e-4931`
        # (≥LDBL_MIN=2^-16382) and `0x1p-16445` (the smallest EXACT
        # denormal) still parse (Devin on #1428, round-75 review —
        # verified live). float64 can't see this boundary: Python
        # underflows to 0.0 around 5e-324, far above ~3.36e-4932.
        # Only exactly-representable denormals escape ERANGE in the
        # subnormal range: v = m·2^-16445 with integer 1 ≤ m < 2^63.
        # The exact Fraction is needed only when float64 underflowed —
        # a nonzero-finite `num` is already above the LDBL min-denormal,
        # and an `inf` is handled by the deadline bound below without
        # building one (a `1e-100000000` literal would otherwise stall
        # the scan on a huge denominator — Devin on #1428/#132/#16,
        # round-76 review — verified live).
        if num == 0.0:
            mag = _strtold_fraction(text)
            if mag is not None:
                amag = abs(mag)
                if 0 < amag < Fraction(2) ** -16382:
                    den = amag * (Fraction(2) ** 16445)
                    if den.denominator != 1 or den >= 2 ** 63:
                        return True     # ERANGE — "invalid timeout"
            return False            # `-0`/`+0` arm an instant timer
        # The deadline `now + w` has to fit int64 — a magnitude that
        # rounds to 2^63 overflows it, and so does anything larger
        # (`9223372036854775807` aborts "cannot set up timer" while
        # `9223372036854775000` and `9.21e18` still run the command —
        # Devin on #132/#16, round-71 review — verified live). The
        # low edge is a one-microsecond floor: a timeout in
        # [-1e-6, 0) rounds to an already-past deadline and the
        # command still runs (`-0.000001` runs, `-0.0000010000001`
        # and `-.5` abort — Devin on #132, round-72 review —
        # verified live).
        return num < -0.000001 or num >= 9.223372036854776e18
    if opt in (b"-E", b"--conflict-exit-code"):
        # strtol skips leading whitespace — `-E ' 5'` runs (round-72
        # review — verified live); trailing junk still aborts (`5 `).
        num = re.fullmatch(rb"\s*([+-]?)([0-9]+)", val)
        if num is None:
            return True
        d = num.group(2).lstrip(b"0")
        # 0-255 — a >3-digit nonzero span always exceeds the range,
        # so `int()` only ever sees short digit strings.
        return (len(d) > 3
                or (num.group(1) == b"-" and d != b"")
                or (d != b"" and int(d) > 255))
    return False


def _find_newer_op(t: bytes) -> bool:
    """`-newerXY REFERENCE` — a predicate named by two letters
    ({a,B,c,m} for the file's own stamp x {a,B,c,m,t} for the
    reference — `B` is the birth stamp: `find . -newerBm --help`
    reads `--help` as the reference on systems with birth-time
    support, and errors "invalid predicate" where unsupported
    either way the operand is consumed — CodeRabbit on #1959,
    round-42 review — verified live) taking ONE operand: `find . -neweram --help` reads
    `--help` as the time spec, not a terminal option (round-41
    review — verified live: `-newerXt` is the invalid form)."""
    return (t.startswith(b"-newer") and len(t) == 8
            and t[6:7] in b"aBcm" and t[7:8] in b"aBcmt")


def _find_expr_spans(enc_words: list, hi: int, enclosing: bytes):
    """Classify a `find` expression: [("action", argv_start, argv_end)]
    for each -exec/-execdir/-ok/-okdir argv plus ("terminal", k, k) for
    terminal-mode words OUTSIDE predicate operands and action argv.
    A terminal word ANYWHERE in the expression exits before actions
    run (`find . -exec echo A \\; -help` prints usage only — round-40,
    verified live), while `-exec sh -help \\;` passes `-help` to the
    action (verified: the action runs)."""
    spans = []
    terminal = _ARGV_PROGRAM_WRAPPER_TERMINAL[b"find"]
    k = hi + 1
    dead = unterminated = False
    hd_delim = None               # (delimiter, nl offset) of a
                                  # pending heredoc — body words
                                  # start AFTER the redirect line
    opt_region = True             # GNU options (`-O`/`-H`/`-L`/`-P`/
                                  # `-D`) precede the first path word
    expr_begun = False            # the first predicate/operator word
                                  # starts the expression — a path
                                  # word after it aborts "paths must
                                  # precede expression" (Devin on
                                  # #1959, round-54 — verified live)

    def _nxt_arg(j):
        # Index of the next word that reaches find's argv, skipping
        # shell redirect words — `> f` consumes two words, `>f`/
        # `2>f`/`2>&1` one (redirects never reach argv: `find .
        # -name > f` aborts "missing argument" while `find . -name
        # > f -exec …` binds `-exec` itself as the -name pattern —
        # Devin on #130, round-63 review — verified live). A `<(…)`
        # process-sub tokenizes as `<` + inner words; the bare `<`
        # still names a target, so the same skip covers it.
        while j < len(enc_words):
            rj = enclosing[enc_words[j][0]:enc_words[j][1]]
            if (rj[:1] in (b"<", b">")
                    or (len(rj) > 1 and rj[:1].isdigit()
                        and rj[1:2] in (b"<", b">"))):
                if re.fullmatch(rb"[0-9]*[<>]+&?", rj):
                    # bare operator — the NEXT word is its target
                    j += 2
                else:
                    # glued target (`>f`, `2>&1`, `>>f`) — one word
                    j += 1
                continue
            return j
        return len(enc_words)

    while k < len(enc_words):
        t = _word_text(enclosing[enc_words[k][0]:enc_words[k][1]])
        rw = enclosing[enc_words[k][0]:enc_words[k][1]]
        if (hd_delim is not None
                and enc_words[k][0] > hd_delim[1]):
            # Words past the redirect's line are the heredoc BODY —
            # data, not find argv — until the delimiter word. Words
            # ON the redirect's own line stay argv (`find . <<EOF
            # -exec sh x \;` still runs the action — Devin on
            # #1393/#1959/#12, round-56 review — verified live).
            if t == hd_delim[0]:
                hd_delim = None
            k += 1
            continue
        if (opt_region
                and t != b"--"
                and t not in _FIND_GLOBAL_FLAG
                and t not in (b"-D", b"-files0-from")
                and not (t.startswith(b"-O") and t[2:].isdigit())
                and not (rw[:1] in (b"<", b">")
                         or (len(rw) > 1 and rw[:1].isdigit()
                             and rw[1:2] in (b"<", b">")))):
            # The option region ends at the first word that is not a
            # GNU pre-expression option — a path OR a predicate alike
            # (`find -name x -H` → unknown predicate — Devin on #130,
            # round-54 review — verified live). A shell redirect word
            # never reaches find's argv — `-H 2>/dev/null -L` still
            # binds both flags (Devin on #130, round-57 — verified
            # live).
            opt_region = False
        if t in _FIND_ACTION:
            expr_begun = True
            start = k + 1
            end = start
            while end < len(enc_words):
                tt = _word_text(
                    enclosing[enc_words[end][0]:enc_words[end][1]])
                # `+` ends the action argv only as the `{} +` pair on
                # `-exec`/`-execdir` — a bare `+` is passed to the
                # command (`find . -exec echo + --help \;` prints
                # `+ --help` — Devin on #1959, round-45 review,
                # verified live). `-ok`/`-okdir` take ONLY `;` —
                # `{} +` is literal argv (`find . -ok echo {} + \;`
                # prompts and runs — Devin on #1959, round-62
                # review — verified live on findutils 4.8).
                if (tt == b";" or
                        (tt == b"+" and t in (b"-exec", b"-execdir")
                         and end > start and
                         _word_text(
                             enclosing[enc_words[end - 1][0]:
                                       enc_words[end - 1][1]])
                         == b"{}")):
                    break
                end += 1
            if end < len(enc_words):
                if end == start:
                    # The terminator IS the first argv word — `-exec`
                    # with no command aborts the whole expression
                    # ("invalid argument `;' to `-exec`") before any
                    # action runs, not just itself (Devin on #1959,
                    # round-60 review — verified live).
                    unterminated = True
                elif not dead:
                    spans.append(("action", start, end))
            else:
                # A `-exec` with no `;`/`{} +` terminator makes find
                # exit on a parse error BEFORE traversing — no action
                # ever runs (`find . -exec sh x` → "missing argument
                # to `-exec`" — Devin on #130, round-49 review —
                # verified live).
                unterminated = True
            k = end + 1
            continue
        if t == b"-quit":
            expr_begun = True
            # `-quit` exits only when EVALUATED — later words still
            # PARSE (`-help` after it prints usage — Devin on #12,
            # round-42 review, verified live) and a later `-o`/`-or`/`,`
            # branch can still reach the action (`find . -false -quit
            # -o -exec` runs it — Devin/Codex/CodeRabbit round-42
            # review, verified live). Dead only when no such branch
            # follows; keeping dep on `-quit -o -exec` is the safe
            # direction (real quits first — over-block). Only EXPR-
            # level words count — a `-o`/`,` inside an action argv or
            # a predicate operand is the command's data (`find .
            # -quit -exec echo -o \; -exec sh x \;` still quits —
            # Devin on #12, round-44 review, verified live).
            later = []
            m = k + 1
            while m < len(enc_words):
                tm = _word_text(
                    enclosing[enc_words[m][0]:enc_words[m][1]])
                if tm in _FIND_ACTION:
                    m += 1
                    astart = m
                    while m < len(enc_words):
                        tmw = _word_text(
                            enclosing[enc_words[m][0]:
                                      enc_words[m][1]])
                        if (tmw == b";" or
                                (tmw == b"+" and m > astart and
                                 _word_text(
                                     enclosing[enc_words[m - 1][0]:
                                               enc_words[m - 1][1]])
                                 == b"{}")):
                            break
                        m += 1
                    m += 1
                    continue
                if tm in _FIND_TWO_OP:
                    m = _nxt_arg(m + 1)
                    m = _nxt_arg(m + 1)
                    continue
                if tm in _FIND_ONE_OP or _find_newer_op(tm):
                    m = _nxt_arg(m + 1)
                    continue
                later.append(tm)
                m += 1
            if not any(x in (b"-o", b"-or", b",") for x in later):
                dead = True
            k += 1
            continue
        if t in _FIND_TWO_OP:
            expr_begun = True
            o1 = _nxt_arg(k + 1)
            o2 = _nxt_arg(o1 + 1) if o1 < len(enc_words) else o1
            if o2 >= len(enc_words):
                # A two-operand predicate without both argv operands
                # aborts "missing argument" before traversal (Devin
                # on #130, round-55 — verified live).
                spans.append(("terminal", k, k))
                k = len(enc_words)
            else:
                k = o2 + 1
            continue
        if t in _FIND_ONE_OP or _find_newer_op(t):
            # `-D`/`-files0-from` are GNU pre-expression options —
            # legal only in the option region. Mid-expression they
            # are unknown predicates and abort before any action
            # (`find . -D help` → "unknown predicate `-D'" — Devin
            # on #130, round-57 review — verified live).
            if t in (b"-D", b"-files0-from") and not opt_region:
                spans.append(("terminal", k, k))
                k = _nxt_arg(k + 1) + 1
                continue
            if t not in (b"-D", b"-files0-from") or not opt_region:
                expr_begun = True
            o1 = _nxt_arg(k + 1)
            if (t == b"-D" and o1 < len(enc_words)
                    and b"help" in _word_text(
                        enclosing[enc_words[o1][0]:
                                  enc_words[o1][1]]).split(b",")):
                # `-D help` (anywhere in the debugopts list) prints the
                # -D usage and exits BEFORE the expression — `find -D
                # exec,help . -exec …` never runs the action; `all`
                # excludes help and runs (Codex on #1393, round-47
                # review — verified live).
                spans.append(("terminal", k, k))
            if o1 >= len(enc_words):
                # A predicate with no operand aborts "missing argument"
                # — the earlier actions never ran (Devin on #130,
                # round-55 — verified live).
                spans.append(("terminal", k, k))
                k = len(enc_words)
            else:
                k = o1 + 1
            continue
        if t in terminal:
            spans.append(("terminal", k, k))
        elif t in _FIND_GLOBAL_FLAG:
            # A global flag inside the expression is an unknown
            # predicate — find exits before any action (round-53).
            # In the option region it consumes in place and the
            # region stays open.
            if not opt_region:
                spans.append(("terminal", k, k))
        elif t == b"--" and opt_region:
            # GNU's end-of-options marker is legal in the pre-path
            # region — `find -- . -exec …` still runs the action.
            # Mid-expression it is an unknown predicate (the dash
            # branch below marks it terminal — `find . --` aborts
            # "unknown predicate" — Codex on #1393, round-56 review
            # — verified live).
            opt_region = False
        elif (t.startswith(b"-") and t != b"-"
                and t not in _FIND_ZERO_OP):
            # `-OLEVEL` binds only in the option region BEFORE any
            # path — `find -O3 .` reorders tests, but `-O3` inside the
            # expression is an unknown predicate and `-Oabc` aborts
            # "specify a decimal number" — either way find exits
            # before the action (Devin on #1959/#12, round-52 review
            # — verified live). Any other unlisted dash-word is an
            # unknown predicate too (`-bogus` — round-51): a terminal
            # word kills every action in the expression.
            if not (opt_region and t.startswith(b"-O")
                    and t[2:].isdigit()):
                spans.append(("terminal", k, k))
        elif t in _FIND_ZERO_OP:
            expr_begun = True
        elif t in (b"!", b"(", b")", b","):
            expr_begun = True
        elif (rw[:1] in (b"<", b">")
                or (len(rw) > 1 and rw[:1].isdigit()
                    and rw[1:2] in (b"<", b">"))):
            # A shell redirect attaches to the find command itself,
            # never the expression — `find . -exec sh x \; >/dev/null`
            # still runs the action (Codex on #1393, round-55 —
            # verified live). The RAW word decides: a QUOTED `'>f'`
            # is a literal operand — `find . -exec sh x \; '>f'`
            # aborts "paths must precede expression" (Devin on
            # #12/#1959, round-56 — verified live). A word ENDING in a
            # bare operator takes the NEXT word as its target (`> f`,
            # `2> f`, `>& f`), and `<<`/`<<-` opens a heredoc. The
            # heredoc BODY begins on the line AFTER the redirect —
            # same-line words stay argv (`find . <<EOF -exec …` runs
            # the action — Devin on #1393/#1959/#12, round-56 —
            # verified live), so only words past the first newline
            # are body. No newline in the window means the body lies
            # outside it — don't hide the remaining argv. (Raw-word
            # gate needs `rw`; `t` above already strips quotes.)
            hd = None
            if t[:1] == b"<" and t[1:2] == b"<" and t[2:3] != b"<":
                hd = t[2:]
                if hd[:1] == b"-":
                    hd = hd[1:]
            if (t[-1:] in (b"<", b">", b"&", b"|")
                    or t.endswith(b"<<-")):
                if k + 1 >= len(enc_words):
                    # `find … >` is a shell parse error — nothing runs.
                    spans.append(("terminal", k, k))
                elif hd == b"":
                    hd = _word_text(
                        enclosing[enc_words[k + 1][0]:
                                  enc_words[k + 1][1]])
                k += 1
            if hd:
                nl = enclosing.find(b"\n", enc_words[k][1])
                if nl >= 0:
                    hd_delim = (hd, nl)
        else:
            # The first positional ends GNU's option region — `-O`
            # after it is a predicate, not an option. A positional AFTER
            # the expression has begun aborts the whole parse — `find .
            # -name x .` errors "paths must precede expression" before
            # any action runs (Devin on #1959, round-54 — verified live).
            if expr_begun:
                spans.append(("terminal", k, k))
            opt_region = False
        k += 1
    # A terminal word ANYWHERE exits before every action (round-40) —
    # action spans are dropped under a terminal so callers that only
    # consume "action" entries stay consistent with _argv_wrap_start.
    # An UNTERMINATED action is a parse error — it kills every action
    # in the expression, not just itself.
    if unterminated or any(s[0] == "terminal" for s in spans):
        return [s for s in spans if s[0] == "terminal"]
    return spans


def _argv_wrap_start(enc_words: list, hi: int, enclosing: bytes):
    """Index of the wrapped command's first word after an argv-spawning
    wrapper head at `hi`, or None."""
    key = _command_key(enclosing[enc_words[hi][0]:enc_words[hi][1]])
    terminal = _ARGV_PROGRAM_WRAPPER_TERMINAL.get(key, frozenset())
    if key == b"find":
        # The argv starts after `-exec`/`-execdir`/`-ok`/`-okdir` —
        # find's other words are paths and tests, not the command
        # (Codex on #128, round-25 review). A terminal word ANYWHERE
        # in the expression — even after an action — exits first
        # (round-40, verified live).
        spans = _find_expr_spans(enc_words, hi, enclosing)
        if any(s[0] == "terminal" for s in spans):
            return None
        for s in spans:
            if s[0] == "action" and s[1] < len(enc_words):
                return s[1]
        return None
    optops = _ARGV_PROGRAM_WRAPPER_OPTOPS.get(key, frozenset())
    # `flock FILE CMD…` — the FIRST positional is the lockfile; the
    # command argv begins one word later (Codex on #128, round-25).
    pos_skip = 1 if key == b"flock" else 0
    args_x = None
    ended = False
    j = hi + 1
    while j < len(enc_words):
        t = _word_text(enclosing[enc_words[j][0]:enc_words[j][1]])
        if (key == b"flock" and pos_skip == 0
                and t != b"-" and t.startswith(b"-")):
            # After the lockfile every word is command argv —
            # `--` included (`flock L -- sh x` execs the literal
            # `--`, ENOENT — Devin on #1959, round-44 review,
            # verified live). Only an exact `-c`/`--command`
            # binds a shell command string at the NEXT word — even
            # after a `--` that ended the PRE-lockfile options
            # (`flock -- L -c CMD` still runs CMD — Devin on #130,
            # round-50 review — verified live); any other word,
            # even dash-shaped, is the literal argv[0] flock
            # execs — `flock L -n`/`flock L --help` fail ENOENT
            # (Devin on #130, round-42 review, verified live;
            # `-cCMD`/`--command=CMD` fail identically — util-linux
            # getopt stops at the lockfile: round-41). The argv
            # index stays marked so callers can tell the dead
            # argv[0] from words after it.
            if t in (b"-c", b"--command"):
                return j + 1 if j + 1 < len(enc_words) else None
            return j
        if not ended and t != b"-" and t.startswith(b"-"):
            if t == b"--":
                ended = True
            elif key in _WRAPPER_LONG:
                # GNU option semantics — unique-prefix terminal
                # modes and ambiguous/unknown options exit before
                # the wrapped argv (Codex on #1959, round-44 —
                # verified live).
                skip = _wrapper_opt_skip(key, t)
                if skip is None:
                    return None
                if key == b"xargs":
                    # A malformed xargs option OPERAND also aborts
                    # before the utility — `-n`/`--max-args` <1 or
                    # non-numeric, `-P`/`--max-procs` <0, `-d`/
                    # `--delimiter` multi-char (Devin on #130, round-66
                    # review — verified live).
                    if args_x is None:
                        args_x = [
                            _word_text(
                                enclosing[enc_words[k][0]:
                                          enc_words[k][1]])
                            for k in range(hi + 1, len(enc_words))]
                    if _xargs_bad_opt(args_x, j - hi - 1):
                        return None
                if key == b"flock":
                    # A malformed flock option OPERAND likewise aborts
                    # before the wrapped argv — `-w`/`--timeout` needs a
                    # strtod-parseable number and `-E`/
                    # `--conflict-exit-code` an integer 0-255 (Devin on
                    # #130, round-69 review — verified live).
                    if args_x is None:
                        args_x = [
                            _word_text(
                                enclosing[enc_words[k][0]:
                                          enc_words[k][1]])
                            for k in range(hi + 1, len(enc_words))]
                    if _flock_bad_opt(args_x, j - hi - 1):
                        return None
                j += skip
                continue
            elif t in terminal:
                return None
            elif t in optops:
                j += 2
                continue
            j += 1
            continue
        if pos_skip:
            pos_skip -= 1
            j += 1
            continue
        return j
    return None


def _find_action_start(enc_words: list, hi: int, wi: int,
                       enclosing: bytes):
    """Start index of the `find` `-exec`/`-execdir`/`-ok`/`-okdir`
    action argv that CONTAINS word `wi`, or None — every action runs
    per match, so the action owning the operand (not the first one)
    decides its role (Devin on #128, round-26 review — verified live:
    `find . -exec true \\; -exec echo P \\;` still prints P)."""
    span = _find_action_span(enc_words, hi, wi, enclosing)
    return span[0] if span is not None else None


def _find_action_span(enc_words: list, hi: int, wi: int,
                      enclosing: bytes):
    """(argv_start, argv_end) of the `find` action argv containing
    word `wi`, or None."""
    for s in _find_expr_spans(enc_words, hi, enclosing):
        if s[0] == "action" and s[1] <= wi < s[2]:
            return s[1], s[2]
    return None


def _is_wrap_argv0(enc_words: list, wi: int, enclosing: bytes) -> bool:
    """True when word `wi` is a program wrapper's exec'd argv[0] —
    a literal command name (`flock L -cCMD` names a FILE flock fails
    to exec — round-41, verified live), not an option's glued
    operand (`node -rP` is)."""
    whi = _effective_head(enc_words, enclosing)
    if whi is None or whi < 0:
        return False
    wkey = _command_key(
        enclosing[enc_words[whi][0]:enc_words[whi][1]])
    if wkey not in _ARGV_PROGRAM_WRAPPERS:
        return False
    if wkey == b"find":
        s = _find_action_span(enc_words, whi, wi, enclosing)
        return s is not None and wi == s[0]
    ws = _argv_wrap_start(enc_words, whi, enclosing)
    return ws is not None and wi == ws


def _xargs_argfile(args: list):
    """The operand of the LAST xargs `-a`/`--arg-file` before the
    utility argv, or None when argv items come from stdin. GNU xargs
    lets a later `-a` replace an earlier one (`-a /dev/null -a -`
    still reads the pipe — verified live). `-a F`, `--arg-file F`,
    glued `-aF` and `--arg-file=F` all bind it (Devin + Codex on
    #128/#1382). Option parsing ends at the first non-option word — a
    `-a`-shaped UTILITY argument is not an xargs option (`xargs -a
    /dev/null echo -a -` prints `-a -`, Devin on #128, round-25
    review — verified live). GNU unique-prefix resolution applies
    too — `--arg-f F` IS `--arg-file` (Devin on #130, round-45
    review, verified live)."""
    found: bytes | None = None
    seen = False
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == b"--":
            break
        if a.startswith(b"--"):
            base = a.split(b"=", 1)[0]
            if base in _WRAPPER_LONG[b"xargs"]:
                resolved = base
            else:
                cands = [o for o in _WRAPPER_LONG[b"xargs"]
                         if o.startswith(base)]
                if len(cands) != 1:
                    return _XARGS_EXIT   # exits — nothing is read
                resolved = cands[0]
            if _xargs_bad_opt(args, i):
                return _XARGS_EXIT       # bad operand exits pre-read
            if resolved == b"--arg-file":
                seen = True
                if b"=" in a:
                    found = a.split(b"=", 1)[1]
                    i += 1
                elif i + 1 < n:
                    found = args[i + 1]
                    i += 2
                else:
                    found = b""
                    i += 1
                continue
            if resolved in _WRAPPER_REQ_LONG[b"xargs"]:
                i += 1 if b"=" in a else 2
                continue
            if (resolved in _ARGV_PROGRAM_WRAPPER_TERMINAL[b"xargs"]
                    or (b"=" in a and resolved not in
                        _WRAPPER_OPTARG_LONG[b"xargs"])):
                return _XARGS_EXIT  # help/version or flag+`=` exits;
                                    # a glued value on an OPTIONAL-arg
                                    # long keeps scanning (`-a -
                                    # --eof=STOP -a /dev/null` reads
                                    # /dev/null — Devin on #130,
                                    # round-46 review, verified live)
            i += 1                  # flag / optional-arg long
            continue
        if a != b"-" and a.startswith(b"-"):
            # Short-cluster walk: flag letters pass through; the first
            # arg-letter ends the cluster (required consumes rest/next
            # word, optional consumes the glued rest only). `a`
            # ANYWHERE binds the argfile — `-0a/dev/null` reads
            # /dev/null (CodeRabbit on #130, round-46 review —
            # verified live).
            if _xargs_bad_opt(args, i):
                return _XARGS_EXIT       # bad operand exits pre-read
            j = 1
            while j < len(a):
                c = a[j:j + 1]
                if c == b"a":
                    seen = True
                    if j + 1 < len(a):
                        found = a[j + 1:]
                        i += 1
                    elif i + 1 < n:
                        found = args[i + 1]
                        i += 2
                    else:
                        found = b""
                        i += 1
                    break
                if c in _WRAPPER_REQ_SHORT[b"xargs"]:
                    i += 1 if j + 1 < len(a) else 2
                    break
                if c in _WRAPPER_OPT_SHORT[b"xargs"]:
                    i += 1          # rest is its glued optional arg
                    break
                if c not in _WRAPPER_FLAG_SHORT[b"xargs"]:
                    j = -1          # unknown/terminal letter → exits
                    break
                j += 1
            else:
                i += 1              # all-flag cluster
            if j == -1:
                return _XARGS_EXIT  # exits — no argfile is ever read
            continue
        break              # utility argv begins — its `-a` is its arg
    return found if seen else None


# xargs exits BEFORE reading an argfile or stdin — `--help`/`--version`
# and an ambiguous prefix or unknown option all end in usage text
# (Devin on #12, round-47 review — verified live: `xargs -a - --help`
# leaves the pipe for a SIBLING command). The sentinel can't collide
# with a real argv word.
_XARGS_EXIT = b"\x00xargs-exit"


def _xargs_utility(args: list) -> list:
    """The utility argv xargs execs — option operands folded away,
    `--` ended. Defaults to `echo` when no command word follows
    (Devin on #11/#1382, round-24 review)."""
    i = 0
    ended = False
    while i < len(args):
        a = args[i]
        if not ended and a != b"-" and a.startswith(b"-"):
            if a == b"--":
                ended = True
            else:
                # GNU unique-prefix resolution — `--arg-f F` consumes
                # its operand like `--arg-file` (Devin on #130,
                # round-45 review, verified live); an ambiguous or
                # unknown option exits before the utility runs.
                skip = _wrapper_opt_skip(b"xargs", a)
                if skip is None or _xargs_bad_opt(args, i):
                    return []
                i += skip
                continue
            i += 1
            continue
        return list(args[i:])
    return [b"echo"]


def _operand_is_program(enc_words: list, wi: int,
                        enclosing: bytes) -> bool:
    """True when enc_words[wi] is program text the enclosing command's
    head interprets — a `sh -c`/`perl -e` flag operand, `eval` argv, a
    program-first reader's first positional (`sed '1e x'`, `awk '{…}'`,
    or its `-e`/`-f` script), or the remote command of `ssh h '…'`. A
    quoted FILENAME operand is not: `bash 'x.sh;safe'` names a different
    file (Devin on #9/#127, round-19 review)."""
    # `env -S`/`--split-string` re-parses its operand INTO the command
    # line — the operand is program text, but _effective_head consumes
    # it as a wrapper option operand and finds no head (`env -S 'bash
    # x.sh'`, `timeout 1 env -S 'bash x.sh'` — Codex on #128, round-23
    # review — verified live). Scan for it before the head walk.
    j = 0
    while j < len(enc_words):
        w = _word_text(enclosing[enc_words[j][0]:enc_words[j][1]])
        if _ASSIGN_WORD.match(w):
            j += 1
            continue
        wk = _command_key(enclosing[enc_words[j][0]:enc_words[j][1]])
        if wk == b"env":
            k = j + 1
            while k < len(enc_words):
                t = _word_text(
                    enclosing[enc_words[k][0]:enc_words[k][1]])
                if _ASSIGN_WORD.match(t):
                    k += 1
                    continue
                if t in (b"-S", b"--split-string"):
                    if k + 1 == wi:
                        return True
                    k += 2
                    continue
                if (t.startswith(b"--split-string=")
                        or (t.startswith(b"-S") and len(t) > 2
                            and not t.startswith(b"--"))):
                    if k == wi:
                        return True
                    k += 1
                    continue
                if t.startswith(b"-") and t != b"-":
                    k += 2 if t in _WRAPPER_OPT_OPERAND.get(
                        b"env", frozenset()) else 1
                    continue
                break
            # env's command word may itself be a wrapper — `env env -S
            # 'x'` re-parses through the INNER env, `timeout 1 env -S
            # 'x'` through env after a wrapper (Codex on #128,
            # round-26 review — verified live). Keep scanning at it.
            j = k
            continue
        if wk in _EXEC_WRAPPERS:
            j += 1
            possk = _WRAPPER_POS_SKIP.get(wk, 0)
            while j < len(enc_words):
                t = _word_text(
                    enclosing[enc_words[j][0]:enc_words[j][1]])
                if _ASSIGN_WORD.match(t):
                    j += 1
                    continue
                if t.startswith(b"-") and t != b"-":
                    if t == b"--":
                        # POSIX end-of-options — the NEXT word is the
                        # wrapped argv[0] (`unshare -- sh x` runs sh;
                        # passing `--` to the strict class read it as
                        # an abort — Devin on #1393, round-51 review,
                        # verified live).
                        j += 1
                        break
                    cls = _wrapper_opt_class(wk, t)
                    if wk == b"taskset" and cls == "operand_next":
                        # Same `--cpu* LIST` abbreviation reset as
                        # _effective_head (Devin on #1959, round-61).
                        possk = 0
                    if cls == "describe":
                        # Query/describe modes never reach a command —
                        # `ionice -p 1 sh`, `taskset --pid $$ sh`, and
                        # `chrt -p 1 sh` all read `sh` as another PID
                        # operand and error out (Codex on #1393,
                        # round-48 review — verified live).
                        return False
                    j += 2 if (cls == "operand_next"
                               and j + 1 < len(enc_words)) else 1
                    continue
                if possk:
                    possk -= 1
                    j += 1
                    continue
                break
            continue
        break
    hi = _effective_head(enc_words, enclosing)
    if hi is None or hi < 0:
        return False
    if wi == hi and _sudo_shell_tail(enc_words, enclosing, hi):
        # A `sudo -s`/`--shell`/`-i`/`--login` tail head IS a program
        # slot — sudo passes the tail to `$SHELL -c` as one string
        # (round-66 — verified live).
        return True
    if wi <= hi:
        return False
    key = _command_key(enclosing[enc_words[hi][0]:enc_words[hi][1]])
    if key == b"eval":
        return True
    if key == b"find":
        # `-exec`/`-execdir`/`-ok`/`-okdir` introduce an argv the
        # action execs — each action runs its own argv (Codex on #128,
        # round-25 review — verified live). A terminal-mode word
        # ANYWHERE in the expression exits first (round-40).
        spans = _find_expr_spans(enc_words, hi, enclosing)
        if any(s[0] == "terminal" for s in spans):
            return False
        for s in spans:
            if s[0] == "action" and s[1] <= wi < s[2]:
                return _operand_is_program(
                    enc_words[s[1]:s[2]], wi - s[1], enclosing)
        return False
    if key == b"flock":
        # `-c`/`--command` binds a command STRING (program text) —
        # but ONLY as an exact word AFTER the lockfile positional:
        # util-linux getopt stops option parsing at the lockfile, so
        # `-c`/`--command` before it is an invalid option, and the
        # attached forms `-cCMD`/`--command=CMD` are literal command
        # NAMES flock fails to exec (Devin + CodeRabbit on #1959,
        # round-41 review — verified live). Every other word after
        # the lockfile is literal argv — `flock L sh -c 'P'` runs P
        # (Codex on #128, round-25 review — verified live).
        pos0 = ended = False
        j = hi + 1
        while j < len(enc_words):
            t = _word_text(enclosing[enc_words[j][0]:enc_words[j][1]])
            if pos0 and t in (b"-c", b"--command"):
                # Post-lockfile argv — an exact `-c`/`--command`
                # binds command text even after a `--` that ended
                # the pre-lockfile options (`flock -- L -c CMD`
                # still runs CMD — Devin on #130, round-50 review,
                # verified live).
                if j + 1 == wi:
                    return True
                j += 2
                continue
            if not ended and t != b"-" and t.startswith(b"-"):
                if pos0:
                    # Post-lockfile argv — `--` and every other DASH
                    # word is the literal argv[0] name flock fails
                    # to exec (ENOENT — nothing after it runs
                    # either: Devin on #130, round-42/44 review,
                    # verified live).
                    return False
                if t == b"--":
                    ended = True
                else:
                    # Pre-lockfile — the shared validated walk resolves
                    # unique long prefixes (`--vers` is `--version`,
                    # `--ve` is ambiguous between --version/--verbose
                    # — both exit BEFORE the command argv: Devin on
                    # #130, round-48 review, verified live), terminal
                    # shorts, glued operands, and operand options.
                    skip = _wrapper_opt_skip(b"flock", t)
                    if skip is None:
                        return False
                    j += skip
                    continue
                j += 1
                continue
            if not pos0:
                pos0 = True      # the lockfile operand
                j += 1
                continue
            if j == wi:
                return False     # argv[0] is a literal command name
            return _operand_is_program(enc_words[j:], wi - j,
                                       enclosing)
        return False
    if key == b"split":
        # `--filter CMD` runs CMD via $SHELL -c — its operand is
        # program text: `split --filter='sh scripts/x.sh'` execs the
        # bundled script even with no downstream pipe (Codex on
        # #1959, round-50 review — verified live). The LAST-binding
        # and abort rules of the pipeline scan decide which word is
        # the live filter operand (`--filter='sh x' --filter=true`
        # never runs the first). A READER head inside it only reads
        # the path — `cat scripts/x.sh` re-emits the bytes (the
        # pipeline scan marks them "script" provenance for `|sh`);
        # the literal-read gate treats it the same as bare `cat`.
        aargs = _argv_only(enc_words, enclosing, hi + 1)
        afilt, _afin, _atout, fidx, anct = _split_scan(key, aargs)
        return (fidx is not None
                and _argv_index(enc_words, enclosing, hi + 1, wi)
                == fidx
                and ((anct
                      and not _split_closed_input(_afin, enclosing))
                     or not _split_dead_input(_afin, enclosing))
                and _filter_script_role(afilt) == "exec")
    if key in _ARGV_PROGRAM_WRAPPERS:
        # The program operand belongs to the command the wrapper execs —
        # evaluate it as that command's argv.
        start = _argv_wrap_start(enc_words, hi, enclosing)
        if start is None or wi <= start:
            return False
        return _operand_is_program(enc_words[start:], wi - start,
                                   enclosing)
    # Inline-program flags only — `-c`/`-e` take program TEXT, while
    # `-f`/`--file` name a FILE and pattern flags (`grep -e`, `jq -f`)
    # are not shell-interpreted.
    pflags = frozenset()
    if key in _SH_STDIN_HEADS:
        pflags = {b"-c", b"--command"}
    elif key == b"python" or key == b"python3":
        pflags = {b"-c"}
    elif key in (b"perl", b"ruby", b"php", b"lua", b"tclsh"):
        # `php -r` is the ONLY `-r` that takes program text — `ruby -r`
        # preloads a LIBRARY file (a filename operand, like `node -r`),
        # and perl/lua/tclsh have no `-r` at all (Devin on #128,
        # round-23 review — verified live).
        pflags = {b"-e", b"--eval"}
        if key == b"perl":
            # `perl -E` takes program text like -e (plus feature
            # bundles) — listed in _EXEC_OPERAND_FLAGS too (Devin on
            # #128, round-21 review).
            pflags |= {b"-E"}
        if key == b"php":
            pflags |= {b"-r"}
    elif key == b"node":
        # `node -p`/`--print` evaluates its operand like -e (Codex on
        # #128, round-22 review). `node -r` does NOT — it preloads a
        # MODULE file (a filename operand — Devin on #128, round-23,
        # verified live).
        pflags = {b"-e", b"--eval", b"-p", b"--print"}
    elif key == b"bun":
        # `bun -e`/`--eval`/`-p`/`--print` evaluate their operand like
        # `node` (Codex on #128, round-23 review).
        pflags = {b"-e", b"--eval", b"-p", b"--print"}
    elif key == b"env":
        # `env -S 'bash x.sh'`/`--split-string` re-parses its operand
        # INTO a command line — the operand is program text (Codex on
        # #128, round-23 review — verified live).
        pflags = {b"-S", b"--split-string"}
    elif key == b"sed":
        pflags = {b"-e", b"--expression"}
    elif key in (b"awk", b"gawk", b"mawk", b"nawk"):
        # gawk reads program text from `-e`/`--source` as well as its
        # first positional (Codex on #1382/#1957, round-21 review).
        pflags = {b"-e", b"--source"}
    flagops = _READER_FLAG_OPS.get(key, frozenset())
    if key == b"ssh":
        # ssh option letters that take an operand — `-p PORT`/`-o OPT`/
        # `-i FILE` consume a word (or the attached remainder) BEFORE
        # the destination, so they never count as the host/remote
        # command positionals (Devin on #128, round-23 review —
        # `ssh -p 22 host` makes `host` positional 1, not 2). The set
        # holds character CODES — `frozenset(b"...")` yields ints.
        ssh_optops = frozenset(
            b"BbcDEeFIiJLlmOoPpQRSWw")
    else:
        ssh_optops = frozenset()
    ended = False
    positional = 0
    sh_cmd = False        # a sh-family cluster held `c` — program is
                          # a POSITIONAL word
    s_seen = False        # a sh-family cluster held `s` — the
                          # program comes from stdin, positionals
                          # are argv
    op_seq = []           # operand letters in argv order — shell `-o`/
                          # `-O` bind option NAMES (never a program —
                          # `bash -o x.sh` aborts "invalid option name"
                          # before opening it, Codex on #130, round-67,
                          # verified live), `-c` binds program TEXT —
                          # each consumes one following word (`bash
                          # -oc n P` gives o→n, c→P — round-62)
    got_prog = False      # sed/awk saw a -e/-f/--program flag — its
                          # positionals are INPUT FILES, not a script
    j = hi + 1
    while j < len(enc_words):
        t = _word_text(enclosing[enc_words[j][0]:enc_words[j][1]])
        if not ended and t != b"-" and t.startswith(b"-"):
            if t == b"--":
                ended = True
            elif key in _SH_STDIN_HEADS and not t.startswith(b"--"):
                # sh `-c` never binds attached text — the command
                # string is a following NON-OPTION word: `bash -ce
                # 'P'`, `sh -c -e 'P'` and `bash -xec 'P'` all run P,
                # while `bash -cwhoami` is a parse error (CodeRabbit
                # on #128, round-22 review — verified live). Each
                # `o`/`O` letter in the cluster binds one following
                # word first, in argv order (`bash -o nounset -c P`
                # — CodeRabbit on #128, round-23; `bash -oc n P`
                # gives o→n, c→P — Codex on #130, round-62 review —
                # verified live on bash and dash).
                op_seq.extend(t[k:k + 1] for k in range(1, len(t))
                              if t[k:k + 1] in (b"o", b"O"))
                # `-o` operands bind each following word in cluster
                # order; `-c`'s operand is the first NON-OPTION word
                # AFTER all option parsing — it binds last even when
                # `c` precedes `o` in the cluster (`bash -co X n`
                # gives o→X, c→n — round-67, verified live).
                if b"c" in t[1:]:
                    op_seq.append(b"c")
                if b"s" in t[1:]:
                    s_seen = True     # `-s` — program from stdin;
                                      # positionals are argv
                if b"c" in t[1:]:
                    sh_cmd = True
            elif t in _INTERP_OPT_OPERAND.get(key, frozenset()):
                # `-X`/`-W` consume a following operand word — any
                # value warns-or-runs (`python3 -X bogus x` runs x);
                # `--check-hash-based-pycs` aborts on a bad value —
                # round-67, verified live.
                if j + 1 >= len(enc_words):
                    return False            # missing operand aborts
                if j + 1 == wi:
                    return False            # the operand itself
                if t == _PYCS_OPT:
                    v2 = _word_text(enclosing[
                        enc_words[j + 1][0]:enc_words[j + 1][1]])
                    if v2 not in _PYCS_VALUES:
                        return False        # bad pycs value aborts
                j += 2
                continue
            elif t in pflags or t in flagops:
                if j + 1 == wi:
                    return t in pflags
                # `got_prog` marks a PROGRAM-supplying flag only —
                # operand flags (`awk -v x=1`, `sed -l 80`) leave the
                # first positional as the program (CodeRabbit on #128,
                # round-24 review — verified live).
                if (key in (b"sed", b"awk", b"gawk", b"mawk", b"nawk")
                        and (t in pflags
                             or t in _READER_PROG_FLAGS.get(
                                 key, frozenset()))):
                    got_prog = True
                j += 2
                continue
            elif ssh_optops:
                # `-p22` binds its operand attached; `-p` at the word
                # end binds the NEXT word (Devin on #128, round-23).
                k = next((k for k in range(1, len(t))
                          if t[k] in ssh_optops), None)
                j += 2 if k == len(t) - 1 else 1
                continue
            elif t.startswith(b"--") and b"=" in t:
                # `--eval=P`/`--expression=P`/`--command=P` — the word
                # itself is the program text (Codex on #11, round-20).
                # A program-FILE flag (`--file=F`) names a file but
                # still supplies the program — later positionals are
                # input files too (Devin on #11, round-24 review).
                pre = t.split(b"=", 1)[0]
                pset = pflags | _READER_PROG_FLAGS.get(
                    key, frozenset())
                if pre in pset or (pre not in pset and len(
                        [p for p in pset if p.startswith(pre)]) == 1):
                    got_prog = True
                    if j == wi:
                        return (pre in pflags
                                or (pre not in pset
                                    and len([p for p in pflags
                                             if p.startswith(pre)])
                                    == 1))
                    j += 1
                    continue
            elif not t.startswith(b"--") and len(t) > 2:
                pf_all = (pflags
                          | _READER_PROG_FLAGS.get(key, frozenset()))
                k = next((k for k in range(1, len(t))
                          if b"-" + t[k:k + 1] in pf_all), None)
                if k is not None:
                    in_pflags = b"-" + t[k:k + 1] in pflags
                    if k == len(t) - 1:
                        # The cluster ENDS on a program flag — it binds
                        # the NEXT word (`perl -we 'P'`, `sh -ec 'P'`,
                        # Codex on #128, round-21 review). `-f` binds
                        # it as a program FILE — later positionals are
                        # input files (Devin on #11, round-24 review).
                        if j + 1 == wi:
                            return in_pflags
                        if key in (b"sed", b"awk", b"gawk", b"mawk",
                                   b"nawk"):
                            got_prog = True
                        j += 2
                        continue
                    # A mid-cluster program flag takes the attached
                    # remainder — `perl -eE 'system(…)'` runs program
                    # "E", NOT the next word (CodeRabbit on #128,
                    # round-22 review — verified live). A `-f`-style
                    # flag glues a FILE (`sed -ep`/`awk -fprog` make
                    # the positionals input files — Devin on #11,
                    # round-24 review).
                    if j == wi:
                        return in_pflags
                    if key in (b"sed", b"awk", b"gawk", b"mawk",
                               b"nawk"):
                        got_prog = True
                    j += 1
                    continue
            j += 1
            continue
        if key in _SH_STDIN_HEADS and t == b"-":
            # For shells a bare `-` ends option parsing like `--` —
            # the NEXT word is the program verbatim, dashes included
            # (`sh - -c x` opens a file named `-c` — Devin on #1959,
            # round-62 review — verified live on bash and dash).
            ended = True
            j += 1
            continue
        positional += 1
        if positional <= len(op_seq):
            # Bound by the positional-th operand letter, in argv order
            # (`-oc n P` gives o→n, c→P — round-62/67, verified live).
            bound = op_seq[positional - 1]
            if j == wi:
                # `-c`'s operand is program TEXT; `-o`/`-O`'s is an
                # option NAME — never a script (`bash -o x.sh` errors
                # "invalid option name" — Codex on #130, round-67).
                return bound == b"c"
            if bound in (b"o", b"O") and not _OPT_NAME_WORD.match(t):
                # An option name that can't be one aborts the command
                # before the program (`bash -o ./x y`, `dash -o /f x`
                # — verified live, round-67).
                return False
            j += 1
            continue
        if j == wi:
            # sed/awk's first positional is its PROGRAM (`sed '1e x'`,
            # `awk 'BEGIN{system("x")}'`) — but only when no `-e`/`-f`/
            # `--expression`/`--source` flag already supplied it: after
            # `sed -e p`/`awk -f f` the positionals are INPUT FILES
            # (Devin on #128, round-23 review). ssh's operands after
            # the host join into the remote command; a sh `-c`
            # cluster's command string is the positional AFTER any
            # `o`/`O` option-name operands. A bare positional is the
            # program FILE — but only unquoted: a quoted name is one
            # literal filename whose scripts/ bytes are filename
            # fragments (`bash 'x.sh;safe'`, `sh 'bash x.sh'` both open
            # a different name — verified live).
            return (((key in _SH_STDIN_HEADS and not s_seen
                      and not sh_cmd
                      and enclosing[
                          enc_words[wi][0]:
                          enc_words[wi][0] + 1]
                      not in (b"'", b'"'))
                     and positional == len(op_seq) + 1)
                    or (key in (b"sed", b"awk", b"gawk", b"mawk", b"nawk")
                        and positional == 1 and not got_prog)
                    or (key == b"ssh" and positional > 1))
        j += 1
    return False


def _command_start(src: bytes, pos: int) -> int:
    """Start of the command containing `pos` — the byte after the last
    UNQUOTED separator before it. Separators inside quotes are literal —
    `echo "note; bash x"` is still the echo command, so a backward scan
    (which cannot tell an opening from a closing quote) must not split
    there. Quote state is therefore computed by a forward scan. A
    backslash outside single quotes escapes the next byte; a backtick
    counts as a separator even inside double quotes (its substitution
    executes) but `$(` does NOT split — the enclosing command's head
    still governs, and `$(...)` regions are handled separately by
    _substitution_spans — their INNER separators (`$(a; b)`) likewise
    must not move the start (Devin on #1380, round-14 review)."""
    start = 0
    in_s = in_d = False
    # `$(`/`<(`/`>(` open index -> closing index: separators inside the
    # region are literal to the enclosing command. The end is already
    # exclusive — `b + 1` would skip the byte AFTER `)` (a closing quote
    # or `;`) and hide the next command (Devin + CodeRabbit on
    # #1380/#1957, round-15 review).
    subs = {a: b for a, b in _substitution_spans(src)}
    i = 0
    while i < pos:
        if i in subs:
            i = subs[i]
            continue
        c = src[i]
        if in_s:
            if c == 0x27:
                in_s = False
        elif in_d:
            if c == 0x5C:
                i += 1
            elif c == 0x60:
                k = i + 1
                while k <= pos and k < len(src) and src[k] != 0x60:
                    k += 2 if src[k] == 0x5C else 1
                if k <= pos and k < len(src) and src[k] == 0x60:
                    # A paired substitution closes the command's arg —
                    # words AFTER it belong to the enclosing command
                    # (Devin on #1382, round-24 review). A closer AT
                    # pos is still inside the pair's word — the
                    # enclosing command owns it (`x.sh`` ` keeps the
                    # split head — Codex on #1393, round-55 review).
                    i = k
                else:
                    start = i + 1
            elif c == 0x22:
                in_d = False
        elif c == 0x5C:
            i += 1
        elif c == 0x22:
            in_d = True
        elif c == 0x27:
            in_s = True
        elif c in b"\n|&;`":
            if c == 0x26:
                if src[i + 1:i + 2] == b"&":
                    # `&&` is always the AND-IF separator — `x &&>f
                    # cmd` runs cmd with its stdout redirected: the
                    # `>` is cmd's redirect, not a glued `&>` (Devin
                    # on #128, round-26 review — verified in
                    # bash/dash).
                    start = i + 2
                    i += 1
                    continue
                # `&` glued to a redirect is operator text, not a
                # background separator — `0<&0 sh`, `cmd >&2`,
                # `x &>f` (mirrors the segment splitter's rule).
                p = i - 1
                while p >= 0 and src[p] in b" \t":
                    p -= 1
                pv = src[p:p + 1] if p >= 0 else b""
                if (pv in (b"<", b">")
                        or src[i + 1:i + 2] == b">"):
                    i += 1
                    continue
            if c == 0x60:
                k = i + 1
                while k <= pos and k < len(src) and src[k] != 0x60:
                    k += 2 if src[k] == 0x5C else 1
                if k <= pos and k < len(src) and src[k] == 0x60:
                    # Skip a BALANCED backtick pair whole — words
                    # after its closer stay inside the enclosing
                    # command (`echo `printf ok` bash x` is still
                    # echo's argv — Devin on #1382, round-24 review —
                    # verified live). A pos inside the pair keeps the
                    # separator treatment; a closer AT pos is inside
                    # the pair's word, not an opener (round-55).
                    i = k
                else:
                    start = i + 1
            else:
                start = i + 1
        i += 1
    while start < pos and src[start] in b" \t":
        start += 1
    return start


def _substitution_spans(window: bytes) -> list[tuple[int, int]]:
    """Byte spans of `$(...)` and `<(`/`>(` substitutions in `window`.

    The shell runs a substitution's contents BEFORE the outer command —
    `echo "$(bash scripts/x.sh)"` and `cat <(bash scripts/x.sh)` both
    execute the script even though the outer head only prints or reads,
    so spans inside one are not literal text. An opener inside single
    quotes (or escaped) is literal and opens no span; double quotes do
    not disable it. Nested substitutions and balanced inner parens are
    tracked by depth; an unclosed opener runs to the end of the window
    (fail-closed)."""
    spans: list[tuple[int, int]] = []
    # [start, inner-paren depth, in_d before open] — inside `$(...)` the
    # shell parses quotes fresh, so the enclosing double-quote state is
    # saved at each open and restored at the matching close.
    stack: list[list] = []
    in_s = in_d = False
    i = 0
    n = len(window)
    while i < n:
        c = window[i]
        if in_s:
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if c == 0x5C and i + 1 < n:
            i += 2
            continue
        if in_d:
            if c == 0x22:
                in_d = False
            elif c == 0x24 and window[i + 1:i + 2] == b"(":
                # `$(` expands inside double quotes; `<(`/`>(` do NOT —
                # `cat "<(bash x)"` passes literal text (Devin Review).
                stack.append([i, 0, True])
                in_d = False
                i += 2
                continue
            i += 1
            continue
        if c == 0x22:
            in_d = True
            i += 1
            continue
        if c == 0x27:
            in_s = True
            i += 1
            continue
        if (c == 0x24 and window[i + 1:i + 2] == b"(") or (
                # `<(cmd)`/`>(cmd)` process substitution — bash/zsh run the
                # body BEFORE the outer command sees its /dev/fd path, so
                # `cat <(bash scripts/x.sh)` executes the script the same
                # way `$(bash x)` does (Codex on vendored-resolver review).
                # The 2-char openers share the `$(`'s paren balancing.
                c in (0x3C, 0x3E) and window[i + 1:i + 2] == b"("
                # `<<`/`<>`/`>>` are redirections, not substitution — the
                # char before must not be another redirect char.
                and window[i - 1:i] not in (b"<", b">", b"&", b"|")):
            stack.append([i, 0, False])
            i += 2
            continue
        if stack:
            if c == 0x28:
                stack[-1][1] += 1
            elif c == 0x29:
                if stack[-1][1] == 0:
                    _s, _depth, outer_d = stack.pop()
                    spans.append((_s, i + 1))
                    in_d = outer_d
                else:
                    stack[-1][1] -= 1
        i += 1
    for s, _depth, _d in stack:
        spans.append((s, n))
    return spans


# Command heads that execute what they read on stdin — a non-executing
# head piped into one of these is NOT literal text (`printf 'bash x' | sh`
# runs it). xargs without a command runs echo — deliberately absent.
_STDIN_EXEC_HEADS = frozenset({
    b"sh", b"bash", b"dash", b"zsh", b"ksh", b"ash",
    b"python", b"perl", b"ruby", b"node", b"php", b"lua", b"tclsh",
    # `bc`/`dc` interpret stdin as PROGRAM text — `cat scripts/calc.bc | bc`
    # runs the file, and `bc`'s own output can carry code onward
    # (`print \"echo ran\"` | sh). Interpreters, not sinks (Codex on #125
    # and #1374).
    b"bc", b"dc",
})
# `-s` means "read the script from stdin" only for shells — on
# python/perl/ruby it is an ordinary option (`python -s f.py` still
# runs the file), so only these heads may treat it as a stdin marker.
_SH_STDIN_HEADS = frozenset(
    {b"sh", b"bash", b"dash", b"zsh", b"ksh", b"ash"})
# Heads that only prepare an environment and then exec the command
# behind them — `| env bash` and `| command bash` both launch bash on
# the pipe, so the real consumer is the word after the wrapper (Codex +
# Devin on vendored-resolver review). `sudo` and `nohup` are the same
# shape; `exec` replaces the shell with what follows.
_EXEC_WRAPPERS = frozenset({
    b"env", b"command", b"sudo", b"nohup", b"stdbuf", b"exec", b"time",
    b"timeout",
    # `nice` execs its COMMAND — `nice -n 10 sh -c 'P'` runs P
    # (Codex on #128, round-24 review — verified live).
    b"nice",
    # `setsid` runs its program in a new session — `setsid sh -c 'P'`
    # and `setsid --wait …` still exec P; its flags are all boolean
    # (Codex on #128, round-25 review — verified live).
    b"setsid",
    # `ionice -c C CMD`/`taskset [mask|-c LIST] CMD` exec CMD after
    # their scheduling options (Codex on #128, round-26 review —
    # verified live).
    b"ionice", b"taskset",
    # `chrt [opts] PRIO CMD`/`unshare [opts] CMD` exec CMD after the
    # scheduler/namespace options (Codex on #128, round-28 review —
    # verified live).
    b"chrt", b"unshare",
    # `prlimit [opts] COMMAND`/`setpriv [opts] PROGRAM` exec their
    # wrapped program; `-p`/`--dump` are query modes, handled by
    # _WRAPPER_DESCRIBE (Codex on #128, round-31 review — verified
    # live).
    b"prlimit", b"setpriv",
})
# Positional words a wrapper consumes BEFORE the wrapped command —
# `timeout DURATION sh -c P` execs `sh` after its duration operand
# (Codex on #128/#1382, round-20 review).
_WRAPPER_POS_SKIP = {b"timeout": 1,
                     # `taskset MASK CMD` — the mask is a positional
                     # UNLESS `-c`/`--cpu-list` already carried it
                     # (handled inline at each skip loop).
                     b"taskset": 1,
                     # `chrt [opts] PRIO CMD` — the priority is the
                     # positional before the command (`chrt -o 0 sh`
                     # runs sh — Codex on #128, round-28).
                     b"chrt": 1}
# Wrapper options that bind the FOLLOWING word — `sudo -u root bash`
# skips `root` before identifying `bash`; `env -C /tmp bash` and
# `stdbuf -o L bash` are the same shape (Devin Review on #1370).
_WRAPPER_OPT_OPERAND = {
    b"env": frozenset({b"-C", b"-S", b"-u",
                       b"--chdir", b"--unset", b"--split-string",
                       b"--argv0"}),
    b"sudo": frozenset({b"-u", b"-g", b"-h", b"-r", b"-t", b"-D", b"-R",
                        b"-p", b"-U", b"-T", b"-C",
                        b"--user", b"--group", b"--host", b"--role",
                        b"--type", b"--chdir", b"--chroot", b"--prompt",
                        b"--other-user", b"--command-timeout",
                        b"--close-from"}),
    b"stdbuf": frozenset({b"-i", b"-o", b"-e",
                          b"--input", b"--output", b"--error"}),
    b"exec": frozenset({b"-a"}),
    b"time": frozenset({b"-o", b"-f", b"--output", b"--format"}),
    b"timeout": frozenset({b"-s", b"-k", b"--signal", b"--kill-after"}),
    # `nice`'s only operand option is the adjustment — `-n10` binds
    # attached, `-n 10`/`--adjustment 10` take the next word (Codex on
    # #128, round-24 review — verified live).
    b"nice": frozenset({b"-n", b"--adjustment"}),
    # ionice's class/data/target options all bind the next word
    # (util-linux `ionice --help` — Codex on #128, round-26).
    # `-p`/`-P`/`-u` are QUERY modes — a trailing word is another PID
    # operand, never a command (`ionice -p 1 sh` errors "invalid PID
    # argument" — Codex on #1393, round-48 review — verified live).
    # They live in _WRAPPER_DESCRIBE instead.
    b"ionice": frozenset({b"-c", b"-n", b"--class", b"--classdata"}),
    # taskset's `-c`/`--cpu-list` takes the CPU LIST; without it the
    # mask is positional (pos_skip). `-p`/`--pid` is a query mode —
    # the remaining words are PID operands (`taskset -p $$ sh` errors
    # "invalid PID" — Codex on #1393, round-48 — verified live), so it
    # lives in _WRAPPER_DESCRIBE.
    b"taskset": frozenset({b"-c", b"--cpu-list"}),
    # chrt's deadline params and `-p` query take operands; the policy
    # flags (-o/-f/-r/-b/-i/-d/-R/-m/-v) are boolean (util-linux
    # `chrt --help` — Codex on #128, round-28).
    b"chrt": frozenset({b"-T", b"-P", b"-D",
                        b"--sched-runtime",
                        b"--sched-period", b"--sched-deadline"}),
    # unshare's separate-word operands (util-linux `unshare --help`;
    # `[=file]`-style optional args bind attached only — Codex on
    # #128, round-28). `--mount-proc[=<dir>]`/`--kill-child[=<sig>]`
    # take only ATTACHED optional args, `--map-auto` is boolean, and
    # `--load-interp`/`--kill-child-signo` are not util-linux options
    # at all — none consumes the next word (Devin on #11, round-30
    # review — verified live).
    b"unshare": frozenset({b"--setgroups", b"--setuid", b"--setgid",
                           b"--root", b"--wd", b"--mount-bind",
                           b"--mount-ro-bind", b"--propagation",
                           b"--monotonic", b"--boottime",
                           b"--map-user", b"--map-users",
                           b"--map-group", b"--map-groups",
                           # `--setenv NAME=VALUE` binds its operand
                           # (util-linux 2.40+)
                           b"--setenv",
                           b"-R", b"-w", b"-S", b"-G"}),
    # `setpriv`'s uid/gid/caps/label options bind the next word; the
    # rest are boolean (util-linux `setpriv --help` — Codex on #128,
    # round-31).
    b"setpriv": frozenset({b"--ambient-caps", b"--inh-caps",
                           b"--bounding-set", b"--ruid", b"--euid",
                           b"--rgid", b"--egid", b"--reuid",
                           b"--regid", b"--groups", b"--securebits",
                           b"--pdeathsig", b"--selinux-label",
                           b"--apparmor-profile"}),
    # `prlimit -o LIST` is its only separate-word operand — resource
    # limits take attached `[=lim]` (`--cpu 1` tries to exec `1`), and
    # `-p` query mode is in _WRAPPER_DESCRIBE (Codex on #128,
    # round-31 — verified live).
    b"prlimit": frozenset({b"-o", b"--output"}),
    b"setsid": frozenset(),
    b"nohup": frozenset(),
    b"command": frozenset(),
}
# Flags that make a wrapper never exec its tail — `command -v`/`-V`
# only describes a command (Devin Review on #1370); `setpriv --dump`
# prints state, and `prlimit -p` targets a pid — both reject a
# trailing COMMAND (Codex on #128, round-31 — verified live).
# `--help`/`--version` print and exit on every binary wrapper —
# verified live on coreutils + util-linux (Devin on #11, round-32).
_WRAPPER_DESCRIBE = {b"command": frozenset({b"-v", b"-V"}),
                    b"env": frozenset({b"--help", b"--version"}),
                    b"nohup": frozenset({b"--help", b"--version"}),
                    b"stdbuf": frozenset({b"--help", b"--version"}),
                    b"timeout": frozenset({b"--help", b"--version"}),
                    b"nice": frozenset({b"--help", b"--version"}),
                    # `-l`/`--list`, `-v`/`--validate` and `-e`/`--edit`
                    # never reach a trailing command — `-l` lists the
                    # privilege, `-v` exits with a usage error when a
                    # command follows, and `-e` edits the named files
                    # (verified live, round-48).
                    b"sudo": frozenset({b"-l", b"--list",
                                        b"-v", b"--validate",
                                        b"-e", b"--edit",
                                        b"-V", b"--version",
                                        # `-K`/`--remove-timestamp`
                                        # is terminal: a usage
                                        # error before any command
                                        # (sudo 1.9.9 — verified
                                        # live, round-70).
                                        b"-K",
                                        b"--remove-timestamp"}),
                    b"exec": frozenset({b"--help"}),
                    b"setsid": frozenset({b"-h", b"--help",
                                          b"-V", b"--version"}),
                    b"ionice": frozenset({b"-p", b"-P", b"-u",
                                          b"--pid",
                                          b"--process-group",
                                          b"--user",
                                          b"-h", b"--help",
                                          b"-V", b"--version"}),
                    b"taskset": frozenset({b"-p", b"--pid",
                                           b"-h", b"--help",
                                           b"-V", b"--version"}),
                    b"chrt": frozenset({b"-p", b"--pid",
                                        # `-m`/`--max` prints the
                                        # priority table and exits —
                                        # a trailing command never
                                        # runs (Codex on #1393,
                                        # round-58 — verified live).
                                        b"-m", b"--max",
                                        b"-h", b"--help",
                                        b"-V", b"--version"}),
                    b"unshare": frozenset({b"-h", b"--help",
                                           b"-V", b"--version"}),
                    b"setpriv": frozenset({b"-d", b"--dump",
                                           b"-h", b"--help",
                                           b"-V", b"--version"}),
                    b"prlimit": frozenset({b"-p", b"--pid",
                                           b"-h", b"--help",
                                           b"-V", b"--version"})}
# Boolean wrapper flags — no operand. Only wrappers with a fully
# enumerated GNU option set get an entry: an option word NOT in
# operand/describe/flags then provably aborts (`unshare --bogus sh`
# exits "unrecognized option" before the program runs — Codex on
# #1393, round-50 review — verified live). Wrappers absent here keep
# the permissive skip-anything behaviour.
_WRAPPER_FLAGS = {
    # util-linux setsid — every operational flag is boolean (`-c`/
    # `--ctty`, `-f`/`--fork`, `-w`/`--wait`); any other option aborts
    # before the program runs (`setsid --bogus sh` → "unrecognized
    # option" — Codex on #1393, round-54 review — verified live).
    b"setsid": frozenset({b"-c", b"--ctty",
                          b"-f", b"--fork",
                          b"-w", b"--wait"}),
    # util-linux unshare — `[=<file>]`-style optional-arg options sit
    # in _WRAPPER_OPTARG_FLAGS instead (an attached `=` binds, a
    # separate word stays positional).
    b"unshare": frozenset({b"--fork", b"--map-root-user",
                           b"--map-current-user", b"--keep-caps",
                           # `--map-auto` (2.39+), `--persistent` and
                           # `--cleanup` (2.40+) are booleans — newer
                           # util-linux versions than the host's still
                           # honor them
                           b"--map-auto", b"--persistent",
                           b"--cleanup",
                           b"-f", b"-r", b"-c"}),
    # util-linux nice — only `-n`/`--adjustment` (operand table),
    # `-N` legacy glued numerics (handled inline in
    # _wrapper_opt_class), and `--help`/`--version` exist; any other
    # option aborts "unrecognized option" before the command runs —
    # `nice --bogus sh` never reaches sh (Codex on #1393, round-63
    # review — verified live).
    b"nice": frozenset(),
    # util-linux chrt — boolean policy/sched flags (util-linux `chrt
    # --help`); `-T`/`-P`/`-D` are operands and `-p`/`-m` query modes
    # (their own tables). Any other option aborts "unrecognized
    # option" before the command runs — `chrt --bogus 0 sh` never
    # reaches sh (Codex on #1393, round-62 review — verified live).
    b"chrt": frozenset({b"-b", b"--batch", b"-d", b"--deadline",
                        b"-f", b"--fifo", b"-i", b"--idle",
                        b"-o", b"--other", b"-r", b"--rr",
                        b"-R", b"--reset-on-fork",
                        b"-a", b"--all-tasks",
                        b"-v", b"--verbose"}),
    # util-linux taskset — `-a`/`--all-tasks` is the only boolean
    # flag (`-c`/`--cpu-list` is special-cased in
    # _wrapper_opt_class; `-p` is a query mode). `taskset --bogus`
    # aborts before the command (Codex on #1393, round-62 review —
    # verified live).
    b"taskset": frozenset({b"-a", b"--all-tasks"}),
    # util-linux ionice — `-t`/`--ignore` is the only boolean flag
    # (`-c`/`-n` are operands, `-p`/`-P`/`-u` query modes). Same
    # "unrecognized option" abort (Codex on #1393, round-62 —
    # verified live).
    b"ionice": frozenset({b"-t", b"--ignore"}),
    # sudo 1.9 — every operational flag is boolean (the `-l`/`-v`/
    # `-e`/`-V` describe modes and the operand options live in their
    # own tables; `--preserve-env=LIST` is the only optional-arg
    # form). Any other option aborts "invalid option" BEFORE the
    # command runs — `sudo -sx x` never reaches x (Codex on #130,
    # round-69 review — verified live).
    b"sudo": frozenset({b"-A", b"--askpass",
                        b"-b", b"--background",
                        b"-B", b"--bell",
                        b"-E",
                        b"-H", b"--set-home",
                        b"-i", b"--login",
                        # `-K`/`--remove-timestamp` is a TERMINAL
                        # mode like `-v` — `sudo -K sh x` prints
                        # usage and runs nothing (sudo 1.9.9 — Devin
                        # on #132, round-70 review — verified live).
                        # `-L` is not a sudo option at all in 1.9.9
                        # — "invalid option" abort (verified live).
                        # `-k` (reset the timestamp) still RUNS the
                        # command — stays a flag.
                        b"-k", b"--reset-timestamp",
                        b"-n", b"--non-interactive",
                        b"-P", b"--preserve-groups",
                        b"-S", b"--stdin",
                        b"-s", b"--shell"}),
}
# Wrapper flags whose argument is OPTIONAL and attached-only —
# `unshare --mount` (unshares mounts), `--mount=/tmp/m` (binds the
# persistence FILE), `--kill-child=SIGTERM`, `--mount-proc=/proc`, and
# the namespace shorts `-m`/`-u`/`-i`/`-n`/`-p`/`-U`/`-C`/`-T` (all
# `[=<file>]`); a following word is never consumed (util-linux
# `unshare --help` — Codex on #1393, round-50 review).
_WRAPPER_OPTARG_FLAGS = {
    b"unshare": frozenset({b"--mount", b"--uts", b"--ipc", b"--net",
                           b"--pid", b"--user", b"--cgroup",
                           b"--time", b"--kill-child",
                           b"--mount-proc",
                           b"-m", b"-u", b"-i", b"-n", b"-p",
                           b"-U", b"-C", b"-T"}),
    # `sudo --preserve-env=LIST` binds an attached env list; bare
    # `--preserve-env`/`-E` is a plain flag (sudo 1.9 — verified
    # live, round-69).
    b"sudo": frozenset({b"--preserve-env"}),
}


def _wrapper_opt_class(key: bytes, t: bytes):
    """Option class for wrapper `key` word `t`: "describe" (the wrapper
    never execs a trailing command), "operand_next" (binds the NEXT
    word), "operand_glued" (`-oVAL`/`--opt=VAL` carry it in-word), or
    None. GNU long options resolve any unambiguous PREFIX — `setpriv
    --rui` abbreviates `--ruid` and still consumes `1000`, while an
    ambiguous or unknown prefix errors and binds nothing (Devin on
    #1957, round-34 review — verified live). Glued shorts bind too:
    `prlimit -p1` is query mode — the trailing command never runs."""
    if not t.startswith(b"-") or t == b"-":
        return None
    if key == b"taskset":
        # util-linux binds `-c`/`--cpu-list` ONLY as a separate
        # operand — `-c0` exits "invalid option" and `--cpu-list=0`
        # "doesn't allow an argument", both before the command runs
        # (Codex on #1393, round-52 review — verified live). Long
        # prefixes like `--cpu` still abbreviate normally.
        if t in (b"-c", b"--cpu-list"):
            return "operand_next"
        tn = t.split(b"=", 1)[0]
        if (t.startswith(b"--cpu-list=")
                or (t.startswith(b"-c")
                    and not t.startswith(b"--"))
                or (t.startswith(b"--") and b"=" in t
                    and b"--cpu-list".startswith(tn))):
            # Any abbreviated `--cpu…=LIST` binds its arg inline and
            # still aborts "doesn't allow an argument" (`taskset
            # --cpu=0` — Devin on #1959, round-61 — verified live).
            return "describe"
    if (key == b"nice" and len(t) > 2 and t[1] in (43, 45)
            and t[2:].isdigit()):
        # `nice -+N`/`- -N` signed legacy adjustment — still runs the
        # command (Devin on #1393, round-64 review — verified live).
        return "operand_glued"
    if key == b"nice" and len(t) > 1 and t[1:].isdigit():
        # util-linux `nice -N` is the legacy glued ADJUSTMENT — `nice
        # -5 sh` still runs sh; it isn't an unknown option (Codex on
        # #1393, round-63 review — verified live).
        return "operand_glued"
    vals = _WRAPPER_OPT_OPERAND.get(key, frozenset())
    desc = _WRAPPER_DESCRIBE.get(key, frozenset())
    flags = _WRAPPER_FLAGS.get(key, frozenset())
    oflags = _WRAPPER_OPTARG_FLAGS.get(key, frozenset())
    # A wrapper with a fully enumerated option set aborts on anything
    # unrecognised — `unshare --bogus` exits before the program runs
    # (Codex on #1393, round-50 review — verified live). Wrappers
    # without a flag table keep the permissive skip.
    strict = key in _WRAPPER_FLAGS or key in _WRAPPER_OPTARG_FLAGS
    if t.startswith(b"--"):
        name = t.split(b"=", 1)[0]
        pool = vals | desc | flags | oflags
        if name in pool:
            resolved = name
        else:
            uniq = {o for o in pool if o.startswith(name)}
            if len(uniq) != 1:
                return "describe" if strict else None
            resolved = next(iter(uniq))
        if resolved in desc:
            return "describe"
        if resolved in oflags:
            # `[=file]`-style optional arg — an attached `=` binds, a
            # separate word stays positional (`unshare --mount=/x`,
            # `--kill-child=SIGTERM` — verified live).
            return "operand_glued" if b"=" in t else None
        if resolved in flags:
            # A pure flag + `=` aborts "doesn't allow an argument"
            # (`unshare --map-root-user=x` — verified live).
            return "describe" if b"=" in t else None
        return "operand_glued" if b"=" in t else "operand_next"
    if len(t) > 2:
        head2 = t[:2]
        if head2 in desc:
            return "describe"
        if head2 in vals:
            return "operand_glued"
        if not strict:
            return None
        # Cluster scan — `-fm` is `-f` + `-m`; an optional-arg letter
        # swallows the rest of the word (`-mfoo` = `-m` + file `foo`),
        # a required-operand letter binds it or the next word, and an
        # unknown letter aborts (`unshare -y` — verified live).
        j = 1
        while j < len(t):
            c2 = b"-" + t[j:j + 1]
            if c2 in desc:
                return "describe"
            if c2 in vals:
                return ("operand_glued" if j + 1 < len(t)
                        else "operand_next")
            if c2 in oflags:
                return None            # rest of word = optional arg
            if c2 in flags:
                j += 1
                continue
            return "describe"          # unknown letter — aborts
        return None
    if t in desc:
        return "describe"
    if t in vals:
        return "operand_next"
    if strict and t not in flags and t not in oflags:
        return "describe"              # unknown single letter — aborts
    return None


def _wrapper_opt_name(key: bytes, t: bytes) -> bytes:
    """The resolved operand-option name for token `t` — exact or unique
    long abbreviation, else the first two bytes (`-n`, `-c`)."""
    if not t.startswith(b"--"):
        return t[:2]
    tn = t.split(b"=", 1)[0]
    pool = _WRAPPER_OPT_OPERAND.get(key, frozenset())
    if tn in pool:
        return tn
    cands = [o for o in pool if o.startswith(tn)]
    return cands[0] if len(cands) == 1 else tn


def _wrapper_opt_value(key: bytes, t: bytes):
    """(opt_name, glued_value) for an operand-bearing option word —
    the cluster-aware form of `_wrapper_opt_name(key, t)` + `t[2:]`:
    a `-HC2` cluster binds `-C`'s operand to `2`, not `-H`'s to `C2`
    (`sudo -HC2` aborts "-C must be >= 3" — Devin on #1428, round-75
    review — verified live). `glued_value` None means the operand
    binds the NEXT word. Returns (name, None) when no operand letter
    is found — callers only reach this when _wrapper_opt_class says
    an operand binds."""
    if len(t) > 2 and not t.startswith(b"--"):
        vals = _WRAPPER_OPT_OPERAND.get(key, frozenset())
        flags = _WRAPPER_FLAGS.get(key, frozenset())
        j = 1
        while j < len(t):
            c = b"-" + t[j:j + 1]
            if c in vals:
                return c, (t[j + 1:] if j + 1 < len(t) else None)
            if c in flags:
                j += 1
                continue
            # desc/oflags/unknown letters never reach a vals letter —
            # the class scan already aborted or consumed the tail.
            break
        return _wrapper_opt_name(key, t), None
    if t.startswith(b"--") and b"=" in t:
        return _wrapper_opt_name(key, t), t.split(b"=", 1)[1]
    return _wrapper_opt_name(key, t), None


def _wrapper_bad_value(key: bytes, opt: bytes, val: bytes) -> bool:
    """True when a wrapper option's operand VALUE makes the whole
    command abort before the wrapped program runs — `nice -n 5.5`
    ("invalid adjustment"), `nice --adjustment=5.5`, `ionice -c -5`
    ("unknown scheduling class"), `ionice -n x` ("invalid class
    data argument") — all verified live, round-67. Numeric operands
    that PARSE but fail at the syscall (`nice -n -5` unprivileged,
    `ionice -n -1`, `ionice -c 1`) still count as runs — the
    resolver models reachability, not the kernel's verdict."""
    if key == b"nice" and opt in (b"-n", b"--adjustment"):
        return re.fullmatch(rb"[+-]?[0-9]+", val) is None
    if key == b"ionice":
        if opt in (b"-c", b"--class"):
            return val not in (b"0", b"1", b"2", b"3",
                               b"idle", b"best-effort", b"realtime",
                               b"none")
        if opt in (b"-n", b"--classdata"):
            return re.fullmatch(rb"[+-]?[0-9]+", val) is None
    if key == b"sudo" and opt in (b"-C", b"--close-from"):
        # `-C`/`--close-from` must be a number in 3..INT_MAX — `-C 2`,
        # `-C0`, `-C x`, `--close-from=2` abort "must be a number >= 3"
        # and `2147483648`+ hits strtonum ERANGE, before the command
        # runs; leading-zero pads still parse (sudo 1.9.9 — Devin +
        # CodeRabbit on #132/#1961/#16, round-70/71 review — verified
        # live). Significant-digit count, not int(val): a >4300-digit
        # operand would raise ValueError and crash the scan.
        # strtol accepts leading whitespace and a sign: `-C ' 3'` and
        # `-C +3` both run (CodeRabbit on #1961, round-74 review —
        # verified live); `-3` still fails the <3 bound below.
        v2 = val.lstrip()
        if v2[:1] == b"+":
            v2 = v2[1:]
        if re.fullmatch(rb"[0-9]+", v2) is None:
            return True
        sig = v2.lstrip(b"0") or b"0"
        return len(sig) > 10 or int(sig) < 3 or int(sig) > 2147483647
    return False


# Heads whose output provably does NOT carry the input stream — a pipe
# into one ends the chain without executing anything downstream: `cat x
# | wc -l | sh` feeds sh a line count, not the script (Devin on #123).
# Kept to commands that REPLACE the stream: digest/count/printer tools.
# Filters and transformers (grep/sed/awk/tr/sort/uniq/tee/…) still emit
# script content — they are NOT here, so the walk continues past them.
_STDIN_SINK_HEADS = frozenset({
    b"wc", b"md5sum", b"sha1sum", b"sha224sum", b"sha256sum",
    b"sha384sum", b"sha512sum", b"b2sum", b"cksum", b"sum",
    b"echo", b"printf", b"yes", b"true", b"false", b"sleep",
    b"date", b"seq", b"pwd", b"uname", b"hostname", b"cal", b"factor",
    b"expr", b"env", b"printenv",
})
# Sink heads that EMIT their argv on stdout — a substitution inside
# their arguments re-reads the pipe and re-emits it downstream, so
# `cat x | echo "$(cat)" | sh` executes x despite the echo head
# (Devin on #1374, round-9 review). `expr` echoes a non-numeric
# operand; the other sinks interpret argv as filenames/values.
_STDIN_EMIT_HEADS = frozenset(
    {b"echo", b"printf", b"yes", b"expr", b"date"})
# `date` joins the emit heads: its FORMAT operand is echoed verbatim
# — `date "+$(cat x)" | sh` executes x's content (CodeRabbit on #1955,
# round-10 review).
# grep long options whose required operand may be a separate word —
# `grep --regexp -q` makes `-q` the PATTERN, not quiet mode (Devin +
# CodeRabbit on #1374/#127/#9, round-9 review). Glued `--opt=val`
# forms carry their operand inline and consume nothing.
_GREP_OPERAND_OPTS = frozenset({
    b"--regexp", b"--file", b"--max-count", b"--after-context",
    b"--before-context", b"--context", b"--binary-files",
    b"--directories", b"--devices", b"--include", b"--exclude",
    b"--exclude-from", b"--exclude-dir", b"--label",
    b"--group-separator",
})
_ASSIGN_WORD = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*=")
# Interpreter options whose OPERAND is the program — `sh -c 'x'` and
# `python -c 'x'` never read stdin, so piping a script into them is inert
# (Devin Review on #1953). `-e` means errexit for shells but the eval
# operand for perl/ruby/node/lua, so the table is per-head. `python -m`
# takes its program from the named module (`python -m json.tool` parses
# the pipe as DATA), so it ends the chain the same way — EXCEPT for
# the exec/transform modules classified by _py_module_verdict below.
_EXEC_OPERAND_FLAGS = {
    b"sh": frozenset({b"-c"}), b"bash": frozenset({b"-c"}),
    b"dash": frozenset({b"-c"}), b"zsh": frozenset({b"-c"}),
    b"ksh": frozenset({b"-c"}), b"ash": frozenset({b"-c"}),
    b"python": frozenset({b"-c", b"-m"}),
    b"perl": frozenset({b"-e", b"-E"}),
    b"ruby": frozenset({b"-e"}),
    b"node": frozenset({b"-e", b"--eval", b"-p", b"--print"}),
    b"bun": frozenset({b"-e", b"--eval", b"-p", b"--print"}),
    b"php": frozenset({b"-r", b"-f"}),
    b"lua": frozenset({b"-e"}),
    b"tclsh": frozenset(),
}

# Program-flag heads: options that consume the NEXT word, so they may
# sit between the program flag and its operand (`bash -O extglob -c
# 'P'`, `python -X dev -c 'P'` — Devin on #11, round-32 — verified
# live; `dash -O` is NOT an option and errors out, so it stays
# absent; `perl -x` takes its script, not a value).
_EXEC_VALUE_OPTS = {
    b"bash": frozenset({b"-O", b"-o"}),
    b"sh": frozenset({b"-o"}), b"dash": frozenset({b"-o"}),
    b"zsh": frozenset({b"-o"}), b"ksh": frozenset({b"-o"}),
    b"ash": frozenset({b"-o"}),
    b"python": frozenset({b"-X", b"-W",
                          b"--check-hash-based-pycs"}),
    b"perl": frozenset({b"-I", b"-M", b"-m"}),
    b"ruby": frozenset({b"-I", b"-r"}),
    b"node": frozenset({b"-r", b"--require", b"--import"}),
    b"bun": frozenset({b"-r", b"--require", b"--preload"}),
    b"php": frozenset({b"-d", b"-c"}),
    b"lua": frozenset({b"-l"}),
}
# A positional expansion inside a `-c` program text — its content can
# reach stdout (`bash -c 'printf %s "$0"' "$(cat x)" | sh` — Devin on
# #11, round-32 — verified live).
_POS_REF = re.compile(rb"\$\{?[0-9@*]")
# Shell heads whose `-c` program text can reference positional
# parameters ($0…); other interpreters name argv differently
# (sys.argv, $ARGV) and are out of scope.
_SHELL_PROG_HEADS = frozenset(
    {b"sh", b"bash", b"dash", b"zsh", b"ksh", b"ash"})


def _prog_capture_role(win: bytes, words: list, hi: int, rel: int,
                       flags: frozenset, key: bytes) -> str | None:
    """Role of the substitution at `rel` under a program-flag head:
    "program" — it IS the flag's own operand (executed as code);
    "emit" — a positional ($0…) the `-c` program text may forward to
    stdout; None — data (Devin on #11, round-32)."""
    valopts = _EXEC_VALUE_OPTS.get(key, frozenset())
    k = next((i for i, w in enumerate(words)
              if w[0] <= rel < w[1]), None)
    if k is None:
        return None
    j = hi + 1
    while j <= k:
        t = _word_text(win[words[j][0]:words[j][1]])
        if j == k:
            return ("program" if any(t.startswith(f) for f in flags)
                    else None)
        if t in flags:
            # Options (and their value words) may sit between the flag
            # and its operand (`bash -O extglob -c 'P'`).
            m = j + 1
            while m < k:
                tm = _word_text(win[words[m][0]:words[m][1]])
                if tm in valopts:
                    m += 2
                    continue
                if not tm.startswith(b"-"):
                    break
                m += 1
            if m == k:
                return "program"
            # The capture is a positional AFTER the program operand —
            # its content executes only when the program text forwards
            # positionals to stdout (`bash -c 'printf %s "$0"' "$(cat
            # x)" | sh` — verified live).
            if (m < k and key in _SHELL_PROG_HEADS
                    and _POS_REF.search(
                        _word_text(win[words[m][0]:words[m][1]]))):
                return "emit"
            return None
        if not t.startswith(b"-"):
            return None  # an operand ends option parsing
        j += 2 if t in valopts else 1
    return None


def _unquoted_herestring(seg: bytes) -> bool:
    """`<<<` at top level of `seg` — outside quotes, parens, and
    backticks (a `<<<` inside `$(…)` is the INNER body's own
    redirect)."""
    i, depth = 0, 0
    in_s = in_d = in_bt = False
    while i < len(seg):
        c = seg[i:i + 1]
        if in_s:
            if c == b"'":
                in_s = False
        elif in_bt:
            if c == b"`":
                in_bt = False
            elif c == b"\\":
                i += 1
        elif in_d:
            if c == b'"':
                in_d = False
            elif c == b"\\":
                i += 1
        elif c == b"'":
            in_s = True
        elif c == b'"':
            in_d = True
        elif c == b"`":
            in_bt = True
        elif c == b"\\":
            i += 1
        elif c == b"(":
            depth += 1
        elif c == b")":
            depth = max(0, depth - 1)
        elif c == b"<" and depth == 0 and seg[i:i + 3] == b"<<<":
            return True
        i += 1
    return False


def _herestring_pos(swin: bytes, words: list, rel: int) -> bool:
    """True when position `rel` in `swin` lies inside a `<<<`
    here-string target — its expansion feeds the head's fd0 instead of
    the pipe, so a passthrough head emits it (`cat <<<"$(echo x)"` —
    Devin on #11, round-33 review — verified live)."""
    scratch = _fresh_fds()
    pending = False
    for w in words:
        raw = swin[w[0]:w[1]]
        if pending:
            # This word is the `<<<` target — `rel` must sit inside
            # it; a later word is a separate operand.
            return w[0] <= rel < w[1]
        _t, pend = _word_redirects(raw, scratch)
        if w[0] <= rel < w[1]:
            # `<<<tgt` glued — an unquoted `<<<` anywhere before the
            # position opens the target the position sits in.
            return _unquoted_herestring(raw[:rel - w[0]])
        pending = (pend is not None and pend[0] == 0
                   and pend[1] in ("file", "hdoc")
                   and _unquoted_herestring(raw))
    # `rel` fell past every word — a pending `<<<` means the target is
    # whatever follows, typically the `$(` _cmd_window cut away.
    return pending


def _passthrough_emit_herestring(skey: bytes, swin: bytes,
                                 words: list, hi: int, rel: int) -> bool:
    """True when a passthrough head emits the `<<<` target containing
    `rel` — `cat <<<"$(echo x)"` feeds the here-string to fd0 and the
    head echoes it. `tee` reads stdin regardless of file operands;
    `cat`/`pv` only when no file operand replaces the stdin feed
    (Devin on #11, round-33 review — verified live)."""
    if skey not in _PIPE_PASSTHRU:
        return False
    if not _herestring_pos(swin, words, rel):
        return False
    if skey == b"tee":
        return True
    sargs: list = []
    scratch = _fresh_fds()
    pend = None
    subs = {a: b for a, b in _substitution_spans(swin)}
    for w in words[hi + 1:]:
        raw = _fold_span_arg(swin, w, subs)
        if raw is None:
            continue
        if pend is not None:
            pend = None
            continue
        at, pend = _word_redirects(raw, scratch)
        # A quoted EMPTY operand is a real argv member (`sed -e ''`
        # binds an empty program — verified live); a pure redirect
        # word (`>f`, `2>&1`) has a non-empty unquoted canon, which is
        # how `b""` from a redirect is told apart (Codex on #1393,
        # round-68 review).
        if at or _word_unquote(raw)[0] == b"":
            sargs.append(at)
    sops = _reader_operands(skey, sargs)
    return (sops is not None
            and all(_operand_feeds_stream(o) for o in sops))


# `-m` modules that run stdin as PROGRAM text — `python -m code` and
# `python -m asyncio` open a REPL over the pipe. Everything else with a
# `-m` entry point parses stdin as DATA (`-m` is a sink for them):
# verified against the stdlib — `bz2`/`lzma`/`zlib`/`binascii` have no
# stdin filter entry point, `pdb` requires a program argv, `idlelib`
# never touches stdin (Devin + CodeRabbit on the round-7 review).
_PYTHON_STDIN_EXEC = frozenset({b"code", b"asyncio"})
# `-m` modules that TRANSFORM stdin to stdout. Encoding (`base64`,
# `uu`, `gzip` compression) emits non-executable bytes — a downstream
# `sh` can't run them, so encode mode is a SINK. Decoding emits the
# ORIGINAL stream — program text a downstream interpreter executes
# (`python -m base64 -d | sh`) — so decode mode is "other" and the pipe
# walk continues (Devin on #8, CodeRabbit on #125, round-7 review).
_PYTHON_STDIN_TRANSFORM = frozenset({b"base64", b"quopri", b"uu", b"gzip"})
# Codec flag tables are PER MODULE — `gzip` rejects `-u` while `base64`
# decodes with it, and the modules abort on an unrecognized flag
# before emitting anything (Codex on #127, round-10 review).
_PY_MODULE_DECODE = {
    b"base64": frozenset({b"-d", b"-u"}),
    b"quopri": frozenset({b"-d"}),
    b"uu": frozenset({b"-d", b"--decode"}),
    b"gzip": frozenset({b"-d", b"--decompress"}),
}
# Only non-direction, non-aborting flags live here — `-e` is NOT a
# quopri option (getopt aborts), uu's `-t` aborts over stdin, and
# `-h`/`--help` print usage and exit (Devin + CodeRabbit on #127/#1380,
# round-11 review).
_PY_MODULE_FLAGS = {
    b"base64": frozenset({b"-d", b"-e", b"-u"}),
    b"quopri": frozenset({b"-d", b"-t"}),
    b"uu": frozenset({b"-d", b"--decode"}),
    b"gzip": frozenset({b"-d", b"--decompress", b"--fast", b"--best"}),
}
# getopt-driven modules cluster short flags (`-du` decodes); argparse
# modules (gzip, uu) do not (Codex on #1374, round-9 review). Cluster
# letters apply IN ORDER with last-mode-wins (`base64 -ed` decodes,
# `-de` encodes — Devin on #1380/#1957, round-11 review). `-e` is not
# a quopri option at all (getopt aborts on it), so quopri's cluster
# alphabet is `dt` only.
_PY_MODULE_CLUSTER = {b"base64": frozenset(b"deu"),
                      b"quopri": frozenset(b"dt")}
_PY_MODULE_CLUSTER_DECODE = {b"base64": frozenset(b"du"),
                             b"quopri": frozenset(b"d")}
_PY_MODULE_CLUSTER_ENCODE = {b"base64": frozenset(b"e")}
# Direction flags are last-wins too — `base64 -d -e` ENCODES (the pipe
# becomes ciphertext — a sink), `-e -d` decodes (Devin on #1380/#1957,
# round-11 review).
_PY_MODULE_ENCODE = {
    b"base64": frozenset({b"-e"}),
    b"gzip": frozenset({b"--fast", b"--best"}),
}
# Flags that ABORT the module before stdin is read: `-h`/`--help` print
# usage and exit (all four modules), and uu's `-t`/`--text` exits with
# "cannot do -t to stdout/from stdin" whenever the pipe would be the
# input (verified on 3.12 — CodeRabbit on #127, round-11 review).
_PY_MODULE_HELP = frozenset({b"-h", b"--help"})
_PY_MODULE_ABORT = {b"uu": frozenset({b"-t", b"--text"})}
# argparse/optparse modules resolve unique LONG-option prefixes —
# `python -m uu --de` decodes, `gzip --decomp` decompresses (CodeRabbit
# on #127, round-11 review). getopt modules (base64, quopri) have no
# long options at all — `--decode` there is an unrecognized flag.
_PY_MODULE_LONGS = {
    b"uu": frozenset({b"--decode", b"--text", b"--help"}),
    b"gzip": frozenset({b"--decompress", b"--fast", b"--best",
                        b"--help"}),
}
# Operand-position `-` reads the pipe in all four modules — verified:
# `python -m gzip -d -` decodes stdin, `python -m uu -d -` uudecodes it,
# base64 (first operand only; extras ignored) and quopri/gzip (iterate
# operands, so ANY `-` re-reads stdin even after a file — `quopri -d
# missing -` and `gzip -d f.gz -` both decode the pipe; Codex +
# CodeRabbit + Devin on #127/#9/#1380/#1957, round-12 review).
_PY_MODULE_STDIN_DASH = frozenset(
    {b"base64", b"quopri", b"gzip", b"uu"})
# getopt modules stop option parsing at the FIRST positional —
# `base64 -d - -e` treats `-e` as a second operand and still decodes
# stdin (verified); argparse modules (gzip, uu) keep parsing options
# after operands.
_PY_MODULE_GETOPT = frozenset({b"base64", b"quopri"})
# Modules that iterate EVERY operand — a `-` at any operand position
# reads the pipe even after file operands. base64 reads only its FIRST
# operand; uu's second operand is the output file (bytes diverted).
_PY_MODULE_ITER_OPS = frozenset({b"quopri", b"gzip"})


def _py_module_verdict(mod: bytes, rest_words: list, sub: bytes) -> str:
    """Verdict for `python -m MOD <rest>` — "exec" when stdin IS the
    program, "other" when decode mode emits the original stream on the
    pipe, else "sink".

    The rest_words are the MODULE's argv, not python's: a `--` ends
    option parsing (`base64 -d -- -` still decodes stdin), redirect
    words are folded away instead of parsed as operands (`python -m
    base64 -d 2>/dev/null` decodes, `0<&0` is a self-dup — Codex +
    Devin on #127/#1380/#1957, round-11 review), positional files end
    the pipe as input, and direction flags last-win (`-d -e` encodes).
    """
    top = mod.split(b".")[0]
    if top in _PYTHON_STDIN_EXEC:
        return "exec"
    if top not in _PYTHON_STDIN_TRANSFORM:
        return "sink"
    flags = _PY_MODULE_FLAGS[top]
    decode = _PY_MODULE_DECODE[top]
    encode = _PY_MODULE_ENCODE.get(top, frozenset())
    abort = _PY_MODULE_ABORT.get(top, frozenset())
    longs = _PY_MODULE_LONGS.get(top, frozenset())
    cluster = _PY_MODULE_CLUSTER.get(top, frozenset())
    cl_dec = _PY_MODULE_CLUSTER_DECODE.get(top, frozenset())
    cl_enc = _PY_MODULE_CLUSTER_ENCODE.get(top, frozenset())
    scratch = _fresh_fds()  # redirect words fold here — never operands
    pending = None
    mode = None          # "dec"/"enc" — codec direction, last-wins
    # a `--` word — or, for getopt modules, the first operand
    opts_done = False
    positional = 0
    stdin_live = False   # a `-` operand names the pipe
    getopt = top in _PY_MODULE_GETOPT
    saw_dec = saw_t = saw_compress = False
    for w in rest_words:
        raw = sub[w[0]:w[1]]
        if pending is not None:
            pending = None  # a split redirect's target — not an operand
            continue
        t, pending = _word_redirects(raw, scratch)
        if not t:
            continue  # pure redirect word (`2>/dev/null`, `0<&0`)
        if t == b")":
            # An unquoted group closer ends the stage — it is not an
            # operand (`( cat x | python -m base64 -d ) | sh` — Codex
            # on #1957, round-29 review — verified live).
            break
        if (not opts_done and not (getopt and positional)
                and t.startswith(b"-") and t != b"-"):
            if t == b"--":
                opts_done = True
                continue
            if t in _PY_MODULE_HELP or t in abort:
                return "sink"  # exits before the pipe is read
            if t in decode:
                mode = "dec"
                saw_dec = True
                continue
            if t in encode:
                mode = "enc"
                saw_compress |= top == b"gzip"
                continue
            if t in flags:
                saw_t |= top == b"quopri" and t == b"-t"
                continue
            if longs and t.startswith(b"--"):
                cand = [o for o in longs if o.startswith(t)]
                if len(cand) != 1:
                    return "sink"  # ambiguous/unknown — module aborts
                c0 = cand[0]
                if c0 in _PY_MODULE_HELP or c0 in abort:
                    return "sink"
                if c0 in decode:
                    mode = "dec"
                    saw_dec = True
                elif c0 in encode:
                    mode = "enc"
                    saw_compress |= top == b"gzip"
                continue
            if (len(t) > 2 and t[1:2] != b"-"
                    and all(c in cluster for c in t[1:])):
                for c in t[1:]:  # getopt applies letters in order
                    if c in cl_dec:
                        mode = "dec"
                        saw_dec = True
                    elif c in cl_enc:
                        mode = "enc"
                    elif top == b"quopri" and c == 0x74:  # 't'
                        saw_t = True
                continue
            return "sink"  # invalid flag — the module aborts
        # A positional operand — a FILE the module reads, or `-` for
        # the pipe. getopt stops option parsing at the first operand
        # (`base64 -d - -e` decodes stdin; Codex on #9, round-12).
        # An fd-path operand names the pipe too — `python -m base64 -d
        # /dev/stdin` decodes it (Codex on #1957, round-14 review).
        positional += 1
        if getopt:
            opts_done = True
        if top == b"gzip" and t != b"-":
            # `python -m gzip` iterates its positional operands in
            # order: a `-` first emits decoded stdin to stdout even
            # when a LATER operand aborts (`gzip -d - bad` — Devin on
            # #1382/#1957, round-21 review), and a valid *.gz name is
            # decompressed then parsing continues (`gzip -d f.gz -`
            # still reads the pipe; CodeRabbit on #128, round-21).
            # Only an invalid operand ends the stream.
            if not t.endswith(b".gz"):
                if mode != "dec":
                    # Compress mode accepts ANY filename operand —
                    # `gzip bad` compresses it; keep scanning, a later
                    # `-` still reads the pipe and emits TRANSFORMED
                    # bytes (Devin on #128, round-22 review).
                    continue
                return "other" if stdin_live else "sink"
            continue
        if _operand_feeds_stream(t):
            # `-`/fd-path, or a `<(BODY)` process substitution whose
            # inner command re-reads the upstream pipe into an fd the
            # decoder consumes (Codex on #1957, round-19 review).
            stdin_live = True
            continue
        if top in _PY_MODULE_ITER_OPS:
            continue  # iterates operands; a later `-` still reads stdin
        if top == b"base64" and positional > 1:
            continue  # base64 uses only its FIRST operand
        return "sink"
    if mode != "dec":
        return "sink"
    # Mutually-exclusive co-occurrences abort the module before the
    # pipe is read: `quopri -d -t` (cluster `-dt` too) and gzip
    # `--fast`/`--best` together with `-d`/`--decompress` (verified).
    if saw_t and saw_dec:
        return "sink"
    if saw_compress and saw_dec:
        return "sink"
    # No operand at all means stdin for every one of the four modules
    # (verified: `gzip -d`, `uu -d`, `base64 -d`, `quopri -d` all read
    # the pipe); a `-` operand names it explicitly.
    return "other" if not positional or stdin_live else "sink"


def _effective_head(words: list, win: bytes) -> int | None:
    """Index of the effective command word — past `VAR=value` assignments
    and wrapper heads (env/sudo/command/…) with their operands. -1 for a
    describe-only `command -v`/`-V`; None when nothing is a head.

    Leading redirect words are skipped — `0<&0 sh` runs `sh`, not the
    redirect (a bare `<`/`>` operator's target sits in the NEXT word).
    Callers fold the same words into their fd map for the binding's
    effect (Codex on #1957, round-15 review)."""
    i = 0
    redir_scratch = _fresh_fds()
    redir_pend = None
    while i < len(words):
        text = _word_text(win[words[i][0]:words[i][1]])
        if redir_pend is not None:
            redir_pend = None
            i += 1
            continue
        _at, redir_pend = _word_redirects(
            win[words[i][0]:words[i][1]], redir_scratch)
        if not _at:
            i += 1
            continue
        if _ASSIGN_WORD.match(text):
            i += 1
            continue
        key = _command_key(win[words[i][0]:words[i][1]])
        if key in (b"{", b"}", b""):
            # A bare group opener/closer can't head a command — `{`
            # splits off as its own word (unlike `(`, which glues
            # onto the head) — `{ echo bash x; } | sh` resolves to
            # echo (Devin on #132, round-82 — verified live).
            i += 1
            continue
        if key in _EXEC_WRAPPERS:
            i += 1
            pos_skip = _WRAPPER_POS_SKIP.get(key, 0)
            while i < len(words):
                t = _word_text(win[words[i][0]:words[i][1]])
                if redir_pend is not None:
                    redir_pend = None
                    i += 1
                    continue
                _at2, redir_pend = _word_redirects(
                    win[words[i][0]:words[i][1]], redir_scratch)
                if not _at2:
                    i += 1
                    continue
                if _ASSIGN_WORD.match(t):
                    i += 1
                    continue
                if t.startswith(b"-"):
                    if t == b"--":
                        # End-of-options — the next word is the
                        # wrapped argv[0] (`unshare -- sh x` runs sh —
                        # Devin on #1393, round-51 review, verified
                        # live).
                        i += 1
                        break
                    cls = _wrapper_opt_class(key, t)
                    if key == b"taskset" and cls == "operand_next":
                        # `taskset -c/--cpu*/-c LIST cmd` — the mask
                        # came via ANY cpu-list spelling (unique
                        # prefixes like `--cpu` abbreviate normally —
                        # Devin on #1959, round-61 review, verified
                        # live), so the NEXT positional is the
                        # command. `taskset MASK cmd` still skips it.
                        pos_skip = 0
                    if cls == "describe":
                        return -1
                    if cls == "operand_next":
                        if i + 1 >= len(words):
                            i += 1
                            continue
                        _na, _np = _word_redirects(
                            win[words[i + 1][0]:words[i + 1][1]],
                            _fresh_fds())
                        if not _na:
                            # A redirect word is never the operand —
                            # `unshare --setuid >/dev/null sh` leaves
                            # --setuid with no arg: the option parse
                            # fails and the wrapped command never
                            # runs (Codex on #1393, round-65 review —
                            # verified live).
                            return -1
                        nm2, _gv2 = _wrapper_opt_value(key, t)
                        if _wrapper_bad_value(
                                key, nm2, _operand_text(_na)):
                            # A bad operand value aborts before the
                            # wrapped program (`nice -n 5.5 sh`,
                            # `ionice -c -5 sh` — round-67, verified
                            # live).
                            return -1
                        i += 2
                    else:
                        if cls == "operand_glued":
                            nm3, gv3 = _wrapper_opt_value(key, t)
                            if (gv3 is None and b"=" in t):
                                gv3 = t.split(b"=", 1)[1]
                            if (gv3 is None
                                    and not t.startswith(b"--")):
                                gv3 = t[2:]
                            if _wrapper_bad_value(
                                    key, nm3, gv3 or b""):
                                return -1
                        i += 1
                    continue
                if pos_skip:
                    # A wrapper's own leading operand (timeout's
                    # DURATION) — the wrapped command starts after it.
                    pos_skip -= 1
                    i += 1
                    continue
                break
            continue
        return i
    return None


# Pipe-reading heads counted INSIDE an emit head's substitution arg —
# `echo "$(cat)"` forwards upstream bytes down the pipe; `echo
# "$(printf foo)"` emits only its own text (Devin + CodeRabbit on
# #127/#1380/#1957, round-11 review). Presence counts for every reader
# except `cat`, which needs its operand checked (`$(cat f)` reads f,
# not the pipe; a file operand only over-blocks, which is safe).
_EMIT_PIPE_READERS = frozenset(
    b"head tail tee tac rev dd sort uniq cut paste fold nl tr sed awk "
    b"perl python python3 ruby node php lua sh bash zsh dash ksh ash "
    b"jq yq grep egrep fgrep zgrep rg base64 fmt column xxd od sponge "
    b"xargs bc dc expand unexpand comm join split pr gzip gunzip zcat "
    b"bzip2 bunzip2 bzcat xz unxz xzcat lz4 zstd tar strings iconv "
    b"diff cmp patch csplit tsort colrm col hexdump hd wc cksum "
    b"md5sum sha1sum sha256sum sha512sum b2sum sum uudecode uuencode "
    b"openssl gpg read mapfile readarray".split())
# Command separators inside a substitution body — each starts a NEW
# command whose own head must be identified before a reader name in it
# counts (`$(printf cat)` emits the text `cat`, it never reads the
# pipe — Devin + CodeRabbit on #1380/#1957, round-12 review). Newlines
# separate commands too (`$(printf safe\ncat)` runs cat — round-13
# consumer reviews). A bare `&` IS a background separator, but the
# `<&0`/`>&2`/`&>f`/`|&`/`&&` forms are redirect or pipeline operators
# that must stay glued (Codex on #127/#1380/#1957, round-14 review).
# Separators inside quotes are literal text — `$(printf 'a;cat')`
# prints one string, it does not run `cat` (Devin on #127/#1380,
# round-14 review) — so the split is a scanner, not a regex.
def _sub_cmd_seps(a: bytes):
    """Yield (start, end, kind) separators inside substitution body `a`.

    kind `b"|"` marks a pipe continuation (`|` or `|&` — the next
    region reads THIS region's output); any other kind is a command
    boundary (`;`, `&&`, `||`, bare `&`, backtick, newline, `$(`) whose
    next region is a fresh command on the upstream pipe. A `|` glued to
    `>` (`>|` noclobber) is a redirect, not a pipe."""
    in_s = in_d = esc = False
    i = 0
    n = len(a)
    while i < n:
        c = a[i]
        if esc:
            esc = False
            i += 1
            continue
        if c == 0x5C and not in_s:
            esc = True
            i += 1
            continue
        if in_s:
            if c == 0x27:
                in_s = False
            i += 1
            continue
        if c == 0x27:
            in_s = True
            i += 1
            continue
        if c == 0x22:
            in_d = not in_d
            i += 1
            continue
        if in_d:
            # Inside "..." only a substitution still executes —
            # separators stay literal.
            if a[i:i + 2] == b"$(":
                yield i, i + 2, b"$("
                i += 2
                continue
            if c == 0x60:
                yield i, i + 1, b"`"
            i += 1
            continue
        if a[i:i + 2] == b"$(":
            yield i, i + 2, b"$("
            i += 2
            continue
        if a[i:i + 2] in (b"&&", b"||"):
            yield i, i + 2, a[i:i + 2]
            i += 2
            continue
        if c == 0x7C:  # `|` — `|&` counts as one pipe operator
            if a[i - 1:i] == b">":
                i += 1
                continue  # `>|` — redirect, not a pipe
            j = i + 1
            if a[j:j + 1] == b"&":
                j += 1
            yield i, j, b"|"
            i = j
            continue
        if c == 0x26:  # `&` — background separator, unless glued to a
            # redirect (`>&`, `<&`, `&>`, `&>>`) or pipeline (`|&`)
            p = i - 1
            while p >= 0 and a[p] in b" \t":
                p -= 1
            pv = a[p:p + 1] if p >= 0 else b""
            if pv not in (b"<", b">") and a[i + 1:i + 2] not in (
                    b">", b"&"):
                yield i, i + 1, b"&"
            i += 1
            continue
        if c == 0x60:
            yield i, i + 1, b"`"
            i += 1
            continue
        if c in (0x3B, 0x0A):
            yield i, i + 1, a[i:i + 1]
            i += 1
            continue
        i += 1


# Control-flow keywords are never a command head — `$(if :; then cat;
# fi)` runs `cat`, not `then` (Codex on #1380, round-14 review).
# Negation (`!`), `select`/`coproc`/`function` prefixes and the
# `in`/`do`/`else` chains scan through to the real command; a keyword
# with nothing behind it returns (None, [], None) — fail closed.
_SEG_RESERVED = frozenset({
    b"if", b"then", b"elif", b"else", b"fi", b"while", b"until",
    b"do", b"done", b"for", b"in", b"case", b"esac", b"select",
    b"coproc", b"function", b"!"})
# Keywords that open a compound's CONDITION — the remainder shares the
# compound's stdin but its stdout does not flow onward, so whether the
# stream survives depends on whether the condition READS it (round-15).
_SEG_COND_OPENERS = frozenset({
    b"if", b"elif", b"while", b"until", b"for", b"case", b"select"})
# Condition heads that do NOT read the stream — `if :`, `if true`,
# `if [ -f x ]` leave the pipe for `then …` (round-15). The sink heads
# minus the byte-counting readers (`wc`, the checksum tools).
_COND_STREAM_THROUGH = _STDIN_SINK_HEADS - {
    b"wc", b"md5sum", b"sha1sum", b"sha224sum", b"sha256sum",
    b"sha384sum", b"sha512sum", b"b2sum", b"cksum", b"sum"}


def _fold_span_arg(win: bytes, w: tuple, subs: dict):
    """Effective raw operand text for masked word `w` in `win` — a word
    at a substitution's OPENER yields the whole `<(BODY)`/`>(BODY)`/
    `$(BODY)` span as one operand (masked parens split it into fake
    words that otherwise fold `<` as a redirect), a word strictly
    INSIDE a span is inner program text (None), anything else is the
    raw word itself (round-17 review)."""
    a, b = w
    if a in subs:
        return win[a:subs[a]]
    if any(s < a and b <= e for s, e in subs.items()):
        return None
    return win[a:b]


def _seg_head_args(body: bytes, tgts: dict | None = None) -> tuple:
    """(key, args) — the effective head name and folded argv of one
    command segment inside a substitution body.

    The head resolves through assignment prefixes and wrapper commands
    (`command`, `env`, `exec`, `time`, `stdbuf`, `sudo`, `nohup`) with
    their operand-taking options — `$(command cat)` and `$(env cat)`
    run `cat` just as much as `$(cat)` does (Codex + Devin + CodeRabbit
    on #127/#9/#1380/#1957, round-13 review). A leading `{`/`(` group
    is skipped — `{ cat; }` still runs cat. Returns (None, []) when no
    command head can be identified (fail closed upstream: the segment
    keeps the flowing provenance). The returned fd map reflects the
    segment's own redirects — a `< file` rebind means the head's input
    is the file, not whatever the pipeline carried; the redirect's
    target may sit in the NEXT word (`cat < /dev/null` — Devin on
    #9/#1957, round-14 review). When `tgts` is given, tgts[0] records
    # the LAST real filename bound to stdin (`< f`/`<> f`/a pending
    # next-word target) — fd aliases and `<<`-family content are not
    # filenames (round-47 review)."""
    words = _shell_words(_mask_parens(body))
    words = [w for w in words
             if _word_text(body[w[0]:w[1]]) not in (b"{", b"}")]
    subs = {a: b for a, b in _substitution_spans(body)}
    # Leading redirect words are not the head — `$(0<&0 cat)` runs cat
    # on the pipe, `$(>/dev/null cat)` runs cat diverted (Codex on
    # #1957, round-15 review). Fold them into the fd map first; a bare
    # operator's target may sit in the NEXT word (`$(< /dev/null cat)`).
    scratch = _fresh_fds()
    pend = None
    wi = 0
    while wi < len(words):
        raw = _fold_span_arg(body, words[wi], subs)
        if raw is None:
            wi += 1
            continue
        if pend is not None:
            fd, mode = pend
            pend = None
            _word_pending_target(scratch, fd, mode, raw, tgts)
            wi += 1
            continue
        at, pend = _word_redirects(raw, scratch, tgts)
        if at:
            break
        wi += 1
    hi = _effective_head(words[wi:], body)
    if hi is None:
        return None, [], None, None
    if hi < 0:
        return b"", [], None, None  # `command -v` — describes, never runs
    hi += wi
    key = _command_key(body[words[hi][0]:words[hi][1]])
    args: list[bytes] = []
    for w in words[hi + 1:]:
        raw = _fold_span_arg(body, w, subs)
        if raw is None:
            continue
        if pend is not None:
            # A bare `<`/`>` operator's target lives in THIS word —
            # `cat < /dev/null` rebinds stdin to the file.
            fd, mode = pend
            pend = None
            _word_pending_target(scratch, fd, mode, raw, tgts)
            continue
        at, pend = _word_redirects(raw, scratch, tgts)
        # `''`/`""` are real EMPTY argv operands (`sed -e ''` — Codex
        # on #1393, round-68 review); `_word_redirects` also yields
        # b"" for pure redirect words, which have a non-empty canon.
        if at or _word_unquote(raw)[0] == b"":
            args.append(at)
    return key, args, scratch, words[hi][1]


def _sort_files0(args: list):
    """The operand of sort's `--files0-from` — a FILE holding the
    NUL-delimited input list — or None. `--files0-from F` and
    `--files0-from=F` bind it; the list replaces stdin input, so a
    real file leaves the shared stdin unread while a `-`/fd-0 alias
    drains it as the list (Devin on #128, round-25 review — verified
    live)."""
    found: bytes | None = None
    gnu = _READER_GNU_OPS[b"sort"]
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == b"--":
            break
        if not a.startswith(b"--"):
            # A short operand letter ends the cluster — its value is the
            # rest of the word, else the NEXT word (`sort -T
            # --files0-from=/dev/null` reads it as the temp DIR — Devin
            # on #130, round-54 review — verified live).
            if a[:1] == b"-" and a != b"-":
                for j in range(1, len(a)):
                    if a[j:j + 1] in (b"k", b"t", b"T", b"S", b"o"):
                        if j + 1 == len(a):
                            i += 1
                        break
            continue
        # GNU getopt_long resolves any UNAMBIGUOUS long prefix —
        # `--files0-f` and even `--files` abbreviate `--files0-from`
        # and bind the list file the same way (Codex on #1393,
        # round-50 review — verified live). An ambiguous or unknown
        # prefix aborts the command — the abort is modelled by
        # `_reader_operands`, so it is simply skipped here.
        name = a.split(b"=", 1)[0]
        if name in gnu:
            resolved = name
        else:
            cands = [o for o in gnu if o.startswith(name)]
            if len(cands) != 1:
                continue
            resolved = cands[0]
        if resolved == b"--files0-from":
            if b"=" in a:
                found = a.split(b"=", 1)[1]
            else:
                found = args[i] if i < len(args) else b""
                i += 1
            continue
        if resolved in _SORT_OP_OPS and b"=" not in a:
            i += 1              # separate operand word
    return found


# sort options that take a SEPARATE operand word — the next arg is
# their value even when it looks like an option (`sort -T
# --output=/dev/null` reads `--output=/dev/null` as the temp DIR and
# still streams stdout — Devin on #130, round-53 review — verified
# live). `-o`/`--output` resolves instead of skipping.
_SORT_OP_OPS = frozenset({
    b"--batch-size", b"--buffer-size", b"--compress-program",
    b"--field-separator", b"--files0-from", b"--key",
    b"--parallel", b"--random-source", b"--temporary-directory"})


# A second `-o`/`--output` naming a DIFFERENT file aborts sort — GNU
# only compares paths, so `-o X -o X` is legal and still streams
# (`sort -o /dev/stdout -o /dev/stdout` prints — Devin on
# #1393/#1959/#12, round-57 — verified live). The sentinel marks the
# abort so `_sort_diverts` ends the stage.
_SORT_DUP_OUT = b"\x00sort-dup-output"


def _sort_out(args: list):
    """sort's `-o`/`--output` operand — GNU unambiguous prefixes bind
    the same way (`--out`), `-o` glued or separate (Codex on #1393,
    round-52 review). None when stdout is the destination. A SECOND
    output spec aborts 'multiple output files specified' before any
    bytes move — reported as the _SORT_DUP_OUT sentinel (Devin on
    #130, round-56 review — verified live)."""
    gnu = _READER_GNU_OPS[b"sort"]
    out = None
    dup = False
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == b"--":
            break
        if a.startswith(b"--"):
            name = a.split(b"=", 1)[0]
            if name in gnu:
                resolved = name
            else:
                cands = [o for o in gnu if o.startswith(name)]
                if len(cands) != 1:
                    continue
                resolved = cands[0]
            if resolved == b"--output":
                val = (a.split(b"=", 1)[1] if b"=" in a
                       else (args[i] if i < len(args) else b""))
                if out is not None and val != out:
                    dup = True
                out = val
                if b"=" not in a:
                    i += 1      # separate operand word
                continue
            if resolved in _SORT_OP_OPS and b"=" not in a:
                i += 1          # separate operand word
            continue
        if a[:1] == b"-" and a != b"-" and not a.startswith(b"--"):
            for j in range(1, len(a)):
                c = a[j:j + 1]
                if c == b"o":
                    if j + 1 < len(a):
                        val = a[j + 1:]
                    elif i < len(args):
                        val = args[i]
                        i += 1  # separate operand word
                    else:
                        val = b""
                    if out is not None and val != out:
                        dup = True
                    out = val
                    break
                if c in (b"k", b"t", b"T", b"S"):
                    if j + 1 == len(a):
                        i += 1  # separate operand word
                    break       # glued operand ends the word
    return _SORT_DUP_OUT if dup else out


def _sort_diverts(args: list) -> bool:
    """True when sort writes its result to a FILE instead of stdout —
    a downstream pipe then sees nothing (`sort --out /tmp/o` — Codex
    on #1393, round-52 review, verified live). Only an fd-1 device
    alias (`/dev/stdout`, `/dev/fd/1`) keeps the stream — `-o -`
    creates a file LITERALLY named `-` (Devin on #1393, round-52 —
    verified live: output goes to `./-`, not the pipe)."""
    out = _sort_out(args)
    return out is not None and _fd_alias_target(out) != 1


def _split_dead_input(afin, enclosing: bytes) -> bool:
    """True when split's effective INPUT yields ZERO chunks — a
    `/dev/null` operand, or stdin (None/`-`) rebound to `/dev/null`
    or closed (`split --filter='sh x' </dev/null` never fires the
    filter — Devin on #1959, round-52 review, verified live)."""
    if afin == b"/dev/null":
        return True
    if afin is not None and afin[:1] == b"<":
        # A `</dev/null`-style word IS the fd-0 redirect, not an input
        # operand — the real input is its target.
        afin = None
    if afin not in (None, b"-") and _fd_alias_target(afin) != 0:
        return False
    # `/dev/stdin`, `/dev/fd/0`, `/proc/self/fd/0` operands name the
    # same fd the redirect table describes — a dead stdin stays dead
    # through the alias (`split -l1 /dev/stdin --filter='sh x'
    # </dev/null` yields no chunks — Devin on #12, round-60 review —
    # verified live).
    tgts: dict = {}
    _k, _a, sfd, _he = _seg_head_args(enclosing, tgts)
    if sfd is not None and sfd.get(0, _FD_IN) not in (_FD_IN, _FD_FILE):
        return True                     # `<&-` — stdin closed
    return tgts.get(0) == b"/dev/null"


def _split_closed_input(afin, enclosing: bytes) -> bool:
    """True when split's effective INPUT is a CLOSED stdin (`<&-`) —
    `split -n 2 --filter=x - <&-` aborts "Bad file descriptor" before
    any chunk materialises, so even one-part `-n` modes never run the
    filter (Devin on #1961, round-75 review — verified live). A
    READABLE-but-empty input (`/dev/null`) still yields N empty
    chunks — the `-n` exemption applies only to that, not to a closed
    fd."""
    if afin is not None and afin[:1] == b"<":
        afin = None
    if afin not in (None, b"-") and _fd_alias_target(afin) != 0:
        return False
    tgts: dict = {}
    _k, _a, sfd, _he = _seg_head_args(enclosing, tgts)
    return (sfd is not None
            and sfd.get(0, _FD_IN) not in (_FD_IN, _FD_FILE))


# split's option map for the filter/input scan (round-43 audit of
# `split --help`): required-arg longs consume the next word BEFORE it
# can read as `--filter` (`split --lines --filter sh` aborts "invalid
# number of lines: '--filter'" — Codex on #1959, round-43 — verified
# live). `-f` is not a split short.
def _strtold_fraction(text: bytes):
    """Exact value of a strtold-shaped literal as a Fraction —
    needed because the 80-bit long-double underflow boundary
    (~3.36e-4932) is far below float64's own (~5e-324), so `1e-4931`
    parses to 0.0 in Python yet is a normal ldbl in strtold (Devin
    on #1428, round-75 review — verified live). Returns None when
    the text isn't a plain decimal/hex-floating literal."""
    try:
        t = text.decode("ascii")
    except UnicodeDecodeError:
        return None
    t = t.strip()
    if not t:
        return None
    neg = t.startswith("-")
    t2 = t.lstrip("+-")
    try:
        if t2[:2].lower() == "0x":
            m = re.fullmatch(
                r"0[xX]([0-9a-fA-F]*)(?:\.([0-9a-fA-F]*))?"
                r"(?:[pP]([+-]?[0-9]+))?", t2)
            if m is None:
                return None
            digits = (m.group(1) or "") + (m.group(2) or "")
            if not digits:
                return None
            if not int(digits, 16):
                return Fraction(0)    # `0x0p±N` is zero at any exponent
            f = (Fraction(int(digits, 16))
                 / (16 ** len(m.group(2) or "")))
            if m.group(3):
                pe = int(m.group(3))
                # |2^±20000| is outside the 80-bit range — a bound
                # sentinel keeps the caller's range check honest
                # without materialising a million-digit bigint from
                # `0x1p-999999999` (Devin on #1428/#132/#16, round-76
                # review — verified live).
                if pe < -20000:
                    return Fraction(2) ** -17000
                if pe > 20000:
                    return Fraction(2) ** 17000
                f *= Fraction(2) ** pe
        else:
            e_ = re.search(r"[eE]([+-]?[0-9]+)$", t2)
            mant = (e_ is not None and t2[:e_.start()] or t2)
            if (re.fullmatch(
                    r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
                    r"(?:[eE][+-]?[0-9]+)?", t2) is not None
                    and not re.search(r"[1-9]", mant)):
                # A decimal mantissa is zero iff every digit is 0 —
                # `float(mant)` would underflow to 0.0 for nonzero
                # values below binary64's range (`0.`+400 zeros+`1`
                # — CodeRabbit/Devin on #1963/#133/#1431/#17,
                # round-78 review — flock rejects it as ERANGE,
                # verified live).
                return Fraction(0)    # `0e±N`/`0.0e±N` is zero
            if e_ is not None:
                de = int(e_.group(1))
                # Same bound for decimal exponents — `1e-100000000`
                # would otherwise build a hundred-million-digit
                # denominator (Devin on #1428/#132/#16, round-76
                # review — verified live).
                if de < -20000:
                    return Fraction(2) ** -17000
                if de > 20000:
                    return Fraction(2) ** 17000
            f = Fraction(t2)
    except (ValueError, OverflowError, ZeroDivisionError):
        return None
    return -f if neg else f


_SPLIT_REQ_LONG = frozenset({
    b"--additional-suffix", b"--bytes", b"--filter", b"--line-bytes",
    b"--lines", b"--number", b"--separator", b"--suffix-length"})
_SPLIT_LONG = _SPLIT_REQ_LONG | frozenset({
    # `--debug` is not a real split option (rejected on coreutils
    # 8.32 — Devin on #130, round-45 review, verified live).
    b"--numeric-suffixes", b"--hex-suffixes",
    b"--elide-empty-files", b"--unbuffered", b"--verbose",
    b"--help", b"--version"})
_SPLIT_REQ_SHORT = frozenset({b"a", b"b", b"C", b"l", b"n", b"t"})
# Digits are split's obsolete `-NUM` line-count form (`split -1000`
# still runs the filter — CodeRabbit on #130/#1959, round-44 review,
# verified live).
_SPLIT_FLAG_SHORT = frozenset({b"d", b"e", b"u", b"x"}
                              | {bytes([c]) for c in b"0123456789"})


# GNU SIZE suffix multipliers — the table `xstrtol` accepts for head
# `-n`/`-c`, split `-b`/`-C`, etc. (`1K`=1024, `1KB`=1000, `1KiB`=1024,
# `1b`=512 — all verified live; unrecognized units abort "invalid
# number" before any read).
# Lowercase `m` is GNU's legacy alias for `M` and the lowercase-B
# forms exist ONLY for k and m — `1m`, `1kB`, `1kiB`, `1mB`, `1miB`
# all parse while `1g`, `1mb`, `1gb`, `1gB` abort "invalid number"
# (Devin on #1393/#1959/#12, round-59 review — verified live).
_GNU_SIZE_UNITS = {b"": 1, b"b": 512,
                   b"k": 1024, b"K": 1024, b"KB": 1000, b"kB": 1000,
                   b"KiB": 1024, b"kiB": 1024,
                   b"m": 1024**2, b"M": 1024**2, b"MB": 1000**2,
                   b"mB": 1000**2, b"MiB": 1024**2, b"miB": 1024**2,
                   b"G": 1024**3, b"GB": 1000**3,
                   b"GiB": 1024**3, b"T": 1024**4, b"TB": 1000**4,
                   b"TiB": 1024**4, b"P": 1024**5, b"PB": 1000**5,
                   b"PiB": 1024**5, b"E": 1024**6, b"EB": 1000**6,
                   b"EiB": 1024**6, b"Z": 1024**7, b"ZB": 1000**7,
                   b"ZiB": 1024**7, b"Y": 1024**8, b"YB": 1000**8,
                   b"YiB": 1024**8}


def _split_arg_ok(opt: bytes, v: bytes) -> bool:
    """False when `split` aborts on the option's operand — before any
    filter or input is touched (Devin on #1959, round-44 review —
    verified live): `--lines`/`-l` wants pure NONZERO digits —
    `-l 0` aborts "invalid number of lines" (Devin on #12, Codex on
    #1959, round-46 review — verified live); `--suffix-length`/`-a`
    takes digits including zero (`split -a0` runs — round-46);
    the SIZE options `-b`/`--bytes`/`-C`/`--line-bytes` want a leading
    NONZERO digit (`-b0` aborts; SI suffixes like `1K`/`1KB`/`1k` are
    all legal — under-validating stays over-block-safe); `-t`/
    `--separator` wants exactly one byte (`''` and `xy` abort); and
    `-n`/`--number` wants a CHUNKS form — `N`, `K/N`, `l/N`, `l/K/N`,
    `r/N`, `r/K/N` — with every component nonzero and K ≤ N
    (`-n 0`, `-n 0/1`, `-n 2/1` all abort — round-46, verified
    live). Every numeric operand accepts ONE leading `+`
    (`--lines=+1`, `-n +1`, `-b +1K` all run — Codex on #1959,
    round-53 review — verified live; `+0`/`+` alone still abort)."""
    n = v[1:] if v[:1] == b"+" else v
    # xstrtol/xstrtoumax reject the operand once its digits overflow —
    # zero-padding is legal (`-b 01` runs — Devin on #130, round-58
    # review — verified live), a zero VALUE aborts (`-b 00`/`-l 00`
    # "Numerical result out of range" — verified live), and the bound
    # is per-option: -l counts to UINTMAX while -b/-C sizes, -a
    # suffix length, and -n chunk parts cap at INTMAX (verified live
    # at 2**63/-a/-n and 2**64/-l boundaries, coreutils 8.32). The
    # digit-length guard also keeps int() under Python's 4300-digit
    # parse limit (Devin on #1393/#12, round-58 review).
    _INTMAX = (1 << 63) - 1
    _UINTMAX = (1 << 64) - 1
    if opt in (b"--lines", b"-l"):
        d = n.lstrip(b"0")
        return (n.isdigit() and len(d) <= 20
                and int(d or b"0") <= _UINTMAX and bool(d))
    if opt in (b"--suffix-length", b"-a"):
        d = n.lstrip(b"0")
        return n.isdigit() and len(d) <= 19 and int(d or b"0") <= _INTMAX
    if opt in (b"--bytes", b"-b", b"--line-bytes", b"-C"):
        # A GNU SIZE is digits + one optional unit (`1K`=1024,
        # `1KB`=1000, `1KiB`=1024, `1b`=512, `1k`=1024 — all verified
        # live); a bare count is legal too (`-b 1` runs — Devin/Codex
        # on #1393/#1959/#12, round-57 — verified live); anything else
        # aborts "invalid number of bytes" before the filter runs
        # (`-b 1bad`, `-b 1Ki` — Devin on #130, round-56 — verified
        # live). The COMPUTED size must not exceed INTMAX —
        # `-b 9223372036854775807` runs but `...808`, `1ZiB`, and the
        # coreutils>=9.5 `1R`/`1Q` units all abort "Value too large"
        # (Devin on #1393/#12, Codex on #1959, round-58 — verified
        # live). Unrecognized units abort the same way, so the table
        # only names units GNU actually parses.
        m = re.fullmatch(rb"([0-9]+)([a-zA-Z]{0,3})", n)
        u = _GNU_SIZE_UNITS.get(m.group(2) or b"") if m else None
        # Significant-digit count is the bound, not field width —
        # `-b <20 zeros>1` runs (Devin on #130, round-59 review —
        # verified live); the stripped form also keeps int() under
        # Python's 4300-digit parse limit.
        d = m.group(1).lstrip(b"0") if m else None
        return (m is not None and u is not None
                and len(d) <= 19
                and 0 < int(d or b"0") * u <= _INTMAX)
    if opt in (b"--separator", b"-t"):
        # SEP is one byte or the `\0` NUL escape (Codex on #1959,
        # round-45 review — verified live).
        return len(v) == 1 or v == b"\\0"
    if opt in (b"--number", b"-n"):
        p = v.split(b"/")
        if len(p) > 1 and p[0] in (b"l", b"r"):
            p = p[1:]
        p = [x[1:] if x[:1] == b"+" else x for x in p]
        # Each component is an intmax-bounded nonzero count
        # (`1/9223372036854775807` runs, `9223372036854775808/1`
        # aborts "invalid chunk number" — round-58, verified live).
        if not (1 <= len(p) <= 2
                and all(x.isdigit()
                        and len(x.lstrip(b"0")) <= 19
                        and 0 < int(x.lstrip(b"0") or b"0") <= _INTMAX
                        for x in p)):
            return False
        return len(p) == 1 or int(p[0].lstrip(b"0")) <= int(
            p[1].lstrip(b"0"))
    if opt == b"--additional-suffix":
        # A suffix containing `/` aborts "invalid suffix … contains
        # directory separator" before input is read or the filter
        # runs (Codex on #130, round-52 review — verified live).
        return b"/" not in v
    return True
    if opt in (b"--separator", b"-t"):
        # SEP is one byte or the `\0` NUL escape (Codex on #1959,
        # round-45 review — verified live).
        return len(v) == 1 or v == b"\\0"
    if opt in (b"--number", b"-n"):
        p = v.split(b"/")
        if len(p) > 1 and p[0] in (b"l", b"r"):
            p = p[1:]
        p = [x[1:] if x[:1] == b"+" else x for x in p]
        if not (1 <= len(p) <= 2
                and all(x.isdigit() and int(x) != 0 for x in p)):
            return False
        return len(p) == 1 or int(p[0]) <= int(p[1])
    if opt == b"--additional-suffix":
        # A suffix containing `/` aborts "invalid suffix … contains
        # directory separator" before input is read or the filter
        # runs (Codex on #130, round-52 review — verified live).
        return b"/" not in v
    return True


# split --filter heads that only READ a scripts/ operand and re-emit
# its bytes — distinct from interpreter heads that EXECUTE it.
_FILTER_READERS = frozenset(
    {b"cat", b"grep", b"egrep", b"fgrep", b"head", b"tail", b"split"})

# Interpreter flags whose operand is the PROGRAM text — a scripts/
# path AFTER it is argv ($0 onward), never read or executed (`bash
# -c true scripts/x.sh` runs `true`; the path is $0 — Codex on
# #1959, round-60 review — verified live). Shells also take `-s`:
# the program then comes from stdin and every later word is argv.
_EXEC_PROG_FILE_FLAGS = {
    # Program-file/module flags — the flag's operand IS the program
    # (like a bare file operand), so later argv words stay reference
    # deps the way they do after `python m.py` (`python -m M x` —
    # same convention as post-program-file argv, round-65).
    b"python": frozenset({b"-m"}), b"python3": frozenset({b"-m"}),
    b"php": frozenset({b"-f"}),
}

_PROG_FLAG = {
    b"sh": b"c", b"bash": b"c", b"dash": b"c", b"zsh": b"c",
    b"ksh": b"c", b"ash": b"c",
    b"python": b"cm", b"python3": b"cm",   # -c command, -m module
    b"perl": b"e", b"ruby": b"e", b"node": b"e", b"lua": b"e",
}
_PROG_FLAG_LONG = {b"node": frozenset({b"eval"})}
_SH_PROG_HEADS = frozenset(
    {b"sh", b"bash", b"dash", b"zsh", b"ksh", b"ash"})
# Terminal interpreter modes — the interpreter prints/exits or
# syntax-checks without running anything. Shells: `-n` (noexec);
# all: `--help`/`--version` — a dash-family shell errors on every
# long option anyway, so listing help/version is harmless there.
# python: `-V`/`-h` (`-v` is verbose and still runs — capital only).
_INTERP_TERM_SHORT = {h: b"n" for h in _SH_PROG_HEADS}
_INTERP_TERM_SHORT.update(
    {b"python": b"Vh", b"python3": b"Vh"})
_INTERP_TERM_LONG = {h: frozenset({b"help", b"version"})
                     for h in _SH_PROG_HEADS}
_INTERP_TERM_LONG.update(
    {b"python": frozenset({b"help", b"version"}),
     b"python3": frozenset({b"help", b"version"})})
# Interpreter options whose operand is a SEPARATE word — the value is
# not an option slot, so a terminal flag after it still terminates
# (`python3 -X dev -V`/`python3 -W default -h` print and exit without
# running the program — Devin on #130, round-66 review, verified
# live). Only exact flag words bind the next word; glued forms
# (`-Xdev`, `-Wdefault`, `--check-hash-based-pycs=always`) carry the
# value in-word. `-c`/`-m`/a program FILE end option parsing entirely
# — words after them are argv, never flags (`python3 -c 'x' -V` runs
# the program — verified live).
_INTERP_OPT_OPERAND = {
    b"python": frozenset({b"-X", b"-W", b"--check-hash-based-pycs"}),
    b"python3": frozenset({b"-X", b"-W", b"--check-hash-based-pycs"}),
}
# `--check-hash-based-pycs` is the odd one out: a bad -X/-W value only
# warns and the program still runs (`python3 -X bogus x` runs x —
# verified live, round-67), while a bad pycs value exits with a usage
# error before any program (`--check-hash-based-pycs bogus` — verified
# live).
_PYCS_OPT = b"--check-hash-based-pycs"
_PYCS_VALUES = frozenset({b"default", b"always", b"never"})
# Shell `-o`/`-O` operands are option/shopt NAMES — a word that cannot
# be a name (`/`, `.`, `=`, empty, leading digit/uppercase) makes the
# command abort "invalid option name" before any program (`bash -o
# scripts/x.sh`, `dash -o /tmp/x.sh` — Codex on #130, round-67 review,
# verified live). Identifier-shaped-but-unknown names stay
# over-blocked (union of shells' name sets, fail-closed).
_OPT_NAME_WORD = re.compile(rb"[a-z][a-z0-9_-]*\Z")


def _interp_program_end(head: bytes, filt: bytes, start: int,
                        mstart: int):
    """End offset of an interpreter's PROGRAM word in `filt` — the
    `-c`/`-e`/`-m`/`--eval` operand or the first non-option word —
    or `mstart` when the program comes from stdin (a shell `-s`, or
    a bare `-` word for python/perl/ruby/node/lua), or None for
    unknown heads. POSIX-style interpreters glue the program flag
    operand (`perl -eCODE`, `python -cCODE`); the SHELLS do not —
    after `-c` the remaining cluster chars are still flags and the
    program is always the NEXT word (`bash -sc 'sh x'` runs x —
    Devin on #1393, round-61 review — verified live on bash and
    dash). For a shell, `-` and `--` also end option parsing — the
    NEXT word is the program verbatim, dashes included (`sh - -c x`
    opens a file named `-c`), and `-o`/`-O` letters in a cluster
    each bind one following word BEFORE the `-c` operand
    (`bash -co W1 W2` gives `o`→W1, `c`→W2) — Devin/Codex on
    #1393/#130, round-62 review, verified live."""
    flags = _PROG_FLAG.get(head)
    if flags is None:
        return None
    longs = _PROG_FLAG_LONG.get(head, frozenset())
    sh = head in _SH_PROG_HEADS
    s_seen = False
    term = False             # a terminal mode was seen — the
                             # interpreter exits before any program
    n = len(filt)
    pos = start
    while pos < n and filt[pos:pos + 1] not in (b" ", b"\t"):
        pos += 1                              # skip the head token
    while pos < n:
        while pos < n and filt[pos:pos + 1] in (b" ", b"\t"):
            pos += 1
        if pos >= n:
            break
        wend = pos
        if filt[pos:pos + 1] in (b"'", b'"'):
            e = filt.find(filt[pos:pos + 1], pos + 1)
            wend = e + 1 if e >= 0 else n
        else:
            while (wend < n
                   and filt[wend:wend + 1]
                   not in (b" ", b"\t", b"\n", b"|", b"&", b";", b"`")):
                wend += 1
        t = filt[pos:wend]
        if t == b"-":
            if not sh:
                return mstart  # `python -`/`perl -` — stdin program
            # `-` ends options — the NEXT word is the program
            # verbatim, dashes included (`sh - -c x` opens a file
            # named `-c` — Devin on #1959, round-62 review —
            # verified live on bash and dash).
            pos = wend
            while pos < n and filt[pos:pos + 1] in (b" ", b"\t"):
                pos += 1
            if pos >= n:
                return mstart        # `sh -` alone reads stdin
            if filt[pos:pos + 1] in (b"'", b'"'):
                e = filt.find(filt[pos:pos + 1], pos + 1)
                wend = e + 1 if e >= 0 else n
            else:
                wend = pos
                while (wend < n
                       and filt[wend:wend + 1]
                       not in (b" ", b"\t", b"\n", b"|", b"&",
                               b";", b"`")):
                    wend += 1
            return mstart if (s_seen or term) else wend
        if t[:1] != b"-":
            # First non-option word: the program — unless `-s` moved
            # it to stdin, in which case this word is argv.
            return mstart if (s_seen or term) else wend
        if t == b"--":
            # Post-`--` words are positional, never flags — the next
            # word is the program verbatim (`bash -- -c x` opens a
            # file named `-c` — Devin on #1393, round-62 review —
            # verified live).
            pos = wend
            while pos < n and filt[pos:pos + 1] in (b" ", b"\t"):
                pos += 1
            if pos >= n:
                return mstart
            if filt[pos:pos + 1] in (b"'", b'"'):
                e = filt.find(filt[pos:pos + 1], pos + 1)
                wend = e + 1 if e >= 0 else n
            else:
                wend = pos
                while (wend < n
                       and filt[wend:wend + 1]
                       not in (b" ", b"\t", b"\n", b"|", b"&",
                               b";", b"`")):
                    wend += 1
            return mstart if (s_seen or term) else wend
        if t.startswith(b"--"):
            lname = t[2:].split(b"=", 1)[0]
            if lname in _INTERP_TERM_LONG.get(head, frozenset()):
                # `--help`/`--version` print and exit before any
                # program word is even consulted (`bash --help x`,
                # `python3 --version x` — Codex on #130, round-65
                # review — verified live).
                return mstart
            if b"--" + lname in _INTERP_OPT_OPERAND.get(
                    head, frozenset()):
                # `--check-hash-based-pycs` binds an operand — glued
                # `=value` or the next word — and a bad value exits
                # with a usage error before any program (round-67 —
                # verified live).
                if b"=" in t:
                    v = t.split(b"=", 1)[1]
                    pos = wend
                else:
                    pos = wend
                    while (pos < n
                           and filt[pos:pos + 1] in (b" ", b"\t")):
                        pos += 1
                    if pos >= n:
                        return mstart      # missing operand aborts
                    ve = pos
                    while (ve < n
                           and filt[ve:ve + 1]
                           not in (b" ", b"\t", b"\n", b"|", b"&",
                                   b";", b"`")):
                        ve += 1
                    v = filt[pos:ve]
                    pos = ve
                if v not in _PYCS_VALUES:
                    return mstart          # bad pycs value aborts
                continue
            if lname in longs:
                if b"=" in t:
                    return wend    # `--eval=CODE` — program inside
                break              # next word is the program
            pos = wend
            continue
        if t in _INTERP_OPT_OPERAND.get(head, frozenset()):
            # `-X`/`-W` bind a following operand word — any value
            # warns-or-runs (`python3 -X bogus x` still runs x —
            # verified live, round-67), so the operand is skipped
            # without aborting; a missing operand aborts.
            pos = wend
            while pos < n and filt[pos:pos + 1] in (b" ", b"\t"):
                pos += 1
            if pos >= n:
                return mstart
            if filt[pos:pos + 1] in (b"'", b'"'):
                e = filt.find(filt[pos:pos + 1], pos + 1)
                pos = e + 1 if e >= 0 else n
            else:
                while (pos < n
                       and filt[pos:pos + 1]
                       not in (b" ", b"\t", b"\n", b"|", b"&",
                               b";", b"`")):
                    pos += 1
            continue
        o_ops = 0
        prog_flag = False
        for j in range(1, len(t)):
            c = t[j:j + 1]
            if c in _INTERP_TERM_SHORT.get(head, b""):
                # A terminal mode letter — `bash -n`/`dash -n`
                # syntax-check only, `python -V`/`-h` print and exit
                # (`python -v` is VERBOSE and still runs — the
                # capital is deliberate). The program word may still
                # parse, but nothing it names executes (Codex on
                # #130, round-65 review — verified live).
                term = True
                continue
            if sh and c in (b"o", b"O"):
                # `-o`/`-O` bind a FOLLOWING word as the option-name
                # operand — never glued — and the cluster's other
                # chars still scan as flags (`bash -o nounset x`
                # runs x; `bash -onounset -c p` makes `-c` the
                # option name — Codex on #130, round-62 review —
                # verified live on bash and dash).
                o_ops += 1
                continue
            if sh and c == b"s":
                s_seen = True      # `-s` — program from stdin; a
                                     # later `-c` still wins (`-s -c`)
                continue
            if c in flags:
                if sh:
                    # A shell `-c` flags the program word — every
                    # `o`/`O` in the cluster still binds its operand
                    # first (`bash -co W1 W2`: `o` eats W1, `c` eats
                    # W2 — verified live).
                    prog_flag = True
                    continue
                if j + 1 < len(t):
                    return (mstart if term
                            else wend)   # glued program inside the word
                prog_flag = True
                break              # next word is the program
        pos = wend
        for _ in range(o_ops):
            # Each `o`/`O` consumes one following word, bound in argv
            # order BEFORE the program flag's word — and an operand
            # that can't be an option name aborts the shell before
            # any program (`bash -o x.sh y` errors "invalid option
            # name" — round-67, verified live on bash and dash).
            while pos < n and filt[pos:pos + 1] in (b" ", b"\t"):
                pos += 1
            if pos >= n:
                break
            oend = pos
            if filt[pos:pos + 1] in (b"'", b'"'):
                e = filt.find(filt[pos:pos + 1], pos + 1)
                oend = e + 1 if e >= 0 else n
            else:
                while (oend < n
                       and filt[oend:oend + 1]
                       not in (b" ", b"\t", b"\n", b"|", b"&",
                               b";", b"`")):
                    oend += 1
            ot = filt[pos:oend]
            if (len(ot) > 2
                    and ot[:1] in (b"'", b'"')
                    and ot[-1:] == ot[:1]):
                ot = ot[1:-1]
            if not _OPT_NAME_WORD.match(ot):
                return mstart          # invalid option name aborts
            pos = oend
        if not prog_flag:
            continue
        # A program flag's operand is the NEXT word — find its end.
        while pos < n and filt[pos:pos + 1] in (b" ", b"\t"):
            pos += 1
        if pos >= n:
            return None
        if filt[pos:pos + 1] in (b"'", b'"'):
            e = filt.find(filt[pos:pos + 1], pos + 1)
            return mstart if term else (e + 1 if e >= 0 else n)
        wend = pos
        while (wend < n
               and filt[wend:wend + 1]
               not in (b" ", b"\t", b"\n", b"|", b"&", b";", b"`")):
            wend += 1
        return mstart if term else wend
    return mstart if (s_seen or term) else None


def _filter_script_role(filt: bytes):
    """How a split `--filter` command text uses a bundled scripts/
    path: "exec" when an interpreter head runs it (`sh
    scripts/x.sh` — the filter's $SHELL -c executes the file —
    Codex on #1959, round-50 review — verified live), "emit" when a
    pure-reader head re-emits the file's BYTES to the chunk stream
    (`cat`/`head`/`grep` — the script's own content reaches `|sh`),
    or None. Emitted-path heads (`echo scripts/x.sh` — emits the
    path STRING; a downstream `|sh` OUTSIDE the filter would then
    run it) are the accepted emitted-path-exec gap and return None
    — an exec tail INSIDE the filter (`echo x | sh`) is "exec".
    A scripts/
    path past an interpreter's program flag is argv, not the
    program (`bash -c true scripts/x.sh` — Codex on #1959,
    round-60 review — verified live)."""
    if b"scripts/" not in filt:
        return None
    # The filter command IS a bundled script invoked by path — the
    # $SHELL -c execs it directly (`split --filter='./scripts/x'`
    # — Codex on #1959, round-62 review — verified live).
    fw = filt.lstrip(b" \t\"'").split(None, 1)[0].rstrip(b"\"'")
    if fw.startswith((b"./scripts/", b"scripts/")):
        return "exec"
    seps = list(_sub_cmd_seps(filt))
    n = len(filt)
    emit = False
    for m in SCRIPT_REF.finditer(filt):
        # The COMMAND containing the match decides the role — the
        # first word after the last top-level boundary (any kind —
        # a `|` tail's first word is still a fresh command head).
        # `true; echo sh x` only PRINTS the path (Devin on #130,
        # round-64 review — verified live); `echo x; sh x` still
        # execs (Devin on #1393, round-64).
        prev = [e for _s, e, _k in seps if e <= m.start()]
        cw = filt[prev[-1]:].lstrip(b" \t\"'").split(
            None, 1)[0].rstrip(b"\"'") if prev else fw
        head = filt[m.start():].split(None, 1)[0].lstrip(b'"')
        if cw in _STDIN_EMIT_HEADS or head in _FILTER_READERS:
            # An emit/printer or reader head puts the match's bytes
            # on the command's OWN pipeline — the tail after its
            # first `|` decides where they land: `cat x | true`
            # dies at the printer (the `; sh` sibling never sees
            # them — Devin on #130/#12, round-65 review — verified
            # live), `cat x | sh` runs them, and an emit head's
            # emitted TEXT re-parses as a program for the tail
            # (`echo sh x | sh` executes `sh x` — Devin on #1959,
            # round-65 review — verified live). No `|` inside the
            # containing pipeline sends the bytes to split's chunk
            # output — plain "emit".
            pend = next((s for s, _e, k in seps
                         if s >= m.start() and k != b"|"), n)
            tl = next((e for s, e, k in seps
                       if k == b"|" and m.start() <= s < pend), None)
            if tl is not None:
                v = _sub_flow(filt[tl:pend])
                if v == "exec":
                    return "exec"
                if v != "fwd":
                    continue   # print-only/none tail — bytes die
            emit = True
            continue
        pe = _interp_program_end(head, filt, m.start(), m.start())
        if pe is not None and m.end() > pe:
            continue             # $0/argv — never read or executed
        return "exec"
    return "emit" if emit else None


def _split_scan(key: bytes, args: list, seekable_stdin: bool = False):
    """(filter, input, to_stdout) — split's LAST `--filter CMD`
    operand, its first positional INPUT operand (None when split
    reads stdin — `-`/fd-0 also name it), and whether the chunks go
    to STDOUT (the two-part `-n K/N`/`l/K/N`/`r/K/N` select forms
    print chunk K to stdout — `split -n r/1/1` streams a pipe,
    `split -n 1/1 F` streams F — CodeRabbit on #130, round-46
    review — verified live; one-part `N`/`l/N`/`r/N` write chunk
    FILES instead). csplit has no `--filter`: (None, None, False).

    A repeated `--filter` binds its LAST value (Devin on #12,
    round-43 — verified live: `--filter=true --filter=sh` runs sh).
    GNU getopt_long resolves unique prefixes against the full long
    set; an unknown or ambiguous option aborts before any read, so
    the scan reports no filter (over-block-safe). `--help`/
    `--version` are terminal modes: they print and exit no matter
    where they appear, before any filter runs (`--filter=sh --help`
    shows usage — Devin/Codex on #130/#1959/#12/#1393, round-44 —
    verified live). An invalid operand (`--lines=xyz`), a missing
    operand (`split --filter` at end), and a K/N chunk-select combined
    with `--filter` ("does not process a chunk extracted to
    stdout") likewise abort before a filter runs — all reported as
    no-filter. An unseekable stdin does NOT reject `-n` at all on
    coreutils ≥9.x — the input is buffered to a temp file and the
    chunk select streams it (`split -n 1/1` and `-n l/1/1` run on a
    pipe — Codex on #130/#1959, round-51 review, verified live on
    9.4; coreutils 8.32 still aborts "cannot determine file size").
    Union-of-versions keeps the running case — the fail-closed
    direction. `seekable_stdin` is retained for callers."""
    if key != b"split":
        return None, None, False, None, None
    filt = inp = None
    fidx = None                 # args index of the word whose value
                                # bound `filt` (the LAST --filter)
    npos = 0                    # INPUT + PREFIX are the only
                                # positionals — a third aborts
                                # "extra operand" (Devin on #130,
                                # round-50 review — verified live)
    suflen = 2                  # `-a`/`--suffix-length` — LAST wins
    nsuf = hsuf = None          # --numeric-suffixes=/--hex-suffixes=
                                # optional start values — validated
                                # against the FINAL suffix length
    nslash = False              # a K/N chunk-select form — refuses
                                # `--filter`
    ncount = False              # a ONE-PART -n count (N/l/N/r/N) —
                                # always materialises N chunks, even
                                # on empty input
    elide = False               # `-e`/`--elide-empty-files` drops
                                # empty chunks — the -n modes then
                                # yield ZERO chunks on empty input
                                # and the filter never runs (Devin
                                # on #132, round-75 — verified live)
    i = 0
    while i < len(args):
        a = args[i]
        if a == b"--":
            i += 1
            npos += len(args) - i
            if i < len(args) and inp is None:
                inp = args[i]
            break
        if len(a) > 2 and a.startswith(b"--"):
            base = a.split(b"=", 1)[0]
            if base in _SPLIT_LONG:
                resolved = base
            else:
                cands = [o for o in _SPLIT_LONG if o.startswith(base)]
                if len(cands) != 1:
                    return None, None, False, None, None
                resolved = cands[0]
            if resolved in (b"--help", b"--version"):
                return None, None, False, None, None       # terminal mode
            if resolved not in _SPLIT_REQ_LONG:
                # Flags never consume the next word; a `=` on a true
                # flag aborts "doesn't allow an argument" while the
                # `=N` forms of --numeric-suffixes/--hex-suffixes are
                # their OPTIONAL args (round-44 — verified live:
                # `split --numeric-suffixes 5` reads file "5", so the
                # separate word stays positional).
                if resolved in (b"--numeric-suffixes",
                                b"--hex-suffixes"):
                    if b"=" in a:
                        v = a.split(b"=", 1)[1]
                        if resolved == b"--numeric-suffixes":
                            nsuf = v
                        else:
                            hsuf = v
                elif b"=" in a:
                    return None, None, False, None, None
                elif resolved == b"--elide-empty-files":
                    elide = True
                i += 1
                continue
            if b"=" in a:
                v = a.split(b"=", 1)[1]
            elif i + 1 < len(args):
                v = args[i + 1]
                i += 1
            else:
                return None, None, False, None, None       # "requires an argument"
            if resolved == b"--filter":
                filt = v
                fidx = i
            else:
                if not _split_arg_ok(resolved, v):
                    return None, None, False, None, None
                if resolved == b"--suffix-length":
                    # zero-padded is legal — `-a <5000 zeros>1` runs;
                    # significant digits are already validated. The
                    # `+` sign must be stripped too or int() crashes
                    # on 5000-digit padding (Devin on #1393, round-59).
                    suflen = int(v.lstrip(b"+").lstrip(b"0") or b"0")
                if resolved == b"--number":
                    np_ = v.split(b"/")
                    if len(np_) > 1 and np_[0] in (b"l", b"r"):
                        np_ = np_[1:]
                    # Only the two-part K/N forms select a chunk —
                    # `r/N` and `l/N` write every chunk (verified:
                    # `l/2`+filter runs on a file, `r/2`+filter
                    # streams a pipe — round-45).
                    nslash = len(np_) == 2
                    ncount = len(np_) != 2
            i += 1
            continue
        if len(a) > 1 and a[:1] == b"-" and a != b"-":
            j = 1
            abort = False
            while j < len(a):
                c = a[j:j + 1]
                if c in _SPLIT_REQ_SHORT:
                    if j + 1 < len(a):
                        v = a[j + 1:]   # glued operand
                    elif i + 1 < len(args):
                        v = args[i + 1]
                        i += 1          # next word is the operand
                    else:
                        abort = True    # "requires an argument"
                        break
                    if not _split_arg_ok(b"-" + c, v):
                        abort = True
                    elif c == b"a":
                        suflen = int(v.lstrip(b"+").lstrip(b"0")
                                     or b"0")
                    elif c == b"n":
                        np_ = v.split(b"/")
                        if len(np_) > 1 and np_[0] in (b"l", b"r"):
                            np_ = np_[1:]
                        nslash = len(np_) == 2
                        ncount = len(np_) != 2
                    break
                if c in _SPLIT_FLAG_SHORT:
                    if c == b"e":
                        elide = True
                    j += 1
                    continue
                abort = True            # unknown letter → abort
                break
            if abort:
                return None, None, False, None, None
            i += 1
            continue
        if inp is None:
            inp = a                     # first positional = INPUT
        npos += 1
        i += 1
    if npos > 2:
        return None, None, False, None, None       # "extra operand" abort
    # A suffix-start is valid iff its significant digits fit the
    # suffix length — zero-padding is legal (`=01` runs — verified
    # live) while one more digit aborts "start value is too large for
    # the suffix length". Comparing digit COUNTS instead of int()
    # also skips Python's 4300-digit parse limit on absurd values
    # (Codex on #130, round-58 review — verified live).
    if (nsuf not in (None, b"")
            and not (nsuf.isdigit()
                     # `-a 0` auto-computes the length, so ANY start
                     # fits (`-a0 --numeric-suffixes=0` runs — Devin
                     # on #1959, round-59 review — verified live).
                     and (suflen == 0
                          or len(nsuf.lstrip(b"0") or b"0")
                          <= suflen))):
        return None, None, False, None, None       # invalid start for
                                # numerical suffix (`=bad`, `=100` at
                                # -a2 — Devin/Codex round-50, verified
                                # live)
    if (hsuf not in (None, b"")
            and not (all(c in b"0123456789abcdef" for c in hsuf)
                     and (suflen == 0
                          or len(hsuf.lstrip(b"0") or b"0")
                          <= suflen))):
        return None, None, False, None, None       # invalid start for
                                # hexadecimal suffix — same bound
                                # (verified live)
    if nslash and filt is not None:
        return None, None, False, None, None       # `--filter` never sees a
                                # chunk selected to stdout
    # An unseekable stdin does NOT reject `-n`: coreutils ≥9.x buffers
    # pipe input to a temp file, so `split -n 1/1` and `-n l/1/1`
    # stream the selected chunk from a pipe (Codex on #130/#1959,
    # round-51 review — verified live on coreutils 9.4; 8.32 still
    # aborts "cannot determine file size" — modelling the running
    # case is the union-of-versions, fail-closed direction).
    return filt, inp, nslash, fidx, ncount and not elide


def _stdin_path_operand(t: bytes) -> bool:
    """True when operand `t` names the pipe itself — `-`, `/dev/stdin`,
    `/dev/fd/0`, `/proc/self/fd/0` (Codex on #1957, round-14 review)."""
    return t == b"-" or _fd_alias_target(t) == 0


# The repo root the current resolve runs against — `script_dep_block`
# binds it for its duration so content-aware gates can read `cat`-ed
# capture files (a single-word `date +$(cat F)` capture still emits —
# Devin on #128, round-25 review — verified live). None = no probing.
_RESOLVE_ROOT: Path | None = None
# Under a sha:/tag: pin the authoritative content of a plugin file is
# the pinned git OBJECT — a skip-worktree-modified worktree copy must
# not flip a dep verdict the pin records (Devin on #11, round-33
# review). (registry_root, pinned_sha, plugin_dir prefix) or None.
_PIN_SOURCE: tuple[Path, str, str] | None = None


def _pinned_bytes(rel: bytes) -> bytes | None:
    """`rel`'s content at the pinned ref — `rel` is _RESOLVE_ROOT
    (plugin_dir)-relative. None when it can't be read there."""
    if _PIN_SOURCE is None:
        return None
    root, sha, prefix = _PIN_SOURCE
    try:
        p = subprocess.run(
            ["git", "-C", str(root), "show",
             f"{sha}:./{prefix}"
             f"{rel.decode('utf-8', 'surrogateescape')}"],
            capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _ifs_fields(data: bytes, ifs: bytes | None) -> list:
    """Field-split `data` under the effective IFS — None or a
    whitespace-containing IFS splits normally; an IFS of only
    non-whitespace chars (or the empty IFS) splits only on its own
    characters, so `IFS=; date +$(cat x)` keeps `echo HIT` as ONE
    field (Devin on #128, round-35 review — verified live). An IFS
    MIXING whitespace and other chars still splits on both (`IFS='c '`
    cuts `echo` at `c` — Devin on #128, round-36 review). Command
    substitution strips ALL trailing newlines BEFORE field-splitting,
    so a trailing `\n` is never a field of its own even when IFS
    excludes it (Devin on #128, round-38 review — verified live)."""
    data = data.rstrip(b"\n")
    if not data:
        return []
    if ifs is None:
        return data.split()
    nonws = bytes(c for c in ifs if c not in b" \t\n")
    ws = bytes(c for c in b" \t\n" if c in ifs)
    if ws:
        # Only whitespace bytes actually IN IFS delimit — `IFS=', '`
        # leaves a tab inside the field (`a\tb` → ONE field —
        # CodeRabbit on #130, round-40 review — verified live).
        if not nonws:
            s = data.strip(ws)
            return (re.split(rb"[" + re.escape(ws) + rb"]+", s)
                    if s else [])
        # Mixed IFS — each non-whitespace char is its own delimiter
        # with adjacent IFS whitespace folded in; adjacent delimiters
        # emit empty fields (`IFS=', '` gives `a,,b` THREE fields —
        # Devin round-39, verified live). Trailing delimiters emit
        # nothing (`echo,` → 1) while a leading one emits an empty
        # head field (`,a` → 2, ` ,a` → 2 — verified live). Input
        # that is ONLY IFS whitespace emits ZERO fields — `IFS=', '`
        # on ` ` yields $#=0 (Devin on #12, round-40 — verified live).
        s = data.lstrip(ws)
        if not s:
            return []
        parts = re.split(
            rb"[" + re.escape(ws) + rb"]*[" + re.escape(nonws)
            + rb"][" + re.escape(ws) + rb"]*|[" + re.escape(ws)
            + rb"]+", s)
        if parts and parts[-1] == b"":
            parts.pop()
        return parts
    if not nonws:
        return [data]
    # Pure non-whitespace IFS — EVERY delimiter emits a field (no
    # collapsing: `IFS=,` gives `a,,` two fields — Devin round-37,
    # verified live); only the last trailing empty drops (`a,`→1,
    # `,a`→2 — verified live).
    parts = re.split(rb"[" + re.escape(nonws) + rb"]", data)
    if parts and parts[-1] == b"":
        parts.pop()
    return parts or [b""]


def _line_ifs(src: bytes, end: int) -> bytes | None:
    """Effective IFS before position `end` — the value of the LAST
    `IFS=` assignment STANDALONE STATEMENT (`IFS=; date +$(cat x)`
    leaves `echo HIT` one field). A command-prefix `IFS=x` binds only
    for the command's own environment — after word-splitting — so it
    does NOT count, and a `(IFS=)` subshell assignment never reaches
    the parent shell (Devin on #128, round-35/36 review — verified
    live). None = shell default; b"" = an assignment in force whose
    value cannot be proven to split — explicit `IFS=` or a dynamic
    `IFS=$X`/`IFS=$(...)` (round-50)."""
    ifs = None
    region = src[:end]
    # Strip `(...)`/`$(...)` spans only where the paren is OUTSIDE
    # quotes — a quoted `IFS="x(y"` or `IFS='('` value survives, and
    # an `IFS=$(...)` dynamic value keeps its `$` marker so the
    # assignment is skipped below (Devin on #128, round-37 review).
    out = bytearray()
    i = 0
    depth = 0
    while i < len(region):
        c = region[i:i + 1]
        if c in (b'"', b"'"):
            j = region.find(c, i + 1)
            end = len(region) if j < 0 else j + 1
            if not depth:
                out += region[i:end]
            i = end
            continue
        if c == b"(":
            depth += 1
            i += 1
            continue
        if c == b")" and depth:
            depth -= 1
            i += 1
            continue
        if not depth:
            out += c
        i += 1
    region = bytes(out)
    for stmt in re.split(rb"[;\n&|]+", region):
        wsv = _shell_words(_mask_parens(stmt))
        if (wsv and all(
                re.match(rb"[A-Za-z_][A-Za-z0-9_]*=",
                         _operand_text(stmt[w0:w1])) for w0, w1 in wsv)):
            for w0, w1 in wsv:
                if stmt[w0:w0 + 1] in (b'"', b"'"):
                    continue
                t = _operand_text(stmt[w0:w1])
                if t.startswith(b"IFS="):
                    v = t[4:]
                    # a dynamic value (`IFS=$(x)`, `IFS=$y`) cannot
                    # be evaluated statically — it REPLACES IFS with
                    # an unknown one that cannot be PROVEN to split:
                    # `IFS=$UNKNOWN` may resolve empty (`echo a b`
                    # joins as ONE field — Devin on #1393, round-50
                    # review — verified live), so it binds like an
                    # EMPTY IFS, not the shell default.
                    if b"$" in v or b"`" in v:
                        ifs = b""
                    else:
                        ifs = v
    return ifs


def _date_capture_dep(inner: bytes,
                      stream_src: bytes | None = None,
                      ifs: bytes | None = None) -> bool:
    """True when an UNQUOTED `+$(INNER)`/`+`INNER`` capture can still
    join the format operand — the bytes reach a downstream exec unless
    the expansion PROVABLY field-splits to other than one word. `cat
    FILE…` with every operand a readable file gives an exact count
    (one word → dep; an empty or >=2-word capture makes `date +`/`date
    +a b` emit nothing or error); `echo`/`printf` of literal operands
    counts the joined fields the same way. A bare `cat` re-reads the
    upstream stream — when `stream_src` names the scripts/ file whose
    bytes flow there, its word count is the count (Codex on #1957,
    round-29 review — verified live). Every other inner is
    indeterminate — fail closed (Devin on #128, round-25 review —
    verified live on GNU date)."""
    words = _shell_words(_mask_parens(inner))
    if not words:
        return True
    key = _command_key(inner[words[0][0]:words[0][1]])
    if key == b"cat":
        seen = False
        numbered = 0            # 1 = `cat -n`, 2 = `cat -b` (last wins)
        concat = bytearray()    # cat CONCATENATES every operand's
                                # bytes BEFORE the expansion field-
                                # splits — `cat f1 f2` merges f1's
                                # tail field with f2's head, so
                                # per-file counting is wrong (`f1`=
                                # `a`, `f2`=`b` emits `ab` — ONE
                                # field, not two — Devin on #1393,
                                # round-43 — verified live).
        i = 1
        while i < len(words):
            t = _operand_text(inner[words[i][0]:words[i][1]])
            if t == b"--":
                i += 1
                continue
            if t.startswith(b"-") and t != b"-":
                # `cat -n`/`--number` prefixes every line with its
                # number — one EXTRA word per line; `-b`/
                # `--number-nonblank` numbers non-blank lines only
                # (Devin on #128, round-35 review — verified live).
                for longo in (b"--number", b"--number-nonblank"):
                    if t == longo:
                        numbered = 1 if longo == b"--number" else 2
                if not t.startswith(b"--"):
                    for c in t[1:]:
                        if c == 0x6E:   # n
                            numbered = 1
                        elif c == 0x62:  # b
                            numbered = 2
                i += 1
                continue
            if _stdin_path_operand(t) or _RESOLVE_ROOT is None:
                return True
            if _PIN_SOURCE is not None:
                data = _pinned_bytes(t)
                if data is None:
                    return True
                seen = True
                concat += data
                i += 1
                continue
            try:
                p = _RESOLVE_ROOT / t.decode(
                    "utf-8", "surrogateescape")
                if not p.is_file():
                    return True
                seen = True
                concat += p.read_bytes()
            except OSError:
                return True
            i += 1
        data = bytes(concat)
        if numbered and data:
            # `-n`/`-b`/`--number`/`--number-nonblank` prefix every
            # emitted line with its number — under a whitespace IFS
            # the extra fields abort `date` ("extra operand '1'"),
            # while under a narrow IFS the single emitted field is
            # the NUMBERED text and still flows downstream
            # (`IFS=,; date +$(cat -n F)` prints `1\t…` — Devin on
            # #12, round-62 review — verified live).
            data = _numbered_data(data)
        total = len(_ifs_fields(data, ifs))
        if numbered and total == 1:
            # The emitted field is `N<TAB>…` — the number neuters
            # each line's first command (`1` runs, fails; the file's
            # commands are its argv and never execute); only text
            # after a top-level `;`/`&`/`|` still runs.
            return _numbered_execs(data)
        if not seen and stream_src is not None \
                and _RESOLVE_ROOT is not None:
            # Bare `cat` re-reads the upstream stream — a KNOWN
            # scripts/ source gives its word count (the PINNED
            # object's bytes under a pin — never the worktree's).
            if _PIN_SOURCE is not None:
                data = _pinned_bytes(stream_src)
                if data is not None:
                    if numbered:
                        data = _numbered_data(data)
                    if len(_ifs_fields(data, ifs)) != 1:
                        return False
                    return not numbered or _numbered_execs(data)
                return True
            try:
                p = _RESOLVE_ROOT / stream_src.decode(
                    "utf-8", "surrogateescape")
                if p.is_file():
                    sdata = p.read_bytes()
                    if numbered:
                        sdata = _numbered_data(sdata)
                    if len(_ifs_fields(sdata, ifs)) != 1:
                        return False
                    return not numbered or _numbered_execs(sdata)
            except OSError:
                pass
        # no file operand — cat reads the (indeterminate) pipe itself
        return not seen or total == 1
    if key in (b"echo", b"printf"):
        if _RESOLVE_ROOT is None:
            return True
        parts: list[bytes] = []
        i = 1
        while i < len(words):
            raw = inner[words[i][0]:words[i][1]]
            if (_substitution_spans(raw)
                    or _word_unquoted_tick(raw)):
                # An operand containing a substitution expands at
                # runtime — the emitted word count can't be counted
                # from literal fields (Devin on #11, round-25c
                # review): `printf %s "$(cat x)"` still emits x's
                # bytes.
                return True
            t = _operand_text(raw)
            if t.startswith(b"-") and t != b"-":
                i += 1
                continue
            parts.append(t)
            i += 1
        if key == b"printf":
            # parts[0] is the FORMAT — interpreted, not emitted
            # literally: `printf %s a b` concatenates "ab" into ONE
            # word whenever the format and every operand carry no
            # unquoted whitespace (Devin on #128, round-28 review —
            # verified live: `sh` receives the joined text).
            if not parts:
                return False
            if len(parts) == 1:
                # `printf %s` emits "" — only literal format text
                # remains after its directives are dropped.
                lit = re.sub(rb"%.", b"", parts[0])
                out = _ifs_fields(lit, ifs)
                return len(out) == 1
            # operands — the format concatenates each arg's output
            # into one stream; only provable cases return False.
            return True
        return len(_ifs_fields(b" ".join(parts), ifs)) == 1
    return True


def _sub_inner(src: bytes, a: int) -> bytes:
    """Body text of the `$(`/`<(`/`>(`/backtick region starting at
    `a`, or b"" — used by the date capture gate (Devin on #128,
    round-25 review)."""
    if src[a:a + 1] == b"`":
        k = a + 1
        while k < len(src) and src[k] != 0x60:
            k += 2 if src[k] == 0x5C else 1
        return src[a + 1:k]
    for s, e in _substitution_spans(src):
        if s == a:
            return src[a + 2:e - 1 if src[e - 1:e] == b")" else e]
    return b""


def _interp_term_flags(enc_words: list, hi: int, wi: int,
                       enclosing: bytes) -> bool:
    """True when a TERMINAL interpreter mode precedes word `wi` among
    head `hi`'s options — shell `-n`, `--help`/`--version`; python
    `-V`/`-h`/`--version`/`--help`. The scan ends at `--`, `-`, or the
    first non-option word (later words are argv)."""
    key = _command_key(
        enclosing[enc_words[hi][0]:enc_words[hi][1]])
    shorts = _INTERP_TERM_SHORT.get(key, b"")
    longs = _INTERP_TERM_LONG.get(key, frozenset())
    opt_ops = _INTERP_OPT_OPERAND.get(key, frozenset())
    pend = False
    for a, b in enc_words[hi + 1:wi]:
        if pend:
            pend = False              # an option's operand word —
            continue                  # never a flag itself
        t = _word_text(enclosing[a:b])
        if not t.startswith(b"-") or t in (b"-", b"--"):
            break
        if t in opt_ops:
            pend = True
            continue
        if t.startswith(b"--"):
            if t[2:].split(b"=", 1)[0] in longs:
                return True
            continue
        if any(c in shorts for c in t[1:]):
            return True
    return False


def _sh_positional_ok(words, hi, wi, src):
    """False when the word at wi sits in interpreter argv that is never
    executed or read: a terminal flag before the program (`-n`,
    `--version`, `--help`), or argv after a flag-supplied program
    (`-c <text>`, `-s` = stdin, or a post-`--` program name). Words
    following a real program FILE stay deps — the file may read its
    own argv (`bash scripts/a.sh scripts/x.sh`)."""
    head = _command_key(src[words[hi][0]:words[hi][1]])
    flag_prog = False      # program bound by -c/-s (later words = argv)
    prog_file = False      # program-file operand already bound
    dd = False             # past literal `--`
    opt_pend = False       # `-X`/`-W`-style operand word — never the
                           # program file (`python3 -X dev -V x.py`
                           # still hits `-V` — round-66, verified live)
    i = hi + 1
    while i < wi:
        a, pend = _word_redirects(
            src[words[i][0]:words[i][1]], _fresh_fds())
        if not a:
            i += 2 if pend else 1
            continue
        w = _operand_text(a)
        if opt_pend:
            # The operand word of `-X`/`-W`/`--check-hash-based-pycs`
            # — consumed, never the program. A bad pycs value aborts
            # the whole interpreter (`--check-hash-based-pycs bogus`
            # exits with usage — round-67, verified live); bad -X/-W
            # values only warn and still run.
            pend_opt = opt_pend
            opt_pend = False
            if pend_opt == _PYCS_OPT and w not in _PYCS_VALUES:
                return False
            i += 1
            continue
        if w in _INTERP_OPT_OPERAND.get(head, frozenset()):
            opt_pend = _PYCS_OPT if w == _PYCS_OPT else True
            i += 1
            continue
        if prog_file or flag_prog:
            break
        if dd:
            # First post-`--` word is the program FILE; a flag-shaped
            # name there aborts on open (`bash -- -c x` — the file
            # `-c` doesn't exist) so later words are dead argv.
            prog_file = True
            flag_prog = w.startswith(b"-") and w != b"-"
            continue
        if w == b"--":
            dd = True
        elif w.startswith(b"--") and len(w) > 2:
            lname = w[2:].split(b"=", 1)[0]
            if lname in _INTERP_TERM_LONG.get(head, frozenset()):
                return False
            if (b"--" + lname == _PYCS_OPT and b"=" in w
                    and w.split(b"=", 1)[1] not in _PYCS_VALUES):
                return False            # bad pycs value aborts
        elif w.startswith(b"-") and w != b"-":
            cluster = w[1:]
            ops = []                # operand letters in bind order —
                                    # `-o`/`-O` each take the next word
                                    # in cluster order; `-c`'s operand
                                    # is the first non-option word —
                                    # it binds LAST even when `c` leads
                                    # (`bash -co X n` gives o→X, c→n —
                                    # round-67, verified live)
            for cb in cluster:
                c = bytes([cb])
                if c in _INTERP_TERM_SHORT.get(head, b""):
                    return False
                if c == b"s":
                    flag_prog = True
                if c in (b"o", b"O"):
                    ops.append(c)
            if b"c" in cluster:
                ops.append(b"c")
            for oi, oc in enumerate(ops):
                owi = i + 1 + oi
                if owi == wi:
                    # The operand word — `-c`'s is program TEXT;
                    # `-o`/`-O`'s is an option NAME, never a script
                    # (`bash -o x.sh` errors "invalid option name"
                    # before opening anything — Codex on #130,
                    # round-67 review, verified live on bash/dash).
                    return oc == b"c"
                if owi >= len(words):
                    return False    # missing operand aborts
                t2 = _word_text(src[words[owi][0]:words[owi][1]])
                if (oc in (b"o", b"O")
                        and not _OPT_NAME_WORD.match(t2)):
                    return False    # invalid option name aborts
            i += 1 + len(ops)
            continue
        else:
            prog_file = True
        i += 1
    return (not flag_prog and not opt_pend and not (
        dd and prog_file and flag_prog))


def _stdin_rebind_counts(key: bytes, args: list) -> bool:
    """True when a reader head's `< f` stdin rebind is actually read —
    only when NO positional file operand replaces stdin as input.
    `head /dev/null <x` reads /dev/null and never opens fd0 (Devin on
    #1393/#12/#1959, round-65 review — verified live), while `cat - <x`
    reads x through its `-` operand and `cat <x` reads it outright.
    None from _reader_operands is an abort before any read — excluded."""
    files = _reader_operands(key, args)
    return (files is not None
            and (not files
                 or any(_operand_feeds_stream(o) for o in files)))


def _argv_only(words: list, src: bytes, start: int) -> list:
    """Argv texts of `src[w]` for `words[start:]` with redirect words
    and their separate targets dropped — `split --filter=sh f > /tmp/o`
    scans [`--filter=sh`, `f`] only; a bare `>`'s target word is eaten
    by the operator (Codex on #1959, round-65 review — verified live).
    Glued forms (`2>/dev/null`, `-<x`) collapse to the operand side —
    `-<x` still yields `-` (a stdin-feeder operand)."""
    out = []
    skip = False
    for a, b in words[start:]:
        raw = src[a:b]
        if skip:
            skip = False
            continue
        at, pend = _word_redirects(raw, _fresh_fds())
        if not at:
            # `''`/`""` yield b"" but ARE argv members (`sed -e ''`,
            # `grep -e ''` — Codex on #1393, round-68 review); a pure
            # redirect word's canon is non-empty — that tells them
            # apart.
            if _word_unquote(raw)[0] != b"":
                skip = pend is not None
                continue
        out.append(at)
    return out


def _argv_index(words: list, src: bytes, start: int, wi: int):
    """`wi`'s slot in `_argv_only(words, src, start)` — None when the
    word is a redirect operator or its target (never an argv member).
    Redirect words shift word-vs-argv indices — `split > o
    --filter='sh x' f` has the filter operand at word 3 but argv slot
    0 (round-66 review — verified live)."""
    pos = 0
    skip = False
    for wi2 in range(start, len(words)):
        if skip:
            skip = False
            if wi2 == wi:
                return None
            continue
        at, pend = _word_redirects(src[words[wi2][0]:words[wi2][1]],
                                   _fresh_fds())
        if not at:
            # Empty quoted operand — a real argv slot (same round-68
            # `_argv_only` distinction).
            if _word_unquote(src[words[wi2][0]:words[wi2][1]])[0] != b"":
                if wi2 == wi:
                    return None
                skip = pend is not None
                continue
        if wi2 == wi:
            return pos
        pos += 1
    return None


_SUDO_SHELL_FLAGS = frozenset({b"-s", b"--shell", b"-i", b"--login"})
# sudo short letters that bind an operand — in a cluster they swallow
# the REST of the word (`-us` is `-u s`, not shell mode).
# (`-C`/`--close-from` binds one too — `-Cs` is `-C s`, not shell
# mode — CodeRabbit on #1961, round-70 review).
_SUDO_OPERAND_LETTERS = frozenset(b"ughrtDRpUTC")


def _tail_owner(words: list, win: bytes, head: int):
    """Key of the argv-wrapper word owning `words[head]`'s tail — the
    last `_EXEC_WRAPPERS` word before it — or None."""
    i = head - 1
    while i >= 0:
        key = _command_key(win[words[i][0]:words[i][1]])
        if key in _EXEC_WRAPPERS:
            return key
        i -= 1
    return None


def _sudo_shell_tail(words: list, win: bytes, head: int) -> bool:
    """True when `words[head]` is the tail head of a `sudo -s`/
    `--shell`/`-i`/`--login` invocation — sudo runs the tail as ONE
    `$SHELL -c` program string, so the tail head word is program text
    even though it IS the effective head (round-66 — verified live:
    the shell's argv is `-c 'sh scripts/x.sh'`; bare `sudo` and
    operand-only runs like `-u root` keep the literal-name tail).
    Walks back over the tail to the wrapper that owns it, so
    `sudo nice -s x` (nice's `-s`, an abort) is not shell mode."""
    if _tail_owner(words, win, head) != b"sudo":
        return False
    i = head - 1
    while i >= 0 and \
            _command_key(win[words[i][0]:words[i][1]]) != b"sudo":
        i -= 1
    j = i + 1
    while j < head:
        t = _word_text(win[words[j][0]:words[j][1]])
        if _ASSIGN_WORD.match(t):
            j += 1
            continue
        if t == b"--":
            # End of options — everything after is literal argv
            # (`sudo -- -s x` tries to exec a program named `-s`).
            break
        if not t.startswith(b"-"):
            # The first non-option word is the COMMAND — sudo's
            # option run ends there, so `-s` after it belongs to the
            # command's argv (`sudo echo -s x` prints `-s x` — Devin
            # on #130, round-68 review — verified live). Operand words
            # of sudo's own options are consumed by `operand_next`
            # above, so a bare word here is never an operand.
            break
        if t in _SUDO_SHELL_FLAGS:
            return True
        cls = _wrapper_opt_class(b"sudo", t)
        if cls == "operand_next":
            j += 2
            continue
        if cls == "operand_glued" or cls == "describe":
            j += 1
            continue
        # A plain short cluster — `-Hs`, `-ns`, `-si` carry the shell
        # flag; an operand letter swallows the rest (`-us` = -u "s").
        if len(t) > 2 and not t.startswith(b"--"):
            for cb in t[1:]:
                if cb in _SUDO_OPERAND_LETTERS:
                    break
                if cb in (115, 105):       # s / i
                    return True
        j += 1
    return False


def _operand_feeds_stream(a: bytes) -> bool:
    """True when operand `a` re-feeds the stream: a `-`/fd-path name, or a
    `<(BODY)` process substitution whose inner body inherits the outer
    stdin and forwards it into a /dev/fd path the head reads —
    `cat <(cat)` re-reads the pipe (Codex on #127, round-17 review)."""
    if _stdin_path_operand(a):
        return True
    if a[:2] == b"<(":
        body = a[2:-1] if a.endswith(b")") else a[2:]
        return _sub_flow(body) in ("exec", "fwd")
    return False


def _numbered_data(data: bytes) -> bytes:
    """What a `cat -n`/`nl`/`pr -n`-style reader emits: every line
    prefixed `N<TAB>`."""
    return b"1\t" + data.replace(b"\n", b"\n1\t")


def _numbered_execs(data: bytes) -> bool:
    """True when NUMBERED bytes still execute — the `N<TAB>` prefix
    neuters each line's first command (`1: not found`), so only
    text after a top-level `;`/`&`/`|` can still run."""
    for line in data.split(b"\n"):
        for _ in _sub_cmd_seps(line):
            return True
    return False


def _emit_execs(data: bytes) -> bool:
    """True when emitted bytes can still execute a command — per
    line, a `cat -n`-style `N<TAB>` prefix eats only the first
    command (a `;`/`&`/`|` tail still runs), while an unnumbered
    non-blank line runs as-is (mixed `|&` merges carry raw fd2
    bytes alongside numbered fd1 bytes — Devin on #133, round-87).
    """
    for line in data.split(b"\n"):
        i = 0
        while i < len(line) and line[i:i + 1] == b" ":
            i += 1
        j = i
        while j < len(line) and line[j:j + 1].isdigit():
            j += 1
        if j > i and line[j:j + 1] == b"\t":
            for _ in _sub_cmd_seps(line):
                return True
        elif line.strip():
            return True
    return False


def _emit_script_execs(data: bytes) -> bool:
    """True when provable emitted bytes can execute script content —
    numbered `N<TAB>` lines carry the stream's bytes with each line's
    first command eaten (a top-level `;`/`&`/`|` tail still runs),
    while raw sibling text that doesn't echo a numbered line revives
    only by naming a `scripts/` file (`cat -n; echo OK` — `OK` never
    runs the script — Devin on #133/#17, round-91 — verified live)."""
    lines = data.split(b"\n")
    numbered = []
    for line in lines:
        i = 0
        while i < len(line) and line[i:i + 1] == b" ":
            i += 1
        j = i
        while j < len(line) and line[j:j + 1].isdigit():
            j += 1
        if j > i and line[j:j + 1] == b"\t":
            numbered.append(line[j + 1:])
    for line in lines:
        i = 0
        while i < len(line) and line[i:i + 1] == b" ":
            i += 1
        j = i
        while j < len(line) and line[j:j + 1].isdigit():
            j += 1
        if j > i and line[j:j + 1] == b"\t":
            for _ in _sub_cmd_seps(line):
                return True
            continue
        t = line.lstrip()
        if not t:
            continue
        if t[:1] in (b"(", b"{"):
            # A lone compound opener is a syntax error, not a command
            # (`echo "(" | sh` fails — Devin on #133, round-91).
            t = t[1:].lstrip()
            if not t:
                continue
        w = t.split(b" ", 1)[0]
        if b"(" in w or b"{" in w or w.isdigit():
            # A bare number isn't a command — `wc -l`'s `0` output
            # fails `0: not found` (Devin on #133, round-91 —
            # verified live).
            continue
        if not numbered:
            return True
        if b"scripts/" in t or t in numbered:
            return True
    return False


def _numbered_flows(ops: list, stream_src=None,
                    redir_tgt: bytes | None = None,
                    emit: bytes | None = None) -> bool:
    """True when a NUMBERED reader's emitted bytes still carry an
    executable command: the `N<TAB>` prefix neuters only each line's
    FIRST command (`1: not found`), while text after a top-level
    `;`/`&`/`|` still runs (`cat -n sep.sh | sh` executes the
    post-separator command — Devin on #130, round-62 review —
    verified live). Only scripts/-named operands can carry the dep
    (a plain file's commands running is outside the gate's model,
    same as an unnumbered read). A `-`/stdin operand reads the
    segment's stdin — when the stream provably carries a scripts/
    file (`stream_src`), its bytes get the same sep analysis as a
    file operand (`cat x | cat -n - | sh` runs `1` — Devin on #1393,
    round-63 review — verified live); an unprovable stream can't be
    ruled out and flows. An unreadable operand can't be ruled out —
    flows."""
    if _RESOLVE_ROOT is None:
        return True
    # No file operand at all means the reader defaults to stdin —
    # `cat sep.sh | nl | sh` still runs the post-`;` command on the
    # numbered stream (Devin on #1959, round-64 review — verified
    # live). A `-`/feed-stream operand hits the same path, and a `<`
    # input redirect rebinds that stdin to its file target
    # (`cat --number <sep.sh | sh` reads sep.sh, round-64 review).
    for a in ops or [redir_tgt or b"-"]:
        if _operand_feeds_stream(a):
            # `emit` is the stream's provable content — an `echo`'d
            # line's separators survive the N\t prefix (`echo 'a;b' |
            # cat -n | sh` runs b — round-86) while a separator-free
            # emit is dead (all first commands).
            if emit is not None:
                if _numbered_execs(emit):
                    return True
                continue
            if stream_src is None:
                return True
            a = stream_src
        if b"scripts/" not in a:
            continue
        if _PIN_SOURCE is not None:
            data = _pinned_bytes(a)
            if data is None:
                return True
        else:
            try:
                p = _RESOLVE_ROOT / a.decode(
                    "utf-8", "surrogateescape")
                if not p.is_file():
                    return True
                data = p.read_bytes()
            except OSError:
                return True
        for line in data.split(b"\n"):
            for _ in _sub_cmd_seps(line):
                return True
    return False


# Heads that read stdin to END OF FILE — after one runs, a later `;`
# sibling sharing the same stdin sees only EOF (`sh -c 'cat >/dev/null;
# sh'` runs sh on nothing — Devin on #9, round-17 review). Anything that
# may exit early (`head`, `tail`, `dd`, `grep`, `sed`, `awk`, `read`,
# `openssl`, `gpg`, interpreters) or reads nothing (`echo`, `date`,
# `true`) deliberately stays OUT: a false "drained" answer under-detects.
_SEG_STDIN_DRAINS = frozenset(
    b"cat wc tee xargs tr jq yq sort uniq tac rev base64 xxd od sponge "
    b"strings iconv expand unexpand comm join csplit tsort colrm col "
    b"hexdump hd uudecode uuencode fmt column paste fold nl cut pr "
    b"split diff cmp patch cksum sum md5sum sha1sum sha224sum "
    b"sha256sum sha384sum sha512sum b2sum gzip gunzip zcat bzip2 "
    b"bunzip2 bzcat xz unxz xzcat lz4 zstd bc dc mapfile readarray"
    .split())


def _seg_drains(body: bytes) -> bool:
    """True when the segment's first command reads the shared stdin to
    EOF — conservative membership plus stdin rebinding/operand checks
    (a `< f` rebind or file operand drains FILES, not the stream)."""
    ws = _shell_words(_mask_parens(body))
    if not ws:
        return False
    w0 = _word_text(body[ws[0][0]:ws[0][1]])
    if w0 in _SEG_RESERVED:
        # `if wc`/`then cat` — the condition/action command decides.
        return _seg_drains(body[ws[0][1]:])
    key, args, sfd, _ = _seg_head_args(body)
    if key is None or key not in _SEG_STDIN_DRAINS:
        return False
    if sfd is not None and sfd.get(0, _FD_IN) != _FD_IN:
        return False
    if key in (b"tee", b"tr", b"xargs", b"bc", b"dc",
               b"mapfile", b"readarray"):
        if key == b"xargs":
            # `xargs -a F`/`--arg-file F` reads its argv items from F —
            # the shared stdin is NOT drained (Devin on #1957, round-23
            # review — verified live). `-a -`/`-a /dev/stdin` still
            # read the pipe itself as the item source (Devin on
            # #1382/#128, round-24 review — verified live).
            afile = _xargs_argfile(args)
            if afile is not None and not _stdin_path_operand(afile):
                return False
            return True
        if key in (b"mapfile", b"readarray"):
            # `-n N`/`--line-count N` copies at most N records — the
            # tail still reaches a later `; sh` (Devin Review on
            # #1957, round-24 review — verified live). `-n 0` means
            # "all lines" — a full drain; a missing/non-numeric bound
            # fails closed as NOT drained.
            operand_opts = frozenset(
                {b"-d", b"-O", b"-s", b"-u", b"-C", b"-c"})
            i = 0
            ended = False
            while i < len(args):
                a = args[i]
                if not ended and a != b"-" and a.startswith(b"-"):
                    if a == b"--":
                        ended = True
                    elif a in operand_opts:
                        i += 2
                        continue
                    elif a in (b"-n", b"--line-count"):
                        if i + 1 >= len(args) or args[i + 1] != b"0":
                            return False
                        i += 1
                    elif (a.startswith(b"--line-count=")
                            and a[len(b"--line-count="):] != b"0"):
                        return False
                    elif (a.startswith(b"-n") and len(a) > 2
                            and not a.startswith(b"--")
                            and a[2:] != b"0"):
                        return False
                i += 1
            return True
        # `tee F`/`xargs CMD`/`tr`/`bc F` still read stdin to EOF —
        # their operands are outputs or program text, not inputs.
        return True
    if key == b"cat":
        ops = [a for a in args if _operand_feeds_stream(a) or (
            not a.startswith(b"-") and a != b"--")]
    else:
        if key == b"sort":
            # `--files0-from F` reads the input-file LIST from F —
            # the shared stdin is left untouched; `-`/fd-0 aliases
            # drain it as the list (Devin on #128, round-25 review —
            # verified live).
            f0 = _sort_files0(args)
            if f0 is not None:
                return _stdin_path_operand(f0)
        ops = _reader_operands(key, args)
        if ops is None:
            return False    # option error — the head emits nothing
    if ops and not any(_operand_feeds_stream(o) for o in ops):
        return False
    return True


def _sub_drains(body: bytes) -> bool:
    """True when the substitution body's FIRST command reads the
    shared stdin to EOF — the evaluated command (or the next sibling)
    sees only EOF. Partial readers (`head -1`) and non-readers
    (`printf x`) leave the stream live."""
    for s0, e0, kind in _sub_cmd_seps(body):
        if kind in (b"|", b";", b"&&", b"||", b"\n", b"&"):
            return _seg_drains(body[:s0])
    return _seg_drains(body)


# Heads whose operands NEVER replace the stdin read — `tee F` still
# echoes the pipe, `xargs CMD` uses it as command argv, `read`/
# `mapfile`/`readarray` take variable names, `tr SET SET` takes char
# sets (round-14 review).
_READER_STDIN_OPS = frozenset(
    {b"tee", b"tr", b"xargs", b"read", b"mapfile", b"readarray"})
# Interpreter heads whose positionals are PROGRAM text or its argv —
# `python -m base64 -d` names a codec, `python s.py` a file of code,
# `perl -e PROG` a program string; none is a stdin-replacing input
# file, so their operands never demote the stream (Codex on
# #127/#1380/#1957, round-16 review).
_OPAQUE_PROG_HEADS = frozenset(
    _SH_STDIN_HEADS | {b"bc", b"dc", b"python", b"python3", b"perl",
                       b"ruby", b"node", b"php", b"lua", b"tclsh"})
# Reader heads whose FIRST positional operand is program text — the
# pattern/script/filter, not an input file (`grep PAT F`, `sed SCRIPT
# F`, `awk PROG F`, `jq FILTER F`, `openssl SUBCOMMAND …`).
_READER_PROGRAM_FIRST = frozenset(
    {b"grep", b"egrep", b"fgrep", b"zgrep", b"rg", b"sed", b"awk",
     b"jq", b"yq", b"openssl"})
# Flags of reader heads that bind the FOLLOWING word as an option
# value or program text — never the stream input (a flag whose operand
# IS the input — `patch -i`, `xargs -a` — is deliberately absent so it
# still counts as a file operand).
_READER_FLAG_OPS = {
    b"head": frozenset({b"-n", b"-c", b"--lines", b"--bytes"}),
    b"tail": frozenset({b"-n", b"-c", b"--lines", b"--bytes",
                        b"--sleep-interval",
                        # `--max-unchanged-stats`/`-F` consumed words round-40
                        # treated as file operands (Devin on #1959, round-41
                        # review — verified live).
                        b"--max-unchanged-stats", b"--pid"}),
    b"grep": frozenset({b"-e", b"-f", b"-m", b"-A", b"-B", b"-C", b"-D",
                        b"--regexp", b"--file", b"--max-count",
                        b"--after-context", b"--before-context",
                        b"--context", b"--include", b"--exclude",
                        b"--exclude-dir", b"--exclude-from", b"--label",
                        b"--binary-files", b"--directories",
                        b"--devices", b"--group-separator"}),
    b"sed": frozenset({b"-e", b"-f", b"--expression", b"--file",
                       b"-l", b"--line-length"}),
    b"awk": frozenset({b"-f", b"-v", b"-F", b"-e", b"-E", b"--file",
                       b"--assign", b"--field-separator",
                       # Remaining required-arg longs (round-41 audit;
                       # `-e`/`--source`/`-E`/`--exec` are program-
                       # supplying too — _READER_PROG_FLAGS, round-42).
                       b"--exec", b"--include", b"--load",
                       b"--source"}),
    b"sort": frozenset({b"-k", b"-t", b"-o", b"-T", b"-S", b"--key",
                        b"--field-separator", b"--output",
                        b"--temporary-directory", b"--buffer-size",
                        # Operand-valued options — their value is not
                        # a file operand (Codex on #1957, round-24/30
                        # review — verified live).
                        b"--parallel", b"--compress-program",
                        b"--random-source", b"--batch-size",
                        b"--files0-from", b"--sort"}),
    b"fmt": frozenset({b"-w", b"--width", b"-g", b"--goal",
                        b"-p", b"--prefix"}),
    b"expand": frozenset({b"-t", b"--tabs"}),
    b"unexpand": frozenset({b"-t", b"--tabs"}),
    b"cut": frozenset({b"-f", b"-c", b"-b", b"-d", b"--fields",
                       b"--characters", b"--bytes", b"--delimiter",
                       b"--output-delimiter"}),
    b"paste": frozenset({b"-d", b"--delimiters"}),
    # tac's only value-taking option — `-b`/`--before` and `-r`/`--regex`
    # are boolean (Codex on #1957, round-30 review — verified live).
    b"tac": frozenset({b"-s", b"--separator"}),
    b"join": frozenset({b"-1", b"-2", b"-e", b"-j", b"-t", b"-o",
                        b"-a", b"-v"}),
    b"jq": frozenset({b"-f", b"--from-file", b"-L", b"--indent"}),
    b"yq": frozenset({b"-f", b"--from-file"}),
    b"tar": frozenset({b"-f", b"--file", b"-C", b"--directory"}),
    b"iconv": frozenset({b"-f", b"-t", b"--from-code", b"--to-code",
                         b"-o", b"--output"}),
    b"fold": frozenset({b"-w", b"--width"}),
    # `-p` (`--no-renumber`) is a flag, not a required-arg short —
    # `nl -p f` reads `f` as the FILE, and `nl -p` at argv end runs
    # (round-58 audit of `nl --help`, verified live).
    b"nl": frozenset({b"-b", b"-f", b"-h", b"-i", b"-l", b"-n",
                      b"-s", b"-v", b"-w",
                      # Required-arg longs (round-41 audit).
                      b"--body-numbering", b"--footer-numbering",
                      b"--header-numbering", b"--join-blank-lines",
                      b"--line-increment", b"--number-format",
                      b"--number-separator", b"--number-width",
                      b"--section-delimiter",
                      b"--starting-line-number"}),
    b"od": frozenset({b"-A", b"-j", b"-N", b"-S", b"-t", b"-w",
                      # Required-arg longs (round-41 audit).
                      b"--address-radix", b"--endian", b"--format",
                      b"--read-bytes", b"--skip-bytes"}),
    b"xxd": frozenset({b"-g", b"-c", b"-l", b"-o", b"-s"}),
    b"hexdump": frozenset({b"-e", b"-f", b"-n", b"-s",
                           b"--format", b"--format-file",
                           b"--length", b"--skip"}),
    b"strings": frozenset({b"-n", b"-t", b"-e", b"-U",
                          # `-s`/`-T` are the required-arg shorts for
                          # `--output-separator`/`--target` — `strings
                          # -s ,` consumes `,`, not a file (CodeRabbit
                          # on #130, round-43 — verified live).
                          b"-s", b"-T", b"--bytes",
                          b"--radix", b"--encoding",
                          # Required-arg longs (round-41 audit).
                          b"--unicode", b"--output-separator",
                          b"--target"}),
    b"split": frozenset({b"-l", b"-b", b"-C", b"-n", b"-a", b"-t",
                         b"--lines", b"--bytes", b"--line-bytes",
                         b"--number", b"--suffix-length",
                         # `--separator` takes SEP; `--filter` takes
                         # COMMAND (separate word verified — round-41).
                         b"--separator", b"--filter",
                         b"--additional-suffix"}),
    b"rg": frozenset({b"-e", b"-f", b"-m", b"-A", b"-B", b"-C", b"-g",
                      b"-t", b"-T", b"--regexp", b"--file",
                      b"--max-count", b"--after-context",
                      b"--before-context", b"--context", b"--glob",
                      b"--type", b"--type-not"}),
    # Only REQUIRED-arg shorts belong here — `-r`/`-d`/`-J`/`-T`/`-a`/
    # `-m`/`-t`/`-v`/`-c`/`-f`/`-F` are flags and `-e`/`-i`/`-n`/`-s`/
    # `-S` bind a value only when glued (`pr -s,`); listing either
    # class made `pr -r` at argv end abort "option requires an
    # argument" and stole the next file operand (Codex on #1393,
    # round-58 review — verified live on coreutils 8.32).
    b"pr": frozenset({b"-D", b"-h", b"-l", b"-N", b"-o", b"-w", b"-W",
                      # Required-arg longs (round-41 audit —
                      # `--pages` verified live; `--indent` errors
                      # "option requires an argument" — CodeRabbit on
                      # #1959, round-42 review, verified live).
                      b"--columns", b"--date-format",
                      b"--first-line-number", b"--header", b"--indent",
                      b"--length", b"--page-width", b"--pages",
                      b"--width"}),
}
# GNU long options taking an OPTIONAL argument — valid only glued
# (`--color=always`); a separate word is NOT the option's operand
# (`grep --color always` uses `always` as the PATTERN — getopt_long
# optional_argument semantics, round-41 audit).
_READER_GNU_OPTARG = {
    b"grep": frozenset({b"--color", b"--colour"}),
    b"sed": frozenset({b"--in-place"}),
    b"pr": frozenset({b"--expand-tabs",
                      b"--number-lines", b"--output-tabs",
                      b"--sep-string", b"--separator"}),
    b"od": frozenset({b"--strings", b"--width"}),
    b"tail": frozenset({b"--follow"}),
    b"awk": frozenset({b"--dump-variables", b"--lint",
                       b"--profile",
                       # `--pretty-print[=FILE]` is OPTIONAL-arg — the
                       # separate word is still the PROGRAM (`awk
                       # --pretty-print '1' F` runs '1' on F,
                       # pretty-printing to awkprof.out — Codex on
                       # #130, round-43 — verified live).
                       b"--pretty-print"}),
    b"hexdump": frozenset({b"--color"}),
    b"split": frozenset({b"--numeric-suffixes",
                         b"--hex-suffixes"}),
}
_READER_GNU_OPTARG[b"egrep"] = _READER_GNU_OPTARG[b"grep"]
_READER_GNU_OPTARG[b"fgrep"] = _READER_GNU_OPTARG[b"grep"]
_READER_GNU_OPTARG[b"zgrep"] = _READER_GNU_OPTARG[b"grep"]
_READER_GNU_OPTARG[b"hd"] = _READER_GNU_OPTARG[b"hexdump"]
_READER_FLAG_OPS[b"egrep"] = _READER_FLAG_OPS[b"grep"]
_READER_FLAG_OPS[b"fgrep"] = _READER_FLAG_OPS[b"grep"]
_READER_FLAG_OPS[b"zgrep"] = _READER_FLAG_OPS[b"grep"]
_READER_FLAG_OPS[b"hd"] = _READER_FLAG_OPS[b"hexdump"]
# Program-supplying flag operands — `grep -e PAT`/`sed -e SCRIPT`
# (glued `-ePAT` included) mean the first positional is already a
# FILE.
_READER_PROG_FLAGS = {
    b"grep": frozenset({b"-e", b"-f", b"--regexp", b"--file"}),
    b"sed": frozenset({b"-e", b"-f", b"--expression", b"--file"}),
    b"awk": frozenset({b"-f", b"--file",
                       # `-e`/`--source` supply program TEXT and
                       # `-E`/`--exec` a program FILE (gawk --help) —
                       # `awk --source P F` reads F as DATA, not the
                       # program (Codex on #130, round-42 review —
                       # verified live).
                       b"-e", b"-E", b"--source", b"--exec"}),
    b"jq": frozenset({b"-f", b"--from-file"}),
    b"yq": frozenset({b"-f", b"--from-file"}),
}
_READER_PROG_FLAGS[b"egrep"] = _READER_PROG_FLAGS[b"grep"]
_READER_PROG_FLAGS[b"fgrep"] = _READER_PROG_FLAGS[b"grep"]
_READER_PROG_FLAGS[b"zgrep"] = _READER_PROG_FLAGS[b"grep"]
_READER_PROG_FLAGS[b"rg"] = frozenset({b"-e", b"-f", b"--regexp",
                                      b"--file"})
# Options whose operand must come from a fixed value set — anything
# else aborts before any read (`strings --unicode bad` errors
# "invalid argument to -U/--unicode" — Codex on #130, round-42
# review — verified live; `-e`/`--encoding`/`-t`/`--radix` share the
# same fixed domains).
_READER_OPT_VALUES = {
    b"strings": {
        # `-e`/`--encoding` picks a byte encoding ({s,S,l,L,b,B} —
        # verified live on binutils 2.38).
        b"-e": frozenset({b"s", b"S", b"l", b"L", b"b", b"B"}),
        b"--encoding": frozenset({b"s", b"S", b"l", b"L", b"b",
                                  b"B"}),
        # `-U`/`--unicode` picks the unicode MODE — a DIFFERENT
        # domain: single letters AND full names both bind (`-U d`,
        # `--unicode=hex` — Devin/Codex/CodeRabbit on #130/#1959/
        # #12, round-43 — verified live). `show`/`s` ride along for
        # newer binutils builds (over-block-safe).
        b"-U": frozenset({b"d", b"s", b"i", b"l", b"e", b"x",
                          b"h", b"default", b"invalid", b"locale",
                          b"escape", b"hex", b"highlight",
                          b"show"}),
        b"--unicode": frozenset({b"d", b"s", b"i", b"l", b"e",
                                 b"x", b"h", b"default", b"invalid",
                                 b"locale", b"escape", b"hex",
                                 b"highlight", b"show"}),
        b"-t": frozenset({b"d", b"o", b"x"}),
        b"--radix": frozenset({b"d", b"o", b"x"}),
    },
    b"grep": {
        # `--binary-files` picks a fixed MODE — binary/text/
        # without-match; anything else exits "unknown binary-files
        # type" before any read (Codex on #130, round-52 review —
        # verified live).
        b"--binary-files": frozenset(
            {b"binary", b"text", b"without-match"}),
    },
    b"tail": {
        # `--follow` accepts only `name`/`descriptor` (`--retry`
        # flips it to `name`; bare `--follow` defaults to
        # `descriptor`) — `tail --follow=wat` exits "invalid
        # argument 'wat' for '--follow'" before any read (Codex on
        # #130, round-62 review — verified live).
        b"--follow": frozenset({b"name", b"descriptor"}),
    },
}
# Reader options whose operand must parse as a number — an invalid
# value aborts before any read (`tail --pid nope`, `pr --indent xyz`
# — Codex on #130, round-45 review, verified live). The digit is the
# numeric domain: 0 = GNU non-negative integer (`+1` runs, `-1`
# aborts — Devin on #1959, round-46) bound to UINTMAX; pr's options
# parse as C `int` instead — 1 = zero-or-more (`-o 0` runs), 2 =
# SIGNED (`-N -1` and `-N -2147483648` run, `-2147483649` aborts),
# 3 = strictly positive (`-l 0` aborts, `2147483647` runs,
# `2147483648` aborts) — Devin on #1393/#1959/#12, round-59 review,
# all verified live.
_READER_NUM_VALS = {
    # `--max-unchanged-stats` shares the non-negative-integer domain —
    # `tail --max-unchanged-stats=bad` aborts before any read (Codex
    # on #130, round-48 review — verified live).
    b"tail": {b"--pid": 0, b"--max-unchanged-stats": 0},
    # `-N` is `first line number` (signed); `-o` is `indent` (zero
    # legal); `-l`/`-w`/`-W`/`--columns` want a positive int.
    b"pr": {b"--indent": 1, b"-o": 1,
            b"-N": 2, b"--first-line-number": 2,
            b"-l": 3, b"--length": 3,
            b"-w": 3, b"--width": 3,
            b"-W": 3, b"--page-width": 3,
            b"--columns": 3},
}

# Page-range operands — `--pages FIRST[:LAST]` and the `+FIRST[:LAST]`
# operand form abort on anything but a non-zero number with an optional
# `:LAST` (`--pages=bad`, `--pages=2:`, `+bad`, `0` all exit before the
# read — Codex on #130, round-49 review — verified live).
_READER_PAGE_VALS = {
    b"pr": frozenset({b"--pages"}),
}


def _pages_ok(v: bytes) -> bool:
    if v[:1] == b"+":
        v = v[1:]
    head, sep, tail = v.partition(b":")
    # Either component past UINTMAX aborts "argument too large" before
    # the read (`--pages=18446744073709551616`, `=1:18446744073709551616`
    # — Codex on #130, round-58 review — verified live). The digit
    # guard also keeps int() under the 4300-digit parse limit.
    hd = head.lstrip(b"0") or b"0"
    td = tail.lstrip(b"0") or b"0"
    if len(hd) > 20 or len(td) > 20:
        return False
    if not head.isdigit():
        return False
    h = int(hd)
    if h == 0 or h > (1 << 64) - 1:
        return False
    # `--pages FIRST:LAST` — LAST must be >= FIRST (`1:0` and `2:1`
    # abort "invalid page range" before any read — Devin on #130/#12/
    # #1959, round-50 review — verified live).
    return (not sep
            or (tail.isdigit()
                and h <= int(td) <= (1 << 64) - 1))


def _num_ok(v: bytes, dom: int = 0) -> bool:
    """Digit forms by domain (see _READER_NUM_VALS). int() raises
    ValueError past Python's 4300-digit parse limit — a
    significant-digit guard keeps resolution from crashing on absurd
    operands, and zero-padding is legal everywhere (`head -n <5000
    zeros>1` prints one line — Devin on #12/#1393, round-58 review,
    verified live).

    dom 0 — `+`-prefixed or bare digits up to UINTMAX (`tail --pid`);
    dom 1 — pr's unsigned C int (`-o 0` legal, bound 2147483647);
    dom 2 — pr's SIGNED C int (`-N -1`, `-N -2147483648` run);
    dom 3 — pr's positive C int (`-l 0` aborts)."""
    neg = v[:1] == b"-"
    if neg and dom != 2:
        return False
    n = v[1:] if v[:1] in (b"+", b"-") else v
    d = n.lstrip(b"0")
    if not n.isdigit():
        return False
    if dom == 2:
        return (len(d) <= 10
                and int(d or b"0") <= (2147483648 if neg
                                       else 2147483647))
    if dom == 3:
        return (len(d) <= 10
                and 0 < int(d or b"0") <= 2147483647)
    if dom == 1:
        return len(d) <= 10 and int(d or b"0") <= 2147483647
    return len(d) <= 20 and int(d or b"0") <= (1 << 64) - 1


# Complete GNU long-option sets per reader head — abbreviation resolves
# only against the FULL set: a prefix matching ≥2 options (or none) is
# a command error, not an abbreviation (`sort --s` matches both
# `--sort` and `--stable` — GNU sort aborts before reading a byte;
# Devin on #128, round-35 review — verified live). Heads parsed by
# non-GNU option parsers (jq/yq/rg/xxd) are absent — they never
# abbreviate.
_READER_GNU_OPS = {
    b"cat": frozenset({b"--number", b"--number-nonblank", b"--show-all",
                       b"--show-ends", b"--show-nonprinting",
                       b"--show-tabs", b"--squeeze-blank", b"--help",
                       b"--version"}),
    b"head": frozenset({b"--lines", b"--bytes", b"--quiet", b"--silent",
                        b"--verbose", b"--zero-terminated", b"--help",
                        b"--version"}),
    b"tail": frozenset({b"--lines", b"--bytes", b"--follow", b"--pid",
                        b"--quiet", b"--silent", b"--retry",
                        b"--sleep-interval", b"--verbose",
                        b"--max-unchanged-stats",
                        b"--zero-terminated", b"--help", b"--version"}),
    b"grep": frozenset({b"--extended-regexp", b"--fixed-strings",
                        b"--basic-regexp", b"--regexp", b"--ignore-case",
                        b"--word-regexp", b"--line-regexp", b"--count",
                        b"--color", b"--colour", b"--line-buffered",
                        b"--line-number", b"--with-filename",
                        b"--no-filename", b"--invert-match", b"--silent",
                        b"--quiet", b"--files-with-matches",
                        b"--files-without-match", b"--max-count",
                        b"--before-context", b"--after-context",
                        b"--context", b"--binary", b"--text",
                        b"--directories", b"--devices", b"--recursive",
                        b"--dereference-recursive", b"--include",
                        b"--exclude", b"--exclude-from",
                        b"--exclude-dir", b"--file", b"--group-separator",
                        b"--no-group-separator", b"--only-matching",
                        b"--byte-offset", b"--null", b"--help",
                        b"--binary-files", b"--initial-tab",
                        b"--label", b"--no-ignore-case",
                        b"--no-messages", b"--null-data",
                        b"--version", b"--perl-regexp"}),
    b"sed": frozenset({b"--expression", b"--file", b"--in-place",
                       b"--quiet", b"--silent", b"--line-length",
                       b"--posix", b"--regexp-extended",
                       b"--follow-symlinks", b"--separate", b"--sandbox",
                       b"--null-data", b"--debug", b"--unbuffered",
                       # `--binary` and `--zero-terminated` are real
                       # sed options that still forward the stream
                       # (`sed '' --binary` — Codex on #1393,
                       # round-61 review — verified live).
                       b"--binary", b"--zero-terminated",
                       b"--help", b"--version"}),
    b"awk": frozenset({b"--assign", b"--characters-as-bytes",
                       b"--copyright", b"--debug", b"--dump-variables",
                       b"--exec", b"--field-separator", b"--file",
                       b"--gen-pot", b"--help", b"--include", b"--lint",
                       b"--lint-old", b"--load", b"--no-optimize",
                       b"--non-decimal-data", b"--optimize",
                       b"--posix", b"--pretty-print", b"--profile",
                       b"--re-interval", b"--sandbox", b"--source",
                       b"--traditional", b"--use-lc-numeric",
                       # `--trace` prints the parse tree to stderr
                       # and still runs the program (gawk 5.3+;
                       # older gawks abort — over-block, safe —
                       # Codex on #1393, round-42 review).
                       b"--trace",
                       b"--version", b"--bignum"}),
    # `--check` is deliberately absent: it is a validation mode that
    # emits nothing on stdout — an unknown-option abort models the
    # observable stdout the same way.
    b"sort": frozenset({b"--batch-size", b"--buffer-size",
                        b"--compress-program", b"--debug",
                        b"--dictionary-order", b"--field-separator",
                        b"--files0-from", b"--general-numeric-sort",
                        b"--human-numeric-sort", b"--ignore-case",
                        b"--ignore-leading-blanks", b"--ignore-nonprinting",
                        b"--key", b"--merge", b"--month-sort",
                        b"--numeric-sort",
                        b"--output", b"--parallel", b"--random-sort",
                        b"--random-source", b"--reverse", b"--sort",
                        b"--stable", b"--temporary-directory",
                        b"--unique", b"--version-sort",
                        b"--zero-terminated", b"--help", b"--version"}),
    b"fmt": frozenset({b"--width", b"--goal", b"--prefix",
                       b"--split-only", b"--tagged-paragraph",
                       b"--uniform-spacing", b"--crown-margin",
                       b"--help", b"--version"}),
    b"expand": frozenset({b"--tabs", b"--initial", b"--help",
                          b"--version"}),
    b"unexpand": frozenset({b"--tabs", b"--all", b"--first-only",
                            b"--help", b"--version"}),
    b"cut": frozenset({b"--fields", b"--characters", b"--bytes",
                       b"--delimiter", b"--complement",
                       b"--only-delimited", b"--output-delimiter",
                       b"--zero-terminated", b"--help", b"--version"}),
    b"paste": frozenset({b"--delimiters", b"--serial",
                         b"--zero-terminated", b"--help", b"--version"}),
    b"tac": frozenset({b"--separator", b"--before", b"--regex",
                       b"--help", b"--version"}),
    b"join": frozenset({b"--check-order", b"--header", b"--ignore-case",
                        b"--nocheck-order", b"--zero-terminated",
                        b"--help", b"--version"}),
    b"iconv": frozenset({b"--from-code", b"--to-code", b"--output",
                         b"--list", b"--verbose", b"--silent",
                         b"--usage", b"--help",
                         b"--version"}),
    b"fold": frozenset({b"--width", b"--bytes", b"--spaces", b"--help",
                        b"--version"}),
    b"nl": frozenset({b"--body-numbering", b"--header-numbering",
                      b"--footer-numbering", b"--starting-line-number",
                      b"--line-increment", b"--no-renumber",
                      b"--join-blank-lines", b"--number-format",
                      b"--number-width", b"--number-separator",
                      b"--section-delimiter", b"--help", b"--version"}),
    b"od": frozenset({b"--address-radix", b"--skip-bytes",
                      b"--read-bytes", b"--strings", b"--format",
                      b"--width", b"--traditional", b"--endian",
                      b"--output-duplicates",
                      b"--help", b"--version"}),
    b"hexdump": frozenset({b"--canonical", b"--one-byte-char",
                           b"--one-byte-octal", b"--two-bytes-decimal",
                           b"--two-bytes-octal",
                           b"--two-bytes-hex", b"--format",
                           b"--format-file", b"--length", b"--skip",
                           b"--no-squeezing", b"--color", b"--help",
                           b"--version"}),
    b"strings": frozenset({b"--all", b"--bytes", b"--encoding",
                           b"--print-file-name", b"--radix", b"--target",
                           b"--include-all-whitespace",
                           b"--output-separator", b"--data",
                           b"--unicode", b"--help",
                           b"--version"}),
    b"split": frozenset({b"--lines", b"--bytes", b"--line-bytes",
                         b"--number", b"--additional-suffix",
                         b"--suffix-length", b"--filter",
                         b"--elide-empty-files", b"--numeric-suffixes",
                         b"--hex-suffixes", b"--separator",
                         b"--unbuffered", b"--verbose", b"--help",
                         b"--version"}),
    b"pr": frozenset({b"--columns", b"--across",
                      b"--show-control-chars", b"--double-space",
                      b"--date-format", b"--expand-tabs", b"--form-feed",
                      b"--header", b"--output-tabs", b"--join-lines",
                      b"--length", b"--merge", b"--number-lines",
                      b"--first-line-number", b"--indent",
                      b"--no-file-warnings", b"--separator",
                      b"--sep-string", b"--omit-header",
                      b"--omit-pagination", b"--show-nonprinting",
                      b"--pages", b"--width", b"--page-width",
                      b"--help", b"--version"}),
}
_READER_GNU_OPS[b"egrep"] = _READER_GNU_OPS[b"grep"]
_READER_GNU_OPS[b"fgrep"] = _READER_GNU_OPS[b"grep"]
_READER_GNU_OPS[b"zgrep"] = _READER_GNU_OPS[b"grep"]
_READER_GNU_OPS[b"hd"] = _READER_GNU_OPS[b"hexdump"]


def _reader_operands(key: bytes, args: list):
    """Positional file operands of reader head `key` — flags and their
    operand values folded away; `--` ends option parsing; the first
    positional is dropped for program-first heads unless a program flag
    already supplied it (`grep -e p f` — `f` is a file). Returns None
    when an option error aborts the command before it reads anything —
    an ambiguous or unrecognized GNU long prefix (`sort --s` matches
    both --sort and --stable; Devin on #128, round-35 review —
    verified live)."""
    if key == b"dd":
        # `dd` operands are `key=value` — `dd status=none` still copies
        # stdin to stdout; only `if=FILE` replaces the input (Codex on
        # #1957, round-17 review).
        return [a.split(b"=", 1)[1] for a in args
                if a.startswith(b"if=")]
    flagops = _READER_FLAG_OPS.get(key, frozenset())
    optarg = _READER_GNU_OPTARG.get(key, frozenset())
    progflags = _READER_PROG_FLAGS.get(key, frozenset())
    gnu = _READER_GNU_OPS.get(key)
    ops: list[bytes] = []
    prog_seen = ended = False
    prw = prc = None      # pr's effective page width / --columns
    i = 0
    while i < len(args):
        a = args[i]
        if not ended and a != b"-" and a.startswith(b"-"):
            if a == b"--":
                ended = True
            elif gnu is not None and a.startswith(b"--"):
                # GNU getopt_long: an EXACT option name always
                # resolves even when another option shares its
                # prefix (`cat --number` is valid though
                # `--number-nonblank` exists — Devin round-39,
                # verified live); a non-exact prefix must name
                # EXACTLY one option — ambiguity or an unknown name
                # aborts the command (round-35).
                base = a.split(b"=", 1)[0]
                if base in gnu:
                    resolved = base
                else:
                    cands = [o for o in gnu if o.startswith(base)]
                    if len(cands) != 1:
                        return None
                    resolved = cands[0]
                if resolved in (b"--help", b"--version",
                                b"--usage"):
                    # Print-and-exit modes — the reader never
                    # touches the stream (`iconv --usage`, `tail
                    # --version` — Codex on #1959, round-45 review,
                    # verified live).
                    return None
                if resolved in flagops:
                    prog_seen |= resolved in progflags
                    if b"=" not in a and i + 1 >= len(args):
                        # A required-arg long at argv end aborts —
                        # `pr --indent` errors "option '--indent'
                        # requires an argument" (Devin on #130,
                        # round-43 — verified live).
                        return None
                    valset = _READER_OPT_VALUES.get(
                        key, {}).get(resolved)
                    dom = _READER_NUM_VALS.get(
                        key, {}).get(resolved)
                    rangev = resolved in _READER_PAGE_VALS.get(
                        key, frozenset())
                    if (valset is not None or dom is not None
                            or rangev):
                        v = (a.split(b"=", 1)[1] if b"=" in a
                             else args[i + 1])
                        if valset is not None and v not in valset:
                            return None
                        if dom is not None and not _num_ok(v, dom):
                            return None
                        if rangev and not _pages_ok(v):
                            return None
                        if key == b"pr" and dom is not None:
                            if resolved in (b"-w", b"--width",
                                            b"-W", b"--page-width"):
                                prw = int(v.lstrip(b"+").lstrip(b"0")
                                          or b"0")
                            elif resolved == b"--columns":
                                prc = int(v.lstrip(b"+").lstrip(b"0")
                                          or b"0")
                    i += 1 if b"=" in a else 2
                    continue
                if resolved in optarg:
                    # An optional-arg long binds a value ONLY glued
                    # (`--color=auto`); a separate word stays a
                    # positional operand (round-41 audit). A glued
                    # value still validates against the fixed set —
                    # `tail --follow=wat` aborts "invalid argument"
                    # before any read (Codex on #130, round-62
                    # review — verified live).
                    if b"=" in a:
                        vset = _READER_OPT_VALUES.get(
                            key, {}).get(resolved)
                        if (vset is not None
                                and a.split(b"=", 1)[1] not in vset):
                            return None
                    prog_seen |= resolved in progflags
                    i += 1
                    continue
                if b"=" in a:
                    # `=v` on a flag-only option aborts before any
                    # read — `cat --number=1` errors out (Codex +
                    # CodeRabbit round-41, verified live).
                    return None
                prog_seen |= resolved in progflags
                i += 1
                continue
            elif a in flagops:
                # A value option consumes the following word (short
                # options are exact; long options resolved above).
                prog_seen |= a in progflags
                if i + 1 >= len(args):
                    # `strings -U` / `tail --pid` with no operand
                    # aborts — "option requires an argument" (Devin
                    # on #130, round-43 — verified live).
                    return None
                valset = _READER_OPT_VALUES.get(
                    key, {}).get(a)
                dom = _READER_NUM_VALS.get(key, {}).get(a)
                rangev = a in _READER_PAGE_VALS.get(key, frozenset())
                if (valset is not None or dom is not None or rangev):
                    v = args[i + 1]
                    if valset is not None and v not in valset:
                        return None
                    if dom is not None and not _num_ok(v, dom):
                        return None
                    if rangev and not _pages_ok(v):
                        return None
                    if (key == b"pr" and dom is not None
                            and a in (b"-w", b"-W")):
                        prw = int(v.lstrip(b"+").lstrip(b"0") or b"0")
                i += 2
                continue
            elif (len(a) > 2 and a[:2] in flagops
                    and (a[:2] in _READER_OPT_VALUES.get(key, {})
                         or a[:2] in _READER_NUM_VALS.get(key, {})
                         or a[:2] in _READER_PAGE_VALS.get(
                             key, frozenset()))):
                # A glued fixed-domain/numeric value aborts like its
                # separate form — `-Ubad` like `-U bad`, `-obad` like
                # `-o bad` (Devin on #130, round-55 — verified live:
                # `pr -obad` exits "invalid line offset").
                v = a[2:]
                valset = _READER_OPT_VALUES.get(key, {}).get(a[:2])
                if valset is not None and v not in valset:
                    return None
                dom = _READER_NUM_VALS.get(key, {}).get(a[:2])
                if dom is not None and not _num_ok(v, dom):
                    return None
                if (a[:2] in _READER_PAGE_VALS.get(key, frozenset())
                        and not _pages_ok(v)):
                    return None
                if (key == b"pr" and dom is not None
                        and a[:2] in (b"-w", b"-W")):
                    prw = int(v.lstrip(b"+").lstrip(b"0") or b"0")
                i += 1
                continue
            elif (len(a) > 2 and a[:2] in progflags) or (
                    a.startswith(b"--") and b"=" in a
                    and (a.split(b"=", 1)[0] in progflags
                         or any(f[:len(a.split(b"=", 1)[0])]
                                == a.split(b"=", 1)[0]
                                for f in progflags))):
                # glued `-ePAT` or long `--regexp=P`/`--file=F` program
                prog_seen = True
            i += 1
            continue
        if key == b"pr" and a[:1] == b"+":
            # `pr +FIRST[:LAST]` — a page spec, not a file operand;
            # an invalid one aborts like `--pages` (Codex on #130,
            # round-49 review — verified live: `+bad` errors out).
            if not _pages_ok(a[1:]):
                return None
            i += 1
            continue
        ops.append(a)
        i += 1
    if (key == b"pr" and prc is not None
            and prc > ((prw if prw is not None else 72) + 1) // 2):
        # `--columns` aborts "page width too narrow" once a column
        # gets under two chars — the bound is (width + 1) / 2 on the
        # last -w/-W, defaulting to 72 (verified live: 36 runs / 37
        # aborts at 72, 50 runs / 51 aborts at -w 100).
        return None
    if key in _READER_PROGRAM_FIRST and not prog_seen and ops:
        ops = ops[1:]
    return ops


def _seg_prov(body: bytes, prov: str,
              stream_src: bytes | None = None,
              ifs: bytes | None = None):
    """Advance the output provenance `prov` through one pipeline stage
    body. Returns None when the stage EXECUTES its input (a dep — the
    stream is consumed by an interpreter); otherwise the provenance of
    the stage's stdout.

    A sink head emits a replacement (`wc -l`), a diverted stdout emits
    nothing (`tee >/dev/null`), a `< file` rebind or a plain file
    operand emits the file — each resets provenance to "own"."""
    if not body.strip():
        return prov
    # A leading compound keyword strips for classification only.
    # `if`/`elif`/`while`/`until`/`for`/`case`/`select` open a CONDITION
    # sharing the compound's stdin: a non-reader (`:`, `true`, `[`)
    # leaves the stream for `then …` — transparent; a reader (`cat`,
    # `wc`) drains or re-emits it; an interpreter executes it (dep).
    # `then`/`else`/`do`/`in`/`!`/`coproc`/`function` introduce the
    # action — classify the remainder as the command it is. A bare
    # `fi`/`done`/`esac` emits no captured data; preserving provenance
    # there made `$(if true; then echo hi; fi)` a false dep (CodeRabbit
    # on #1957, round-15 review).
    ws = _shell_words(_mask_parens(body))
    if ws and _word_text(body[ws[0][0]:ws[0][1]]) in _SEG_RESERVED:
        first = _word_text(body[ws[0][0]:ws[0][1]])
        rest = body[ws[0][1]:]
        if not _shell_words(_mask_parens(rest)):
            # A bare compound closer emits whatever its body emitted —
            # `if :; then cat; fi | sh` pipes cat's bytes to sh (Devin
            # on #1380/#1957, round-16 review); `then echo hi` already
            # reset the provenance before `fi` sees it.
            return prov
        if first in _SEG_COND_OPENERS:
            v2 = _stdin_exec_head(rest, stream_src)
            if v2 == "exec":
                return None if prov in ("up", "script", "thru") else "own"
            k2, _, _, _ = _seg_head_args(rest)
            if k2 is not None and (
                    k2 in _COND_STREAM_THROUGH
                    or k2 in (b":", b"[", b"test")):
                # The condition never reads stdin — the stream survives
                # for `then …` but this segment emits nothing: "thru".
                return "thru"
            if v2 == "sink":
                return "own"  # a reader replaced the stream (`if wc`)
            # The condition forwarded the stream — unless its first
            # stage's own fd1 is diverted: `if cat >/dev/null` drains
            # the script to a file and `then`/downstream see nothing
            # (Codex on #1957, round-29 review — verified live).
            if _stdout_redirected(_cmd_window(rest, 0)):
                return "own"
            return prov  # a reader forwards its emission (`if cat`)
        body = rest
    v = _stdin_exec_head(body, stream_src)
    if v == "exec":
        # Executing UPSTREAM/SCRIPT bytes is a dep — but an interpreter
        # handed replaced content (`cat scripts/x.sh | wc -l | sh` —
        # sh runs a line count, Devin on #127, round-14 review) is not.
        # Its output is its own either way, so the walk continues.
        return None if prov in ("up", "script", "thru") else "own"
    if v == "sink":
        return "own"       # the stage emits a replacement, not content
    # "other" — a pass-through or unknown head.
    tgt0: dict = {}
    key, args, sfd, head_end = _seg_head_args(body, tgt0)
    if key is not None:
        fd_in = sfd is None or sfd.get(0, _FD_IN) == _FD_IN
        if key == b"cat":
            # `cat` forwards the pipe when it reads stdin (no operand,
            # or a `-`/`/dev/stdin` operand joins the input list —
            # `cat f -` reads BOTH f and the pipe, round-13 review);
            # a plugin script's bytes join the stream when its operand
            # names one; a plain file operand (`cat f`) or a `< file`
            # rebind emits unrelated bytes — unless the rebind names
            # the script (`cat <scripts/x.sh` emits it — round-60
            # review).
            if (any(b"scripts/" in arg for arg in args)
                    or (b"scripts/" in (tgt0.get(0) or b"")
                        and _stdin_rebind_counts(key, args))):
                prov = "script"
            elif not fd_in:
                prov = "own"
            else:
                ops = [a2 for a2 in args if _operand_feeds_stream(a2) or (
                    not a2.startswith(b"-") and a2 != b"--")]
                if ops and not any(_operand_feeds_stream(o) for o in ops):
                    prov = "own"
        elif key in _EMIT_PIPE_READERS:
            # split/csplit route their scripts/ operand through their
            # own branch below — whether the file's bytes reach stdout
            # is a `-n K/N`/filter question, not a read question.
            if key == b"sort" and _sort_diverts(args):
                # `-o`/`--output FILE` sends the result to FILE — a
                # downstream pipe sees nothing (`sort --out /tmp/o`
                # — Codex on #1393, round-52 review, verified live).
                prov = "own"
            elif (key not in (b"split", b"csplit")
                    and (any(b"scripts/" in arg for arg in args)
                         or (b"scripts/" in (tgt0.get(0) or b"")
                             and _stdin_rebind_counts(key, args)))):
                # A `< scripts/f` rebind reads the script like a file
                # operand — `nl <sep.sh | sh` still execs the post-`;`
                # command past the line numbers (Devin on #1959,
                # round-64 review — verified live). A numbered sep-
                # free source already sank in _stdin_exec_head.
                prov = "script"
            elif key in (b"split", b"csplit"):
                # split/csplit write chunks to FILES — the input
                # stream never reaches stdout UNLESS a `--filter CMD`
                # pipes each chunk to CMD (Codex on #130, round-41).
                # The filter's own stdout decides: `--filter=cat`
                # forwards, `--filter=true`/`false` emit nothing
                # (Devin/Codex on #130, round-42 — verified live),
                # and a filter that EXECUTES its stdin (`sh`) is a
                # dep. GNU getopt_long resolves unique prefixes —
                # `--fil=cat` is `--filter` (CodeRabbit on #1959,
                # round-42 — verified live; csplit has no --fi*
                # option, so the prefix check is split-only). The
                # `-n` K/N stdout modes stream the chunk even from
                # an unseekable pipe on coreutils ≥9.x — the input
                # is buffered to a temp file (Codex on #130/#1959,
                # round-51 review — verified live on 9.4; 8.32
                # aborts — union models the running case).
                # A `< file` stdin rebind is SEEKABLE — `-n K/N`
                # chunk-selects work on it (`split -n 1/1 -
                # <scripts/x.sh | sh` streams the script — Devin on
                # #130/#12/#1393, round-48 review, verified live).
                # `< /dev/stdin`/an absent rebind stays a pipe.
                t0 = tgt0.get(0)
                seek0 = (t0 is not None
                         and _fd_alias_target(t0) != 0)
                dead0 = (sfd is not None
                         and sfd.get(0, _FD_IN)
                         not in (_FD_IN, _FD_FILE))
                filt, finput, tout, fidx3, _nc3 = _split_scan(
                    key, args, seekable_stdin=seek0)
                # split's INPUT: a named operand wins regardless of a
                # `< f` rebind (`split -n r/1/1 F </dev/null` still
                # emits F's chunk — Devin on #1959, round-47 review
                # — verified live); otherwise the stage's stdin —
                # itself possibly a `< f` file, so `--filter=sh -
                # <scripts/x.sh` feeds the SCRIPT to the filter
                # (Codex on #130/#1959, round-47 — verified live).
                src = finput
                if src is None or _stdin_path_operand(src):
                    src = tgt0.get(0)
                    if src is not None and _stdin_path_operand(src):
                        src = None   # `< /dev/stdin` keeps the pipe
                if dead0 and src is None:
                    # `<&-`/`0>`/`<&M` left stdin unreadable — a `-`/
                    # absent input dies EBADF before any chunk or
                    # filter runs (Devin on #130/#12, round-49 review
                    # — verified live).
                    prov = "own"
                elif src == b"/dev/null" and not _nc3:
                    # An EMPTY input yields zero chunks — the filter
                    # never fires and a `-n K/N` select emits nothing
                    # (Devin on #130, round-51 review — verified live:
                    # `--filter='echo RAN'` never runs on /dev/null).
                    # A one-part `-n N` still materialises N empty
                    # chunks and RUNS the filter (round-75 — verified
                    # live: `split -n 2 --filter='cat x' /dev/null`
                    # emits x's bytes to the pipe), so the dead-input
                    # gate lifts and the filter analysis below decides.
                    prov = "own"
                elif tout and filt is None:
                    # `-n K/N`/`l/K/N`/`r/K/N` print the selected
                    # chunk to stdout — the INPUT flows through like
                    # a reader's (CodeRabbit on #130, round-46 review
                    # — verified live: `split -n r/1/1` streams a
                    # pipe, `split -n 1/1 F` streams F). A named FILE
                    # replaces the upstream pipe; `-`/no operand
                    # keeps it.
                    if src is not None:
                        prov = ("script" if b"scripts/" in src
                                else "own")
                elif filt is None or filt == b"" or filt == b"-":
                    # A missing or `-` filter operand is not a
                    # runnable command — `split --filter -` execs `-`
                    # (ENOENT).
                    prov = "own"
                else:
                    # The filter sees split's INPUT chunks — a named
                    # FILE or `< f` rebind replaces the upstream pipe
                    # (`split --filter=cat /dev/null` forwards the
                    # file — Devin on #130/#12, round-43 — verified
                    # live); `sh` runs its stdin through `$SHELL -c`,
                    # so a LIST like `cat | sh`/`true; sh` executes
                    # too — `_sub_flow`, not _stdin_exec_head
                    # (CodeRabbit on #130, round-43 — verified live).
                    if src is not None:
                        prov = ("script" if b"scripts/" in src
                                else "own")
                    # A `$`/backtick in the filter's COMMAND WORD
                    # expands to an opaque head — `$(printf sh)`
                    # resolves to `sh` before split runs and execs
                    # each chunk (Codex on #1959, round-48 review —
                    # verified live). An expansion in a LATER word
                    # is just an argument — `true $HOME` still drops
                    # the bytes (Devin on #1393, round-49 review —
                    # verified live). An all-whitespace filter has
                    # no command word at all (Devin on #130,
                    # round-50 review — verified live).
                    fparts = filt.split(None, 1)
                    ftok = fparts[0] if fparts else b""
                    v3 = ("exec" if (b"$" in ftok or b"`" in ftok)
                          else _sub_flow(filt))
                    if not ftok:
                        # `--filter=' '` — no command word; the
                        # $SHELL -c no-op drops the chunk bytes
                        # (round-50, verified live: exit 1 filter,
                        # nothing reaches `|sh`)
                        v3 = "none"
                    if v3 != "exec":
                        frole = _filter_script_role(filt)
                        if frole == "exec":
                            v3 = "exec"
                        elif frole == "emit":
                            # The filter re-emits the script's own
                            # bytes (`cat`/`head`/`grep` heads) —
                            # provably script content joins the
                            # stream.
                            prov = "script"
                    if v3 == "exec":
                        return (None
                                if prov in ("up", "script", "thru")
                                else "own")
                    if v3 == "none" and frole != "emit":
                        prov = "own"
                    # "fwd" — the filter re-emits the chunks onward.
            elif (key == b"xargs"
                    and _xargs_argfile(args) is _XARGS_EXIT):
                # `--help`/`--version`/a parse error exits BEFORE the
                # argfile or stdin is touched — the stage emits only
                # usage text while the pipe stays unread for a
                # SIBLING (`xargs -a - --help; sh` runs the pipe —
                # Devin on #12, round-47 review — verified live).
                prov = "own"
            elif not fd_in:
                prov = "own"   # `< file` rebind — the stage (and any
                # utility it execs) reads the file, not the pipe
                # (`xargs -a /dev/null cat </dev/null` emits
                # /dev/null's bytes — Devin on #128, round-25 review
                # — verified live).
            elif (key == b"xargs"
                    and _xargs_argfile(args) is not None
                    and not _stdin_path_operand(_xargs_argfile(args))):
                # `-a F`/`--arg-file F` reads argv items from F — the
                # shared stdin is neither drained nor forwarded by
                # xargs itself (Devin on #1957, round-23 review —
                # verified live), but the UTILITY it execs inherits the
                # live pipe: `xargs -a /dev/null sh -c 'sh'` runs it,
                # the default `echo` sinks it, and `cat` re-emits it
                # (Devin on #1382/#11, round-24 review — verified
                # live). `-a -`/`-a /dev/stdin` read the pipe as items
                # — forwarded like bare xargs (Devin on #1382/#128,
                # round-24 review).
                v2 = _stdin_exec_head(
                    b" ".join(_xargs_utility(args)), stream_src)
                if v2 == "exec":
                    return (None if prov in ("up", "script", "thru")
                            else "own")
                if v2 == "sink":
                    prov = "own"
                elif v2 == "other":
                    # An "other" utility inherits the live pipe — unless
                    # its own file operands replace the input: `xargs -a
                    # /dev/null cat /dev/null` emits the file and leaves
                    # the pipe unread, like a normal reader stage
                    # (Devin on #11, round-25c review — verified live).
                    uargs = _xargs_utility(args)
                    ukey = _command_key(uargs[0]) if uargs else b""
                    if (ukey not in _READER_STDIN_OPS
                            and ukey not in _OPAQUE_PROG_HEADS):
                        uops = _reader_operands(ukey, uargs[1:])
                        if uops is None or (uops and not any(
                                _operand_feeds_stream(o) for o in uops)):
                            prov = "own"
                # "none" — the utility reads and re-emits the live pipe
                # (cat), so prov flows on.
            elif (key == b"sort"
                    and _sort_files0(args) == b"/dev/null"):
                # `sort --files0-from /dev/null` reads an EMPTY list —
                # the shared stdin is ignored and nothing is emitted
                # (Devin on #128, round-25 review — verified live). A
                # regular list file may itself name `-`/`/dev/stdin`,
                # which pulls the pipe INTO the sorted output (Codex
                # on #1393, round-46 review — verified live); its
                # contents are static-unknowable, so the stream is
                # never proven dead — prov flows on (the round-25
                # unconditional `prov = "own"` was the under-block).
                prov = "own"
            elif key not in _READER_STDIN_OPS and key not in (
                    _OPAQUE_PROG_HEADS):
                # File operands replace the input — `head -n 1
                # /etc/hosts` emits /etc/hosts, not the pipe (Devin on
                # #1380, round-14 review). A `-`/fd-path operand keeps
                # the pipe in the input list (`head f -` reads both).
                # Interpreter and bc/dc heads are exempt: `sh -c PROG`,
                # `python -m base64 -d`, `bc F` positionals are program
                # text, not input files — `$(bash -c cat)` still
                # forwards the pipe (Codex on #1380, round-15 review).
                ops = _reader_operands(key, args)
                if ops is None or (ops and not any(
                        _operand_feeds_stream(o) for o in ops)):
                    prov = "own"
            # Otherwise the reader forwards its input — prov flows.
        elif key == b"eval":
            prog = b" ".join(args)
            if not prog.strip():
                # Bare `eval`/`eval ''` runs nothing and emits nothing.
                prov = "own"
            else:
                # `eval` joins its operands into a command run on the
                # SAME stdin/stdout — `eval cat` forwards the pipe just
                # like `cat` (Codex on #1380, round-18 review). A `< f`
                # rebind feeds the EVALUATED program the file — but
                # substitutions inside `prog` expanded in the PARENT's
                # stdin context, so `eval "$(cat)" < /dev/null` still
                # executes the pipe (Devin on #1382, round-20 review).
                inner = _sub_flow(prog, stream_src)
                # The inner "exec" reads the EVALUATED command's stdin —
                # bound by `fd_in` like any other head (`eval sh <
                # /dev/null` runs sh on nothing — Devin on
                # #128/#1382/#1957, round-21). Substitutions inside the
                # args expand in the PARENT's stdin context BEFORE the
                # rebind, so `eval "$(cat)" < /dev/null` still executes
                # the pipe regardless.
                sub_read = False
                sub_opaque = False   # a substitution whose body does
                                     # NOT drain stdin — the evaluated
                                     # text it produces may still read
                                     # the live pipe
                pspans = _substitution_spans(prog)
                for pa, pb in pspans:
                    if any(x < pa and pb <= y for x, y in pspans):
                        continue  # nested — decided via the container
                    pbody = prog[pa + 2:
                                 pb - 1 if prog[pb - 1:pb] == b")" else pb]
                    pflow = _sub_flow(pbody, stream_src)
                    if pflow in ("exec", "fwd"):
                        # The captured output carries the stream into
                        # the evaluated command — `eval "$(cat)"`
                        # runs the script bytes (Devin on #1382,
                        # round-20 review).
                        sub_read = True
                        break
                    if not _sub_drains(pbody):
                        # A body that drains the pipe to EOF (`$(cat
                        # | wc -l)` captures a COUNT) generates
                        # stdin-independent text — the evaluated
                        # command sees only EOF, so it is not a dep
                        # (Devin on #11, round-23 review). Anything
                        # else — `$(printf sh)`, an unread or partial
                        # read — leaves live stdin: opaque.
                        sub_opaque = True
                # Backtick substitutions read the same stdin —
                # _substitution_spans covers only `$(`/`<(`/`>(`. A
                # literal tick (single-quoted/escaped) is skipped; an
                # unclosed one still makes the generated command
                # opaque, same as a closed pair.
                bt = 0
                in_s = in_d = False
                while bt < len(prog):
                    c = prog[bt]
                    if in_s:
                        if c == 0x27:
                            in_s = False
                        bt += 1
                        continue
                    if c == 0x5C:
                        bt += 2   # `\`` escapes a tick outside '…' —
                                  # inside '…' the backslash is literal
                                  # and cannot eat the closing quote
                                  # (CodeRabbit/Codex on #128/#1382,
                                  # round-23 review — verified live).
                        continue
                    if c == 0x22:
                        in_d = not in_d
                        bt += 1
                        continue
                    if c == 0x27 and not in_d:
                        in_s = True
                        bt += 1
                        continue
                    if c == 0x60:
                        pb = bt + 1
                        while pb < len(prog) and prog[pb] != 0x60:
                            pb += 2 if prog[pb] == 0x5C else 1
                        if pb < len(prog):
                            bflow = _sub_flow(prog[bt + 1:pb],
                                               stream_src)
                            if not sub_read and bflow in (
                                    "exec", "fwd"):
                                sub_read = True
                            elif not _sub_drains(prog[bt + 1:pb]):
                                sub_opaque = True
                        else:
                            # Unclosed — the generated command can't
                            # be bounded: opaque.
                            sub_opaque = True
                        bt = pb + 1
                        continue
                    bt += 1
                if sub_read or (inner == "exec" and fd_in):
                    return None if prov in (
                        "up", "script", "thru") else "own"
                if sub_opaque and fd_in:
                    # A substitution PRODUCES the evaluated command
                    # text — `eval "$(printf sh)"` runs sh on the pipe
                    # though `inner` only sees literal `$(` (Devin on
                    # #1382, round-22 review). Opaque generation can't
                    # prove the result won't consume stdin — fail
                    # closed when the pipe is live (bodies proven to
                    # drain it — `$(cat|wc -l)` — are excluded: Devin
                    # on #11, round-23 review).
                    return None if prov in (
                        "up", "script", "thru") else "own"
                if inner == "none" or not fd_in or inner == "exec":
                    prov = "own"
        elif key in (b"source", b"."):
            # `source FILE` executes FILE in this shell — only the FIRST
            # operand is the file; later words are the script's
            # positional parameters (`source /dev/null /dev/stdin` reads
            # /dev/null — Codex + Devin on #128/#1382, round-20 review).
            # A `<(BODY)` operand expands in the PARENT's stdin context
            # BEFORE a `< f` rebind applies, so it counts even when
            # fd_in is False; an fd-path operand (/dev/stdin) is opened
            # at exec and obeys the rebind (Codex on #11, round-21).
            if (args and _operand_feeds_stream(args[0])
                    and (fd_in or args[0].startswith(b"<("))):
                return None if prov in ("up", "script", "thru") else "own"
            prov = "own"
        elif key in _SEG_RESERVED:
            # Compound/conjunction keywords are transparent to the
            # stream: `if :; then cat; fi` runs cat on the `if`
            # statement's stdin — the pipeline's provenance flows
            # through (Codex on #1380, round-14 review). A `for i in
            # scripts/x.sh` list still names dep bytes.
            if any(b"scripts/" in arg for arg in args):
                prov = "script"
        else:
            # Not a known reader (e.g. `$(git status)`) — it emits its
            # own text; a scripts/ operand still loads dep bytes it
            # may re-emit, and an emit head (`echo`, `date`) re-emits a
            # substitution that re-read the pipe (round-16 review).
            if any(b"scripts/" in arg for arg in args):
                prov = "script"
            elif not (key in _STDIN_EMIT_HEADS
                      and _emit_forwards_stdin(key, body, head_end,
                                               stream_src, ifs)):
                prov = "own"
    # A stage whose stdout is diverted forwards nothing — the next pipe
    # stage (or the capture) reads an empty stream.
    if _stdout_redirected(body):
        return "own"
    return prov


def _sub_reads_stdin(a: bytes, stream_src=None) -> bool:
    """True when a substitution's captured stdout carries upstream pipe
    bytes or plugin-script bytes — the emit head's output then IS that
    data (`echo "$(cat)"`), not the head's own text (`echo "$(printf
    foo)"` — Devin + CodeRabbit on #127/#1380/#1957, round-11 review).

    A reader name counts only as a command HEAD: `$(printf cat)` emits
    the literal text `cat` and reads nothing, and a reader whose own
    fd1 is redirected away hands the emit head nothing either
    (`$(cat >/dev/null; echo safe)` — round-12 review). Inside one
    command the walk tracks PROVENANCE through inner pipelines: only
    the last pipe stage's output reaches the capture, so `$(cat |
    wc -l)` and `$(cat scripts/x.sh | head -n 0)` forward nothing
    (Devin on #1380 + CodeRabbit on #127, round-13 review).

    `a` is a substitution BODY — the caller supplies each span."""
    return _sub_flow(a, stream_src) in ("exec", "fwd")


def _region_body(a: bytes, s: int, e: int) -> tuple:
    """(body, close_index) of the region a[s:e] — the text up to the
    first UNQUOTED `)` plus its index (it closes the inner substitution
    the region belongs to), or the whole region and None. A quoted or
    escaped `)` is literal — `cat "hi)" -` keeps its `-` operand and
    everything after it (Devin on #1957, round-16 review)."""
    in_s = in_d = esc = False
    depth = 0
    i = s
    while i < e:
        c = a[i]
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            esc = True
        elif in_s:
            if c == 0x27:
                in_s = False
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = not in_d
        elif in_d:
            if a[i:i + 2] == b"$(":
                depth += 1
                i += 1
        elif a[i:i + 2] in (b"$(", b"<(", b">("):
            # A nested substitution/subshell OPENER's own `)` does not
            # close the region — `$(cat <(echo safe))` reads to its
            # matching close, not the inner one (Devin on #9, round-19).
            depth += 1
            i += 1
        elif c == 0x28:
            depth += 1
        elif c == 0x29:
            if depth:
                depth -= 1
            else:
                return a[s:i], i
        i += 1
    return a[s:e], None


def _sub_flow(a: bytes, stream_src=None) -> str:
    """How a substitution body / `sh -c` command list treats upstream
    pipe bytes: "exec" — a stage EXECUTED dep bytes; "fwd" — the list's
    stdout carried dep bytes (captured or piped onward); "none".

    The walk cannot stop at the first forwarding command — `sh -c 'cat;
    sh'` still executes the pipe at its second command (CodeRabbit +
    Devin on #1380/#1957, round-15 review), so a "fwd" is recorded and
    the scan continues; any later "exec" wins.

    A nested `$(`/backtick inside the body opens a CAPTURE context: its
    inner commands still read the upstream pipe (`echo "$(cat)"`
    forwards it), but the captured bytes land in the CONTAINING
    command's argv — they reach the stream only when that command
    re-emits argv text to fd1 (`echo`/`date` do, `wc` counts a
    filename, a `>/dev/null` diverts — Devin on #1380/#1957, round-16
    review)."""
    # Split the body into command regions: each separator starts a
    # fresh command whose FIRST word is the head. A `|`/`|&` instead
    # continues the pipeline — the next segment reads THIS segment's
    # output, not the upstream pipe.
    seps = list(_sub_cmd_seps(a))
    spans = [(0, seps[0][0] if seps else len(a))]
    sepk = [None]
    for i, (s0, e0, kind) in enumerate(seps):
        end = seps[i + 1][0] if i + 1 < len(seps) else len(a)
        spans.append((e0, end))
        sepk.append(kind)
    # Provenance of the current pipeline's output: "up" = upstream pipe
    # bytes flow through, "script" = a scripts/ operand's bytes joined
    # the stream, "own" = the last stage emits its own content,
    # "thru" = a compound condition left the stream for its `then …`.
    prov = "up"
    # scripts/ operand whose bytes provably fill the stream — behind a
    # "script" prov for walked segments; the caller's `stream_src` is
    # the stdin provenance for the FIRST segment (and any `$(`-capture
    # inside it — Codex on #1957, round-29; Devin on #1393, round-63).
    flow_src = stream_src
    ifs: bytes | None = None  # last bare `IFS=` assignment seen — the
    # expansion's field-split uses it (`IFS=; date +$(cat x)` emits
    # ONE format word — Devin on #128, round-35 review).
    fwd = False
    drained = False     # a prior sibling read the shared stdin to EOF
    out = None          # aggregate fd1 of the finished `;` siblings
    stack: list = []    # (containing_prov, emits_capture, kind, out)
    prev_body = b""
    prev_in: bytes | None = None
    for (s, e), sep in zip(spans, sepk):
        body, close_i = _region_body(a, s, e)
        bws = _shell_words(_mask_parens(body))
        if bws and all(
                re.match(rb"[A-Za-z_][A-Za-z0-9_]*=",
                         _operand_text(body[w0:w1])) for w0, w1 in bws):
            # An assignment-only sibling — `IFS=` before `date +$(…)`
            # changes the expansion's field-split (round-35).
            ifs = _line_ifs(body, len(body))
            continue
        # The stream a `$(` inside THIS region drains is this region's
        # own stdin — snapshot it before the region's provenance update
        # clears it (Codex on #1957, round-29).
        in_src = flow_src
        tail_done = False
        if sep == b"`" and stack and stack[-1][2] == b"`":
            # A second backtick CLOSES the substitution it opened. The
            # region after the close is the containing command's tail —
            # its argv (`eval `cat` -n`), not a fresh command — so the
            # pop's provenance stands and only an fd1 redirect in the
            # tail can change the emission (like the `)` close below).
            eff = ("up" if out == "up" or prov in ("up", "script")
                   else out if out is not None else prov)
            cprov, emits, _, out, pprev, cflow = stack.pop()
            if emits == "eval":
                # The captured text is evaluated on the containing
                # stdin — dep bytes in it are executed, not emitted
                # (Devin on #1382, round-21).
                if eff in ("up", "script"):
                    return "exec"
                prov = "own"
                flow_src = None
            else:
                emits = emits and not _stdout_redirected(pprev + body)
                if emits and eff in ("up", "script"):
                    prov = eff      # inner emission — flow_src stays
                elif emits:
                    prov = "own"
                    flow_src = None
                else:
                    if drained:
                        # The inner capture drained the shared stdin
                        # into bytes it never emitted — they die with
                        # the capture, downstream sees EOF (Codex on
                        # #1957, round-29 review — verified live).
                        prov = "own"
                        flow_src = None
                    else:
                        prov = cprov
                        flow_src = cflow
            tail_done = True
        elif sep in (b"$(", b"`"):
            ck, _, _, hend = _seg_head_args(prev_body)
            if ck == b"date":
                # `date` echoes captured text only inside a `+FORMAT`
                # operand — `date --date=$(cat)` parses the capture and
                # emits a timestamp (Devin on #1957, round-19 review).
                # An unquoted `+$(cat)` field-splits on expansion, but
                # `date +x` still emits a single-word payload — only a
                # MULTI-word capture dies on extra operands, and the
                # expansion's word count isn't knowable statically, so
                # the conservative may-forward verdict stands (Codex on
                # #1957, round-21 review — verified on GNU date).
                tail = prev_body[hend:].split()
                # Quoted `date "+$(cat)"` emits the capture. UNQUOTED
                # `date +$(cat)`/`date +`cat`` field-splits — a split
                # to !=1 word makes date error out, but a SINGLE-word
                # capture still joins the format (Devin on #128,
                # round-25 review — verified live).
                emits = (bool(tail)
                         and tail[-1].lstrip(b"\"'").startswith(b"+")
                         and (tail[-1].count(b'"') % 2 == 1
                              or _date_capture_dep(body, prev_in,
                                                   ifs)))
            else:
                # Emit heads echo their argv to fd1 — the substitution
                # being OPENED supplies that argv, so its capture lands
                # on the output stream. `prev_body` ends at the opener
                # and cannot name it (Devin on #128/#1382 + Codex on
                # #11, round-20 review). `eval` is stronger still: the
                # captured text becomes a COMMAND it runs on the same
                # stdin — dep bytes in the capture are executed
                # regardless of fd1 (Devin on #1382, round-21).
                emits = ("eval" if ck == b"eval" else
                         ck in _STDIN_EMIT_HEADS
                         and not _stdout_redirected(prev_body))
            stack.append((prov, emits, sep, out, prev_body,
                          flow_src))
            prov = "own" if drained else "up"
            if drained:
                flow_src = None
            out = None
        elif sep is not None and sep != b"|":
            if prov in ("up", "script"):
                fwd = True  # a finished command emitted dep bytes
            # The compound's fd1 is the sum of its `;` segments — dep
            # bytes survive when ANY sibling emitted them (Devin on
            # #1380/#1957, round-16 review). The next sibling inherits
            # the shared stdin where the previous one left it — a
            # full-read head (`cat`, `wc`) leaves only EOF, so the
            # stream is empty for `cat >/dev/null; sh` (Devin on #9,
            # round-17 review).
            out = ("up" if prov in ("up", "script")
                   else "up" if out == "up" else "own")
            prov = "own" if drained else "up"
            if drained:
                flow_src = None
        # A backtick-CLOSE pop already decided the tail region's
        # provenance — reclassifying ` " ` alone as a fresh command
        # would wrongly reset it (quoted-backtick form, round-21).
        r = (prov if tail_done
             else _seg_prov(body, prov, in_src, ifs))
        if r is None:
            return "exec"  # a stage EXECUTED its input — dep regardless
        if r == "script":
            # Remember the scripts/ operand feeding the stream — a
            # bare `$(cat)` capture re-reads it (Codex on #1957,
            # round-29 review).
            _k, _a, _f, _h = _seg_head_args(body)
            flow_src = next(
                (_operand_text(a2) for a2 in _a
                 if b"scripts/" in a2), flow_src)
        elif r == "own":
            flow_src = None
        prov = r
        if sep not in (b"|", b"&&", b"||") and _seg_drains(body):
            # Region-first commands read the shared fd (a `|`
            # continuation reads stage output; `&&`/`||` may not run).
            # Inside `$(`/backtick captures the fd is the same one.
            drained = True
        bw = _shell_words(_mask_parens(body))
        if bw and _word_text(body[bw[0][0]:bw[0][1]]) in _SEG_CLOSERS \
                and not _shell_words(
                    _mask_parens(body[bw[0][1]:])) and out is not None:
            # A bare `fi`/`done`/`esac` emits the compound's aggregate,
            # not the re-fed upstream — `if true; then echo hi; fi`
            # emitted `hi`, `if cat; fi` emitted the pipe.
            prov = out
            if out != "up":
                flow_src = None
        if close_i is not None and stack and stack[-1][2] == b"$(":
            # The text after `)` is the containing command's own —
            # `echo "$(cat)" >/dev/null` diverts its fd1 there. Scan
            # the tail JOINED to the containing text so the tail's
            # closing quote pairs with its opener — `" >/dev/null`
            # alone parses the redirect as quoted (Devin on #1380,
            # round-16 review).
            tail = a[close_i + 1:e]
            eff = ("up" if out == "up" or prov in ("up", "script")
                   else out if out is not None else prov)
            cprov, emits, _, out, _pprev, cflow = stack.pop()
            if emits == "eval":
                # eval executes the captured text on its own stdin —
                # dep bytes are run regardless of where fd1 points
                # (Devin on #1382, round-21).
                if eff in ("up", "script"):
                    return "exec"
                prov = "own"
                flow_src = None
            else:
                emits = emits and not _stdout_redirected(
                    prev_body + tail)
                if emits and eff in ("up", "script"):
                    prov = eff      # inner emission — flow_src stays
                elif emits:
                    prov = "own"
                    flow_src = None
                elif drained:
                    # The inner capture drained the shared stdin into
                    # bytes it never emitted — they die with the
                    # capture, downstream sees EOF (Codex on #1957,
                    # round-29 review — verified live).
                    prov = "own"
                    flow_src = None
                else:
                    prov = cprov
                    flow_src = cflow
        prev_body = body
        prev_in = in_src
    return "fwd" if fwd or prov in ("up", "script") else "none"


def _pipe_ends_prov(src: bytes, pos: int) -> bool:
    """True when the pipeline starting at the unquoted `|`/`|&` at
    `pos` still emits upstream/script bytes at its last stage — the
    substitution's captured output then carries dep bytes (round-13
    review)."""
    prov = "up"
    # The stage ENDING at pos supplies the stream — a scripts/ operand
    # there makes its word count knowable (Codex on #1957, round-29).
    flow_src: bytes | None = None
    if pos:
        s0 = _command_start(src, pos - 1)
        _k0, _a0, _f0, _h0 = _seg_head_args(src[s0:pos])
        flow_src = next(
            (_operand_text(a2) for a2 in _a0 if b"scripts/" in a2),
            None)
    j = pos
    while j < len(src):
        if src[j:j + 1] != b"|" or src[j + 1:j + 2] == b"|":
            break
        j += 1
        if src[j:j + 1] == b"&":
            j += 1
        while j < len(src) and src[j] in b" \t":
            j += 1
        in_src = flow_src
        win = _cmd_window(src, j)
        r = _seg_prov(src[j:j + len(win)], prov, in_src,
                      _line_ifs(src, j))
        if r is None:
            return True  # an exec stage consumed the stream
        if r == "script":
            _k, _a, _f, _h = _seg_head_args(src[j:j + len(win)])
            flow_src = next(
                (_operand_text(a2) for a2 in _a
                 if b"scripts/" in a2), flow_src)
        elif r == "own":
            flow_src = None
        prov = r
        j += len(win)
    # "thru" — a compound stage's condition never read the stream, so a
    # `then …` continuation this window cannot see may still emit the
    # dep bytes: fail closed (round-15).
    return prov in ("up", "script", "thru")


def _emit_forwards_stdin(key: bytes, win: bytes, head_end: int,
                         stream_src: bytes | None = None,
                         ifs: bytes | None = None) -> bool:
    """True when emit head `key` re-emits upstream bytes — some
    substitution in its operands (past `head_end`) re-reads the pipe.

    Spans are taken from the WINDOW, not from masked argv words: an
    UNQUOTED `$(cat)` is split across words by paren masking, so a
    per-word scan would miss `echo $(cat) | sh` (Devin on #1380,
    round-12 review). `date` echoes only a `+FORMAT` operand verbatim
    — `date --date="$(cat)" | sh` parses the script as a date and
    emits a timestamp, never the bytes (Codex on #1957)."""
    words = _shell_words(win)
    spans = _substitution_spans(win)
    # Backtick pairs substitute too — `_substitution_spans` covers only
    # `$(`/`<(`/`>(`; an unclosed pair runs to the window end. A tick
    # inside single quotes or after a backslash is literal text, never
    # a substitution — `echo '`cat`'` prints the ticks (Devin + Codex
    # on #128/#1382, round-22 review).
    bt_spans: list[tuple[int, int]] = []
    bt = 0
    in_s = in_d = False
    while bt < len(win):
        c = win[bt]
        if in_s:
            if c == 0x27:
                in_s = False
            bt += 1
            continue
        if c == 0x5C:
            bt += 2   # `\`` escapes a tick outside '…' — inside '…'
                      # the backslash is literal and cannot eat the
                      # closing quote ('a\' "`cat`" executes —
                      # CodeRabbit/Codex on #128/#1382, round-23).
            continue
        if c == 0x22:
            in_d = not in_d
            bt += 1
            continue
        if c == 0x27 and not in_d:
            in_s = True
            bt += 1
            continue
        if c == 0x60:
            pb = bt + 1
            while pb < len(win) and win[pb] != 0x60:
                pb += 2 if win[pb] == 0x5C else 1
            bt_spans.append((bt, pb + 1))
            bt = pb + 1
            continue
        bt += 1
    all_spans = spans + bt_spans
    for a, b in all_spans:
        if a < head_end:
            continue
        if any(a2 < a and b <= b2 for a2, b2 in all_spans):
            # A span nested inside another is evaluated through the
            # containing body's flow — `echo "$(printf "$(cat)"
            # | wc -l)"` captures a count, not the stream the inner
            # `$(cat)` re-read (Devin on #127, round-17 review).
            continue
        # The command window can end mid-substitution (`echo $(printf
        # a; cat)` — an unquoted `;` closes the window while the body
        # runs on). An unclosed body may hold a reader we cannot see —
        # fail closed and count it as forwarding.
        if win[a:a + 1] == b"`":
            # The closer can sit AT the window end — `echo `cat` `
            # closes at the last byte (CodeRabbit on #128, round-22).
            closed = b - 1 > a and win[b - 1:b] == b"`"
            body = win[a + 1:b - 1 if closed else b]
        else:
            closed = b < len(win) or win[b - 1:b] == b")"
            body = win[a + 2:
                       b - 1 if closed and win[b - 1:b] == b")" else b]
        if not closed or _sub_reads_stdin(body, stream_src):
            if key == b"date":
                # `date` echoes only a `+FORMAT` operand — `date
                # "+$(cat)"` emits the capture inside double quotes;
                # an UNQUOTED `+$(…)`/`+`…`` still joins it when the
                # capture field-splits to one word (Devin on #128,
                # round-25 review — verified live).
                w = next((w for w in words if w[0] <= a < w[1]), None)
                if (w is None
                        or _word_text(win[w[0]:w[1]])[:1] != b"+"
                        or (win[w[0]:a].count(b'"') % 2 == 0
                            and not _date_capture_dep(body,
                                                      stream_src,
                                                      ifs))):
                    continue
            return True
    return False


def _sh_c_word(sub: bytes, sub_words: list, n: int):
    """The `-c` command string — the first NON-OPTION word after the
    flag. Option parsing continues past `-c`: `sh -c -e 'P'` runs P
    (the `-e` is still an option, not the command — verified on bash
    AND dash; Devin on #1957, round-23 review) and `-o`/`-O` consume
    their option name (`sh -c -o x 'P'` runs P). Redirect operators
    and their target words are NOT the command string either — `sh -c
    > /dev/null P` still runs P (Devin on #1382, round-24 review —
    verified live on bash AND dash)."""
    k = n + 1
    scratch = _fresh_fds()
    pend = None
    ended = False
    while k < len(sub_words):
        raw = sub[sub_words[k][0]:sub_words[k][1]]
        if pend is not None:
            # A bare redirect operator's target lives in THIS word.
            fd, mode = pend
            pend = None
            _word_pending_target(scratch, fd, mode, _word_text(raw))
            k += 1
            continue
        at, pend = _word_redirects(raw, scratch)
        if at == b"":
            # Redirect-only word — its target was glued (`>f`, `2>&1`)
            # or is the next word (pending).
            k += 1
            continue
        if ended or at == b"--":
            ended = True
            if at != b"--":
                return at
            k += 1
            continue
        if at.startswith(b"-") and at != b"-":
            if at[-1:] in (b"o", b"O") and pend is None:
                k += 2
            else:
                k += 1
            continue
        return at
    return None


def _number_sep_unsafe(key: bytes, args: list) -> bool:
    """True when a numberer's separator can itself split commands —
    `nl -s ';'` / `nl --number-separator=';'` / `pr -n';'` emit
    `N;cmd`, and text after the `;` executes raw, so the stream is
    NOT a numbered sink (Devin on #1431/#17, round-91 — verified
    live: `nl -s ';'` prints `     1;sh x` and `sh` runs it)."""
    if key == b"nl":
        sep = None
        i2 = 0
        while i2 < len(args):
            a = args[i2]
            if a == b"--":
                break
            if a.startswith(b"--"):
                base = a.split(b"=", 1)[0]
                if (len(base) > 2
                        and b"--number-separator".startswith(base)):
                    if b"=" in a:
                        sep = a.split(b"=", 1)[1]
                    elif i2 + 1 < len(args):
                        sep = args[i2 + 1]
                        i2 += 1
            elif a == b"-s":
                if i2 + 1 < len(args):
                    sep = args[i2 + 1]
                    i2 += 1
            elif len(a) > 2 and a[:2] == b"-s":
                sep = a[2:]
            i2 += 1
        return sep is not None and any(c in b";&|\n" for c in sep)
    if key == b"pr":
        for a in args:
            if a == b"--":
                break
            if a.startswith(b"--"):
                continue
            if len(a) > 1 and a.startswith(b"-"):
                for ci, c in enumerate(a[1:]):
                    if c == 0x6E:                       # n
                        # `pr -n<SEP>` — SEP chars follow `n` in the
                        # cluster (`-n';'` = sep `;`).
                        return any(c2 in b";&|\n" for c2 in a[ci + 2:])
                    if c in b"DhlNowWeisS":
                        break
    return False


def _stage_numbers_stream(stg: bytes) -> bool:
    """True when the stage's head prepends a line number to content
    lines — `cat -n`/`-b`, `nl` body-numbering on, `pr -n`. The `N\t`
    prefix kills ANY command word flowing through (`1 bash x` runs
    `1`, not `bash`), so numbering sinks the stream no matter the
    content's provenance — unlike `_stdin_exec_head`'s numbered gate,
    no scripts/ stream operand is needed (Devin on #17/#1963,
    round-85 — verified live)."""
    key, args, _sfd, _he = _seg_head_args(stg, {})
    if key == b"cat":
        for a in args:
            if a == b"--":
                break
            if a.startswith(b"--"):
                if a.split(b"=", 1)[0].startswith(b"--number"):
                    return True
            elif (a.startswith(b"-") and a != b"-"
                    and any(c in b"nb" for c in a[1:])):
                return True
        return False
    if key == b"nl":
        body = b"t"
        i2 = 0
        while i2 < len(args):
            a = args[i2]
            if a == b"--":
                break
            if a.startswith(b"--"):
                base = a.split(b"=", 1)[0]
                if (len(base) > 2
                        and b"--body-numbering".startswith(base)):
                    if b"=" in a:
                        body = a.split(b"=", 1)[1]
                    elif i2 + 1 < len(args):
                        body = args[i2 + 1]
                        i2 += 1
            elif a == b"-b":
                if i2 + 1 < len(args):
                    body = args[i2 + 1]
                    i2 += 1
            elif len(a) > 2 and a[:2] == b"-b":
                body = a[2:]
            i2 += 1
        # Only `a`/`t` number EVERY (non-empty) line — `pBRE` numbers
        # just regex matches, so an unmatching stream line survives
        # unnumbered (`nl -bp'^safe'` — Devin on #1431, round-90 —
        # verified live); `n` numbers nothing.
        if _number_sep_unsafe(key, args):
            return False
        return body in (b"a", b"t")
    if key == b"pr":
        # `-n`/`--number-lines` prefixes `N<TAB>` per content line;
        # inside a cluster `n` counts only before an operand-taking
        # short (same as _stdin_exec_head's pr branch) — `pr -hname`
        # is `-h` with header 'name', NOT numbering (Devin on #1963,
        # round-86 — verified live).
        for a in args:
            if a == b"--":
                break
            if a.startswith(b"--"):
                if a.split(b"=", 1)[0] == b"--number-lines":
                    return True
            elif a.startswith(b"-") and a != b"-":
                for ch in a[1:]:
                    if ch == 0x6E:               # n
                        # `pr -n<SEP>` — a command-separator SEP lets
                        # the line tail run (`pr -n';'` — Devin on
                        # #1431/#17, round-91 — verified live).
                        return not _number_sep_unsafe(key, args)
                    if ch in b"DhlNowWeisS":
                        break
        return False
    return False


_EMIT_SCALAR = frozenset(
    b"wc seq date whoami hostname uname tty pwd base64 cksum sum "
    b"md5sum sha1sum sha224sum sha256sum sha384sum sha512sum b2sum "
    b"uuidgen".split())

_EMIT_NOOUT = frozenset(
    b"true false : test [ [[ cd exit return alias unalias umask "
    b"readonly export declare local typeset set shift trap wait "
    b"let break continue getopts".split())


def _number_lines(data: bytes) -> bytes:
    """`cat -n`-style transform — every non-empty line gains a `N\\t`
    prefix, which neuters its first command (`1: not found`) while a
    `;`/`&`/`|` tail still runs (Devin on #1963, round-87 — verified
    live)."""
    out = []
    n = 1
    for line in data.split(b"\n"):
        if line:
            out.append(str(n).encode() + b"\t" + line)
            n += 1
        else:
            out.append(line)
    return b"\n".join(out)


def _stream_bytes(stream_src) -> bytes | None:
    """Provable content bytes of a `scripts/` operand — the bundled
    file's bytes when readable and bounded below one read buffer
    (round-91); larger or missing files stay unprovable."""
    if stream_src is None or b"scripts/" not in stream_src:
        return None
    if _PIN_SOURCE is not None:
        data = _pinned_bytes(stream_src)
        return data if data is not None and len(data) <= 65536 else None
    if _RESOLVE_ROOT is None:
        return None
    try:
        p = _RESOLVE_ROOT / stream_src.decode("utf-8", "surrogateescape")
        if not p.is_file() or p.stat().st_size > 65536:
            return None
        return p.read_bytes()
    except OSError:
        return None


def _emit_own(stg: bytes) -> bytes | None:
    """Bytes a stage emits when its output is its OWN (prov 'own') —
    None when unprovable. Inert assignments and headless stages emit
    nothing; `echo` joins its operands (`-e` escapes may decode into
    separators — unprovable); no-output heads (`true`/`test`/`cd`…)
    emit nothing; scalar/sink heads (`wc`, sums, `seq`, `date`,
    `yes`…) emit their operands — separator-free unless an operand
    literally carries one (`date '+a;b'` — unprovable)."""
    _bw = _shell_words(_mask_backticks(_mask_parens(stg)))
    if _assign_words_inert(_bw, stg):
        return b""
    _tg: dict = {}
    key, args, _f, _h = _seg_head_args(stg, _tg)
    if key is None:
        return b""
    if key == b"echo":
        out = []
        ends_nl = True
        for a in args:
            t = _word_text(a)
            if t == b"-n":
                ends_nl = False
                continue
            if t in (b"-e", b"-E", b"-ne", b"-en"):
                return None          # escapes may decode to seps
            if t.startswith(b"-") and t != b"-":
                return None          # unknown flag — unprovable
            if (b"$" in t or b"`" in t or b"\\" in t or b"\n" in t):
                return None
            out.append(t)
        return b" ".join(out) + (b"\n" if ends_nl else b"")
    if key in _EMIT_NOOUT:
        return b""
    if key in _EMIT_SCALAR or key in _STDIN_SINK_HEADS:
        for a in args:
            t = _word_text(a)
            if t.startswith(b"-") and t != b"-":
                continue             # flags don't emit
            if (any(True for _ in _sub_cmd_seps(t))
                    or b"$" in t or b"`" in t or b"\\" in t):
                return None          # literal sep/sub — unprovable
        if key == b"date":
            return _emit_own_date(args)
        if key in _EMIT_SCALAR:
            # A scalar head's output is provably not a command word
            # — model it as a bare number, dead under exec
            # (`wc -l | sh` runs `0` — round-91 — verified live).
            return b"0\n"
        # A sink head's own output is arbitrary text — an
        # exec-able-shaped placeholder keeps the emitted stream
        # unruled-out (round-91).
        return b"x\n"
    if _reader_operands(key, args):
        return None                  # file-emit — unprovable
    return None


def _emit_own_date(args) -> bytes | None:
    """`date`'s own output — bare `date` prints a (dead) timestamp;
    a `+FORMAT` operand prints the format's literal text when it
    holds no `%` directives (`date '+sh x' | sh` runs `sh x` — Devin
    on #17/#1963, round-92 — verified live); a `%`-bearing format or
    an operand-taking option's value stays unprovable, and extra or
    non-`+` operands make date error out (nothing on fd1). A second
    output-format option conflicts with `+FORMAT` (`--rfc-3339=sec
    '+x'` errors "multiple output formats" — Devin on #1431/#17,
    round-93 — verified live); `--help`/`--version` exit before the
    format runs; and `-d`/`--date`-class options make the emit
    unprovable — a bad value errors to nothing while a good one
    emits the format (`date -d tomorrow '+sh x'` runs `sh x`)."""
    _TAKES = (b"--date", b"--file", b"--reference", b"--set")
    _FMTOPT = (b"--iso-8601", b"--rfc-3339", b"--rfc-email")
    term = False                     # --help/--version — early exit
    valopt = False                   # value options — validity unprovable
    fmtopt = False                   # a second output-format option
    ops = []
    i2 = 0
    end = len(args)
    while i2 < end:
        a = args[i2]
        i2 += 1
        if a == b"--":
            break
        if a.startswith(b"--"):
            base = a.split(b"=", 1)[0]
            if (len(base) > 2
                    and (b"--version".startswith(base)
                         or b"--help".startswith(base))):
                term = True          # unique abbrev of version/help
                continue
            if base in _TAKES:
                valopt = True
                if b"=" not in a:
                    i2 += 1          # consume the option's value arg
                continue
            if base in _FMTOPT:
                fmtopt = True
                if b"=" not in a and base != b"--rfc-email":
                    i2 += 1          # --iso-8601/--rfc-3339 take an arg
                continue
            continue                 # inert longs (--universal, --debug…)
        if a.startswith(b"-") and a != b"-":
            cl = a[1:]
            for ci2, c2 in enumerate(cl):
                if c2 in b"dfrs":
                    valopt = True
                    if ci2 == len(cl) - 1:
                        i2 += 1      # `-d VALUE` — value is next arg
                    break            # mid-cluster — tail is the value
                if c2 in b"IR":
                    fmtopt = True
                    if c2 == 0x49:   # -I takes an optional glued arg
                        break        #   — cluster ends here
            continue
        ops.append(a)
    ops.extend(args[i2:])            # operands after `--`
    if term:
        return b"0\n"                # version/help text — no script ref
    if fmtopt:
        return (b"" if ops else b"0\n")  # +FORMAT conflicts; alone prints a stamp
    if len(ops) > 1:
        return b""                   # extra operand — date errors
    if not ops:
        return b"0\n"
    t = _word_text(ops[0])
    if t[:1] != b"+":
        return b""                   # non-format operand — date errors
    if valopt:
        return None                  # emit needs the value to parse — unprovable
    if b"%" in t:
        return None                  # directives interleave — unprovable
    return t[1:] + b"\n"


def _emit_stage_simple(stg: bytes, data, fd2on: bool):
    """(fd1, fd2) byte pair a simple stage emits given stdin `data`,
    else None when unprovable. fd2 bytes reach the group's pipe only
    when the pipe merges (`|&`/post-closer `2>&1`)."""
    _bws = _shell_words(_mask_backticks(_mask_parens(stg)))
    if _all_assign_words(_bws, stg):
        return b"", b""          # assign-only stage — emits nothing
    sfd = _seg_head_args(stg, {})[2]
    sfd1 = sfd.get(1) if sfd is not None else None
    if sfd1 in (_FD_FILE, _FD_CLOSED):
        return b"", b""        # diverted — nothing reaches either fd
    stg2 = (re.sub(rb"[0-9]*>&2\b", b"", stg)
            if sfd1 == _FD_ERR else stg)
    p_ = _seg_prov(stg2, "up", None, None)
    if p_ in ("up", "thru"):
        if data is None:
            return None          # unprovable input stays unprovable
        if _stage_numbers_stream(stg2):
            # `cat -n`/`nl`/`pr -n` rewrite the bytes — model the
            # N\t prefix rather than passing them through unchanged
            # (Devin on #1963, round-87).
            out = _number_lines(data)
        elif _seg_head_args(stg2, {})[0] in (b"cat", b"tee"):
            out = data
        else:
            # Any other forwarder may transform (tr/sed/awk/cut map
            # characters, head/tail drop lines) — unprovable.
            return None
    elif p_ == "own":
        out = _emit_own(stg2)
        if out is None:
            return None
    elif p_ == "script":
        # `cat`/`tee` on a bundled file emits the file's provable
        # bytes (file-emit — Devin on #133, round-91) — a numbering
        # flag rewrites them as `N\t`-prefixed lines; other heads
        # transform unprovably.
        _k2, _a2, _f2, _h2 = _seg_head_args(stg2, {})
        if _k2 not in (b"cat", b"tee"):
            return None
        _src9 = next((_operand_text(a3) for a3 in _a2
                      if b"scripts/" in a3), None)
        out = _stream_bytes(_src9)
        if out is None:
            return None
        if _stage_numbers_stream(stg2):
            out = _number_lines(out)
    else:
        return None              # exec — unprovable bytes
    if sfd1 == _FD_ERR:
        return b"", out
    return out, b""


def _emit_chain(part: bytes, data, fd2on: bool, raw: bool = False):
    """(fd1_out, fd2_out) of a `|`-chain on stdin `data`, else None.
    A stage's fd2 reaches the shared stream only when its OWN pipe is
    `|&` (or, for the last stage, when the chain's pipe merges). `raw`
    asks for the faithful byte stream — real sibling writes glue
    back-to-back — instead of `_join_emit`'s exec-shape newline join
    (Devin on #133/#17/#1431/#1963, round-93)."""
    bounds = []
    amps = []
    last = 0
    for ss2, se2, k2 in _sub_cmd_seps(part):
        if k2 == b"|":
            bounds.append((last, ss2))
            amps.append(part[se2:se2 + 1] == b"&")
            last = se2
    bounds.append((last, len(part)))
    fd2s = []
    for i2, (sa, sb) in enumerate(bounds):
        stg = part[sa:sb]
        r = _emit_stage_simple(stg, data, fd2on)
        if r is None:
            return None
        if i2 < len(amps) and amps[i2]:
            # `|&` binds the stage's fd2 onto fd1's FINAL binding —
            # when the stage `>&2`'d fd1 into the group's stderr its
            # fd2 bytes land on the group channel, not this pipe
            # (CodeRabbit on #133, round-87 — verified live).
            sfd = _seg_head_args(stg, {})[2]
            sfd1 = sfd.get(1) if sfd is not None else None
            if sfd1 == _FD_ERR:
                data = r[0]
                if fd2on:
                    fd2s.append(r[1])
            else:
                data = r[0] + r[1]
        else:
            data = r[0]
            if fd2on:
                fd2s.append(r[1])
    return data, (b"".join(fd2s) if raw else _join_emit(fd2s))


def _join_emit(parts) -> bytes:
    """Concat emitted byte pieces — sibling emissions are separate
    writes, so glue a newline between pieces that lack one: the real
    stream glues (`x` then `(` is `x(`), but for exec analysis each
    sibling's output stands alone — `x` runs while a lone `(` is a
    syntax error (Devin on #133, round-91 — verified live)."""
    out = b""
    for p in parts:
        if p:
            out += (b"" if out.endswith(b"\n") or not out else b"\n") + p
    return out


def _emit_compound(seg: bytes, fd2on: bool, data, raw: bool = False):
    """Emitted bytes of a `(…)`/`{…}` compound stage — the concat of
    its `;`/`&` siblings' fd1 (+fd2 when merged) — else None. `raw`
    joins sibling writes byte-faithfully (`b"".join`) — the real pipe
    glues pieces, so an invocation can assemble ACROSS a piece
    boundary either direction (`sh `+`cripts/x.sh` vs `sh`+`cripts/`
    — Devin on #133/#17/#1431/#1963, round-93 — verified live)."""
    subs = {a: b for a, b in _substitution_spans(seg)}
    msk = bytearray(seg)
    i = 0
    while i < len(seg):
        if i in subs:
            msk[i:subs[i]] = b" " * (subs[i] - i)
            i = subs[i]
            continue
        c = seg[i:i + 1]
        if c == b"\\":
            msk[i:i + 2] = b"  "
            i += 2
            continue
        if c in (b"'", b'"', b"`"):
            e = i + 1
            while e < len(seg):
                if c != b"'" and seg[e:e + 1] == b"\\":
                    e += 2
                    continue
                if seg[e:e + 1] == c:
                    break
                e += 1
            if e >= len(seg):
                i += 1
                continue
            msk[i:e] = b" " * (e - i)
            i = e + 1
            continue
        i += 1
    i = 0
    while i < len(seg) and seg[i:i + 1] in b" \t":
        i += 1
    if seg[i:i + 1] not in (b"(", b"{"):
        return None
    op = i
    cl = None
    depth = 0
    for k in range(op, len(seg)):
        c2 = msk[k:k + 1]
        if c2 in (b"(", b"{"):
            depth += 1
        elif c2 in (b")", b"}"):
            depth -= 1
            if depth == 0:
                cl = k
                break
    if cl is None:
        return None
    # Post-closer redirects bind the GROUP's fds — `(...) >/dev/null
    # |` kills fd1's bytes while `(...) 2>&1 >/dev/null |` still
    # carries fd2's dup onto the pipe (Devin on #1431/#1963,
    # round-87 — verified live).
    grp_ops = []
    k = cl + 1
    while True:
        while k < len(seg) and seg[k:k + 1] in b" \t":
            k += 1
        if k >= len(seg):
            break
        rj = _closer_redir(seg, k, subs)
        if rj is None:
            return None          # trailing junk — unprovable
        grp_ops.extend(rj[1])
        k = rj[0]
    _g1, _g2 = "pipe", "err"
    for _rfd, _kind, _arg in grp_ops:
        _nv = ("file" if _kind == "file" else
               "closed" if _kind == "close" else
               _g1 if _arg == 1 else _g2 if _arg == 2 else "other")
        if _rfd == 1:
            _g1 = _nv
        elif _rfd == 2:
            _g2 = _nv
    if fd2on:
        _g2 = _g1                # `|&` dups fd2 onto fd1's binding
    g1on = _g1 == "pipe"
    g2on = _g2 == "pipe"
    outs = []
    bounds = []
    last = op + 1
    for ss3, se3, kd in _sub_cmd_seps(seg[op + 1:cl]):
        # `&&`/`||` are sibling boundaries too — a conditional branch
        # still re-reads shared stdin and emits on the group's fds
        # (`true && cat x` runs the `cat` — Devin on #1431/#1963,
        # round-91 — verified live).
        if kd in (b";", b"\n", b"&", b"&&", b"||"):
            bounds.append((last, op + 1 + ss3, kd))
            last = op + 1 + se3
    bounds.append((last, cl, None))
    prev_kd = None
    prev_exit = None
    for sa3, sb3, kd in bounds:
        sib = seg[sa3:sb3]
        if prev_exit is not None and (
                (prev_kd == b"&&" and prev_exit != 0)
                or (prev_kd == b"||" and prev_exit == 0)):
            # `true || sib` / `false && sib` provably skips the
            # conditional branch — it emits nothing AND does not
            # read the shared stdin (so a later sibling still gets
            # the full stream — `true || cat; cat` — Devin on #17,
            # round-92 — verified live). The skipped branch keeps
            # the prior exit status for the next link.
            prev_kd = kd
            continue
        r = _emit_chain(sib, data, g2on, raw)
        if r is None:
            return None
        outs.append((r[0] if g1on else b"")
                    + (r[1] if g2on else b""))
        if kd is not None and _sib_drains_stdin(sib):
            # Siblings share ONE stdin — a `;`/newline/`&&`/`||`
            # sibling whose FIRST `|` stage drains it leaves EOF for
            # the rest (`cat >/dev/null; cat` — Devin on #133,
            # round-90; `cat | true; cat` — Devin on #133, round-91 —
            # verified live); a `&` sibling RACES them, so later
            # input is unprovable.
            data = (None if kd == b"&"
                    else b"" if _sib_drain_complete(sib, data)
                    else None)
        prev_kd = kd
        prev_exit = _sib_exit_known(sib)
    return b"".join(outs) if raw else _join_emit(outs)


def _emit_stage_bytes(seg: bytes, data, amp: bool, raw: bool = False):
    """Bytes a stage lands on the NEXT pipe — its fd1 output plus fd2
    when `amp` (the stage's own `|&`). None = unprovable."""
    t = seg.lstrip()
    if t[:1] in (b"(", b"{"):
        return _emit_compound(seg, amp, data, raw)
    if any(k2 == b"|" for _s2, _e2, k2 in _sub_cmd_seps(seg)):
        r = _emit_chain(seg, data, amp, raw)
        return None if r is None else r[0] + r[1]
    r = _emit_stage_simple(seg, data, amp)
    if r is None:
        return None
    _sfd = _seg_head_args(seg, {})[2]
    _sfd1 = _sfd.get(1) if _sfd is not None else None
    if amp and _sfd1 != _FD_ERR:
        # `|&` dups fd2 onto fd1's binding — when the stage already
        # bound fd1 to fd2 (`cmd >&2 |&`), fd2 lands on real stderr,
        # not the pipe (Devin on #133, round-91 — verified live).
        return r[0] + r[1]
    return r[0]


def _feed_compound_span(src: bytes, pos: int):
    """(opener,) index when the feed ending just before `pos` is a
    `(…)`/`{…}` compound (optionally followed by redirects), else
    None. Quote/substitution text is masked so braces inside it don't
    count."""
    subs = {a: b for a, b in _substitution_spans(src[:pos])}
    msk = bytearray(src[:pos])
    i = 0
    while i < pos:
        if i in subs:
            msk[i:subs[i]] = b" " * (subs[i] - i)
            i = subs[i]
            continue
        c = src[i:i + 1]
        if c == b"\\":
            msk[i:i + 2] = b"  "
            i += 2
            continue
        if c in (b"'", b'"', b"`"):
            e = i + 1
            while e < pos:
                if c != b"'" and src[e:e + 1] == b"\\":
                    e += 2
                    continue
                if src[e:e + 1] == c:
                    break
                e += 1
            if e >= pos:
                i += 1
                continue
            msk[i:e] = b" " * (e - i)
            i = e + 1
            continue
        i += 1
    i = pos - 1
    while i >= 0 and msk[i:i + 1] in b" \t":
        i -= 1
    # Skip a post-closer redirect tail back to the `)`/`}` itself —
    # a `;`/bare `&`/`|`/newline first means the compound isn't the
    # feed. The `&` inside `2>&1`/`>&-`/`&>` redirect ops is not a
    # separator — it is glued to `>` (Devin on #133, round-87 —
    # `(echo x >&2) 2>&1 |` still feeds the compound's stderr).
    while i >= 0:
        c = msk[i:i + 1]
        if c == b"&" and (msk[i - 1:i] == b">"
                         or msk[i + 1:i + 2] == b">"):
            i -= 1
            continue
        if c in (b")", b"}", b";", b"&", b"|", b"\n"):
            break
        i -= 1
    if i < 0 or msk[i:i + 1] not in (b")", b"}"):
        return None
    depth = 0
    for k in range(i, -1, -1):
        c = msk[k:k + 1]
        if c in (b")", b"}"):
            depth += 1
        elif c in (b"(", b"{"):
            depth -= 1
            if depth == 0:
                return k
    return None


def _sib_exit_known(sib: bytes):
    """0/1 when a sibling's exit status is provable — `true`/`:`
    exits 0, `false` exits 1, a leading `!` inverts — used to skip
    provably-dead `&&`/`||` branches (`true || x`/`false && x` —
    Devin on #17, round-92 — verified live). A file-target redirect
    on the last `|` stage makes the exit unprovable — its open is
    attempted BEFORE the command runs (`true </missing` exits
    nonzero — Devin on #17/#1431/#1963, round-93 — verified live);
    anything else is unknown (None)."""
    st = sib
    pos = 0
    for ss, se, k in _sub_cmd_seps(sib):
        if k == b"|":
            pos = se
    st = st[pos:].lstrip()
    neg = False
    if st[:1] == b"!":
        neg = True
        st = st[1:].lstrip()
    key, _a9, sfd9, _h9 = _seg_head_args(st, {})
    if sfd9 is not None and any(
            v == _FD_FILE for v in sfd9.values()):
        return None                  # file open can fail — exit unprovable
    if key in (b"true", b":"):
        return 1 if neg else 0
    if key == b"false":
        return 0 if neg else 1
    return None


def _sib_drains_stdin(sib: bytes) -> bool:
    """True when a compound sibling's FIRST `|` stage provably reads
    shared stdin to EOF — only the chain head reads shared stdin;
    later `|` stages read the upstream pipe (`cat | true; cat` — the
    `cat` still drains — Devin on #133, round-91 — verified live)."""
    for ss, _se, k in _sub_cmd_seps(sib):
        if k == b"|":
            return _seg_drains(sib[:ss])
    return _seg_drains(sib)


def _sib_drain_complete(sib: bytes, data) -> bool:
    """True when a draining sibling provably finishes shared stdin —
    a lone command always does; a pipeline's first stage can be cut
    short by SIGPIPE when a later stage exits early, so only provable
    input bounded below one read buffer completes provably (Devin on
    #133, round-91)."""
    if not any(k == b"|" for _s, _e, k in _sub_cmd_seps(sib)):
        return True
    return data is not None and len(data) <= 65536


def _emit_feed(src: bytes, pos: int, amp: bool, data=None,
               raw: bool = False):
    """Provable emit bytes of the segment feeding the `|`/`|&` at
    `pos` — a compound feed emits its siblings' concat; a plain feed
    strips leading openers (inner-compound stages) and chains
    normally. None = unprovable. `raw` returns the byte-faithful
    stream (no synthetic newlines) for emitted-ref scanning."""
    if not pos:
        return None
    cb = _feed_compound_span(src, pos)
    if cb is not None:
        return _emit_compound(src[cb:pos], amp, data, raw)
    s0 = _command_start(src, pos - 1)
    if s0 is None:
        return None
    return _emit_stage_bytes(src[s0:pos].lstrip(b" \t({"), data, amp,
                             raw)


def _all_assign_words(words: list, win: bytes) -> bool:
    """Every word is a `NAME=value` assignment (substitution-bearing
    or not) — the stage has no command of its own."""
    return bool(words) and all(
        _ASSIGN_WORD.match(_word_text(win[wa:wb])) for wa, wb in words)


def _backtick_bodies(stg: bytes):
    """Bodies of `` `...` `` command substitutions outside single
    quotes — the legacy form `_substitution_spans` doesn't track
    (CodeRabbit on #133, round-87 — `cat x | X=`sh`` consumes the
    stream the same way `$(sh)` does, verified live)."""
    bodies = []
    i = 0
    in_s = False
    while i < len(stg):
        c = stg[i:i + 1]
        if c == b"\\":
            i += 2
            continue
        if in_s:
            if c == b"'":
                in_s = False
            i += 1
            continue
        if c == b"'":
            in_s = True
            i += 1
            continue
        if c == b"`":
            j = i + 1
            while j < len(stg):
                cj = stg[j:j + 1]
                if cj == b"\\":
                    j += 2
                    continue
                if cj == b"`":
                    bodies.append(stg[i + 1:j])
                    break
                j += 1
            i = j + 1 if j < len(stg) else len(stg)
            continue
        i += 1
    return bodies


def _assign_rhs_prov(stg: bytes, prov: str, stream_src=None):
    """Prov for an all-`NAME=value` stage carrying substitutions —
    `$(`/`<(`/`` ` `` bodies inherit the pipeline's stdin: an exec
    head inside runs the stream right there (None = dep fired), a
    stdin-draining body captures it away ('own'), and otherwise the
    stage emits nothing on fd1 — the stream ends there ('own', not a
    pass-through: `cat x | X=$(true) | sh` runs nothing — CodeRabbit
    on #133, round-87 — verified live)."""
    for a, b in _substitution_spans(stg):
        if stg[a:a + 2] not in (b"$(", b"<("):
            continue
        body = stg[a + 2:b - 1]
        if prov in ("up", "script") and (
                _stdin_exec_head(body, stream_src) == "exec"
                or _body_pipe_execs(body, stream_src)):
            return None
        if _seg_drains(body):
            return "own"
    for body in _backtick_bodies(stg):
        if prov in ("up", "script") and (
                _stdin_exec_head(body, stream_src) == "exec"
                or _body_pipe_execs(body, stream_src)):
            return None
        if _seg_drains(body):
            return "own"
    return "own"


def _body_pipe_execs(body: bytes, stream_src=None) -> bool:
    """True when a stage inside a substitution body reaches an exec
    head on the inherited stdin — a `|` forwards it downstream, and a
    `;`/newline/`&`/`&&`/`||` sibling's head re-reads it directly
    (`X=`true; sh`` runs the stream in the capture — Devin on #17,
    round-91 — verified live). A provable draining SIMPLE sibling
    leaves EOF for sequential followers; a `&` sibling races them, so
    stdin stays open (unprovable)."""
    last = 0
    stdin_open = True
    for ss, se, k in _sub_cmd_seps(body):
        if k == b"|":
            if _pipe_to_exec(body, ss):
                return True
            continue
        if k in (b";", b"\n", b"&", b"&&", b"||"):
            sib = body[last:ss]
            if stdin_open:
                h_end = next(
                    (s2 for s2, _e2, k2 in _sub_cmd_seps(sib)
                     if k2 == b"|"), len(sib))
                if (_stdin_exec_head(sib[:h_end], stream_src)
                        == "exec"):
                    return True
            if (k != b"&" and stdin_open and _seg_drains(sib)
                    and not any(k2 == b"|" for _s2, _e2, k2 in
                                _sub_cmd_seps(sib))):
                stdin_open = False
            last = se
    if stdin_open and last < len(body):
        tail = body[last:]
        h_end = next((s2 for s2, _e2, k2 in _sub_cmd_seps(tail)
                      if k2 == b"|"), len(tail))
        if _stdin_exec_head(tail[:h_end], stream_src) == "exec":
            return True
    return False


def _mask_backticks(seg: bytes) -> bytes:
    """`seg` with each `` `...` `` body blanked — backtick bodies are
    one WORD's substitution text, so their `|`/`;` must not split the
    stage (`X=`cat | sh`` is a single `NAME=value` word, not a
    pipeline — Devin on #133, round-90 — verified live). Single-quote
    regions keep their backticks literal."""
    msk = bytearray(seg)
    i = 0
    in_s = False
    while i < len(seg):
        c = seg[i:i + 1]
        if c == b"\\" and not in_s:
            i += 2
            continue
        if c == b"'":
            in_s = not in_s
            i += 1
            continue
        if in_s:
            i += 1
            continue
        if c == b"`":
            j = i + 1
            while j < len(seg):
                cj = seg[j:j + 1]
                if cj == b"\\":
                    j += 2
                    continue
                if cj == b"`":
                    break
                j += 1
            e = j + 1 if j < len(seg) else len(seg)
            # Keep the `` ` `` delimiters and fill the body with a
            # non-word char — blanking to spaces would split the
            # word (`X=`cat | sh`` must stay ONE `NAME=` word).
            msk[i + 1:e - 1] = b"x" * max(0, e - 1 - i - 1)
            i = e
            continue
        i += 1
    return bytes(msk)


def _assign_words_inert(words: list, win: bytes) -> bool:
    """True when every word is a bare `NAME=value` assignment whose
    RHS expands no substitution — such a stage reads nothing and
    emits nothing, so the stream dies there. A `$(`/`<(`/`>(`/`...`
    outside single quotes RUNS its body first, inheriting the
    pipeline's stdin — `cat x | X="$(sh)"` executes the stream
    inside the capture (Devin on #17/#1431, round-86 — verified
    live); single-quoted text stays literal (`X='$(sh)'` is inert)."""
    if not words:
        return False
    for wa, wb in words:
        raw = win[wa:wb]
        if not _ASSIGN_WORD.match(_word_text(raw)):
            return False
        i = raw.find(b"=") + 1
        sq = esc = False
        while i < len(raw):
            c = raw[i:i + 1]
            if esc:
                esc = False
            elif c == b"\\":
                esc = True
            elif sq:
                if c == b"'":
                    sq = False
            elif c == b"'":
                sq = True
            elif c == b"`":
                return False
            elif (c in (b"$", b"<", b">")
                    and raw[i + 1:i + 2] == b"("):
                return False
            i += 1
    return True


def _fwd_stage_prov(stg: bytes, prov: str, stream_src,
                    ifs: bytes | None = None):
    """_seg_prov for an fd1→fd2 FORWARDER stage under fd2on: the
    stage's output lands on the merged stream the pipe reads, so its
    own _stdin_exec_head class applies first — a numbering head
    (`cat -n`, `nl`) emits prefixed text the exec side can't run, a
    replacement head (`wc -l`) emits its own bytes, and an exec head
    (`sh >&2`) runs the stream right there. Returns the _seg_prov
    result vocabulary: None = the stage executes its input."""
    v = _stdin_exec_head(stg, stream_src)
    if v == "exec":
        return None
    if v == "sink":
        return "own"
    # No blanket numbering sink here — `_stdin_exec_head` already
    # routed provable (scripts/-sourced) streams through
    # `_numbered_flows`, and an unprovable stream can't be proven
    # separator-free, so it flows (`echo 'a; sh x' | cat -n | sh`
    # runs the `;`-tail — Devin on #17/#1963/#1431, round-86 —
    # verified live).
    return _seg_prov(stg, prov, stream_src, ifs)


def _stdin_exec_head(win: bytes, stream_src=None) -> str:
    """Classify `win`'s effective command as a pipe consumer.

    `stream_src` is the scripts/ operand whose bytes provably fill the
    segment's stdin (provenance-carried) — a `-` operand's numbering
    gate analyzes those bytes; None = unprovable, flows.

    "exec"  — the head executes what it reads on stdin (`sh`, `python`).
    "sink"  — the head ends the stream without executing it: a
              describe-mode wrapper (`command -v`), an interpreter
              whose program comes from argv (`sh -c 'true'`,
              `python f.py` — the pipe's contents are ignored), or a
              head that replaces the stream (`wc -l`, `sha256sum` —
              downstream sees a count/digest, not the script).
    "other" — anything else; a `|` walk continues past it (a filter or
              an unknown head may still forward the script downstream)."""
    words = _shell_words(_mask_parens(win))
    # `{`/`}` group braces the window scan left behind are separators,
    # not argv — `{ sh; } | …` still execs the pipe (Devin on #9,
    # round-16 review).
    words = [w for w in words
             if _word_text(win[w[0]:w[1]]) not in (b"{", b"}")]
    # `env -S`/`--split-string` re-parses its operand into the command
    # line — `cat x | env -S 'bash -s'` execs bash on the pipe, quoted
    # operand or not (Codex on #1370). Classify the operand text as the
    # command; an operand that doesn't classify falls through to the
    # normal wrapper walk.
    wi = 0
    while wi < len(words):
        w = words[wi]
        t = _word_text(win[w[0]:w[1]])
        if _ASSIGN_WORD.match(t):
            wi += 1
            continue
        wkey = _command_key(win[w[0]:w[1]])
        if wkey in _EXEC_WRAPPERS and wkey != b"env":
            # `command env -S sh` — a wrapper in front of env must not end
            # the pre-pass, or the split-string operand goes unclassified
            # (Codex + Devin on the round-6 review). Skip the wrapper and
            # any operand-taking option of its own, as _effective_head
            # does, then keep looking for `env`.
            wi += 1
            pos = _WRAPPER_POS_SKIP.get(wkey, 0)
            while wi < len(words):
                tw = _word_text(win[words[wi][0]:words[wi][1]])
                if not tw.startswith(b"-") or tw == b"-":
                    break
                if tw == b"--":
                    # End-of-options — the next word is the wrapped
                    # command (`unshare -- sh` runs sh — Devin on
                    # #1393, round-51 review, verified live).
                    wi += 1
                    break
                cls = _wrapper_opt_class(wkey, tw)
                if cls == "describe":
                    # `command -v env -S sh` only DESCRIBES env — the
                    # split operand never runs (Devin on #8/#1374/#1955,
                    # round-7 review). But a substitution inside the
                    # tail still executes during expansion — `cat x |
                    # setpriv --dump "$(sh)"` runs sh on the pipe
                    # (Devin on #11, round-32 — verified live).
                    for sp, _e in _substitution_spans(win):
                        if (_sub_flow(_sub_inner(win, sp), stream_src)
                                == "exec"):
                            return "exec"
                    return "sink"
                # `taskset -c/--cpu* LIST cmd` — the mask came via
                # any cpu-list spelling (abbreviations included —
                # Devin on #1959, round-61), so the NEXT positional is
                # the command. `taskset MASK cmd` still skips it.
                if (wkey == b"taskset"
                        and cls == "operand_next"):
                    pos = 0
                wi += 2 if (cls == "operand_next"
                            and wi + 1 < len(words)) else 1
            # A wrapper's own leading operand (timeout's DURATION) is
            # not the command either — `timeout 1 env -S sh` still runs
            # the split shell (Devin on #128/#1382, round-21 review).
            while pos and wi < len(words):
                tw = _word_text(win[words[wi][0]:words[wi][1]])
                if tw.startswith(b"-"):
                    break
                wi += 1
                pos -= 1
            continue
        if wkey == b"env":
            j = wi + 1
            found_cmd = False
            while j < len(words):
                tj = _word_text(win[words[j][0]:words[j][1]])
                if _ASSIGN_WORD.match(tj):
                    j += 1
                    continue
                operand = None
                consume = 0
                if tj in (b"-S", b"--split-string"):
                    if j + 1 < len(words):
                        operand = _word_text(
                            win[words[j + 1][0]:words[j + 1][1]])
                        consume = 2
                elif tj.startswith(b"--split-string="):
                    operand = tj[len(b"--split-string="):]
                    consume = 1
                elif tj.startswith(b"-S") and len(tj) > 2:
                    operand = tj[2:]
                    consume = 1
                if operand is not None:
                    # `env -S 'sh' -c true` — argv after the operand is
                    # APPENDED to the split command, so a later `-c` or
                    # filename decides whether stdin is read (Devin
                    # BUG_0001 on #125 / BUG_0002 on #1374).
                    rest = b" ".join(
                        _word_text(win[words[k][0]:words[k][1]])
                        for k in range(j + consume, len(words)))
                    v = _stdin_exec_head(
                        operand + (b" " + rest if rest else b""))
                    if v != "other":
                        return v
                    # An operand that doesn't classify is still a COMMAND:
                    # `env -S 'cat'` forwards stdin. Falling through to
                    # the "env printed the environ" sink would end the
                    # walk and miss `env -S 'cat' | sh` (Codex + Devin on
                    # the round-6 review).
                    found_cmd = True
                    break
                if tj.startswith(b"-"):
                    j += 2 if (b"=" not in tj
                               and tj in _WRAPPER_OPT_OPERAND[b"env"]
                               and j + 1 < len(words)) else 1
                    continue
                found_cmd = True
                break
            if not found_cmd:
                # `env` with only options/assignments prints the environ
                # and never forwards stdin — `cat x | env | sh` pipes
                # env vars, not the script (Devin BUG_0005 on #125).
                return "sink"
            if _command_key(win[words[j][0]:words[j][1]]) in _EXEC_WRAPPERS:
                # `env FOO=1 env -S sh` — the command word is itself a
                # wrapper; keep scanning at it so the INNER env's -S
                # operand gets classified (CodeRabbit round-7 on #125).
                wi = j
                continue
            break
        break
    # A TOP-LEVEL substitution that EXECUTES the stream is a dep
    # wherever it sits — `echo "$(sh)"`, `wc "$(sh)"`, `command -v
    # "$(sh)"` all run the inner interpreter on upstream stdin even
    # though the outer head emits its own text (Devin on #1380/#127,
    # round-17 review). Nested spans are already decided through the
    # containing body's flow.
    tops = _substitution_spans(win)
    for a, b in tops:
        if any(a2 < a and b <= b2 for a2, b2 in tops):
            continue
        closed = b < len(win) or win[b - 1:b] == b")"
        if not closed or _sub_flow(
                win[a + 2:b - 1 if win[b - 1:b] == b")" else b],
                stream_src) == "exec":
            return "exec"
    hi = _effective_head(words, win)
    if hi == -1:
        return "sink"
    if hi is None:
        return "other"
    key = _command_key(win[words[hi][0]:words[hi][1]])
    # Redirect words are NOT argv — `grep x 2> -q` writes stderr to a
    # file named `-q`, it does not enable quiet mode, and `head -n 0
    # 2> -n 10` never sees a second limit (Codex + Devin on
    # #1380/#1957, round-12 review).
    args = []
    arg_scratch = _fresh_fds()
    arg_pending = None
    for w in words[hi + 1:]:
        raw = win[w[0]:w[1]]
        if arg_pending is not None:
            arg_pending = None
            continue
        at, arg_pending = _word_redirects(raw, arg_scratch)
        if at or _word_unquote(raw)[0] == b"":
            args.append(at)
    if key in _STDIN_SINK_HEADS:
        if key in _STDIN_EMIT_HEADS and _emit_forwards_stdin(
                key, win, words[hi][1],
                ifs=_line_ifs(win, len(win))):
            # Emit-argv heads forward a substitution's re-read of the
            # pipe — `cat x | echo "$(cat)" | sh` executes x.
            return "other"
        return "sink"
    _tgts0: dict = {}
    _seg_head_args(win, _tgts0)
    _rd0 = _tgts0.get(0)
    if key == b"cat":
        # `cat FILE` replaces the upstream stream — its bytes never
        # reach a later exec (`cat x | cat /dev/null | sh` runs
        # nothing; Devin on #11, round-33 review — verified live). A
        # scripts/ operand keeps flowing so the file→stream dep still
        # fires; `-`/fd/proc-sub operands forward the pipe.
        ops = _reader_operands(key, args)
        if ops is None:
            return "sink"     # `cat --zzz` aborts — emits nothing
        # `cat -n`/`--number` and `-b`/`--number-nonblank` prefix a
        # line number — downstream `sh` runs `1`, never the script's
        # FIRST command per line (Codex on #1959, round-59 review —
        # verified live: `cat -n x | sh` errors "1: not found").
        # Text after a top-level `;`/`&`/`|` still executes (`cat -n
        # sep.sh | sh` — Devin on #130, round-62 review — verified
        # live), so only a separator-free operand set sinks. The
        # other display flags (-E/-T/-v/-A/-s/-u) keep every line's
        # command intact — `echo X$` still runs `echo` — so they
        # stay flowing.
        numbered = False
        for a in args:
            if a == b"--":
                break
            if a.startswith(b"--"):
                if a.split(b"=", 1)[0].startswith(b"--number"):
                    numbered = True
            elif (a.startswith(b"-") and a != b"-"
                    and any(c in b"nb" for c in a[1:])):
                numbered = True
        if numbered and not _numbered_flows(ops, stream_src, _rd0):
            return "sink"
        if ops and not any(
                _operand_feeds_stream(a2) or b"scripts/" in a2
                for a2 in ops):
            return "sink"
    if key == b"nl":
        # `nl` numbers body lines by default (`-b t`) — same
        # transform as `cat -n`, so `sh` runs the NUMBER, not the
        # script (verified live: `nl` emits `     1\techo X`). Only
        # `-b n`/`--body-numbering=n` skips numbering — its output is
        # still space-padded (`       echo X`) but leading blanks are
        # shell-insignificant, so that mode forwards the script
        # (round-59 — verified live).
        ops = _reader_operands(key, args)
        if ops is None:
            return "sink"
        body = b"t"
        i2 = 0
        while i2 < len(args):
            a = args[i2]
            if a == b"--":
                break
            if a.startswith(b"--"):
                base = a.split(b"=", 1)[0]
                if (len(base) > 2
                        and b"--body-numbering".startswith(base)):
                    if b"=" in a:
                        body = a.split(b"=", 1)[1]
                    elif i2 + 1 < len(args):
                        body = args[i2 + 1]
                        i2 += 1
            elif a == b"-b":
                if i2 + 1 < len(args):
                    body = args[i2 + 1]
                    i2 += 1
            elif len(a) > 2 and a[:2] == b"-b":
                body = a[2:]
            i2 += 1
        if (body != b"n" and not _number_sep_unsafe(key, args)
                and not _numbered_flows(ops, stream_src, _rd0)):
            return "sink"
    if key == b"pr":
        # `pr` emits the stream verbatim (paged) — its commands still
        # execute between the page headers. But `-n`/`--number-lines`
        # prefixes `N<TAB>` per content line — `sh` runs `N`, not the
        # command (same transform as `cat -n`; round-59 — verified
        # live). Inside a short cluster `n` counts only BEFORE an
        # operand-taking short: `pr -wn` is `-w` with operand `n`
        # (a bad value — aborts), never numbering.
        ops = _reader_operands(key, args)
        if ops is None:
            return "sink"
        numbered = False
        for a in args:
            if a == b"--":
                break
            if a.startswith(b"--"):
                base = a.split(b"=", 1)[0]
                if (len(base) > 2
                        and b"--number-lines".startswith(base)):
                    numbered = True
            elif len(a) > 1 and a.startswith(b"-"):
                for c in a[1:]:
                    if c == 0x6E:                       # n
                        numbered = True
                        break
                    if c in b"DhlNowWeisS":
                        break
        if (numbered and not _number_sep_unsafe(key, args)
                and not _numbered_flows(ops, stream_src, _rd0)):
            return "sink"
    if key in (b"grep", b"egrep", b"fgrep", b"zgrep"):
        # `grep -q`/`--quiet`/`--silent` emits NO bytes — the pipe ends
        # (`cat x | grep -q p | sh` feeds sh nothing, Devin on #1374).
        # Short-option clusters stop at an operand flag (`-eq` is `-e`
        # with operand 'q', NOT quiet mode) — and a cluster ENDING at
        # an operand flag (`-e`, `--regexp`) consumes the NEXT word, so
        # `grep -e -q` uses `-q` as the pattern and still forwards
        # matches (Devin + CodeRabbit on #1374/#9, round-9 review).
        skip_operand = False
        for a in args:
            if skip_operand:
                skip_operand = False
                continue
            if a == b"--":
                break
            if a in (b"--quiet", b"--silent", b"--count",
                     b"--files-with-matches", b"--files-without-match"):
                # `-c`/`-l`/`-L` emit a count or filenames — the pipe
                # ends the same way `-q` does (Devin on #127, r17).
                return "sink"
            if a in _GREP_OPERAND_OPTS:
                skip_operand = True
                continue
            if a.startswith(b"-") and not a.startswith(b"--"):
                for ci, ch in enumerate(a[1:], start=1):
                    if ch in b"efmABCDd":
                        skip_operand = ci == len(a) - 1
                        break
                    if ch in b"qclL":
                        return "sink"
    if key in (b"head", b"tail"):
        # A bad fixed-domain/numeric operand aborts before any read —
        # `tail --follow=wat` exits "invalid argument 'wat' for
        # '--follow'", `tail --pid nope` exits too (Codex on #130,
        # round-62 review — verified live); the emitted stream is
        # empty either way.
        ops = _reader_operands(key, args)
        if ops is None:
            return "sink"
        # Only a ZERO final limit ends the pipe — GNU head/tail let the
        # LAST `-n`/`-c` win (`head -n 0 -n 10` forwards 10 lines,
        # CodeRabbit + Codex on #127/#1374). Covers `-n 0`, `-n0`,
        # `-n=0`, `--lines 0`, `--lines=0`, `-c`/`--bytes`, and the
        # legacy `-NUM` shorthand.
        last = None
        ai = 0
        while ai < len(args):
            a = args[ai]
            if a == b"--":
                break
            v = None
            if a in (b"-n", b"-c", b"--lines", b"--bytes"):
                if ai + 1 < len(args):
                    v = args[ai + 1]
                    ai += 1
            elif a.startswith(b"--lines="):
                v = a[len(b"--lines="):]
            elif a.startswith(b"--bytes="):
                v = a[len(b"--bytes="):]
            elif (len(a) > 2 and a[:1] == b"-" and a[1] in b"nc"
                    and a[2:3] != b"-"):
                v = a[2:]
                if v.startswith(b"="):
                    v = v[1:]
            elif re.fullmatch(rb"-[0-9]+", a):
                v = a[1:]
            if v is not None:
                last = v
            ai += 1
        # The limit must PARSE as a signed GNU SIZE — `head -n nope`
        # and `head -n <2**64>` abort "invalid number of lines" before
        # any read, so nothing flows downstream (Devin on #12/#1393,
        # round-58 review — verified live: sign, unit suffixes, and a
        # UINTMAX bound all accepted).
        if last is not None:
            m = re.fullmatch(rb"[+-]?([0-9]+)([a-zA-Z]{0,3})", last)
            d = m.group(1).lstrip(b"0") if m else None
            u = (_GNU_SIZE_UNITS.get(m.group(2) or b"")
                 if m else None)
            if (m is None or u is None or len(d) > 20
                    or int(d or b"0") * u > (1 << 64) - 1):
                return "sink"
        # A signed zero's meaning is PER COMMAND (verified against GNU
        # coreutils): `head -n +0`/`head -n -0` — +0 emits nothing,
        # -0 emits everything; `tail -n +0`/`tail -n -0` — the
        # reverse. A plain `0` ends the pipe for both (Codex on
        # #1380, round-12 review).
        if last is not None and re.fullmatch(rb"[+-]?0+", last):
            sign = last[:1]
            if sign == b"+":
                emits_all = key == b"tail"
            elif sign == b"-":
                emits_all = key == b"head"
            else:
                emits_all = False
            if not emits_all:
                return "sink"
    if key not in _STDIN_EXEC_HEADS:
        return "other"
    # The interpreter's own program operand ends the chain: `-c 'x'` runs
    # the operand, a positional runs that FILE — neither reads stdin.
    # `-`/`-s` explicitly mean "read stdin". Option operands are skipped
    # via _option_value_spans (`python -X dev` still reads stdin).
    sub = win[words[hi][0]:]
    operands = set(_option_value_spans(sub))
    # Unmasked words — _option_value_spans computed spans without paren
    # masking, so `$(...)` words keep their coordinates.
    sub_words = _shell_words(sub)
    flags = _EXEC_OPERAND_FLAGS.get(key, frozenset())
    # An fd0 INPUT redirect (`<`, `0<`, `<<`, `<<<`, `<>`, `<&M`)
    # rebinds what the head reads — `cat x | sh </dev/null` executes
    # nothing from the pipe (Devin on #125/#8/#1955). It applies
    # WHEREVER it appears — including after `-s`/`-`/`-m` and mid-word
    # (`sh -s</dev/null`, `python -m base64 -d </dev/null`, Codex +
    # CodeRabbit on #9/#1374, round-9 review) — so redirects are
    # folded into an fd map across ALL words and fd0 judged once at
    # the end; `3<&0 0<&3`-style save/restore dups keep the pipe
    # (Codex on #1955).
    fds = _fresh_fds()
    # Redirect words BEFORE the head bind the head's fds too —
    # `cat x | 0<&3 sh` parks the pipe on fd3 while sh still reads
    # fd0 (Codex on #1957, round-15 review). `sub` starts AT the
    # head word, so these are folded here, not in the loop below.
    lead_pend = None
    lead_subs = {a: b for a, b in _substitution_spans(win)}
    for lw in words[:hi]:
        lraw = _fold_span_arg(win, lw, lead_subs)
        if lraw is None:
            continue
        if lead_pend is not None:
            fd, mode = lead_pend
            lead_pend = None
            _word_pending_target(fds, fd, mode, lraw)
            continue
        _, lead_pend = _word_redirects(lraw, fds)
    saw_program = False  # `-c`/`-e`-style operand flag or program file
    stdin_mode = False   # `-`/shell `-s` — read stdin; later words are args
    py_verdict = None
    sh_c = None          # a shell `-c`'s operand — the command string
    pending = None
    skip_ops = 0         # operand words a clustered `-o`/`-O` consumed
    for n, w in enumerate(sub_words[1:], start=1):
        raw = sub[w[0]:w[1]]
        t = _word_text(raw)
        if pending is not None:
            # This word is a redirect's TARGET (`> f`, `0<& 3`) —
            # never a flag or positional.
            fd, mode = pending
            pending = None
            _word_pending_target(fds, fd, mode, raw)
            continue
        if w in operands:
            # Operand spans are computed quote-blind, so an unquoted
            # `</dev/null` after `-s` still rebinds stdin (`sh -s
            # </dev/null` — Codex on #1374, round-9 review). Quoted
            # operator bytes stay literal inside _word_redirects.
            _, pending = _word_redirects(raw, fds)
            continue
        t, pending = _word_redirects(raw, fds)
        if not t:
            continue
        if skip_ops:
            skip_ops -= 1
            continue
        if saw_program:
            # Everything after the program operand is argv for it —
            # `python -c 'x' -m code` never parses the `-m` (Codex on
            # #9, round-10 review).
            continue
        if t[:2] in (b"<(", b"$("):
            # A substitution program operand IS the inner body's
            # captured stdout — `sh <(cat)` and `sh $(cat)` run whatever
            # the inner body emitted; the inner body reads the OUTER
            # stdin (Codex on #127, round-17 review).
            pb = t[2:-1] if t.endswith(b")") else t[2:]
            if _sub_flow(pb, stream_src) in ("exec", "fwd"):
                return "exec"
            saw_program = True
            continue
        if (key in _SH_STDIN_HEADS and len(t) > 2
                and t[:1] == b"-" and t[1:2] != b"-"
                and t[1:].isalpha()):
            # Shell short-option clusters — `bash -es foo` carries -s
            # INSIDE the cluster, so `foo` is $0 for a script read from
            # stdin, not a program file (Devin on #9, round-17 review).
            ci = 1
            while ci < len(t):
                ch = t[ci:ci + 1]
                if ch == b"s":
                    stdin_mode = True
                elif ch == b"c":
                    # `-c`'s operand is the rest of the cluster or the
                    # NEXT word — `bash -ec x` runs x. Option parsing
                    # CONTINUES past `-c` though (`sh -c -e 'P'` runs
                    # P — Devin on #1957, round-23).
                    saw_program = True
                    if ci + 1 < len(t):
                        sh_c = t[ci + 1:]
                    else:
                        sh_c = _sh_c_word(sub, sub_words, n)
                    break
                elif ch in b"oO":
                    # `-o OPT` / `-O OPT` consume an option operand.
                    if ci + 1 >= len(t):
                        skip_ops += 1
                    break
                ci += 1
            continue
        if t == b"-" or (t == b"-s" and key in _SH_STDIN_HEADS):
            # `-` (any interpreter) and shell `-s` mean "read stdin" —
            # a LATER `<` redirect can still rebind it.
            stdin_mode = True
            continue
        if key == b"python" and t in (b"-m", b"--module"):
            # The module decides: most parse stdin as DATA, `code`/
            # `asyncio` run it as program text, and codec modules emit
            # program text only in DECODE mode for a downstream
            # interpreter (`-m base64 -d | sh`). Redirects after `-m`
            # still apply — keep scanning (Codex on #1374). Only the
            # FIRST `-m` counts — python runs that module and passes
            # the rest as its argv (`python -m base64 -d -m code`
            # decodes; the second `-m` is never parsed, Devin on #127,
            # round-11 review).
            if py_verdict is None:
                mod = (_word_text(
                    sub[sub_words[n + 1][0]:sub_words[n + 1][1]])
                    if n + 1 < len(sub_words) else b"")
                py_verdict = _py_module_verdict(
                    mod, sub_words[n + 2:], sub)
            continue
        if t.startswith(b"-m") and key == b"python" and len(t) > 2:
            if py_verdict is None:
                py_verdict = _py_module_verdict(
                    t[2:], sub_words[n + 1:], sub)
            continue
        if key in _SH_STDIN_HEADS and t in (b"-o", b"-O"):
            # A BARE `-o`/`-O` consumes the NEXT word as its option
            # name — `bash -o pipefail -c P` still runs P (CodeRabbit
            # on #128, round-23 review — verified live).
            skip_ops += 1
            continue
        if t in flags:
            saw_program = True
            if key in _SH_STDIN_HEADS and t == b"-c":
                # The command STRING is the first NON-OPTION word —
                # `sh -c -e 'P'` runs P, not `-e` (Devin on #1957,
                # round-23 review — verified on bash and dash).
                # Classify it as a command list rather than a blind
                # "program from argv" (round-14 review).
                sh_c = _sh_c_word(sub, sub_words, n)
            continue
        if not t.startswith(b"-"):
            if key in (b"bc", b"dc"):
                # `bc file`/`dc file` run the file AND THEN read stdin —
                # a positional is not a program-from-argv sink for them
                # (Codex on #1955, round-7 review).
                continue
            if t in (b"(", b")", b"{", b"}"):
                # Group braces/parens `sub` sliced raw — `( sh )`
                # masks to `  sh  ` for _shell_words but the unmasked
                # `)` would read as a program positional (Devin on
                # #1380, round-16 review).
                continue
            if not stdin_mode:
                saw_program = True
            continue
    if fds.get(0, _FD_UNKNOWN) != _FD_IN:
        return "sink"  # stdin ends bound elsewhere — the pipe is unread
    if py_verdict is not None:
        return py_verdict
    if sh_c is not None:
        # `-c` runs its STRING, never the pipe — `-s` does not change
        # that (`cat x | sh -s -c 'exit'` runs exit, Devin on #127,
        # round-14 review). The string is a command LIST sharing the
        # shell's stdin, so classify every command, not just the first:
        # `sh -c 'true; sh'` and `sh -c 'cat | sh'` execute the pipe at
        # a later stage (Devin + CodeRabbit on #1380/#1957, round-15
        # review), `sh -c 'cat'` re-emits it downstream, anything else
        # leaves it unread.
        flow = _sub_flow(sh_c, stream_src)
        if flow == "exec":
            return "exec"
        return "other" if flow == "fwd" else "sink"
    if saw_program:
        # A program string/file from argv is OPAQUE — `python -c
        # 'sys.stdout.write(sys.stdin.read())'`, `sh s.sh`, `perl -e …`
        # all may read and RE-EMIT the pipe to a downstream executor
        # (Codex on #1380/#1957, round-16 review). "other" lets the
        # provenance walk carry the stream onward; it over-blocks only
        # content-free programs (safe). Interpreters with no operand
        # flag (the `python f.py` fallback inside _EXEC_OPERAND_FLAGS
        # too — the positional is still a program) keep "sink" only
        # when the head has no opaque program form at all.
        return "other" if key in _EXEC_OPERAND_FLAGS else "sink"
    return "exec"


def _group_fd1_prov(src: bytes, pos: int):
    """Merged fd1+fd2 provenance of a compound feeding stage, or None.

    `;`/`&` siblings inside `( )`/`{ }` share the group's stdout — a
    `>`/`&>` on the LAST sibling diverts only that command, so
    `(cat x; cat x >f) | sh` still writes the script into the pipe
    (Devin on #16/#1961/#132, round-76 review — verified live).
    Sibling `>&2` text lands on the group's stderr, which reaches the
    pipe whenever the group's final fd2 binding does: under `|&`
    (which dups fd2 onto fd1's FINAL binding after post-closer
    redirects — `(...) 2>/dev/null |&` still merges — Devin on #133,
    round-82) or under a plain `|` when a post-closer `2>&1` bound
    fd2 onto fd1's pipe target (`(cat x >&2; true) 2>&1 | sh` — Devin
    on #133/#1431, round-83 — verified live). Returns
    (prov, operand_src, opener_pos, fd2on) aggregated over the
    compound's siblings — fd2on says the group's fd2 itself lands on
    the pipe — or None when the stage doesn't end at a `)`/`}` closer
    or when NEITHER group fd ends on the pipe (a whole-group divert
    like `(cat x; cat y) >f | sh`)."""
    # Quoted/escaped/backticked parens are operand text, not
    # delimiters — the backward scan must not count them
    # (`(cat x >&2; echo "(") |&` — Devin on #133, round-79 — verified
    # live). Unlike `_quoted_spans` (which fails closed for exec
    # detection), an UNTERMINATED quote/backtick before `pos` is prose
    # — an apostrophe or a markdown fence — so it is left unmasked:
    # here masking it would hide the group's real delimiters and drop
    # real deps (`don't (cat x >&2; t) |&`, `echo '`'` — round-80).
    msk = bytearray(src)
    i = 0
    while i < pos:
        c = src[i:i + 1]
        if c == b"\\":
            msk[i:i + 2] = b"  "
            i += 2
            continue
        if c in (b"'", b'"', b"`"):
            # Find the matching closer — inside `"` and backtick a
            # `\` escapes the next byte; inside `'` it is literal
            # (POSIX), so `'` pairs with the next raw `'`
            # (`echo "a \" ( b"` — Devin on #17, round-81 — verified
            # live).
            e = i + 1
            while e < pos:
                if c != b"'" and src[e:e + 1] == b"\\":
                    e += 2
                    continue
                if src[e:e + 1] == c:
                    break
                e += 1
            if e >= pos:
                i += 1
                continue
            msk[i:e] = b" " * (e - i)
            i = e + 1
            continue
        i += 1
    subs = {a: b for a, b in _substitution_spans(src)}
    for sa0, sb0 in subs.items():
        # `$(`/`<(`/`>(` spans hold parens of their own — mask ones
        # fully before `pos` so a substitution inside a post-closer
        # redirect target can't shadow the real closer (`(cat x >&2)
        # 2>$(mktemp) |&` — CodeRabbit on #133, round-83).
        if sb0 <= pos:
            msk[sa0:sb0] = b" " * (sb0 - sa0)
    i = pos - 1
    while i >= 0 and src[i:i + 1] in b" \t":
        i -= 1
    if i < 0:
        return None
    grp_ops = []
    if src[i:i + 1] in (b")", b"}"):
        cl = i
    else:
        # Redirects may sit between the closer and the pipe —
        # `(...) 2>/dev/null |&` — the last unmasked `)`/`}` before
        # them is the closer when only spaces and redirects separate
        # it from `pos` (Devin on #133, round-82 — verified live).
        cand = max(msk.rfind(b")", 0, i + 1),
                   msk.rfind(b"}", 0, i + 1))
        if cand < 0:
            return None
        k = cand + 1
        while True:
            while k < len(src) and src[k:k + 1] in b" \t":
                k += 1
            if k >= pos:
                break
            rj = _closer_redir(src, k, subs)
            if rj is None:
                return None
            grp_ops.extend(rj[1])
            k = rj[0]
        if k != pos:
            return None
        cl = cand
    # Replay the group's post-closer fd bindings: fd1 starts on the
    # pipe, fd2 on real stderr, and the operator's own `&` dups fd2
    # onto fd1's FINAL binding LAST (`(...) 2>/dev/null |&` merges —
    # verified live). A plain `|` still merges when the redirects
    # bound fd2 onto fd1 first (`(...) 2>&1 |` — Devin on #133/#1431,
    # round-83 — verified live).
    _g1, _g2 = "pipe", "err"
    for rfd, kind, arg in grp_ops:
        if kind == "file":
            nv = "file"
        elif kind == "close":
            nv = "closed"
        else:
            nv = _g1 if arg == 1 else (_g2 if arg == 2 else "other")
        if rfd == 1:
            _g1 = nv
        elif rfd == 2:
            _g2 = nv
    if src[pos + 1:pos + 2] == b"&":
        _g2 = _g1
    fd2on = _g2 == "pipe"
    i = cl
    depth = 0
    op = None
    while i >= 0:
        c = msk[i:i + 1]
        if c in (b")", b"}"):
            depth += 1
        elif c in (b"(", b"{"):
            depth -= 1
            if depth == 0:
                op = i
                break
        i -= 1
    if op is None:
        return None
    if src[op - 1:op] in (b"$", b"<", b">"):
        # `$(`/`<(`/`>(` open a substitution, not a command group —
        # their `)` is the capture's close and its "siblings" live
        # inside the capture, not on a shared fd1 (`echo "$(cat x)"
        # $(echo x; echo $(true)) | sh` — Devin on #125/#8, round-8).
        return None
    if _g1 != "pipe" and _g2 != "pipe":
        # Whole-group divert — neither fd reaches the pipe
        # (`(cat x; cat y) >f | sh`, `(...) >/dev/null |&` — the `|&`
        # dup lands fd2 on the file too — round-83 — verified live).
        # A `2>&1 >/dev/null` order keeps fd2 on the pipe, so it
        # survives (`(cat x >&2) 2>&1 >/dev/null |` runs x — Devin on
        # #133, round-83 — verified live).
        return None
    spans = []
    cur = op + 1
    for ss, se, kind in _sub_cmd_seps(src[op + 1:cl]):
        # `&&`/`||` are sibling boundaries too — the group's aggregate
        # provenance must cover every feasible branch (`true && cat x`
        # runs the `cat` — Devin on #1431, round-91 — verified live).
        if kind in (b";", b"\n", b"&", b"&&", b"||"):
            spans.append((cur, op + 1 + ss))
            cur = op + 1 + se
    # A ONE-sibling compound is still a group — `(cat x >&2) |& sh`
    # merges its fd2 into the pipe exactly like a multi-sibling one
    # (Devin on #133, round-81 — verified live).
    spans.append((cur, cl))
    prov = "own"
    out_src = None
    for ga, gb in spans:
        seg = src[ga:gb]
        if not seg.strip():
            continue
        # A sibling that is an inner pipeline lands on the group's
        # fds through its LAST stage only — an earlier `>` diverts
        # just that stage (`true >/dev/null | cat x` still feeds x —
        # CodeRabbit on #133, round-83 — verified live), and a sink
        # last stage contributes 'own' no matter what an earlier
        # stage read (`cat x | wc -l`/`head -n 0` hand the pipe a
        # count/nothing — CodeRabbit/Devin on #133/#1431, round-83 —
        # verified live). A stage whose fd1→fd2 lands on the group's
        # stderr instead — contributing its content prov whenever the
        # group's fd2 reaches the pipe (`cat x >&2 | cat >/dev/null`
        # under `|&` or a post-closer `2>&1` — round-83 — verified
        # live).
        bounds = []
        last = 0
        for ss2, se2, k2 in _sub_cmd_seps(seg):
            if k2 == b"|":
                bounds.append((last, ss2))
                last = se2
        bounds.append((last, len(seg)))
        chain = "up"
        chain_src = None       # scripts/ operand feeding the chain
        chain_emit = None      # provable bytes on the chain's stdin
        for sbi, (sa, sb) in enumerate(bounds):
            stg = seg[sa:sb]
            sfd = _seg_head_args(stg, {})[2]
            sfd1 = sfd.get(1) if sfd is not None else None
            if sfd1 == _FD_ERR:
                # fd1→fd2 — the stage's own-output prov lands on the
                # group's stderr; the pipe chain carries nothing past
                # it (a `>&2` stage emits nothing on fd1).
                if fd2on:
                    stg2 = re.sub(rb"[0-9]*>&2\b", b"", stg)
                    if out_src is None:
                        _k2, _a2, _f2, _h2 = _seg_head_args(stg2, {})
                        out_src = next(
                            (_operand_text(a3)
                             for a3 in _a2 if b"scripts/" in a3),
                            None)
                    p2_ = _fwd_stage_prov(
                        stg2, chain, chain_src, _line_ifs(src, ga))
                    if (p2_ == "script"
                            or (p2_ is None
                                and chain in ("up", "script", "thru"))):
                        prov = "script"
                    elif (p2_ is not None and p2_ != "own"
                            and prov == "own"):
                        prov = p2_
                    # p2_ None on an 'own' chain: the stage executed
                    # a REPLACEMENT stream (`wc -l`'s count — Devin on
                    # #17/#1963, round-85) — contributes 'own'.
                chain = "own"
                chain_src = None
                chain_emit = b""     # nothing passes on fd1
                continue
            if sfd1 in (_FD_FILE, _FD_CLOSED):
                chain = "own"        # diverted — nothing passes on
                chain_src = None
                chain_emit = b""     # (CodeRabbit on #133, round-87)
                continue
            _bw = _shell_words(_mask_backticks(_mask_parens(stg)))
            if _assign_words_inert(_bw, stg):
                # A stage of only inert `NAME=value` words has no
                # command — it reads nothing and emits nothing, so
                # the stream dies there (`cat x | X=1` — CodeRabbit
                # on #133, round-85 — verified live).
                chain = "own"
                chain_src = None
                chain_emit = b""
                continue
            if _all_assign_words(_bw, stg):
                # All-assign stage carrying substitutions — `$(…)`
                # bodies inherit the stream: an exec head runs it
                # right here, a drain captures it (round-86).
                p_ = _assign_rhs_prov(stg, chain, chain_src)
            else:
                p_ = _seg_prov(stg, chain, chain_src,
                               _line_ifs(src, ga))
            if _stage_numbers_stream(stg):
                # `cat -n`/`nl`/`pr -n` prefix `N\t` — kills only
                # each line's FIRST command; a `;`/`&`/`|` tail
                # still runs, so sink only when the stream provably
                # has no separator commands (round-86). Provable
                # separator EMIT in an 'own' stream survives the
                # prefix the same way (emit decides, not prov).
                _tg9: dict = {}
                _k9, _a9, _f9, _h9 = _seg_head_args(stg, _tg9)
                _ops9 = _reader_operands(_k9, _a9)
                _nf = (_ops9 is not None and _numbered_flows(
                    _ops9, chain_src, _tg9.get(0),
                    emit=chain_emit))
                if p_ in ("script", "up", "thru") and not _nf:
                    p_ = "own"
                elif (p_ == "own" and _nf and chain_emit is not None
                      and _numbered_execs(chain_emit)):
                    # Promote only on PROVABLE separator emit — an
                    # unprovable stream can't justify revival
                    # (`cat x | cat -n >/dev/null` emits nothing —
                    # CodeRabbit on #133, round-87 — verified live).
                    p_ = "up"
            _em9 = _emit_stage_simple(stg, chain_emit, fd2on)
            chain_emit = None if _em9 is None else _em9[0]
            if p_ is None:
                chain = "own"
                chain_src = None
                break
            chain = p_
            if p_ == "script":
                _k3, _a3x, _f3, _h3 = _seg_head_args(stg, {})
                chain_src = next(
                    (_operand_text(a4)
                     for a4 in _a3x if b"scripts/" in a4),
                    chain_src)
            elif p_ == "own":
                chain_src = None
            if sbi == len(bounds) - 1 and _g1 == "pipe":
                if out_src is None:
                    _k2, _a2, _f2, _h2 = _seg_head_args(stg, {})
                    out_src = next(
                        (_operand_text(a3)
                         for a3 in _a2 if b"scripts/" in a3),
                        None)
                if p_ == "script":
                    prov = "script"  # strongest — a scripts/ operand
                elif p_ != "own" and prov == "own":
                    prov = p_
    return prov, out_src, op, fd2on


def _redir_word(src: bytes, k: int, subs):
    """End index of the redirect-target word starting at `k`, else
    None on an unterminated quote. The target may be separated from
    its operator by blanks — `2> /dev/null` binds the same file as
    `2>/dev/null` (Devin on #17, round-84 — verified live). Quotes,
    `\\c` escapes, and `$(`/`<(`/`>(` spans stay inside the word."""
    while k < len(src) and src[k:k + 1] in b" \t":
        k += 1
    t0 = k
    while k < len(src):
        c2 = src[k:k + 1]
        if c2 in b" \t\n;|&()<>":
            break
        if k in subs:
            k = subs[k]
            continue
        if c2 == b"\\":
            k += 2
            continue
        if c2 in (b"'", b'"', b"`"):
            e = k + 1
            while e < len(src):
                if c2 != b"'" and src[e:e + 1] == b"\\":
                    e += 2
                    continue
                if src[e:e + 1] == c2:
                    break
                e += 1
            if e >= len(src):
                return None
            k = e + 1
            continue
        k += 1
    # A separator right after the blanks is no target at all —
    # `2> |&`/end-of-line is a bash SYNTAX ERROR, so the group's
    # pipe is not viable (Devin on #133, round-85 — verified live).
    return k if k > t0 else None


def _closer_redir(src: bytes, j: int, subs):
    """Parse a redirect operator at `j` — `[fd]op target`. Returns
    (end, ops) where ops is a list of (fd, kind, arg) bindings applied
    in order ('file'/'close'/'dup'), or None when `src[j]` doesn't
    start a redirect. `<`-family redirects bind fd0 — no pipe effect —
    and dynamic `{fd}` prefixes return an empty ops list."""
    k = j
    fd = None
    if src[k:k + 1] == b"{":
        e = src.find(b"}", k + 1)
        if e < 0:
            return None
        fd = -1                      # `{fd}` — runtime fd, unknown
        k = e + 1
    elif src[k:k + 1].isdigit():
        while k < len(src) and src[k:k + 1].isdigit():
            k += 1
        fd = int(src[j:k])
    c = src[k:k + 1]
    if c == b"&" and src[k + 1:k + 2] == b">" and fd is None:
        # `&>`/`&>>` — fd1 AND fd2 to the file.
        k += 2
        if src[k:k + 1] == b">":
            k += 1
        # The target may sit after blanks — `&> /dev/stdout` binds the
        # fd alias the same as the glued form (Devin on #17, round-90
        # — verified live); `ws` must be the word start, not the
        # pre-blank position.
        while k < len(src) and src[k:k + 1] in b" \t":
            k += 1
        ws = k
        k = _redir_word(src, k, subs)
        if k is None or k == ws:
            return None
        _a6 = _fd_alias_target(_word_text(src[ws:k]))
        _o6 = "dup" if _a6 is not None else "file"
        _v6 = _a6 if _a6 is not None else _word_text(src[ws:k])
        return k, [(1, _o6, _v6), (2, _o6, _v6)]
    if c == b">":
        n = 1 if fd is None else fd
        k += 1
        if src[k:k + 1] == b">":
            k += 1                   # >>
        elif src[k:k + 1] == b"|":
            k += 1                   # >| clobber-override
        if src[k:k + 1] == b"&":
            k += 1
            # `>& 1` (spaced) still dups — whitespace before the digit
            # target is legal (Devin on #133, round-87 — verified
            # live). `>& -` spaced is NOT a close (bash errors on the
            # word) — only the glued form closes.
            while k < len(src) and src[k:k + 1] in b" \t":
                k += 1
            t = src[k:k + 1]
            if t == b"-":
                return (k + 1,
                        [] if n == -1 else [(n, "close", None)])
            if t.isdigit():
                s = k
                while k < len(src) and src[k:k + 1].isdigit():
                    k += 1
                return (k,
                        [] if n == -1 else [(n, "dup", int(src[s:k]))])
            # `[n]>&word` with a non-digit target is `[n]>word 2>&1`
            # (POSIX) — fd n to the file, then fd2 dups fd n's new
            # target.
            ws = k
            k = _redir_word(src, k, subs)
            if k is None or k == ws:
                return None
            _a6 = _fd_alias_target(_word_text(src[ws:k]))
            ops = ([] if n == -1 else
                   [(n, "dup", _a6) if _a6 is not None
                    else (n, "file", _word_text(src[ws:k]))])
            ops.append((2, "dup", n))
            return k, ops
        ws = k
        k = _redir_word(src, k, subs)
        if k is None or k == ws:
            return None
        # A descriptor-backed target is a dup, not a file —
        # `(...) 2>/dev/stdout` lands fd2 on fd1's pipe (Devin on
        # #133, round-86 — verified live). Blanks may precede the
        # target (`2> /dev/stdout` — Devin on #17, round-90); `ws`
        # must point at the word, not the blanks, or the alias check
        # misses it.
        while ws < len(src) and src[ws:ws + 1] in b" \t":
            ws += 1
        _a6 = _fd_alias_target(_word_text(src[ws:k]))
        return (k, [] if n == -1 else
                [(n, "dup", _a6) if _a6 is not None
                 else (n, "file", _word_text(src[ws:k]))])
    if c == b"<":
        k += 1
        if src[k:k + 1] == b"<":
            k += 1
            if src[k:k + 1] == b"<":
                k += 1               # <<<
            elif src[k:k + 1] == b"-":
                k += 1               # <<-
        n2 = 0 if fd is None else fd
        if src[k:k + 1] == b"&":
            k += 1
            t = src[k:k + 1]
            if t == b"-":
                # `[n]<&-` closes fd n — `(...) 1<&- |` dies on a
                # closed stdout (Devin on #133, round-86 — verified
                # live). fd0's own close changes nothing the pipe
                # sees.
                return (k + 1,
                        [] if n2 in (0, -1) else [(n2, "close", None)])
            if t.isdigit():
                s = k
                while k < len(src) and src[k:k + 1].isdigit():
                    k += 1
                # `[n]<&m` dups fd n onto fd m's CURRENT binding —
                # `(...) 1<&2 |&` lands fd1 on real stderr before
                # `|&` dups fd2, so nothing reaches the pipe
                # (round-86 — verified live).
                return (k,
                        [] if n2 in (0, -1)
                        else [(n2, "dup", int(src[s:k]))])
        ws = k
        k = _redir_word(src, k, subs)
        if k is None or k == ws:
            return None
        # `n<word` binds fd n to READ the file — fd1's output dies on
        # it (`(...) 1<f |`) the same as a write-binding; a bare
        # `<`/`0<` rebinds only fd0.
        return (k, [] if n2 in (0, -1)
                else [(n2, "file", _word_text(src[ws:k]))])
    return None


def _group_pipe(src: bytes, start: int) -> int:
    """Index of the `|`/`|&` following the `)`/`}` closer of the
    compound that contains `start`, else -1. `;`/newline siblings
    and inner `|`/`&&`/`||` separators inside the compound are
    skipped — the compound still ends at its `)`/`}` (Devin on
    #133/#17, round-81)."""
    return _group_pipe_fds(src, start)[0]


def _group_pipe_fds(src: bytes, start: int):
    """(hit, fd1, fd2) — `_group_pipe` plus the group's final fd
    bindings after post-closer redirects. Quote- and backtick-aware
    (Devin on #132/#1428, round-77 — `(cat x >&2; true) |& sh` merges
    the `>&2` sibling into the pipe). Post-closer redirects bind the
    group's fds in order before `|&`'s own `2>&1` rebinds fd2 onto
    fd1's final target — `(...) 2>/dev/null |&` still merges stderr
    while `(...) >/dev/null |&` empties both (Devin on #133,
    round-82 — verified live); a plain `|` still carries fd2 when a
    post-closer `2>&1` bound it onto fd1's pipe target first
    (`(...) 2>&1 |` — Devin on #133/#1431, round-83 — verified
    live); the pipe is dead only when neither fd ends on it."""
    i = start
    in_s = in_d = esc = False
    subs = {a: b for a, b in _substitution_spans(src)}
    depth = 0
    while i < len(src):
        if i in subs and not (in_s or in_d or esc):
            # `$(`/`<(`/`>(` bodies end at their own `)` — neither an
            # inner group closer nor the containing group's — and a
            # `|` inside is the capture's pipe, not this group's
            # (`$(cat x; echo $(d) | w)` — CodeRabbit on #133, r-80).
            i = subs[i]
            continue
        c = src[i:i + 1]
        if esc:
            esc = False
        elif in_s:
            if c == b"'":
                in_s = False
        elif in_d:
            if c == b"\\":
                i += 1
            elif c == b'"':
                in_d = False
        elif c == b"\\":
            esc = True
        elif c == b"'":
            in_s = True
        elif c == b'"':
            in_d = True
        elif c == b"`":
            e = src.find(b"`", i + 1)
            if e < 0:
                break
            i = e
        elif c == b"{" and src[i - 1:i] == b"$":
            # Match the expansion's real `}` — a quoted `}` is value
            # text, nested `${` count, and `\x` inside `"` is escaped
            # (`echo ${x:-"}"}` — Devin on #1431/#17, round-81).
            e = i + 1
            bd = 1
            sq = dq = False
            while e < len(src):
                q = src[e:e + 1]
                if sq:
                    if q == b"'":
                        sq = False
                elif dq:
                    if q == b"\\":
                        e += 1
                    elif q == b'"':
                        dq = False
                elif q == b"\\":
                    e += 1
                elif q == b"'":
                    sq = True
                elif q == b'"':
                    dq = True
                elif q == b"{" and src[e - 1:e] == b"$":
                    bd += 1
                elif q == b"}":
                    bd -= 1
                    if bd == 0:
                        break
                e += 1
            if e >= len(src):
                break
            i = e            # ${...} expansion — its `}` is no closer
        elif c in (b"(", b"{") and src[i - 1:i] not in (
                b"$", b"<", b">"):
            # A NESTED group after `start` — its closer and `|` are
            # inside the containing compound, not in place of them
            # (`(cat x >&2; (t)) |&` — CodeRabbit on #133, round-80).
            depth += 1
        elif c in (b")", b"}"):
            if depth:
                depth -= 1
                i += 1
                continue
            j = i + 1
            # Post-closer redirects apply to the GROUP in order; a
            # `|&` then rebinds fd2 onto fd1's final target — so
            # `(...) 2>/dev/null |& sh` still merges stderr while
            # `(...) >/dev/null |&` empties both (Devin on #133,
            # round-82 — verified live). fd1 starts on the pipe (pipe
            # setup precedes the element's redirects).
            fd1, fd2 = "pipe", "err"
            hit = None
            while j < len(src):
                while j < len(src) and src[j:j + 1] in b" \t":
                    j += 1
                if j >= len(src):
                    break
                c2 = src[j:j + 1]
                if c2 == b"|":
                    hit = j
                    break
                if c2 in (b")", b"}", b";", b"\n") or (
                        c2 == b"&" and src[j + 1:j + 2] != b">"):
                    # The `)`/`}` closed an INNER sibling — the outer
                    # statement continues (`((cat x >&2; t); t) |&` —
                    # Devin on #133, round-78 — verified live).
                    i = j
                    break
                rj = _closer_redir(src, j, subs)
                if rj is None:
                    return -1, fd1, fd2
                for rfd, kind, arg in rj[1]:
                    if kind == "file":
                        nv = "file"
                    elif kind == "close":
                        nv = "closed"
                    else:            # dup — fd takes arg's binding
                        nv = fd1 if arg == 1 else (
                            fd2 if arg == 2 else "other")
                    if rfd == 1:
                        fd1 = nv
                    elif rfd == 2:
                        fd2 = nv
                j = rj[0]
            if hit is not None:
                if src[hit + 1:hit + 2] == b"&":
                    fd2 = fd1
                return ((hit, fd1, fd2)
                        if fd1 == "pipe" or fd2 == "pipe"
                        else (-1, fd1, fd2))
            if i != j:
                return -1, fd1, fd2
            continue
        # `|`/`&&`/`||` before the containing closer are INNER
        # separators (an inner pipeline or conditional inside the
        # group), not the group's own pipe — keep scanning
        # (`(cat x >&2; (true) | cat) |&` — Devin on #133/#17,
        # round-81 — verified live). Outside a group they lead nowhere:
        # no unquoted `)`/`}` follows, so the loop still ends at -1.
        i += 1
    return -1, "err", "err"


def _pipe_to_exec(src: bytes, pos: int, od_tails=frozenset()) -> bool:
    """True when an unquoted `|` (or `|&`) at `pos` starts a pipeline
    whose contents reach a command that executes stdin.

    The walk continues past forwarding/filter heads — `cat x | tee
    /dev/stderr | sh` runs the script through two hops (Devin Review on
    #123). Provenance replaces the old sink/redirect checks: a stage
    that REPLACES the stream (file operand, fd rebind, diverted
    stdout) ends it (`cat x | head /etc/hosts | sh` feeds sh hosts
    bytes, not x — round-16 review); a stage that EXECUTES the stream
    ends it as a dep; anything else forwards it."""
    prov = "up"          # prov feeding the next `|` stage
    # The stage ENDING at pos supplies the stream — a scripts/ operand
    # there makes its word count knowable (Codex on #1957, round-29).
    flow_src: bytes | None = None
    if pos:
        s0 = _command_start(src, pos - 1)
        tgt0: dict = {}
        _k0, _a0, _f0, _h0 = _seg_head_args(src[s0:pos], tgt0)
        flow_src = next(
            (_operand_text(a2) for a2 in _a0 if b"scripts/" in a2),
            None)
        # A `< f` stdin rebind is another input the stage reads —
        # `split --filter=sh - <scripts/x.sh` execs the script through
        # the filter just like a named operand (Devin on #1959/#12,
        # round-47 review — verified live).
        stdin_src = tgt0.get(0)
        if (_k0 in (b"cat", b"split", b"csplit")
                and (flow_src is not None
                     or (stdin_src is not None
                         and b"scripts/" in stdin_src))):
            # Whether the file's bytes enter the stream is the stage's
            # OWN provenance question — `split -n K/N x` emits one
            # chunk to stdout, bare `split x` writes chunk files and
            # leaves stdout empty, `split --filter=sh x` already
            # executes them (CodeRabbit on #130, round-46 review —
            # verified live), and `cat -n`/`--number` rewrites every
            # line (the numbered text can't run — `cat --number
            # scripts/x.sh | sh` runs `1`, never the script — Devin on
            # #130, round-60 review — verified live). Other heads keep
            # the blanket prov: exec and capture heads have dep paths
            # outside stream prov (`bash -c "echo $0" "$(cat x)"`),
            # and the reader heads forward their operand
            # unconditionally.
            r0 = _seg_prov(src[s0:pos], "up", None, _line_ifs(src, s0))
            if r0 is None:
                return True    # the stage itself executed the file
            prov = r0
            if prov == "own":
                flow_src = None
        gprov = _group_fd1_prov(src, pos)
        if gprov is not None:
            # The feeding stage is a multi-sibling compound — its fd1
            # is shared, so aggregate every sibling: a `>`/`&>` on one
            # diverts only that command, and under `|&` a sibling's
            # `>&2` still lands on the merged stream (Devin on
            # #132/#1428/#1961/#16, round-76/77 — verified live).
            prov, flow_src, _gop, _gfd2 = gprov
            if prov == "own" and flow_src is not None:
                # A sibling EMITS text naming a script (`echo bash
                # x`) — dep-carrying exactly like the non-group
                # `echo bash x | sh` stream; the exec stage + the
                # emitted-word gate decide bare-vs-invocation
                # downstream (Devin on #1431/#1963/#17, round-78 —
                # verified live).
                prov = "up"
        elif _stdout_redirected(src[s0:pos].lstrip(b" \t({")):
            # A `>`/`&>` on the feeding segment diverts its fd1
            # whatever the head — `xargs cat x >/dev/null | sh` and
            # `xargs split -n 1/1 x >/dev/null | sh` feed sh an empty
            # pipe (the per-head prov call above only runs for
            # cat/split/csplit, so wrapper heads like xargs/flock/
            # sudo skipped this check — Devin on #132, round-71
            # review — verified live). Leading `(`/`{` openers still
            # open at pos are stripped first — `(cat x > f; y) | sh`
            # redirects cat's fd1 at group depth, which the depth-0
            # scan inside _stdout_redirected would otherwise miss
            # (Devin on #16, round-72 review — verified live).
            prov = "own"
            flow_src = None
    out = None           # aggregate fd1 inside an open compound
    # The feeding segment may END mid-compound — `(cat x; true) | sh`
    # calls the walk from the `;` inside the `(`, and a `;`/`&` there
    # is a sibling split, not a statement end. Seed depth with the
    # compounds still open at pos or those siblings look terminal
    # (Devin on #16, round-72 review — verified live).
    depth = _open_depth(src, pos, od_tails)
    drained = False      # a prior `;`-sibling read the shared stdin to EOF
    pipe_lead = True     # the boundary before the next seg was `|`
    j = pos
    last_seg = None
    emit_b = _emit_feed(src, pos, src[pos + 1:pos + 2] == b"&")
    # Per-depth shared stdin for compound siblings: every `;`/`&`/
    # newline sibling re-reads the SAME upstream stream (mutated only
    # by drains — `;`/newline drain → EOF; bare `&` races unprovably).
    # sib0 keeps the PRISTINE entry stdin for _emit_feed at `)` — it
    # re-models per-sibling drains itself (Devin on #133, round-90).
    sib_in: dict = {}
    sib0: dict = {}
    chain_head = None   # first seg of the current sibling chain
    while j < len(src):
        if (src[j:j + 1] != b"|" or src[j + 1:j + 2] == b"|"
                or src[j - 1:j] in b">|"):
            # A boundary rather than a `|` stage: `)`/`}` closes a
            # subshell/brace group (keep walking — its fd1 still
            # pipes onward); a `;`/`&`/newline inside an open
            # compound starts a sibling segment sharing the
            # compound's stdin and fd1; anything else ends the
            # pipeline statement (`cat x | tee log; sh` feeds sh
            # nothing — Devin on #1380/#1957, round-16 review).
            c = src[j:j + 1]
            if depth > 0 and c in (b";", b"\n", b"&"):
                # The next sibling restarts on the shared stdin — a
                # drained chain-head leaves EOF for `;`/newline/`&&`,
                # and a bare `&` races (unprovable). Only the chain's
                # FIRST command reads the shared stdin — later `|`
                # stages read the upstream fd1 (`( cat x | cat; sh )`
                # — `cat x` drains nothing — Devin on #133, round-90).
                if chain_head is not None and _seg_drains(chain_head):
                    sib_in[depth] = (None
                                     if c == b"&"
                                     and src[j + 1:j + 2] != b"&"
                                     else b"")
                emit_b = sib_in.get(depth)
            elif (depth > 0 and c == b"|"
                  and (src[j + 1:j + 2] == b"|"
                       or src[j - 1:j] == b"|")):
                # A `||` inside a compound is a `;`-like sibling
                # boundary — the conditional branch still re-reads
                # shared stdin (`true && cat x`/`false || cat x` —
                # Devin on #1431, round-91 — verified live).
                if chain_head is not None and _seg_drains(chain_head):
                    sib_in[depth] = b""
                emit_b = sib_in.get(depth)
            elif c not in (b")", b"}"):
                emit_b = None
            last_seg = None
            chain_head = None
            if depth == 0 and c not in (b")", b"}"):
                return False
            # The just-finished chain's output joins the compound's
            # fd1 — the dep bytes reach the pipe if ANY segment
            # emitted them.
            if out is None:
                out = "up" if prov in ("up", "script") else "own"
            elif prov in ("up", "script"):
                out = "up"
            if c in (b")", b"}"):
                _od = depth
                depth = max(0, depth - 1)
                sib_in.pop(_od, None)
                if depth == 0:
                    k2 = j + 1
                    _subs2 = {a2: b2 for a2, b2 in
                              _substitution_spans(src)}
                    while True:
                        while (k2 < len(src)
                               and src[k2:k2 + 1] in b" \t"):
                            k2 += 1
                        if k2 >= len(src):
                            break
                        rj2 = _closer_redir(src, k2, _subs2)
                        if rj2 is None:
                            break
                        k2 = rj2[0]
                    if src[k2:k2 + 1] == b"|":
                        # The group's prov is the fd1+fd2 aggregate,
                        # not the last stage's fd1 channel — fd2 joins
                        # under `) |&` or a post-closer `2>&1` before
                        # `|` (`cat x | cat >&2` hands x to the pipe —
                        # Devin on #17, round-82; `(cat x >&2; true)
                        # 2>&1 |` — Devin on #133, round-83 — both
                        # verified live). gfdp replays the post-closer
                        # bindings itself and returns None when
                        # neither group fd reaches the pipe.
                        g2 = _group_fd1_prov(src, k2)
                        if g2 is not None:
                            out = g2[0]
                            if g2[1] is not None:
                                flow_src = g2[1]
                            emit_b = _emit_feed(
                                src, k2, src[k2 + 1:k2 + 2] == b"&",
                                sib0.pop(_od, emit_b))
            # Inside the compound a sibling re-reads its stdin — but
            # only what earlier siblings LEFT: a full-read head (`cat`,
            # `wc`) empties it to EOF (Devin on #9, round-17 review).
            # Once it closes, the next `|` reads the aggregated fd1.
            prov = (out if depth == 0
                    else "own" if drained else "up")
            if prov == "own" and out != "up":
                # The drained sibling's 'own' prov is per-seg — the
                # aggregate fd1 still carries earlier siblings'
                # bytes (`cat x | ( cat; true ) | sh` — Devin on
                # #133, round-87 — verified live), so only drop the
                # source when the aggregate is 'own' too.
                flow_src = None
            pipe_lead = False
            j += 1
        else:
            lead_amp = src[j + 1:j + 2] == b"&"
            j += 1
            if src[j:j + 1] == b"&":
                j += 1
            if last_seg is not None:
                emit_b = _emit_stage_bytes(last_seg, emit_b, lead_amp)
            pipe_lead = True
        while j < len(src) and src[j] in b" \t":
            j += 1
        if j >= len(src):
            break
        win = _cmd_window(src, j)
        seg = src[j:j + len(win)]
        # Backtick bodies are one word's substitution text — mask them
        # or their `|`/`;` splits a `X=`cmd`` assign stage into fake
        # pipeline stages (Devin on #133, round-90 — verified live).
        ws = _shell_words(_mask_backticks(_mask_parens(seg)))
        first = (_word_text(seg[ws[0][0]:ws[0][1]])
                 if ws else None)
        pin = prov
        psrc = flow_src
        if _assign_words_inert(ws, seg):
            # A stage of only inert `NAME=value` words has no
            # command — it reads nothing and emits nothing, so the
            # stream dies there (`cat x | X=1` — round-85 — verified
            # live).
            r = "own"
        elif _all_assign_words(ws, seg):
            # All-assign stage carrying substitutions — `$(…)` bodies
            # inherit the stream: an exec head runs it right here, a
            # drain captures it (round-86).
            r = _assign_rhs_prov(seg, prov, flow_src)
        else:
            r = _seg_prov(seg, prov, flow_src, _line_ifs(src, j))
        if _stage_numbers_stream(seg):
            # `cat -n`/`nl`/`pr -n` prefix `N\t` — kills only each
            # line's FIRST command; a `;`/`&`/`|` tail still runs, so
            # sink only when the stream provably has no separator
            # commands (Devin on #1963/#1431/#17, round-86 — verified
            # live). Provable separator EMIT in an 'own' stream
            # survives the prefix the same way — emit decides, not
            # prov.
            _tg9: dict = {}
            _k9, _a9, _f9, _h9 = _seg_head_args(seg, _tg9)
            _ops9 = _reader_operands(_k9, _a9)
            _nf = (_ops9 is not None and _numbered_flows(
                _ops9, flow_src, _tg9.get(0), emit=emit_b))
            if r in ("script", "up", "thru") and not _nf:
                r = "own"
            elif (r == "own" and _nf and emit_b is not None
                  and _numbered_execs(emit_b)
                  and not _stdout_redirected(seg)):
                # Promote only on PROVABLE separator emit reaching the
                # stage's fd1 — an unprovable or diverted stream can't
                # justify revival (`cat x | cat -n >/dev/null` emits
                # nothing — CodeRabbit on #133, round-87 — verified
                # live).
                r = "up"
        if (r == "own" and emit_b is not None
                and _emit_script_execs(emit_b)
                and _stdin_exec_head(seg, psrc) == "exec"):
            # Provable emitted bytes naming a bundled script reach an
            # exec head's stdin even when the stream's PROV is 'own' —
            # `(echo 'sh x' >&2 |& cat -n) |& sh` merges the inner |&'s
            # fd2 bytes into the pipe (Devin on #133, round-87 —
            # verified live).
            return True
        if r is None:
            if emit_b is not None and not _emit_script_execs(emit_b):
                # An exec stage consumed the stream, but the provable
                # emitted bytes cannot run (`echo 'sh x' | (cat -n;
                # true) | sh` — every line's first command is eaten by
                # the `N\t` prefix — Devin on #133, round-87 —
                # verified live). PROVABLE deadness is unconditional:
                # emit already accounts for the operands — a scripts/
                # file's bytes never reach the stage when emit is
                # empty or non-exec (`echo 'sh x' | (cat >/dev/null;
                # cat) | sh` — Devin on #133, round-90 — verified
                # live).
                return False
            return True   # an exec stage consumed the dep stream
        if r == "script":
            _k, _a, _f, _h = _seg_head_args(seg)
            flow_src = next(
                (_operand_text(a2) for a2 in _a
                 if b"scripts/" in a2), flow_src)
        elif r == "own":
            # An 'own' sibling inside an open compound does not erase
            # the stream — the group's fd1 is shared, so `cat x |
            # ( cat; true ) | sh` still feeds sh the script (Devin on
            # #133, round-87 — verified live).
            if depth == 0:
                flow_src = None
        last_seg = seg
        prov = r
        gd = _group_depth(seg)
        if not pipe_lead or gd > 0:
            # First seg of a sibling chain — its head is the only one
            # reading the compound's shared stdin (round-90).
            chain_head = seg
        if (not pipe_lead or first in _SEG_COND_OPENERS
                or gd > 0) and _seg_drains(seg):
            # This segment's first command read the compound's shared
            # stdin — later `;` siblings only get what's left.
            drained = True
        if first in _SEG_COND_OPENERS and first != b"elif":
            # `elif` re-opens a branch of the enclosing `if`, not a new
            # compound — counting it leaves a phantom level after `fi`
            # (Devin on #1428/#1961, round-73 review — verified live).
            depth += 1
            sib_in[depth] = sib0[depth] = emit_b
        elif first in _SEG_CLOSERS:
            sib_in.pop(depth, None)
            sib0.pop(depth, None)
            depth = max(0, depth - 1)
            if depth == 0 and out is not None:
                prov = out  # the compound's fd1 is its segments' sum
            if depth == 0 and _stdout_redirected(seg):
                # `done >/dev/null`/`fi >f`/`} >f` divert the whole
                # compound's fd1 — nothing reaches the next pipe
                # (Devin on #16, round-72 review — verified live).
                prov = "own"
                flow_src = None
        else:
            depth += gd
            if gd > 0:
                # The opened compound's siblings share this segment's
                # stdin — capture it pristine AND mutable (drains).
                sib_in[depth] = sib0[depth] = emit_b
            if gd < 0 and depth <= 0:
                # The group just closed — its fd1 emit is _emit_feed's
                # at the `|` after the close, fed the compound's
                # PRISTINE entry stdin (sib0, not the drained sib_in).
                # last_seg clears so the next `|` doesn't re-apply the
                # LAST sibling's transform to the aggregate (`(cat;
                # true) | sh` — `true` emits b'', but `cat` already
                # pushed the stream — Devin on #133, round-90 —
                # verified live).
                _cl = max(seg.rfind(b")"), seg.rfind(b"}"))
                if _cl >= 0:
                    # _emit_feed wants the `|` after the close — skip
                    # blanks and post-closer redirects like the `)`
                    # boundary path does.
                    _k3 = j + _cl + 1
                    _subs3 = {a2: b2 for a2, b2 in
                              _substitution_spans(src)}
                    while True:
                        while (_k3 < len(src)
                               and src[_k3:_k3 + 1] in b" \t"):
                            _k3 += 1
                        if _k3 >= len(src):
                            break
                        rj3 = _closer_redir(src, _k3, _subs3)
                        if rj3 is None:
                            break
                        _k3 = rj3[0]
                    if src[_k3:_k3 + 1] == b"|":
                        emit_b = _emit_feed(
                            src, _k3, src[_k3 + 1:_k3 + 2] == b"&",
                            sib0.pop(depth - gd, emit_b))
                        sib_in.pop(depth - gd, None)
                        last_seg = None
            if gd < 0 and depth <= 0 and out is not None:
                # A `)`/`}` shared this segment's window — the group's
                # fd1 is its `;` siblings' aggregate, not the last
                # segment's provenance (`( cat; true )` still emits
                # the pipe — Devin on #1957, round-17 review).
                if prov in ("up", "script"):
                    out = "up"
                prov = out
                if _tail_close_redirect(seg):
                    # A `>` AFTER the close binds the whole group —
                    # `(cat x; cat x) > /dev/null | sh` feeds sh an
                    # empty pipe (round-72 review — verified live).
                    prov = "own"
                    flow_src = None
            depth = max(0, depth)
        if prov not in ("up", "script", "thru") and depth == 0:
            # A stage that killed only fd1 still forwards its fd2
            # bytes when the group's fd2 reaches the pipe — under
            # `|&` or a post-closer `2>&1` (`cat x | cat >&2` sends x
            # to the pipe — Devin on #17, round-82; `(cat x >&2;
            # true) 2>&1 |` — Devin on #133, round-83 — verified
            # live).
            k2 = j + len(win)
            _subs3 = {a3: b3 for a3, b3 in _substitution_spans(src)}
            while True:
                while (k2 < len(src)
                       and src[k2:k2 + 1] in b" \t"):
                    k2 += 1
                if k2 >= len(src):
                    break
                rj3 = _closer_redir(src, k2, _subs3)
                if rj3 is None:
                    break
                k2 = rj3[0]
            if src[k2:k2 + 1] == b"|":
                g2 = _group_fd1_prov(src, k2)
                if g2 is not None and g2[0] != "own":
                    prov = g2[0]
                    if g2[1] is not None:
                        flow_src = g2[1]
                elif (g2 is not None and g2[3]
                        and (_seg_head_args(seg, {})[2] or {}).get(1)
                            == _FD_ERR):
                    # The stage's fd1→fd2 lands on the group's merged
                    # stderr — the stream continues there instead of
                    # ending (`(echo bash x | cat >&2) |& sh` forwards
                    # the emitted text to sh — Devin on #1963,
                    # round-84 — verified live). Re-evaluate it as a
                    # forwarder on the chain it read. A head-less or
                    # describe-only stage yields no fd map — it emits
                    # nothing either way (CodeRabbit on #133, r-85).
                    r2 = _fwd_stage_prov(
                        re.sub(rb"[0-9]*>&2\b", b"", seg),
                        pin, psrc, _line_ifs(src, j))
                    if r2 is None:
                        # An exec stage running SCRIPT/emitted input
                        # is the dep — on 'own' input it executes a
                        # replacement stream (`wc -l`'s count — Devin
                        # on #17/#1963, round-85 — verified live).
                        if pin != "own":
                            return True
                        prov = "own"
                        flow_src = None
                    else:
                        prov = r2
                        if r2 == "script":
                            _k4, _a4, _f4, _h4 = _seg_head_args(seg, {})
                            flow_src = next(
                                (_operand_text(a5)
                                 for a5 in _a4 if b"scripts/" in a5),
                                flow_src)
                        elif r2 == "own":
                            flow_src = None
            if prov not in ("up", "script", "thru"):
                return False  # the stage replaced or diverted the stream
        j += len(win)
    return False


_SEG_CLOSERS = frozenset({b"fi", b"done", b"esac", b"})"})


# Heredoc-bearing heads whose PROGRAM comes from argv rather than
# stdin, beyond `_EXEC_OPERAND_FLAGS`: stream filters take their
# program via `-e`/`--expression`/`-f` (`sed 'x' <<E` filters; the
# body is data), and every listed head ALSO stops reading code from
# stdin once a positional script operand appears (`sh s.sh <<E`
# reads the FILE — the heredoc is the script's stdin).
_HDOC_ARGV_PROG_FLAGS = {
    b"sed": frozenset({b"-e", b"--expression", b"-f", b"--file"}),
    b"gsed": frozenset({b"-e", b"--expression", b"-f", b"--file"}),
    b"awk": frozenset({b"-e", b"--source", b"-f", b"--file"}),
    b"gawk": frozenset({b"-e", b"--source", b"-f", b"--file"}),
    b"mawk": frozenset({b"-e", b"--source", b"-f", b"--file"}),
    b"nawk": frozenset({b"-e", b"--source", b"-f", b"--file"}),
}


def _hdoc_prog_from_argv(seg: bytes, hkey: bytes) -> bool:
    """True when a heredoc-bearing head takes its program from argv —
    an `-c`/`-e`/`--eval`-style flag (the head's `_EXEC_OPERAND_FLAGS`
    or `_HDOC_ARGV_PROG_FLAGS` entry) or a positional operand — so the
    heredoc body on stdin is never read as code. `sh -c : <<E` execs
    `:` and the body is inert (Devin on #132, round-75 review —
    verified live); `sh <<E`/`perl <<E` return False — the body IS
    the program."""
    pflags = _EXEC_OPERAND_FLAGS.get(hkey)
    if pflags is None:
        pflags = _HDOC_ARGV_PROG_FLAGS.get(hkey, frozenset())
    vopts = _EXEC_VALUE_OPTS.get(hkey, frozenset())
    ws = _shell_words(_mask_parens(seg))
    k = 1
    saw_dd = False
    s_mode = False          # sh-family `-s` — positionals stay argv
    while k < len(ws):
        raw = seg[ws[k][0]:ws[k][1]]
        at, pend = _word_redirects(raw, _fresh_fds())
        if not at:
            # A redirect is never a program operand: `<<E`/`>f`
            # skip one word, a bare `>`/`2>` pair skips the target
            # word too.
            k += 2 if pend is not None else 1
            continue
        t = _word_text(raw)
        if t == b"--":
            saw_dd = True
            k += 1
            continue
        if not saw_dd and t.startswith(b"-") and t != b"-":
            if t in pflags:
                return True
            if t in vopts:
                k += 2          # the next word is the option's value
                continue
            if hkey in _SH_STDIN_HEADS and t == b"-s":
                s_mode = True   # program stays stdin — `sh -s x <<E`
                                # runs the body with x as $0
            k += 1
            continue
        if s_mode:
            k += 1              # `-s` argv, not the program file
            continue
        return True             # a positional — the program operand
    return False


def _open_depth(src: bytes, pos: int, od_tails=frozenset()) -> int:
    """Unclosed compound/group depth at `pos` — `( cat; ` leaves a `(`
    open that _pipe_to_exec's forward depth counter never saw. Mirrors
    the walk's accounting: cond openers and `(`/`{` open, `)`/`}` and
    fi/done/esac close.

    Two scan-time subtleties (Devin + CodeRabbit on #16/#1428/#1961,
    round-73 review — verified live):
    - `elif` belongs to its enclosing `if` — it does NOT open a new
      level, so after `fi` closes the `if` an `elif` must not leave a
      phantom depth behind.
    - A `#` that opens a comment ends the command window but the
      comment TEXT still needs skipping — `(` in `# (` is data.
      Heredoc body lines are the same: `cat <<E` queues lines that
      carry no syntax weight. The body ends at a line equal to the
      delimiter (`<<-`/`<<~` allow leading tabs), after which the
      NEXT queued heredoc's body begins (same ordering as
      _heredoc_spans)."""
    d = 0
    j = 0
    # queued [delim, strip_tabs, body_start, exec, saved_d] — saved_d
    # is the depth the scan had when the operator was queued, restored
    # when the entry pops so exec-body syntax can't leak past the
    # delimiter (`sh <<E\n(\nE\ncat x | wc` leaves no phantom `(` —
    # Devin on #1961/#16, round-75 review — verified live).
    hd: list = []
    while j < pos:
        if hd and j >= hd[0][2]:
            # Inside a pending heredoc body: a literal body is inert
            # text unless it IS the delimiter line. An _HD_EXEC body
            # is program text (`sh <<E` runs it) — fall through so
            # its grouping depth counts, matching the same construct
            # at top level (Devin on #16, round-74 review).
            eol = src.find(b"\n", j)
            ln = src[j:eol] if eol >= 0 else src[j:pos]
            chk = ln.lstrip(b"\t") if hd[0][1] else ln
            if chk == hd[0][0] or not hd[0][3]:
                if chk == hd[0][0]:
                    d = hd.pop(0)[4]
                    if hd and eol >= 0:
                        hd[0][2] = eol + 1
                j = eol + 1 if eol >= 0 else pos
                continue
        win = _cmd_window(src, j)
        if not win:
            if src[j:j + 1] == b"#":
                # Comment opener — skip the comment tail outright so
                # its text never reads as syntax (`# (` opens no
                # group). A `#` mid-word is literal and never lands
                # here — it is inside the word's own window.
                eol = src.find(b"\n", j)
                j = eol + 1 if eol >= 0 else pos
                continue
            j += 1
            continue
        seg = src[j:j + len(win)]
        ws = _shell_words(_mask_parens(seg))
        first = (_word_text(seg[ws[0][0]:ws[0][1]]) if ws else None)
        if first in _SEG_COND_OPENERS:
            # `elif`/`else` chain branches of the compound that opened
            # earlier — only the leading `if`/`while`/… adds a level.
            if first != b"elif":
                d += 1
        elif first in _SEG_CLOSERS:
            d = max(0, d - 1)
        else:
            d = max(0, d + _group_depth(seg))
        for delim, strip, _q, _p in _heredoc_ops(seg):
            eol = src.find(b"\n", j + len(win))
            if eol >= 0:
                hkey = (_command_key(seg[ws[0][0]:ws[0][1]])
                        if ws else b"")
                tail = j + len(win)
                # `od_tails` breaks the _open_depth ↔ _pipe_to_exec
                # cycle: a tail already being classified is treated
                # as literal here, matching _heredoc_spans' bias.
                hd.append([delim, strip, eol + 1,
                           not (hkey in _NONEXEC_HEADS
                                and (tail in od_tails
                                     or not _pipe_to_exec(
                                         src, tail,
                                         od_tails | {tail})))
                           and not _hdoc_prog_from_argv(seg, hkey),
                           d])
        j += len(win)
    return d


def _tail_close_redirect(seg: bytes) -> bool:
    """True when an fd1-divert redirect appears after the LAST unquoted
    `)`/`}` in `seg` — `cat x) >/dev/null` binds the whole closed group,
    not the last sibling."""
    subs = {a: b for a, b in _substitution_spans(seg)}
    in_s = in_d = esc = False
    last = -1
    i = 0
    while i < len(seg):
        if i in subs and not in_s:
            i = subs[i]
            continue
        c = seg[i]
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            esc = True
        elif in_s:
            if c == 0x27:
                in_s = False
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = not in_d
        elif in_d:
            pass
        elif c in (0x29, 0x7D):
            last = i
        i += 1
    return last >= 0 and _stdout_redirected(seg[last + 1:])


def _group_depth(seg: bytes) -> int:
    """Net `(`/`{` opens minus `)`/`}` closes in the raw command text
    — `( cat )` nets 0, `{ cat` nets +1. Quotes, escapes and `$(...)`
    bodies are skipped so a literal or substituted paren never counts."""
    subs = {a: b for a, b in _substitution_spans(seg)}
    in_s = in_d = esc = False
    d = 0
    i = 0
    while i < len(seg):
        if i in subs and not in_s:
            i = subs[i]
            continue
        c = seg[i]
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            esc = True
        elif in_s:
            if c == 0x27:
                in_s = False
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = not in_d
        elif in_d:
            pass           # a `` ` `` body's parens are opaque text
        elif c in (0x28, 0x7B) or c in (0x29, 0x7D):
            # `(`/`)` are operators anywhere; `{`/`}` are grouping
            # words only as a WHOLE word — `foo{` prints literally
            # and `a{1,2}` is brace expansion (Devin on #132,
            # round-74 review — verified live).
            if c in (0x28, 0x29) or _brace_word(seg, i):
                d += 1 if c in (0x28, 0x7B) else -1
        i += 1
    return d


_GROUP_BOUND = b" \t\n;&|()<>"


def _brace_word(seg: bytes, i: int) -> bool:
    """`{`/`}` at i groups only as a whole word — bounded by a word
    boundary on both sides. `{ cat; }` counts; `{cat`/`a{`/`{a,b}`
    are literal or brace expansion."""
    if i > 0 and seg[i - 1] not in _GROUP_BOUND:
        return False
    return i + 1 >= len(seg) or seg[i + 1] in _GROUP_BOUND


_HEREDOC_DELIM = re.compile(rb"['\"]?([A-Za-z0-9_.-]+)['\"]?")


def _heredoc_ops(line: bytes) -> list[tuple[bytes, bool, bool, int]]:
    """`<<` openers in one line — (delim, strip_tabs, quoted_delim, pos).
    Quote-aware: `<<` inside quotes or comments is text, not an operator.
    `<<<` (here-string) carries its input on the same line — skipped."""
    ops: list[tuple[bytes, bool, bool, int]] = []
    in_s = in_d = False
    i = 0
    n = len(line)
    while i < n:
        c = line[i]
        if in_s:
            if c == 0x27:
                in_s = False
        elif in_d:
            if c == 0x5C:
                i += 1
            elif c == 0x22:
                in_d = False
        elif c == 0x5C:
            i += 1
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = True
        elif c == 0x23 and (i == 0 or line[i - 1] in b" \t"):
            break
        elif c == 0x3C and line[i + 1:i + 2] == b"<" \
                and line[i + 2:i + 3] != b"<":
            j = i + 2
            strip = False
            if line[j:j + 1] in (b"-", b"~"):
                strip = True
                j += 1
            while line[j:j + 1] in (b" ", b"\t"):
                j += 1
            m = _HEREDOC_DELIM.match(line, j)
            if m:
                ops.append((m.group(1), strip,
                            line[j:j + 1] in (b"'", b'"'), i))
                i = m.end()
                continue
        i += 1
    return ops


_HD_LITERAL = 0  # body is inert data end to end
_HD_EXEC = 1     # head (or a pipe consumer) executes the body
_HD_EXPAND = 2   # inert head, but unquoted body — $( ) / ` ` still expand


def _heredoc_spans(src: bytes) -> list[tuple[int, int, int]]:
    """(start, end, mode) spans of heredoc bodies in `src`.

    A `<<[-~]DELIM` opener queues body lines — stdin to its command — until
    a line equal to DELIM (`<<-`/`<<~` allow leading tabs). The body is
    inert data (_HD_LITERAL) only when the owning command's head cannot
    execute (`cat`, `echo`, …), its output is not piped into an
    interpreter, AND the body cannot expand a substitution — a QUOTED
    delimiter disables expansion entirely; an unquoted body with no
    `$(` or backtick is inert too, otherwise it is _HD_EXPAND (only the
    substitution regions inside it execute). `sh <<E` and `cat <<E | sh`
    both run the body (_HD_EXEC). An unterminated heredoc opens no span —
    its tail keeps normal (fail-closed) treatment."""
    spans: list[tuple[int, int, int]] = []
    lines = src.split(b"\n")
    offs: list[int] = []
    o = 0
    for ln in lines:
        offs.append(o)
        o += len(ln) + 1
    pending: list[list] = []  # [delim, strip_tabs, quoted, lit, start_off]
    i = 0
    while i < len(lines):
        ln = lines[i]
        if pending:
            delim, strip, quoted, lit, start_off = pending[0]
            chk = ln.lstrip(b"\t") if strip else ln
            if chk == delim:
                body = src[start_off:offs[i]]
                mode = (_HD_EXEC if not lit
                        else _HD_LITERAL if quoted or (
                            b"$(" not in body and b"`" not in body)
                        else _HD_EXPAND)
                spans.append((start_off, offs[i], mode))
                pending.pop(0)
                if pending:
                    # The next queued heredoc's body starts on the line
                    # AFTER this delimiter — `cat <<A; sh <<B` would
                    # otherwise attribute A's body to B's command too
                    # (Devin on #1370).
                    pending[0][4] = offs[i] + len(ln) + 1
            i += 1
            continue
        for delim, strip, quoted, op_pos in _heredoc_ops(ln):
            cs = _command_start(src, offs[i] + op_pos)
            win = _cmd_window(src, cs)
            w = _shell_words(_mask_parens(win))
            head = _command_key(win[w[0][0]:w[0][1]]) if w else b""
            lit = (head in _NONEXEC_HEADS
                   and not _pipe_to_exec(src, cs + len(win)))
            pending.append(
                [delim, strip, quoted, lit, offs[i] + len(ln) + 1])
        i += 1
    return spans


_FD_OUT, _FD_ERR, _FD_IN = "out", "err", "in"
_FD_FILE, _FD_CLOSED, _FD_UNKNOWN = "file", "closed", "unknown"


def _fresh_fds() -> dict:
    """Default fd map for one command segment: 0→in, 1→out, 2→err."""
    return {0: _FD_IN, 1: _FD_OUT, 2: _FD_ERR}


def _fd_diverted(fds: dict) -> bool:
    """True when fd 1 provably does NOT reach the downstream pipe."""
    return fds.get(1, _FD_UNKNOWN) != _FD_OUT


def _fd_key(digits: bytes, default):
    """Canonical fd key for a digit span — `int` for sane spans, the
    zero-stripped BYTES for absurd ones, so `0001` ≡ `1` while a
    >4300-digit prefix never reaches `int()` (Codex P2 on #125)."""
    if not digits:
        return default
    norm = digits.lstrip(b"0") or b"0"
    return norm if len(norm) > 9 else int(norm)


def _redirect_apply(fds: dict, src: bytes, i: int) -> int:
    """Apply the redirect operator at `i` to `fds`; return the index
    AFTER it. `i` points at an unquoted `>` byte, or at `&` of `&>`/`&>>`.

    Bash applies redirects left-to-right into the command's own fd
    table — `3>&1 1>&3` leaves stdout on the original pipe (Codex on
    #1955), so an fd-duplication `N>&M` records the target fd's CURRENT
    alias rather than a diversion. `>&word` with a non-numeric word is a
    FILENAME redirect (`>&1foo` writes file `1foo` — Codex on #125);
    `N>&-` closes the fd; everything else targets a file. Digit spans
    stay BYTES-sized — `int()` on a >4300-digit fd prefix raises
    ValueError (Codex P2 on #125)."""
    n = len(src)
    if src[i:i + 1] == b"&":  # `&>`/`&>>` — all output fds to target
        i += 1
        while i < n and src[i] == 0x3E:
            i += 1
        # The target may be an fd-backed device path — `&>/dev/stdout`
        # keeps fd1 (and fd2, aliased to it) on the pipe (Devin on
        # #127, round-10 review).
        t, _, _ = _fd_target_word(src, i)
        tgt = _fd_alias_target(t)
        v = _FD_FILE if tgt is None else fds.get(tgt, _FD_UNKNOWN)
        fds[1] = v
        fds[2] = v
        return i
    # `>` — walk to the FIRST `>` of a `>>`-style run: the fd digits
    # live before it (`2>>err` is fd2, CodeRabbit on #1955).
    j = i
    while j > 0 and src[j - 1] == 0x3E:
        j -= 1
    if j > 0 and src[j - 1] == 0x3C:  # `n<>` — read-write on fd n
        op_start, default = j - 1, 0
    else:
        op_start, default = j, 1
    k = op_start
    while k > 0 and src[k - 1:k].isdigit():
        k -= 1
    digits = src[k:op_start]
    # An fd prefix is only the digit run of a STANDALONE word — in
    # `tee log2>/dev/null` the `2` is glued to `log`, so the redirect
    # is fd1 onto the file and `log2` stays argument text (Devin on
    # #1380, round-12 review).
    if digits and k > 0 and src[k - 1:k] not in b" \t\n;&|()<>":
        digits = b""
        k = op_start
    fd = _fd_key(digits, default)
    i = j + 1
    while i < n and src[i] == 0x3E:  # consume the `>` run
        i += 1
    if src[i:i + 1] == b"|":
        # `>|` — the noclobber-bypass form; the `|` is part of the
        # operator, not a pipe (CodeRabbit on #1955/#9). The target
        # can still be an fd alias (`>| /dev/stdout`, Devin on #9,
        # round-10 review).
        fds[fd] = _fd_file_target(fds, src, i + 1)
        return i + 1
    if src[i:i + 1] != b"&":
        fds[fd] = _fd_file_target(fds, src, i)
        return i
    i += 1
    # Whitespace after `>&` still yields a dup/close target — `cmd >& 1`
    # binds fd1 to the CURRENT 1 alias exactly like `>&1`; only a `-`
    # alone (followed by a delimiter) closes (Devin on #9, round-11).
    m = i
    while m < n and src[m:m + 1] in b" \t":
        m += 1
    if (src[m:m + 1] == b"-"
            and (m + 1 == n or src[m + 1:m + 2] in b" \t\n;&|<>()")):
        fds[fd] = _FD_CLOSED
        return m + 1
    d = m
    while m < n and src[m:m + 1].isdigit():
        m += 1
    if m > d and (m == n or src[m:m + 1] in b" \t\n;&|<>()"):
        # `N>&M` — an fd-DUP: N takes M's current alias (`>&1` is a
        # self-dup no-op; `1>&3` after `3>&1` stays on the pipe).
        fds[fd] = fds.get(_fd_key(src[d:m], -1), _FD_UNKNOWN)
        return m
    # `>&word`: a literal word is a filename target, not an fd dup.
    # A `$`/backtick EXPANSION resolves at runtime — possibly to an fd
    # that restores the pipe (`1>&$FD` after `3>&1`, Codex on #127,
    # round-10 review) — so bind the fd's DEFAULT, not a proven file
    # diversion (a restore still registers the dep; a real diversion
    # only over-blocks, which is the safe direction). QUOTED `$`/`tick
    # (`>&'$FD'`, `>&\\$FD`) never expands — a literal filename.
    t, _, has_exp = _fd_target_word(src, i)
    if t.isdigit():
        # The raw digit scan above skips a QUOTED numeric target
        # (`>&"1"`), which bash still reads as an fd DUP once quotes
        # are removed (Devin on #1957, round-12 review).
        fds[fd] = fds.get(_fd_key(t, -1), _FD_UNKNOWN)
        return _fd_target_word(src, i)[1]
    if has_exp:
        fds[fd] = _fresh_fds().get(fd, _FD_UNKNOWN)
        if fd == 1 and not digits:
            fds[2] = _FD_ERR
        return i
    tgt = _fd_alias_target(t)
    v = _FD_FILE if tgt is None else fds.get(tgt, _FD_UNKNOWN)
    fds[fd] = v
    if fd == 1 and not digits:
        fds[2] = v  # `>&word` without an fd prefix binds 1&2
    return i


def _redirect_apply_in(fds: dict, src: bytes, i: int) -> int:
    """Apply the input-side operator at `i` (`<`, `n<>`, `n<&M`,
    `n<&-`) to `fds`; return the index AFTER it.

    `<` rebinds a NON-stdin fd too — `tee 1<&2` writes the pipe's bytes
    to fd2 (stderr) so the next pipe stage gets nothing (Devin on #9,
    round-13 review). `n<<`/`n<<<` (heredoc/herestring) binds literal
    text to fd n; only fd0 matters for the stream and it changes
    nothing about fd1, so those just consume the operator."""
    n = len(src)
    k = i
    while k > 0 and src[k - 1:k].isdigit():
        k -= 1
    digits = src[k:i]
    # Same standalone-word rule as `>`: in `tee log2</x` the `2` is
    # glued argument text, not an fd (round-12 review on the `>` side).
    if digits and k > 0 and src[k - 1:k] not in b" \t\n;&|()<>":
        digits = b""
        k = i
    fd = _fd_key(digits, 0)
    i += 1
    if src[i:i + 1] == b"<":
        while i < n and src[i] == 0x3C:
            i += 1
        # `n<<`/`n<<<` binds fd n to the heredoc/herestring — `tee
        # 1<<<x` diverts fd1 off the pipe so the next stage gets
        # nothing (Devin on #1957, round-16 review).
        fds[fd] = _FD_FILE
        return i
    if src[i:i + 1] == b">":
        i += 1  # `n<>` — read-write bind of fd n to the word target
        fds[fd] = _fd_file_target(fds, src, i)
        return i
    if src[i:i + 1] != b"&":
        fds[fd] = _fd_file_target(fds, src, i)
        return i
    i += 1  # `n<&` — an fd-dup or close target
    m = i
    while m < n and src[m:m + 1] in b" \t":
        m += 1
    if (src[m:m + 1] == b"-"
            and (m + 1 == n or src[m + 1:m + 2] in b" \t\n;&|<>()")):
        fds[fd] = _FD_CLOSED
        return m + 1
    d = m
    while m < n and src[m:m + 1].isdigit():
        m += 1
    if m > d and (m == n or src[m:m + 1] in b" \t\n;&|<>()"):
        # `n<&M` — fd n takes M's CURRENT alias (`1<&2` points fd1 at
        # stderr; `0<&3` picks up a saved pipe).
        fds[fd] = fds.get(_fd_key(src[d:m], -1), _FD_UNKNOWN)
        return m
    # `n<&word` — mirror `_redirect_apply` for the forms bash accepts:
    # a QUOTED digit is still an fd dup (`0<&"0"`), and an expansion
    # may resolve to fd0 at runtime so the fd binds its DEFAULT
    # (`0<&$FD` keeps the pipe — CodeRabbit on #1957, round-14 review).
    # A literal non-numeric word is an AMBIGUOUS redirect — bash
    # aborts before the command runs and nothing consumes the pipe,
    # so UNKNOWN is correct (round-9 review).
    t, end, has_exp = _fd_target_word(src, i)
    if t.isdigit():
        fds[fd] = fds.get(_fd_key(t, -1), _FD_UNKNOWN)
        return end
    if has_exp:
        fds[fd] = _fresh_fds().get(fd, _FD_UNKNOWN)
        return max(end, i)
    fds[fd] = _FD_UNKNOWN
    return max(end, i)


# Redirect targets that alias an fd's CURRENT binding rather than a
# plain file — `>/dev/stdout` keeps fd1 on the pipe, `>/dev/fd/3`
# re-attaches whatever fd3 saved (the restore half of `3>&1 >/dev/null
# 1>&3`, CodeRabbit + Codex on #127/#9, round-9 review).
_FD_DEV_PATHS = {b"/dev/stdin": 0, b"/dev/stdout": 1,
                 b"/dev/stderr": 2}


def _fd_alias_target(t: bytes):
    """fd number when word `t` is an fd-backed device path —
    `/dev/stdin|stdout|stderr`, `/dev/fd/N`, `/proc/self/fd/N` — else
    None (a plain filename)."""
    if t in _FD_DEV_PATHS:
        return _FD_DEV_PATHS[t]
    for pre in (b"/dev/fd/", b"/proc/self/fd/"):
        if t.startswith(pre) and t[len(pre):].isdigit():
            return _fd_key(t[len(pre):], -1)
    return None


def _byte_in_dquotes(raw: bytes, off: int) -> bool:
    """True when byte `off` of word `raw` sits inside double quotes —
    `+$(cat)` is UNQUOTED (the expansion field-splits; only its first
    token joins the format word, Codex on #1957 round-13) while
    `+"$(cat)"` is quoted (the whole expansion joins)."""
    in_s = in_d = esc = False
    i = 0
    while i < off:
        c = raw[i]
        if esc:
            esc = False
        elif in_s:
            if c == 0x27:
                in_s = False
        elif c == 0x5C:
            esc = True
        elif in_d:
            if c == 0x22:
                in_d = False
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = True
        i += 1
    return in_d


def _has_expansion(raw: bytes) -> bool:
    """True when word `raw` holds an UNESCAPED `$`/backtick outside
    single quotes — a runtime expansion (`1>&$FD` may restore a saved
    fd). Double quotes do NOT suppress it (`>&\"$FD\"` still expands);
    `'$FD'` and `\\$FD` are literal text (Devin on #1380, round-11
    review)."""
    in_s = esc = False
    for c in raw:
        if esc:
            esc = False
            continue
        if c == 0x5C and not in_s:
            esc = True
            continue
        if c == 0x27:
            in_s = not in_s
            continue
        if not in_s and c in (0x24, 0x60):
            return True
    return False


def _fd_target_word(src: bytes, i: int) -> tuple:
    """(target, end, expands) — the filename-style redirect target at
    `i`: spaces skipped, word text to the next metachar, whole-word
    quotes stripped; `expands` marks a runtime `$`/backtick in the raw
    word (single quotes/escapes exempt — Devin on #1380, round-11)."""
    n = len(src)
    while i < n and src[i] in b" \t":
        i += 1
    j = i
    while j < n and src[j] not in b" \t\n;&|<>()":
        j += 1
    t = src[i:j]
    expands = _has_expansion(t)
    if len(t) > 1 and t[:1] in b"'\"" and t[-1:] == t[:1]:
        t = t[1:-1]  # a quoted whole-word target
    return t, j, expands


def _fd_file_target(fds: dict, src: bytes, i: int) -> str:
    """Binding a filename-style redirect target at `i` assigns — an fd
    ALIAS for fd-backed device paths, else _FD_FILE."""
    t, _, _ = _fd_target_word(src, i)
    tgt = _fd_alias_target(t)
    return _FD_FILE if tgt is None else fds.get(tgt, _FD_UNKNOWN)


def _word_unquote(raw: bytes) -> tuple:
    """(canon, quoted, expandable) — `canon` is the shell-unquoted text
    of the word (same bytes as _word_text); `quoted[i]` marks bytes
    that came from inside '…'/"…" or a backslash escape, which are
    literal — never operators or separators (Devin on #127, round-10
    review). `expandable[i]` marks canon bytes that sit in an
    EXPANSION-ACTIVE context (unquoted or inside "…") — where a `$` or
    backtick still performs an expansion; single quotes and escapes
    suppress it."""
    canon = bytearray()
    quoted: list[bool] = []
    expandable: list[bool] = []
    i = 0
    n = len(raw)
    in_s = in_d = False
    while i < n:
        c = raw[i]
        if in_s:
            if c == 0x27:
                in_s = False
            else:
                canon.append(c)
                quoted.append(True)
                expandable.append(False)
            i += 1
            continue
        if in_d:
            if c == 0x5C and i + 1 < n:
                canon.append(raw[i + 1])
                quoted.append(True)
                # `\"`/`\$` inside "…" is escaped — the byte is literal.
                expandable.append(raw[i + 1] not in b'"$`\\')
                i += 2
                continue
            if c == 0x22:
                in_d = False
            else:
                canon.append(c)
                quoted.append(True)
                expandable.append(True)
            i += 1
            continue
        if c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = True
        elif c == 0x5C and i + 1 < n:
            canon.append(raw[i + 1])
            quoted.append(True)
            expandable.append(False)
            i += 2
            continue
        else:
            canon.append(c)
            quoted.append(False)
            expandable.append(True)
        i += 1
    return bytes(canon), quoted, expandable


# Metacharacters that end a redirect's glued target word.
_RED_TGT_STOP = b"<>&|();"


def _redir_target(t: bytes, q: list, i: int) -> tuple:
    """The redirect target glued at `i`, or None when the word ends
    there (the target is then the NEXT word). `q` is the quoted mask
    from _word_unquote — a stop byte inside quotes is literal text
    (`>'a;b'` writes the file `a;b`)."""
    n = len(t)
    j = i
    while j < n and (q[j] or t[j] not in _RED_TGT_STOP):
        j += 1
    return (t[i:j], j) if j > i else (None, i)


def _word_pending_target(fds: dict, fd, mode: str, raw: bytes,
                         tgts: dict | None = None) -> None:
    """Apply a redirect whose target arrived as the NEXT word
    (`> f`, `0<& 3`, `>& $FD`). `raw` is the raw word — quoting decides
    whether a `$`/backtick expands (single-quoted/escaped bytes are
    literal filenames — Devin on #1380, round-11 review). 'file' binds
    a filename or fd-backed alias; 'dup' expects `N`/`-`/the `>&word`
    filename form; 'dup_in' (from `<&`) treats a non-numeric word as
    invalid bash — UNKNOWN, which counts as rebound (fail closed)."""
    t, _, _e = _word_unquote(raw)
    if tgts is not None and fd == 0:
        # tgts[0] is the LAST literal filename bound to stdin — keep
        # it only when this pending target is itself a literal file.
        # `<<`-family binds collected content, `<&M`/`-` dups or
        # closes the fd, and a `$`/backtick target resolves only at
        # runtime (`cat x | split --filter=sh - <"$FD"` still streams
        # the pipe when FD=/dev/stdin — Codex on #1959, round-49
        # review — verified live).
        if (mode == "file" and t[:2] != b"<("
                and _fd_alias_target(t) is None
                and not _has_expansion(raw)):
            tgts[0] = t  # a real filename bound to stdin
        elif not (mode in ("dup", "dup_in") and t.isdigit()
                  and _fd_key(t, -1) == 0):
            # A self-dup (`<& 0`) leaves fd0 — and its filename —
            # untouched; every other target retires the record.
            tgts.pop(0, None)
    if t[:2] == b"<(" and mode in ("file", "dup_in"):
        # `< <(BODY)` — the inner body inherits the outer stdin and its
        # captured stdout becomes the fd's content: `sh < <(cat)` still
        # execs the pipe (Codex on #127, round-17 review).
        body = t[2:-1] if t.endswith(b")") else t[2:]
        fds[fd] = (_FD_IN if _sub_flow(body) in ("exec", "fwd")
                   else _FD_FILE)
        return
    if mode == "hdoc":
        # `<<`/`<<<` — the pending word is the delimiter or
        # herestring content, not a filename; the fd binds to the
        # collected body.
        fds[fd] = _FD_FILE
    elif mode in ("file", "file2"):
        tgt = _fd_alias_target(t)
        v = _FD_FILE if tgt is None else fds.get(tgt, _FD_UNKNOWN)
        fds[fd] = v
        if mode == "file2":
            fds[2] = v  # `&> f` binds fds 1&2 together
    elif t == b"-":
        fds[fd] = _FD_CLOSED
    elif t.isdigit():
        # `0<& 0` / `0<& 00` — a self-dup keeps the pipe (Codex on #127).
        fds[fd] = fds.get(_fd_key(t, -1), _FD_UNKNOWN)
    elif _has_expansion(raw):
        # `>& $FD`-style dynamic dup — the expansion may restore a
        # saved fd, so bind the fd's DEFAULT: a restore still
        # registers the dep (Codex on #127, round-10 review).
        fds[fd] = _fresh_fds().get(fd, _FD_UNKNOWN)
        if fd == 1 and mode == "dup":
            fds[2] = _FD_ERR
    elif mode == "dup":
        fds[fd] = _FD_FILE
        if fd == 1:
            fds[2] = _FD_FILE
    else:
        # `n<& word` with a literal non-numeric target is an ambiguous
        # redirect — bash aborts the command; UNKNOWN counts as
        # rebound, which is the fail-closed answer either way.
        fds[fd] = _FD_UNKNOWN


def _word_redirects(raw: bytes, fds: dict,
                    tgts: dict | None = None) -> tuple:
    """Fold the redirect operators inside word `raw` into `fds`.

    Returns (arg, pending): `arg` is the unquoted text before the first
    unquoted `<`/`>` (`-s` in `-s</dev/null`, `file` in `file>x` —
    CodeRabbit on #9, round-9 review); `pending` is (fd, mode) when
    the word ENDS at an operator awaiting its target in the next
    word (`> f`, `0<&` 3), else None. `<(`/`>(` are process-
    substitution argument text, not redirects. Only UNQUOTED
    `<`/`>`/`&` bytes act as operators — `<"/dev/null"` rebinds stdin
    while `'a>b'` keeps `>` literal (Devin on #127, round-10 review).
    An fd prefix counts only as a word-INITIAL unquoted digit run
    (`12>f` is fd12; `file2>f`'s `2` is arg text — the fd is 1)."""
    t, q, ex = _word_unquote(raw)
    n = len(t)

    def tgt_exp(a: int, b: int) -> bool:
        # True when the canon span a:b (a redirect TARGET) holds a
        # runtime expansion — only the target's own expandable bytes
        # count, so an expansion earlier in the word (`-s"$X"<&foo`)
        # does not poison the literal target while `'$FD'` stays
        # literal (Devin on #1957, round-34 review — verified live).
        return any(ex[k] and t[k:k + 1] in (b"$", b"`")
                   for k in range(a, b))

    def op(i: int) -> bool:  # byte at i is an unquoted metachar
        return not q[i]

    i = 0
    depth = 0
    while i < n:
        if q[i]:
            i += 1
            continue
        if t[i:i + 1] == b"(":
            # `$(`, `$((`, `<(`/`>(` bodies — `<`/`>` inside are the
            # SUBSTITUTION's own syntax, not this command's redirects
            # (`date +$(cat <<< $(echo x))` — Devin on #130, round-49
            # review — verified live).
            depth += 1
        elif t[i:i + 1] == b")" and depth:
            depth -= 1
        elif depth == 0 and t[i:i + 1] in b"<>" and not (
                t[i:i + 2] in (b"<(", b">(") and i + 1 < n
                and not q[i + 1]):
            break
        elif depth == 0 and t[i:i + 1] == b"&" \
                and t[i:i + 2] == b"&>" and not q[i + 1]:
            break
        i += 1
    arg = t[:i]
    pending = None
    fd_prefix = False
    while i < n:
        if q[i]:
            i += 1
            continue
        if t[i:i + 1] == b"(":
            depth += 1
            i += 1
            continue
        if t[i:i + 1] == b")" and depth:
            depth -= 1
            i += 1
            continue
        c = t[i:i + 1]
        if c not in b"<>&" or depth:
            i += 1
            continue
        fd_default = 0 if c == b"<" else 1
        if (arg.isdigit() and i == len(arg) and not fd_prefix
                and not any(q[:i])):
            fd = _fd_key(arg, fd_default)
            arg = b""
            fd_prefix = True
        else:
            fd = fd_default
        if c == b"&":
            if t[i:i + 2] != b"&>" or (i + 1 < n and q[i + 1]):
                break  # bare `&` — background/separator text
            i += 2  # `&>`/`&>>` — output fds 1&2 to target
            while i < n and t[i:i + 1] == b">" and op(i):
                i += 1
            tgt, i = _redir_target(t, q, i)
            if tgt is None:
                pending = (1, "file2")
            else:
                # `&>/dev/stdout` keeps fd1 (and fd2 aliased to it) on
                # the pipe (Devin on #127, round-10 review).
                tgt_fd = _fd_alias_target(tgt)
                v = (_FD_FILE if tgt_fd is None
                     else fds.get(tgt_fd, _FD_UNKNOWN))
                fds[1] = v
                fds[2] = v
            continue
        i += 1
        if c == b">":
            while i < n and t[i:i + 1] == b">" and op(i):
                i += 1  # `>>`
            if i < n and t[i:i + 1] == b"|" and op(i):  # `>|` clobber
                i += 1
                tgt, i = _redir_target(t, q, i)
                if tgt is None:
                    pending = (fd, "file")
                else:
                    tgt_fd = _fd_alias_target(tgt)
                    fds[fd] = (_FD_FILE if tgt_fd is None
                               else fds.get(tgt_fd, _FD_UNKNOWN))
                continue
            if i < n and t[i:i + 1] == b"&" and op(i):  # `>&`
                i += 1
                ts = i
                tgt, i = _redir_target(t, q, i)
                if tgt is None:
                    pending = (fd, "dup")
                elif tgt == b"-":
                    fds[fd] = _FD_CLOSED
                elif tgt.isdigit():
                    fds[fd] = fds.get(_fd_key(tgt, -1), _FD_UNKNOWN)
                elif tgt_exp(ts, i):
                    # `>&$FD` — the expansion may restore a saved fd;
                    # bind the fd's DEFAULT so a restore registers the
                    # dep (Codex on #127, round-10 review). Checked on
                    # the raw TARGET SPAN so a quoted/escaped `$`
                    # (`>&'$FD'`) stays a literal filename (Devin on
                    # #1380) — and an expansion elsewhere in the word
                    # no longer counts (Devin on #1957, round-34).
                    fds[fd] = _fresh_fds().get(fd, _FD_UNKNOWN)
                    if fd == 1 and not fd_prefix:
                        fds[2] = _FD_ERR
                else:
                    v = _FD_FILE
                    tgt_fd = _fd_alias_target(tgt)
                    if tgt_fd is not None:
                        v = fds.get(tgt_fd, _FD_UNKNOWN)
                    fds[fd] = v
                    if fd == 1 and not fd_prefix:
                        fds[2] = v  # `>&word` binds 1&2
                continue
            tgt, i = _redir_target(t, q, i)  # `>`/`>>` filename target
            if tgt is None:
                pending = (fd, "file")
            else:
                if tgts is not None and fd == 0:
                    # `0>`/`0>>` rebind stdin for WRITING — the earlier
                    # `< f` record no longer applies.
                    tgts.pop(0, None)
                tgt_fd = _fd_alias_target(tgt)
                fds[fd] = (_FD_FILE if tgt_fd is None
                           else fds.get(tgt_fd, _FD_UNKNOWN))
            continue
        # `<` side — `<<`/`<<-`/`<<<` hand the fd the heredoc body or
        # herestring (still not the pipe); `<>` opens rw; `<&` dups.
        if t[i:i + 1] == b"<" and op(i):
            i += 1
            if t[i:i + 1] == b"-" and op(i):
                i += 1
            if t[i:i + 1] == b"<" and op(i):
                i += 1  # `<<<`
            fds[fd] = _FD_FILE
            if tgts is not None and fd == 0:
                # The fd now carries the heredoc body or herestring
                # CONTENT — not a seekable filename — so the earlier
                # `< f` record is stale (`split -n 1/1 - <f <<<x`
                # dies "cannot determine file size" — Devin on #12,
                # round-49 review — verified live).
                tgts.pop(0, None)
            tgt, i = _redir_target(t, q, i)
            if tgt is None:
                pending = (fd, "hdoc")
            continue
        if t[i:i + 1] == b">" and op(i):  # `<>` read-write
            i += 1
            ts = i
            tgt, i = _redir_target(t, q, i)
            if tgt is None:
                pending = (fd, "file")
            else:
                tgt_fd = _fd_alias_target(tgt)
                if (tgts is not None and fd == 0
                        and tgt_fd is None):
                    if tgt_exp(ts, i):
                        # `<$F` — the bound name is runtime-decided;
                        # keep the pipe candidate, not a fixed file
                        # (Codex on #1959, round-49 review).
                        tgts.pop(0, None)
                    else:
                        tgts[0] = tgt
                fds[fd] = (_FD_FILE if tgt_fd is None
                           else fds.get(tgt_fd, _FD_UNKNOWN))
            continue
        if t[i:i + 1] == b"&" and op(i):  # `<&` — dup or close
            i += 1
            ts = i
            tgt, i = _redir_target(t, q, i)
            if (tgts is not None and fd == 0
                    and not (tgt is not None and tgt.isdigit()
                             and _fd_key(tgt, -1) == 0)):
                # `<&M`/`<&-`/`<&$F`/`<&w` rebinds or CLOSES stdin —
                # the recorded filename no longer describes fd0
                # (`split -n 1/1 - <f <&-` dies EBADF — Devin on
                # #130/#12, round-49 review — verified live). A
                # self-dup keeps it.
                tgts.pop(0, None)
            if tgt is None:
                pending = (fd, "dup_in")
            elif tgt == b"-":
                fds[fd] = _FD_CLOSED
            elif tgt.isdigit():
                fds[fd] = fds.get(_fd_key(tgt, -1), _FD_UNKNOWN)
            elif tgt_exp(ts, i):
                # `<&$FD` — dynamic dup; bind the fd's default so a
                # possible pipe-binding still registers the dep.
                # Quoted/escaped `$` is a literal (invalid) word; an
                # expansion BEFORE the target in the same word no
                # longer poisons it (Devin on #1957, round-34).
                fds[fd] = _fresh_fds().get(fd, _FD_UNKNOWN)
            else:
                fds[fd] = _FD_UNKNOWN  # `<&word` — invalid syntax
            continue
        ts = i
        tgt, i = _redir_target(t, q, i)  # `<file`
        if tgt is None:
            pending = (fd, "file")
        else:
            tgt_fd = _fd_alias_target(tgt)
            if tgts is not None and fd == 0 and tgt_fd is None:
                if tgt_exp(ts, i):
                    # `<$F`/``<`cmd` `` — a runtime-decided name is
                    # unknown: keep stdin pipe-capable rather than
                    # recording a fixed file (Codex on #1959,
                    # round-49 review — verified live).
                    tgts.pop(0, None)
                else:
                    tgts[0] = tgt
            fds[fd] = (_FD_FILE if tgt_fd is None
                       else fds.get(tgt_fd, _FD_UNKNOWN))
    return arg, pending


def _stdout_redirected(win: bytes) -> bool:
    """True when unquoted redirects inside the command window `win`
    leave fd 1 pointing anywhere but the original pipe — the segment
    forwards nothing to the next pipe stage (`cmd | tee >/dev/null | sh`
    feeds sh nothing). Procsub/grouping parens, quotes and backtick
    pairs are honoured; an unclosed backtick fails toward "redirected"
    (the chain is treated as broken — not a dep)."""
    fds = _fresh_fds()
    in_s = in_d = esc = False
    depth = 0
    i = 0
    while i < len(win):
        c = win[i]
        if esc:
            esc = False
        elif in_s:
            # `\` is literal inside '...' — it does NOT escape the
            # closing quote (`'a\''>x'` ends at the second `'`).
            if c == 0x27:
                in_s = False
        elif c == 0x5C:
            esc = True
        elif in_d:
            if c == 0x22:
                in_d = False
        elif c == 0x27:
            in_s = True
        elif c == 0x22:
            in_d = True
        elif c == 0x60:
            e = win.find(b"`", i + 1)
            if e < 0:
                return True
            i = e
        elif c == 0x28:
            depth += 1
        elif c == 0x29:
            depth = max(0, depth - 1)
        elif depth == 0 and c == 0x3E and win[i + 1:i + 2] != b"(":
            i = _redirect_apply(fds, win, i)
            continue
        elif depth == 0 and c == 0x3C and win[i + 1:i + 2] != b"(":
            i = _redirect_apply_in(fds, win, i)
            continue
        elif (depth == 0 and c == 0x26 and win[i + 1:i + 2] == b">"
                and win[i - 1:i] not in (b"<", b">")):
            i = _redirect_apply(fds, win, i)
            continue
        i += 1
    return _fd_diverted(fds)


def _pipe_pos(src: bytes, pos: int) -> int:
    """Index of the first UNQUOTED `|`/`|&` at or after `pos`, or -1.

    The enclosing command ends at `;`, `&&`, `||`, a newline, a bare
    paren, or a word-start `#` comment — nothing downstream then executes
    this command's output. A stdout redirect (`>`, `&>` — `echo "$(x)"
    >/dev/null | sh` hands sh an EMPTY pipe, Devin on #125) also ends it;
    fd>1 redirects (`2>&1`) and input redirects (`<`) do not. Later
    `$(...)`, `<(`/`>(`, and backtick substitutions are balanced spans —
    arguments, not separators — and are SKIPPED so their inner quotes
    never leak into the outer quote state (Devin BUG_0002/0003 on #125)."""
    # Spans append on CLOSE, so a nested inner span precedes its outer
    # opener — `$(outer $(inner))` records inner first. span_end keys
    # on the OPEN offset, so the list must be sorted by `a` or the early
    # `a > j` break misses the outer span and a `|` or `;` inside it is
    # read as the command's end (Devin on #125/#8, round-8 review).
    subs = sorted(_substitution_spans(src))

    def span_end(j: int) -> int:
        """End of the substitution span OPENING at j, else -1."""
        for a, b in subs:
            if a == j:
                return b
            if a > j:
                break
        return -1

    def tick_end(j: int) -> int:
        """End of a backtick pair OPENING at j, else -1 (approximate —
        inside a pair, `\\`` escapes the tick)."""
        k = j + 1
        while True:
            k = src.find(b"`", k)
            if k < 0:
                return -1
            if src[k - 1:k] != b"\\":
                return k + 1
            k += 1

    in_s = in_d = esc = False
    # Learn the quote state AT pos first — `pos` typically sits right
    # after a substitution close, so `"` or `'` there may be CLOSING a
    # quote, not opening one (`"$(x)" | sh`). Substitution and backtick
    # bodies are skipped whole: their quotes bind inside the sub, never
    # to the enclosing command.
    j = 0
    # A stdout redirect EARLIER in this command segment also empties the
    # pipe (`echo >/dev/null "$(cat x)" | sh`). The fd map is reset at
    # every command separator so only the segment containing `pos`
    # counts; fd-dup ALIASES are tracked (`3>&1 1>&3` keeps stdout on
    # the pipe — Codex on #1955).
    fds = _fresh_fds()
    saved: list[tuple] = []  # (in_s, in_d, esc, fds) per enclosing descent
    while j < pos:
        e = span_end(j)
        if e > 0:
            if e <= pos:
                j = e
                continue
            # The span ENCLOSES pos — descend into its body and keep
            # scanning so quote/redirect state inside is real
            # (`echo "$(echo "$(cat x)" | sh)"` — the inner `|` is the
            # inner sub's pipeline, CodeRabbit on #127). The enclosing
            # quote/fd context resumes at the span's own `)` close.
            saved.append((in_s, in_d, esc, fds))
            j += 2
            in_s = in_d = esc = False
            fds = _fresh_fds()
            continue
        c = src[j]
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            esc = True
        elif c == 0x60 and not in_s:
            e = tick_end(j)
            if e > 0:
                # Resume AT the closing tick's successor — a shared
                # `j += 1` would skip the byte after it (the `"` in
                # `"`cat x`" | sh`), losing the quote state (Devin +
                # CodeRabbit on the round-6 review).
                j = e
                continue
            j = pos
        elif c == 0x27 and not in_d:
            in_s = not in_s
        elif c == 0x22 and not in_s:
            in_d = not in_d
        elif in_s or in_d:
            pass
        elif c == 0x3E and src[j + 1:j + 2] != b"(":
            j = _redirect_apply(fds, src, j)
            continue
        elif c == 0x3C and src[j + 1:j + 2] != b"(":
            # `1<&2`-style INPUT-side dups also move fd1 off the pipe
            # (Devin on #127/#9, round-14 review).
            j = _redirect_apply_in(fds, src, j)
            continue
        elif c == 0x26 and src[j + 1:j + 2] == b">":
            j = _redirect_apply(fds, src, j)  # `&>`/`&>>` -> fds 1&2
            continue
        elif c in (0x3B, 0x0A, 0x7C):
            fds = _fresh_fds()  # new command segment
        elif c == 0x26 and src[j - 1:j] not in (b"<", b">"):
            fds = _fresh_fds()  # `&&` / background `&` — not a redirect
        j += 1
    # A diverted fd1 at `pos` is not yet final — a later redirect in the
    # same segment may restore it (`3>&1 >/dev/null "$(x)" 1>&3 | sh`),
    # so the map is judged only at the `|` itself (Devin + CodeRabbit on
    # #127/#9/#1374, round-9 review).
    def enclose_end() -> int:
        """Index after the INNERMOST enclosing `$(...)` close, or -1.

        A command boundary (`;`, `&&`, `||`, newline, a group) INSIDE a
        substitution enclosing pos does NOT end the output flow — the
        command's bytes already flowed into the sub's captured stream,
        and the enclosing command decides where they go next (`echo
        "$(echo "$(cat x)"; echo foo)" | sh` still executes x — Devin
        on #127, round-11 review). Jumping past the enclosing `)`
        resumes the outer context; at top level there is no jump.
        """
        if not saved:
            return -1
        ends = [b for a, b in subs if a < pos and b > j]
        return min(ends) if ends else -1

    while j < len(src):
        e = span_end(j)
        if e > 0:
            j = e
            continue
        c = src[j]
        if esc:
            esc = False
        elif c == 0x5C and not in_s:
            # `\` inside '...' is LITERAL — it cannot escape the closing
            # quote (`'a\''>x'` keeps `>x` quoted, CodeRabbit on #1955).
            esc = True
        elif c == 0x27 and not in_d:
            in_s = not in_s
        elif c == 0x22 and not in_s:
            in_d = not in_d
        elif in_s or in_d:
            pass
        elif c == 0x60:
            e = tick_end(j)
            if e < 0:
                return -1
            j = e
            continue
        elif c == 0x7C:
            if src[j + 1:j + 2] == b"|":
                e2 = enclose_end()
                if e2 > 0:
                    in_s, in_d, esc, fds = saved.pop()
                    j = e2
                    continue
                return -1
            return -1 if _fd_diverted(fds) else j
        elif c == 0x3E:  # `>`/`>>`/`>&`/`n<>`/`>|` — the fd map decides
            j = _redirect_apply(fds, src, j)
            continue
        elif c == 0x3C and src[j + 1:j + 2] != b"(":
            j = _redirect_apply_in(fds, src, j)  # `1<&2` dup moves fd1
            continue                           # off the pipe too (r-14)
        elif c == 0x26:
            prev = src[j - 1:j]
            nxt = src[j + 1:j + 2]
            if prev in (b"<", b">"):
                pass  # `N>&M` was already consumed by the `>` branch
            elif nxt == b">":
                j = _redirect_apply(fds, src, j)  # `&>`/`&>>` -> 1&2
                continue
            else:
                e2 = enclose_end()  # `&&`/`& ` inside an enclosing sub
                if e2 > 0:
                    in_s, in_d, esc, fds = saved.pop()
                    j = e2
                    continue
                return -1  # `&&`/`& ` separate commands
        elif c in (0x3B, 0x0A, 0x28):
            e2 = enclose_end()
            if e2 > 0:
                in_s, in_d, esc, fds = saved.pop()
                j = e2
                continue
            return -1
        elif c == 0x29:
            # `)` closing a substitution that ENCLOSES pos is that
            # sub's own delimiter — the pre-scan descended into its
            # body, so skip it and restore the enclosing quote/fd
            # context (`echo "$(echo "$(cat x)")" | sh`). Any other `)`
            # inside an enclosing body is just another boundary.
            if any(a < pos and b == j + 1 for a, b in subs):
                if saved:
                    in_s, in_d, esc, fds = saved.pop()
                j += 1
                continue
            e2 = enclose_end()
            if e2 > 0:
                in_s, in_d, esc, fds = saved.pop()
                j = e2
                continue
            return -1
        elif c == 0x23 and src[j - 1:j] in b" \t\n;&|":
            return -1  # unquoted word-start `#` — a comment to EOL
        j += 1
    return -1


# Heads whose pipeline stage forwards the stdin stream unchanged —
# a bare `cat`/`tee`/`pv` passes the same bytes to the next stage's
# stdin, so an unquoted `date +$(cat)` gate finds the scripts/
# operand behind the stream by walking back through them (Codex on
# #1957, round-29 review — verified live).
_PIPE_PASSTHRU = frozenset({b"cat", b"tee", b"pv"})


def _upstream_script_operand(src: bytes, pos: int) -> bytes | None:
    """The scripts/ operand feeding the stage starting at `pos`, or
    None. The shared stdin of a `date +$(cat)` capture is the previous
    pipeline stage's output; through transparent stages (`cat`, `tee`)
    it stays the same stream (Codex on #1957, round-29 review —
    verified live)."""
    p = 0
    prev = -1
    while True:
        q = _pipe_pos(src, p)
        if q < 0 or q >= pos:
            break
        prev = q
        p = q + 1
    if prev < 0:
        return None
    s = _command_start(src, prev - 1)
    k, args, _f, _h = _seg_head_args(src[s:prev])
    if k is None:
        return None
    found = next(
        (_operand_text(a2) for a2 in args if b"scripts/" in a2), None)
    if found is not None:
        return found
    if (k in _PIPE_PASSTHRU and all(
            a2.startswith(b"-") or _operand_feeds_stream(a2)
            for a2 in args)):
        return _upstream_script_operand(src, s)
    return None


def _span_output_exec(src: bytes, a: int, after: int | None = None) -> bool:
    """True when the substitution starting at `a` produces output the
    enclosing command EXECUTES — so a reader inside it (`cat scripts/x`)
    supplies code, not data (Codex on #123).

    - `<(`/`>(` operands are fd-paths the head opens and runs:
      `bash <(cat x)` and `source <(cat x)` execute x's contents.
    - `$(` output becomes code as `eval`'s argument
      (`eval "$(cat x)"`), the operand of a `-c`/`-e`-style program
      flag (`bash -c "$(cat x)"`, `node -e "$(cat x)"`), or as the
      enclosing command's output piped to an executor
      (`echo "$(cat x)" | sh` — Devin on the consumer PRs)."""
    procsub = src[a] in (0x3C, 0x3E)
    cs = _command_start(src, a)
    win = _cmd_window(src, cs)
    words = _shell_words(_mask_parens(win))
    hi = _effective_head(words, win)
    if hi is None or hi < 0:
        return False
    key = _command_key(win[words[hi][0]:words[hi][1]])
    if procsub:
        return key in _STDIN_EXEC_HEADS or key in (b"source", b".")
    if (not procsub and key in _STDIN_SINK_HEADS
            and key not in _STDIN_EMIT_HEADS):
        # A stream-replacing head's output is never the substitution's
        # text — `wc "$(cat x)" | sh` hands sh a line count, not the
        # file (CodeRabbit on #1955, round-10 review). Emit heads
        # forward argv text, so they keep the pipe check.
        return False
    if key == b"eval":
        return True
    if key == b"date":
        # `date` echoes ONLY its `+FORMAT` operand — `date "$(cat x)" |
        # sh` parses the script as a date string and emits a formatted
        # timestamp, never the file's bytes (Codex on #1380, round-12
        # review). The substitution must sit inside a `+…` word:
        # `date +$(cat x)` field-splits the expansion — when it yields
        # one word it still joins the format (a split merely
        # over-blocks — Codex on #1957, round-16 review).
        rel_d = a - cs
        w = next((w for w in words if w[0] <= rel_d < w[1]), None)
        if (w is None or _word_text(win[w[0]:w[1]])[:1] != b"+"
                or (win[w[0]:rel_d].count(b'"') % 2 == 0
                    and not _date_capture_dep(
                        _sub_inner(src, a),
                        _upstream_script_operand(src, cs),
                        _line_ifs(src, a)))):
            # An UNQUOTED `+$(…)`/`+`…`` reaches a downstream exec
            # only when its capture provably field-splits to one
            # word — a >=2-word split errors inside date (Codex on
            # #1957 round-24 + Devin on #128, round-25 review).
            return False
    # `$(` is code when it sits in the operand word of a program flag —
    # checked BEFORE the pipe: `-c` consumes the capture as program
    # text, not stdout, so a `>` diversion can't stop it (`bash -c
    # "$(cat x)" >f` still runs the capture).
    flags = _EXEC_OPERAND_FLAGS.get(key, frozenset())
    if flags:
        role = _prog_capture_role(win, words, hi, a - cs, flags, key)
        if role == "program":
            return True
        if role != "emit":
            return False
        # "emit" — a positional the `-c` program echoes to stdout
        # (`bash -c 'printf %s "$0"' "$(cat x)" | sh`): dep iff the
        # stage's stdout reaches an executor downstream — same gate as
        # the plain capture path below (Devin on #11, round-32).
    # The enclosing command's window stops AT the substitution opener,
    # so the pipe check scans from `after` — just past the
    # substitution's close — to the next unquoted `|` (`echo "$(cat x)"
    # | sh` — Devin on #6).
    p = (cs + len(win)) if after is None else _pipe_pos(src, after)
    if p >= 0 and _pipe_to_exec(src, p):
        # A `>`/`&>` diversion on the containing stage leaves fd1
        # pointing at a file — the pipe carries an EMPTY stream (`echo
        # "$(cat x)" >/dev/null | sh` hands sh a newline only — Devin
        # on #11/#128, round-28 review — verified live).
        return not _stdout_redirected(win)
    return False


def _sub_survives_body(body: bytes, pos: int) -> bool:
    """True when a nested substitution at `pos` inside `body` emits
    bytes that reach the body's output OR execute inside it — the
    containing stage's head must emit them onward (emit head, with
    `date`'s `+FORMAT` gate), its own stdout must not be diverted,
    and every later `|` stage must forward the stream (a sink ends
    it; an exec stage means the bytes ran — Devin on #11/#128,
    round-27/28 review — verified live)."""
    scs = _command_start(body, pos)
    swin = _cmd_window(body, scs)
    swords = _shell_words(_mask_parens(swin))
    shi = _effective_head(swords, swin)
    if shi is None or shi < 0:
        return False
    skey = _command_key(swin[swords[shi][0]:swords[shi][1]])
    # The containing stage may consume the capture as PROGRAM text —
    # `eval "$(cat x)"` runs it, and a program-flag operand position
    # (`bash -c "$(cat x)"`) does too; neither cares about the stage's
    # stdout (Devin on #1957, round-29 review — verified live).
    if skey == b"eval":
        return True
    sflags = _EXEC_OPERAND_FLAGS.get(skey, frozenset())
    emits_positional = False
    if sflags:
        rel = pos - scs
        for k in range(len(swords)):
            if swords[k][0] <= rel < swords[k][1]:
                # The capture must BE the flag's value — the first
                # non-option word after the flag (`bash -c "$(cat
                # x)"`) — or glued to the flag itself (`-c$(cat x)`).
                # Words after the value are positional parameters
                # ($0…) — data unless the program text echoes
                # positionals to stdout (Devin on #1957, round-30 +
                # #11, round-32 — verified live).
                role = _prog_capture_role(
                    swin, swords, shi, rel, sflags, skey)
                if role == "program":
                    return True
                emits_positional = role == "emit"
                break
    # A containing stage whose own stdout is diverted drops the
    # capture's bytes — `$(echo "$(cat x)" >/dev/null)` emits nothing.
    if _stdout_redirected(swin):
        return False
    # The containing stage must emit the capture's bytes onward —
    # `echo "$(cat x)"`/`printf "$(cat x)"` echo them to stdout, while
    # `cat "$(cat x)"` treats them as a filename and `wc -l <"$(cat
    # x)"` digests them. A `-c` program echoing a positional counts
    # too (`bash -c 'echo "$0"' "$(cat x)"` — round-32), and a
    # passthrough head echoes a `<<<` target it sits in (`cat
    # <<<"$(echo x)"` — round-33).
    if (not emits_positional and skey not in _STDIN_EMIT_HEADS
            and not _passthrough_emit_herestring(
                skey, swin, swords, shi, pos - scs)):
        return False
    if skey == b"date":
        # `date` emits only its `+FORMAT` operand (same gate as
        # _span_output_exec) — and an UNQUOTED `+$(…)` joins it only
        # when the capture provably field-splits to one word (Codex on
        # #1957, round-29 review — verified live).
        rel_d = pos - scs
        w = next((w for w in swords if w[0] <= rel_d < w[1]), None)
        if (w is None
                or _word_text(swin[w[0]:w[1]])[:1] != b"+"
                or (swin[w[0]:rel_d].count(b'"') % 2 == 0
                    and not _date_capture_dep(
                        _sub_inner(body, pos),
                        _upstream_script_operand(body, scs),
                        _line_ifs(body, pos)))):
            return False
    p = _pipe_pos(body, scs + len(swin))
    while p >= 0:
        v = _stdin_exec_head(body[p + 1:])
        if v == "exec":
            return True
        if v != "other":
            return False
        p = _pipe_pos(body, p + 1)
    return True


def _enclosing_sub_exec(src: bytes, a: int) -> bool:
    """True when `a` lies inside an enclosing `$(` whose own output
    reaches an exec — the inner capture's bytes ride the outer capture
    (`date +$(printf %s "$(cat x)") | sh` emits x's bytes downstream;
    Devin on #11, round-25c review — verified live)."""
    outer = [s for s in _substitution_spans(src)
             if s[0] < a < s[1] and src[s[0]:s[0] + 1] == b"$"]
    if not outer:
        return False
    oa, ob = min(outer, key=lambda s: s[1] - s[0])
    # The inner capture's bytes must SURVIVE the enclosing body's own
    # stages — checked FIRST, because an exec inside the body is a dep
    # on its own (`$(echo "$(cat x)" | sh)` runs x whatever the outer
    # capture feeds) and a dead stage kills them whatever the outer
    # output does (`$(echo "$(cat x)" | wc -c)` emits a byte count,
    # not the file — Devin on #11, round-27/28 review, live-verified).
    bstart = oa + 2
    body = src[bstart:ob - 1 if src[ob - 1:ob] == b")" else ob]
    pos = a - bstart
    scs = _command_start(body, pos)
    swin = _cmd_window(body, scs)
    swords = _shell_words(_mask_parens(swin))
    shi = _effective_head(swords, swin)
    if shi is None or shi < 0:
        return False
    skey = _command_key(swin[swords[shi][0]:swords[shi][1]])
    # The containing stage may consume the capture as PROGRAM text —
    # `$(eval "$(cat x)")` runs it regardless of what the outer capture
    # feeds (`date "$(eval "$(cat x)")"` — Devin on #1957, round-29).
    if skey == b"eval":
        return True
    sflags = _EXEC_OPERAND_FLAGS.get(skey, frozenset())
    emits_positional = False
    if sflags:
        rel = pos - scs
        for k in range(len(swords)):
            if swords[k][0] <= rel < swords[k][1]:
                # The capture must BE the flag's value — the first
                # non-option word after the flag (`bash -c "$(cat
                # x)"`) — or glued to the flag itself (`-c$(cat x)`).
                # Words after the value are positional parameters
                # ($0…) — data unless the program text echoes
                # positionals to stdout (Devin on #1957, round-30 +
                # #11, round-32 — verified live).
                role = _prog_capture_role(
                    swin, swords, shi, rel, sflags, skey)
                if role == "program":
                    return True
                emits_positional = role == "emit"
                break
    # A containing stage whose own stdout is diverted drops the
    # capture's bytes — `$(echo "$(cat x)" >/dev/null)` emits nothing
    # (Devin on #11/#128, round-27/28 review — verified live).
    if _stdout_redirected(swin):
        return False
    # The containing stage must emit the capture's bytes onward —
    # `echo "$(cat x)"`/`printf "$(cat x)"` echo them to stdout, while
    # `cat "$(cat x)"` treats them as a filename and `wc -l <"$(cat
    # x)"` digests them. A `-c` program echoing a positional counts
    # too (`bash -c 'echo "$0"' "$(cat x)"` — round-32), and a
    # passthrough head echoes a `<<<` target it sits in (`cat
    # <<<"$(echo x)"` — round-33).
    if (not emits_positional and skey not in _STDIN_EMIT_HEADS
            and not _passthrough_emit_herestring(
                skey, swin, swords, shi, pos - scs)):
        return False
    if skey == b"date":
        # `date` emits only its `+FORMAT` operand (same gate as
        # _span_output_exec) — an UNQUOTED `+$(…)` joins it only when
        # the capture provably field-splits to one word (Codex on
        # #1957, round-29 review — verified live).
        rel_d = pos - scs
        w = next((w for w in swords if w[0] <= rel_d < w[1]), None)
        if (w is None
                or _word_text(swin[w[0]:w[1]])[:1] != b"+"
                or (swin[w[0]:rel_d].count(b'"') % 2 == 0
                    and not _date_capture_dep(
                        _sub_inner(body, pos),
                        _upstream_script_operand(body, scs),
                        _line_ifs(body, pos)))):
            return False
    # Every later `|` stage inside the body must forward the stream —
    # a stream-replacing sink (wc/digest/count) ends it before the
    # outer capture forms.
    p = _pipe_pos(body, scs + len(swin))
    while p >= 0:
        v = _stdin_exec_head(body[p + 1:])
        if v == "exec":
            return True
        if v != "other":
            return False
        p = _pipe_pos(body, p + 1)
    # The bytes join the outer capture — dep iff THAT output reaches
    # an exec downstream. When the enclosing `$(` is itself nested in
    # another `$(`'s body the check recurses one level out — evaluating
    # it at line level mixes quote contexts (`date +"$(echo "$(echo
    # $(cat x))")" | sh` — Devin on #128, round-35 review).
    return (_enclosing_sub_exec(src, oa)
            or _span_output_exec(src, oa, ob))


def _descend_sub(src: bytes, pos: int,
                 region: tuple[int, int] | None = None,
                 output_exec: bool = False) -> bool | None:
    """If `pos` is inside the innermost `$(...)` (or a backtick pair) of
    `src` (restricted to `region` when given), classify it inside that
    substitution's body. Returns None when pos is in no substitution."""
    a0, b0 = region if region is not None else (0, len(src))
    # The span must OPEN inside the region; it may run past the end —
    # `$(` inside an unquoted heredoc body still parses to its closing
    # paren even when that lies beyond the delimiter line.
    if region is None:
        inner = [s for s in _substitution_spans(src)
                 if s[0] <= pos < s[1] and a0 <= s[0]]
    else:
        # An unquoted heredoc body parses NO outer quotes — `'$(x)'`
        # still expands, so the quote-aware whole-src scan misses it;
        # a quote only counts inside an open substitution (Devin on
        # #11, round-24 review — verified live).
        inner = [(s + a0, e + a0)
                 for s, e in _hd_sub_spans(src[a0:b0])
                 if s + a0 <= pos < e + a0]
    if inner:
        a, b = min(inner, key=lambda s: s[1] - s[0])
        body_end = b - 1 if src[b - 1:b] == b")" else b
        # A `$(` nested inside another `$(` evaluates against its
        # PARENT body's pipeline — _command_start skips the enclosing
        # `$(` and _span_output_exec would see the outer command's
        # pipe/redirect instead of the inner stage's (Devin on #11,
        # round-28 review — verified live).
        nested = any(s[0] < a and b <= s[1]
                     and src[s[0]:s[0] + 1] == b"$"
                     for s in _substitution_spans(src))
        downstream = (_enclosing_sub_exec(src, a) if nested
                      else _span_output_exec(src, a, b))
        return _command_literal(
            src[a + 2:body_end], pos - a - 2,
            (output_exec and _sub_survives_body(src, a))
            or downstream)
    # Backtick pairing is quote-aware: ticks inside a single-quoted span
    # are literal (`'grep `x` y'` is an argument, not a substitution —
    # Devin BUG_0002 on #1953), as is a backslash-escaped tick; inside
    # double quotes a tick still opens a substitution.
    # Quotes toggle only OUTSIDE heredoc regions — in an unquoted
    # heredoc body `'it\'s'` is literal text yet backticks still expand,
    # so an apostrophe must not hide a `sh scripts/x.sh` pair
    # (CodeRabbit on #125). Backslash escapes still apply in either
    # context.
    quote_aware = region is None
    in_s = in_d = esc = False
    ticks: list[int] = []
    for t in range(a0, b0):
        c = src[t]
        if esc:
            esc = False
            continue
        if c == 0x5C and not in_s:  # backslash
            esc = True
            continue
        if quote_aware and c == 0x27 and not in_d:  # single quote
            in_s = not in_s
            continue
        if quote_aware and c == 0x22 and not in_s:  # double quote
            in_d = not in_d
            continue
        if c == 0x60 and not in_s:
            ticks.append(t)
    for t1, t2 in zip(ticks[::2], ticks[1::2]):
        if t1 < pos < t2:
            # `eval \`cmd\`` / `bash -c \`cmd\`` execute the output the
            # same way the `$(` forms do (backtick is not procsub).
            # A backtick pair nested inside a `$(` evaluates against
            # the parent's body pipeline the same way (round-28).
            tick_nested = any(
                s[0] < t1 and t2 + 1 <= s[1]
                and src[s[0]:s[0] + 1] == b"$"
                for s in _substitution_spans(src))
            downstream = (_enclosing_sub_exec(src, t1)
                          if tick_nested
                          else _span_output_exec(src, t1, t2 + 1))
            return _command_literal(
                src[t1 + 1:t2], pos - t1 - 1,
                (output_exec and _sub_survives_body(src, t1))
                or downstream)
    return None


def _win_stage_fd1(win: bytes, off: int):
    """fd1 binding of the stage containing `off` inside `win`, or
    None.

    `_seg_head_args(win)` alone answers with the LAST stage's
    binding — wrong when the window continues past the word's stage
    into a `)`/`}` and the group's post-closer redirects (`(cat x
    >&2) 2>&1 |`: the trailing `2>&1`/`>/dev/null` are the group's,
    while the word's `>&2` bound its own fd1 to fd2 — Devin on
    #133, round-83 — verified live). Quote-, escape-, backtick- and
    substitution-aware."""
    wst5 = win
    m5 = bytearray(win)
    for a5, b5 in _substitution_spans(win):
        m5[a5:b5] = b" " * (b5 - a5)
    in5 = ind5 = es5 = False
    ci5 = 0
    while ci5 < len(win):
        q5 = m5[ci5:ci5 + 1]
        if es5:
            es5 = False
        elif in5:
            in5 = q5 != b"'"
        elif ind5:
            if q5 == b"\\":
                es5 = True
            elif q5 == b'"':
                ind5 = False
        elif q5 == b"\\":
            es5 = True
        elif q5 == b"'":
            in5 = True
        elif q5 == b'"':
            ind5 = True
        elif q5 == b"`":
            e5 = m5.find(b"`", ci5 + 1)
            if e5 < 0:
                break
            ci5 = e5
        elif q5 in (b")", b"}"):
            wst5 = win[:ci5]
            break
        ci5 += 1
    cur = 0
    for s6, e6, k6 in _sub_cmd_seps(wst5):
        if k6 in (b";", b"\n", b"&", b"|"):
            if cur <= off < s6:
                f6 = _seg_head_args(wst5[cur:s6], {})[2]
                return f6.get(1) if f6 is not None else None
            cur = e6
    f6 = _seg_head_args(wst5[cur:], {})[2]
    return f6.get(1) if f6 is not None else None


def _command_literal(src: bytes, pos: int,
                     output_exec: bool = False) -> bool:
    """True when `pos` sits in text the shell does NOT execute.

    Literal zones: arguments of a head that cannot run its arguments
    (`echo`, `printf`, `cat`, …) — unless that output pipes into an
    interpreter; inert heredoc bodies; and the trailing comment
    `_cmd_window` stopped at. `$(...)` bodies and backticks recurse —
    each substitution's OWN head decides (`$(echo bash x)` prints,
    `$(bash x)` runs), nesting descending to the innermost command.

    `output_exec` marks bodies whose OUTPUT becomes code (`bash -c
    "$(cat x)"`): a print/read head's operands are code-bound too."""
    for a, b, mode in _heredoc_spans(src):
        if a <= pos < b:
            if mode == _HD_LITERAL:
                return True
            r = _descend_sub(src, pos, (a, b), output_exec)
            if mode == _HD_EXPAND:
                return True if r is None else r
            if r is not None:
                # _HD_EXEC — a substitution inside the body decides by
                # its own inner head: `'$(echo x)'` prints, `'$(bash
                # x)'` executes (Codex on #1382, round-24 review).
                return r
            break  # _HD_EXEC — the body is a script; classify it directly
    r = _descend_sub(src, pos, output_exec=output_exec)
    if r is not None:
        return r
    cs = _command_start(src, pos)
    win = _cmd_window(src, cs)
    if pos >= cs + len(win):
        return True  # trailing comment — documentation, not code
    words = _shell_words(_mask_parens(win))
    if not words:
        return False
    key = _command_key(win[words[0][0]:words[0][1]])
    if key not in _NONEXEC_HEADS:
        return False
    if key == b"split":
        # A `--filter=CMD` operand is program text the filter's
        # $SHELL -c runs — `split --filter='sh scripts/x.sh' in` execs
        # the script even with no downstream pipe (Devin on
        # #1393/#12, Codex on #1959, round-51 review — verified
        # live). The LAST-bound filter word decides (an earlier
        # `--filter` is dead); a READER head inside it only re-emits
        # the bytes, which the word-level emit gate handles.
        # Redirect operators and their targets are NOT argv — a bare
        # `> out` pair poisoned the scan into an invalid-operand abort
        # (`split --filter='sh x' in > out` runs the filter — Devin on
        # #1393, round-66 review — verified live).
        aargs = _argv_only(words, win, 1)
        _af, _ai, _at, fidx, anc = _split_scan(key, aargs)
        wpos = next((k for k, (wa, wb) in enumerate(words)
                     if wa <= pos < wb), None)
        if (fidx is not None and wpos is not None
                and _argv_index(words, win, 1, wpos) == fidx):
            # The filter fires only when a chunk exists — an input
            # yielding none (`split --filter='sh x' </dev/null` —
            # Devin on #1959, round-52 review, verified live) leaves
            # the operand as inert text.
            # `-n N`/`l/N`/`r/N` always materialises N chunks — the
            # filter runs even on an empty input (verified live:
            # `split -n 2 --filter=sh /dev/null` fires twice).
            return (_split_dead_input(_ai, win)
                    and (not anc
                         or _split_closed_input(_ai, win)))
    if output_exec:
        # The command's output is code — unless its own fd1 is diverted,
        # in which case its bytes never join the captured stream that
        # becomes code (`echo "$(cat x >/dev/null; echo safe)" | sh`
        # runs `safe`, never x — Devin on #1380/#1957, round-12 review).
        # An INNER pipeline continuation gets the same treatment: only
        # its last stage's output reaches the capture (`cat scripts/x
        # | head -n 0` emits nothing — round-13 review). The window's
        # leading `(`/`{` openers sit at group depth — strip them so a
        # `>` redirect on the word's own head is seen (`(cat x
        # >/dev/null | cat >&2) |& sh` runs nothing — Devin on #1431,
        # round-82 — verified live).
        if _stdout_redirected(win.lstrip(b" \t({")):
            # A `>&2` divert inside a compound piped by `|&` still
            # reaches the stream — the group's stderr IS the pipe, so
            # the sibling's fd1→fd2 lands on it (`(cat x >&2; true)
            # |& sh` runs x — Devin on #132/#1428, round-77 review —
            # verified live). A bare `cmd >&2 |&` still dies: fd1
            # binds to REAL stderr before `|&` copies fd1's binding
            # (verified live — `cat x >&2 |& sh` feeds sh nothing).
            p, _pf1, pf2 = _group_pipe_fds(src, cs + len(win))
            if p < 0:
                # The command window may INCLUDE the `)`/`}` and its
                # post-closer redirects — `(cat x >&2) 2>&1 |` — so
                # rescan from the word, which always sits before the
                # containing closer (Devin on #133, round-83).
                p, _pf1, pf2 = _group_pipe_fds(src, pos)
            gp = (_group_fd1_prov(src, p)
                  if p >= 0 and pf2 == "pipe" else None)
            # The fd check wants the WORD's own stage, not the
            # window's trailing post-closer redirects — `(cat x >&2)
            # 2>&1 |` ends win on `>/dev/null`-style binds while the
            # word's `>&2` bound its fd1 to fd2 (Devin on #133,
            # round-83 — verified live).
            _wfd5 = _win_stage_fd1(win, pos - cs)
            if (gp is not None and gp[2] <= cs
                    and _wfd5 == _FD_ERR):
                return not _pipe_ends_prov(src, p)
            return True
        p = _pipe_pos(src, cs + len(win))
        if p < 0:
            # The window ended mid-compound — the pipe that matters is
            # the GROUP's, past the `)`/`}` closer.
            p = _group_pipe(src, cs + len(win))
        return p >= 0 and not _pipe_ends_prov(src, p)
    # The word's command may end mid-compound — `(cat x >&2; true)
    # |& sh` calls with the tail at the `;`, where _pipe_to_exec sees
    # no `|` at all; the pipe that matters is the group's (Devin on
    # #132/#1428, round-77 — verified live). Only a `)`/`}` closer
    # whose opener precedes `cs` counts — `_group_pipe` returns -1
    # for a compound that opens after the word's command.
    # A pure reader's own fd1 may leave the stream entirely — a file
    # or closed target never reaches any pipe (`(cat x >/dev/null |
    # cat >&2) |& sh` sends x's bytes to the file — Devin on #1431,
    # round-82 — verified live). Only readers: emit-heads reach the
    # emitted-word gate and `split`'s filter still runs its operand's
    # chunks no matter where its own fd1 points.
    wfd1 = _win_stage_fd1(win, pos - cs)
    if key in _NONEXEC_FILE_READERS and wfd1 in (_FD_FILE, _FD_CLOSED):
        return True
    p, _pf1, pf2 = _group_pipe_fds(src, cs + len(win))
    if _pipe_pos(src, cs + len(win)) >= 0:
        # The word's own `;`-sibling continues via an INNER `|` —
        # the word's fd1 feeds that inner pipeline and only its LAST
        # stage's output reaches the group's outer pipe
        # (`( cat x | python -m base64 ) | sh` hands sh encoded
        # bytes, not the script — round-29 semantics). Unless fd1
        # went to fd2 inside a `|&` group — those bytes bypass the
        # inner pipeline onto the merged stderr (`(cat x >&2 | cat
        # >/dev/null) |&` still runs x — Devin on #17, round-82 —
        # verified live).
        if (wfd1 == _FD_ERR and p >= 0
                and pf2 == "pipe"):
            return not _pipe_to_exec(src, p)
        if p >= 0:
            p6, pf6 = p, pf2
        else:
            p6, _p6b, pf6 = _group_pipe_fds(src, pos)
        if (key in _STDIN_EMIT_HEADS and p6 >= 0
                and pf6 == "pipe"):
            # The inner pipeline's LAST stage may be an fd1→fd2
            # forwarder — it hands the stream to the group's stderr,
            # which reaches the pipe under `|&`/post-closer `2>&1`
            # (`(echo bash x | cat >&2) |& sh` runs the emitted text —
            # Devin on #1963, round-84 — verified live). An emit
            # head's operand isn't literal in that case — the emitted
            # gate decides; reader heads keep the prov consult (their
            # file's bytes classify by content: `cat -n >&2` still
            # dies on the numbering). Find the containing `)`/`}`
            # (quote/escape/substitution-aware) and test the stage
            # right before it.
            m6 = bytearray(src)
            for a6, b6 in _substitution_spans(src):
                m6[a6:b6] = b" " * (b6 - a6)
            cl6 = -1
            ci6 = cs + len(win)
            in6 = ind6 = es6 = False
            while ci6 < len(src):
                q6 = m6[ci6:ci6 + 1]
                if es6:
                    es6 = False
                elif in6:
                    in6 = q6 != b"'"
                elif ind6:
                    if q6 == b"\\":
                        es6 = True
                    elif q6 == b'"':
                        ind6 = False
                elif q6 == b"\\":
                    es6 = True
                elif q6 == b"'":
                    in6 = True
                elif q6 == b'"':
                    ind6 = True
                elif q6 == b"`":
                    e6 = m6.find(b"`", ci6 + 1)
                    if e6 < 0:
                        break
                    ci6 = e6
                elif q6 in (b")", b"}"):
                    cl6 = ci6
                    break
                elif q6 in (b";", b"\n"):
                    break
                ci6 += 1
            if cl6 > 0:
                t6 = src[cs + len(win):cl6]
                # The last stage's own fd1 binding decides — stage
                # text after the final `|` (the forwarder reads the
                # inner pipe).
                last6 = 0
                for s6, e6, k6 in _sub_cmd_seps(t6):
                    if k6 == b"|":
                        last6 = e6
                lfd = _seg_head_args(t6[last6:], {})[2]
                if lfd is not None and lfd.get(1) == _FD_ERR:
                    return False   # defer to the emitted-word gate
        return not _pipe_to_exec(src, cs + len(win))
    if p >= 0 and _group_fd1_prov(src, p) is None:
        # A `)`/`}` at pos-1 that _group_fd1_prov accepts is a real
        # command group; a `$(` substitution close is not. amp follows
        # the operator: `>&2` siblings die under `|` but merge under
        # `|&` ((cat x >&2 | cat >/dev/null) |& sh runs x — Devin on
        # #17, round-82 — verified live).
        return not _pipe_to_exec(src, cs + len(win))
    if p >= 0:
        return not _pipe_to_exec(src, p)
    return not _pipe_to_exec(src, cs + len(win))


def _glued_short_hides_path(text: bytes) -> bool:
    """A short option with the operand glued on (`-dscripts/site`).

    `-d` always takes that operand. Any other flag hides the path only
    when it is not itself a script file — `node -rscripts/preload.js`
    still counts as an invocation. Any dotted extension counts —
    scripts/ has no allowlist (`-rscripts/x.bash` is an invocation)."""
    if len(text) < 3 or text[1:2] == b"d":
        return len(text) >= 3
    name = text[2:].rsplit(b"/", 1)[-1].rsplit(b"=", 1)[-1]
    return not re.search(rb"\.[A-Za-z0-9_-]+$", name)


def _option_value_spans(window: bytes) -> list[tuple[int, int]]:
    """Byte spans of words that are option operands, not invoked scripts.

    `python -m http.server --directory scripts/site` serves that directory;
    it does not execute `scripts/site`. The same goes for `--directory=…`,
    `-d scripts/site`, and a path glued onto the flag (`-dscripts/site`).
    A later positional (`--directory scripts/site scripts/serve.py`) is
    still an invocation. `--` ends option parsing. Interpreter flags that
    never take an operand (`python -u`, `bash -e`, `bash --posix`) leave
    the next word positional."""
    words = _shell_words(window)
    if not words:
        return []
    wkey = _command_key(window[words[0][0]:words[0][1]])
    bools = _BOOL_SHORT.get(wkey, frozenset())
    spans: list[tuple[int, int]] = []
    i = 0
    ended = False
    while i < len(words):
        start, end = words[i]
        text = _word_text(window[start:end])
        if ended or text == b"-" or not text.startswith(b"-"):
            i += 1
            continue
        if text == b"--":
            ended = True
            i += 1
            continue
        if text.startswith(b"--"):
            eq = window.find(b"=", start, end)
            if eq != -1:
                # A `split --filter=CMD` value is program text the
                # filter's $SHELL -c execs — not an inert option
                # operand (`--filter='./scripts/x'` — Codex on
                # #1959, round-62 review — verified live).
                if eq + 1 < end and not (
                        wkey == b"split" and eq - start > 2
                        and b"--filter".startswith(
                            window[start:eq])):
                    spans.append((eq + 1, end))
                i += 1
                continue
            if _long_option_takes_value(text) and i + 1 < len(words):
                if not (wkey == b"split"
                        and b"--filter".startswith(text)):
                    spans.append(words[i + 1])
                i += 2
                continue
            i += 1
            continue
        # Short option. A pure letter cluster (`-euo`, `-OO`) is flags,
        # not an attached operand. A tail with a path or `=` is the value
        # (`-dscripts/site`, `-d=scripts/site`). A separate following word
        # is an operand only for interpreters whose flags we know (`-d`,
        # `-o`, `-W`); other commands stay fail-closed so
        # `node -r scripts/preload.js` is still an invocation.
        if len(text) >= 2 and (65 <= text[1] <= 90 or 97 <= text[1] <= 122):
            tail = text[2:]
            if tail and not tail.isalpha():
                if b"scripts/" in text and _glued_short_hides_path(text):
                    spans.append((start, end))
                i += 1
                continue
            if (not tail and bools and text[1] not in bools
                    and i + 1 < len(words)):
                spans.append(words[i + 1])
                i += 2
                continue
        i += 1
    return spans


# A `|`/`>` block-scalar indicator with optional chomping (+/-) and
# explicit-indentation (1-9) modifiers in either order: `|`, `>+`, `|-`,
# `|2`, `|2-`, `|-2`, `|+2`, `|2+`. `|0` is not legal YAML (digit is 1-9)
# and fails closed through the plain-scalar path.
BLOCK_IND_RE = re.compile(r"[>|](?:[1-9]?[+-]?|[+-][1-9])")


_DQ_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n",
    "v": "\v", "f": "\f", "r": "\r", "e": "\x1b", '"': '"',
    "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0",
    "L": "\u2028", "P": "\u2029",
    " ": " ",  # YAML's standard \-space escape (PyYAML accepts it)
}


def _dq_decode(s: str) -> str:
    """YAML double-quoted scalar escapes — \\xNN, \\uNNNN, \\UNNNNNNNN and the
    single-char set. Unknown escapes raise rather than reinterpret."""
    out = []
    i = 0
    while i < len(s):
        if s[i] != "\\":
            out.append(s[i])
            i += 1
            continue
        i += 1
        if i >= len(s):
            raise ValueError("trailing backslash in double-quoted scalar")
        c = s[i]
        i += 1
        if c in _DQ_ESCAPES:
            out.append(_DQ_ESCAPES[c])
            continue
        n = {"x": 2, "u": 4, "U": 8}.get(c)
        if n is None:
            raise ValueError(f"unsupported escape \\{c}")
        hexs = s[i:i + n]
        if len(hexs) != n or not re.fullmatch(r"[0-9a-fA-F]+", hexs):
            raise ValueError(f"malformed escape \\{c}{hexs}")
        out.append(chr(int(hexs, 16)))
        i += n
    return "".join(out)


def _mini_yaml(text: str):
    """Stdlib-only YAML subset so the vendored resolver runs without PyYAML.

    Covers the ai-manifest + plugin-frontmatter grammar: block mappings,
    block sequences (scalar items and `- key: value` inline maps continued
    by deeper-indented keys), flow `[a, b]` lists and `{k: v}` maps —
    nested collections and collections folded across lines included —
    comments, `|`/`>` block scalars (literal content, '#' lines included),
    single-document `---`/`...` markers, and plain/quoted/int/float/bool/
    null scalars. Anything richer (anchors, multi-doc, tabs) raises
    ValueError — callers must fail closed, never guess."""
    def strip_comment(s: str) -> str:
        # ' #' starts a comment only outside quotes. Track quote state
        # properly — an apostrophe inside a double-quoted scalar (or a
        # backslash escape) must not corrupt the balance check.
        in_s = in_d = False
        sep = 0
        i = 0
        while i < len(s):
            ch = s[i]
            if in_d:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_d = False
            elif in_s:
                if ch == "'":
                    if s[i + 1:i + 2] == "'":
                        i += 2   # doubled '' is an escaped quote
                        continue
                    in_s = False
            elif ch == '"' and not s[sep:i].strip():
                in_d = True
            elif ch == "'" and not s[sep:i].strip():
                in_s = True
            elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
                return s[:i]
            else:
                # Quotes open a region only at a token boundary — a quote
                # inside an already-started scalar (an apostrophe like
                # "don't") is plain text, not a quote opener. A '-' counts
                # only as the block-sequence indicator — at a token start
                # AND followed by whitespace; 'editor-'s' is one scalar.
                if (ch in ":,[{"
                        or (ch == "-" and not s[sep:i].strip()
                            and s[i + 1:i + 2] in (" ", "\t", ""))):
                    sep = i + 1
            i += 1
        return s

    def flow_depth(s: str) -> int:
        # Bracket depth outside quoted regions — used to fold a flow
        # collection that continues on the next line(s). Quote gating
        # matches strip_comment (quotes only open at a token boundary).
        depth = 0
        in_s = in_d = False
        sep = i = 0
        while i < len(s):
            ch = s[i]
            if in_d:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_d = False
            elif in_s:
                if ch == "'":
                    if s[i + 1:i + 2] == "'":
                        i += 2
                        continue
                    in_s = False
            elif ch == '"' and not s[sep:i].strip():
                in_d = True
            elif ch == "'" and not s[sep:i].strip():
                in_s = True
            else:
                if ch in "[{":
                    depth += 1
                    sep = i + 1
                elif ch in "]}":
                    depth -= 1
                elif ch in ":,":
                    sep = i + 1
            i += 1
        return depth

    def map_colon(v: str) -> int:
        # Index of the `:` that separates a mapping key from its value,
        # or -1. The key may be quoted — a `:` inside quotes is key
        # content, not the separator. Quotes open a region only at a
        # token boundary (same rule as strip_comment/flow_depth) — an
        # apostrophe inside a plain scalar ("author's:") is text.
        in_s = in_d = False
        sep = 0
        i = 0
        while i < len(v):
            ch = v[i]
            if in_d:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_d = False
            elif in_s:
                if ch == "'":
                    if v[i + 1:i + 2] == "'":
                        i += 2
                        continue
                    in_s = False
            elif ch == '"' and not v[sep:i].strip():
                in_d = True
            elif ch == "'" and not v[sep:i].strip():
                in_s = True
            elif (ch == ":"
                    and v[i + 1:i + 2] in (" ", "\t", "")):
                # The ':' separates key from value only when followed by
                # whitespace or EOL — `rollout:phase` is a legal plain
                # key (its ':' precedes 'p', not a separator).
                return i
            else:
                if (ch in ",[{"
                        or (ch == "-" and not v[sep:i].strip()
                            and v[i + 1:i + 2] in (" ", "\t", ""))):
                    sep = i + 1
            i += 1
        return -1

    def open_quote(s: str) -> str:
        # The quote char left open at the end of `s` ("'" or '"'), else ''.
        # Same token-boundary gating as strip_comment: a quote mid-scalar
        # ("don't", `x"y`) is plain text, not a quote opener.
        in_s = in_d = False
        sep = 0
        i = 0
        while i < len(s):
            ch = s[i]
            if in_d:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_d = False
            elif in_s:
                if ch == "'":
                    if s[i + 1:i + 2] == "'":
                        i += 2
                        continue
                    in_s = False
            elif ch == '"' and not s[sep:i].strip():
                in_d = True
            elif ch == "'" and not s[sep:i].strip():
                in_s = True
            else:
                if (ch in ":,[{"
                        or (ch == "-" and not s[sep:i].strip()
                            and s[i + 1:i + 2] in (" ", "\t", ""))):
                    sep = i + 1
            i += 1
        return '"' if in_d else ("'" if in_s else "")

    # Quoted keys are legal YAML in block mappings just as in flow maps —
    # `"version": 1` decodes to the same key as `version: 1`.
    key_re = re.compile(
        # Plain-scalar keys may contain a mid-word apostrophe (`author's`) —
        # but may NOT start with one: a leading quote opens a quoted scalar,
        # so `- 'setup: done'` is the string 'setup: done', not key 'setup.
        # The quoted alternatives are tried first, so a quoted key still
        # parses ('key': v). The plain alternative accepts every character
        # YAML allows in a plain scalar key — `rollout/phase`, `a+b`, `x=y`
        # are all legal keys — excluding only the indicator characters that
        # can never open one (- ? : , [ ] { } # & * ! | > ' " % @ `) and
        # whitespace. A ':' may appear INSIDE the key when not followed by
        # whitespace — `rollout:phase: true` keys on `rollout:phase`
        # (PyYAML agrees). '#' can't appear at all (comment territory).
        r"^(\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*'"
        # A leading `-`/`?` is an indicator only when followed by space —
        # `-x: v` and `?x: v` are legal plain keys (PyYAML agrees). `#`
        # mid-token is plain content too (`rollout#phase` — a comment
        # needs a preceding space, which the tail's \s exclusion
        # already rules out) (Codex on vendored-resolver review).
        r"|(?:[-?](?=\S)|[^\s?:,\[\]{}#&*!|>'\"%@`-])"
        r"(?:[^\s\[\]{},:]|:(?=\S))*)"
        # The ':' separates a key only when followed by spaces or EOL — a
        # tab is not a separator (`key:\tv` is a ScannerError in PyYAML).
        # re.S: a folded multiline quoted value can carry a literal '\n'.
        r" *:(?: +(.*)|)$",
        re.S)

    lines = []
    raw_lines = text.splitlines()
    # Whether the document's last line carries a line break — a `|+`/`>+`
    # block whose final content line ends at an unterminated EOF must not
    # gain a phantom terminator that splitlines() can no longer see.
    last_term = not text or text[-1] in "\n\r"
    li = 0
    block_indent = None    # set: deeper lines are literal block content
    content_indent = None  # the block's dedent level (first content line)
    pending_ws = []        # leading all-spaces lines awaiting content_indent
    seen_doc_start = False

    def flush_pending_ws():
        # Leading all-spaces lines are blank — unless one sits deeper than
        # the first real content line, which is an error in YAML ("a leading
        # empty line may not be more indented than the first non-empty line").
        for pi, pt in pending_ws:
            if content_indent is not None and pi > content_indent:
                raise ValueError(
                    "leading empty line deeper than block content")
            lines.append((block_indent + 1, "", pt))
        pending_ws.clear()

    while li < len(raw_lines):
        raw = raw_lines[li]
        term = li < len(raw_lines) - 1 or last_term
        li += 1
        if block_indent is not None:
            # Inside a `|`/`>` block scalar — content is literal: '#' lines
            # are NOT comments and blank lines are content too. The block
            # ends at the first non-blank line no deeper than the key.
            if raw[:1] == "\t":
                # A tab can never start a token — PyYAML ScannerError, even
                # inside a block scalar's leading whitespace.
                raise ValueError("tab cannot start a block-scalar line")
            ind = len(raw) - len(raw.lstrip(" "))
            if raw[ind:]:
                if (raw[ind:ind + 1] == "\t"
                        and content_indent is not None
                        and ind < content_indent):
                    # A tab in the indentation region can never start a
                    # token — PyYAML ScannerError. Once the content
                    # indent is established a tab AT/AFTER it is content
                    # (`  \tb` -> `\tb`), and a tab-led first content
                    # line (`  \ta`) makes the tab content itself.
                    raise ValueError("tab in block-scalar indentation")
                # A comment line deeper than the key ends the block when it
                # sits shallower than the established content indent (or,
                # before any content, shallower than a deeper whitespace
                # line already seen) — the line itself stays a comment,
                # not content. At/above the content indent it is literal.
                comment_ends = (
                    ind > block_indent
                    and raw[ind:].startswith("#")
                    and ind < (content_indent
                               if content_indent is not None
                               else max((pi for pi, _ in pending_ws),
                                        default=block_indent + 1)))
                # Non-blank — indentation is the leading SPACES only; a tab
                # after the spaces is content, not a token start.
                if ind > block_indent and not comment_ends:
                    if content_indent is None:
                        content_indent = ind
                        flush_pending_ws()
                    if ind < content_indent:
                        # Less indented than the first content line but
                        # deeper than the key — invalid YAML, not quieter
                        # content.
                        raise ValueError(
                            "inconsistent block scalar indentation")
                    # YAML dedents block content by the first line's
                    # indent — deeper lines keep their extra (relative)
                    # indentation, and trailing spaces are literal
                    # content too.
                    lines.append((ind, raw[content_indent:], term))
                    continue
            else:
                # Whitespace-only line (all spaces — a tab already raised).
                # A blank line NEVER ends a block, whatever its indent.
                if content_indent is None:
                    # BEFORE the first content line its validity depends on
                    # the dedent level the first content line will set —
                    # defer the decision.
                    pending_ws.append((ind, term))
                elif ind > content_indent:
                    # Interior whitespace-only line deeper than the dedent
                    # level — its excess spaces are significant content.
                    lines.append((ind, raw[content_indent:], term))
                else:
                    lines.append((block_indent + 1, "", term))
                continue
            flush_pending_ws()
            block_indent = None
            content_indent = None
        if not raw.strip() or raw.lstrip().startswith("#"):
            # Blank lines and comments are invisible to structure, but NOT
            # to a plain-scalar continuation: a blank line folds to '\n'
            # ('x:\n  a\n\n  b' -> 'a\nb') while a comment line ENDS the
            # scalar ('x: a\n# c\n  b' is a PyYAML error). Blanks emit ""
            # and comments emit "\x00" so parse can tell them apart; both
            # carry their own indent so a stray ind can't reshape the doc.
            kind = "" if not raw.strip() else "\x00"
            lines.append(
                (len(raw) - len(raw.lstrip(" ")), kind, term))
            continue
        rstripped = raw.rstrip()
        body = strip_comment(rstripped)
        if not body.strip():
            continue
        # An inline comment still ENDS the scalar it trails — `k: v # c`
        # followed by a deeper `more` line is a PyYAML error, not the
        # value 'v more'. Mark the boundary the same way a standalone
        # comment does, so a later continuation can't fold across it
        # (Devin on vendored-resolver review).
        inline_comment = len(body) != len(rstripped)
        # Single-document markers: exactly one leading `---` is boilerplate;
        # an EMPTY first document still counts, so a second `---` is a new
        # document and raises. `...` ends the document — anything after it
        # is trailing garbage. Markers count ONLY at column zero — an
        # indented `---` is scalar content, not a document boundary.
        if body == body.lstrip() and body.strip() == "---":
            if (seen_doc_start
                    or any(ln[1] not in ("", "\x00") for ln in lines)):
                raise ValueError(
                    "multiple YAML documents are not supported")
            seen_doc_start = True
            continue
        if (body == body.lstrip() and body.strip().startswith("---")
                and body.strip()[3] in " \t"):
            # `--- <node>` — the root node may share the marker line
            # (`--- {version: 1, ...}`). The marker still counts as the
            # document start; the remainder parses as the line's content.
            if (seen_doc_start
                    or any(ln[1] not in ("", "\x00") for ln in lines)):
                raise ValueError(
                    "multiple YAML documents are not supported")
            seen_doc_start = True
            body = body.strip()[3:].strip()
            if not body:
                continue
            if body.startswith("- ") or body == "-":
                # `--- - 1` — a seq entry directly on the marker line is a
                # ScannerError in PyYAML, not a document.
                raise ValueError(
                    "sequence entries are not allowed on a '---' line")
            if key_re.match(body):
                # `--- key: v` — the marker line's node must be COMPLETE:
                # a flow collection, scalar, or block-scalar indicator. A
                # block mapping entry cannot share the `---` line — PyYAML
                # raises "mapping values are not allowed here".
                raise ValueError(
                    "mapping entries are not allowed on a '---' line")
        if body == body.lstrip() and body.strip() == "...":
            for rest in raw_lines[li:]:
                if rest.strip() and not rest.lstrip().startswith("#"):
                    raise ValueError("content after document end '...'")
            break
        # A quoted scalar may continue on deeper lines — YAML folds the
        # break to one space and strips the continuation's indent; a blank
        # continuation line folds to a real '\n' (the space join resumes
        # only after a non-blank line). Consumed lines are literal inside
        # the quote — '#'/indents carry no syntax there.
        while open_quote(body) and li < len(raw_lines):
            nxt = raw_lines[li]
            li += 1
            # In a double-quoted scalar an ODD-length run of trailing
            # backslashes escapes the line break itself: the last '\' is
            # consumed and the continuation joins with NO separator. An
            # even run is an escaped backslash then an ordinary folded
            # break ('a\\\n  b' -> 'a\\ b'). Single-quoted scalars have
            # no escapes — '\' is literal there.
            if (open_quote(body) == '"'
                    and (len(body) - len(body.rstrip("\\"))) % 2 == 1):
                body = body[:-1]
                if nxt.strip():
                    body += nxt.strip()
                else:
                    body += "\n"
            elif nxt.strip():
                body += ("" if body.endswith("\n") else " ") + nxt.strip()
            else:
                body += "\n"
        if not open_quote(body):
            # Once the quote closes, the rest of that line regains YAML
            # syntax — a trailing comment must come off (it is text, not
            # scalar content), while a '#' inside the folded quote stays.
            body = strip_comment(body)
        # A flow collection may continue on deeper lines — fold each
        # (comment-stripped) line in with one space until the brackets
        # balance. Folding is gated on the VALUE actually opening a
        # collection: a '[' or '{' inside a plain scalar ('description:
        # Use [ to open') is ordinary text, not a bracket to balance.
        value = body.lstrip()
        seq_item = value[:1] == "-"
        if seq_item:
            value = value[1:].lstrip()
        fold = value[:1] in "[{"
        if not fold:
            ci = map_colon(value)
            if ci != -1:
                fold = value[ci + 1:].lstrip()[:1] in "[{"
        if fold:
            while flow_depth(body) > 0 and li < len(raw_lines):
                part = strip_comment(raw_lines[li].strip())
                li += 1
                if part.strip():
                    body += " " + part
            if flow_depth(body) != 0:
                raise ValueError("unterminated flow collection")
        indent = len(body) - len(body.lstrip(" "))
        if body[indent:indent + 1] == "\t":
            # Only spaces may indent — a tab can never start a token.
            raise ValueError("tab indentation is not supported")
        # A lone `|`/`>` on the line AFTER an empty value (`key:`, `-`,
        # `- key:`) still opens a block scalar — scoped by the KEY's
        # indent (or the item's key column for `- key:`), not by the
        # indicator line's own column. Emit a \x01-tagged header at the
        # effective block indent so parse treats it as block content; a
        # bare `|` at document root works the same way.
        lone_ind = BLOCK_IND_RE.fullmatch(body.lstrip())
        if lone_ind:
            # The preceding line for block discovery is the last REAL
            # line — blank/comment markers between `x:` and the `|` do
            # not detach it.
            prev = next((ln for ln in reversed(lines)
                         if ln[1] not in ("", "\x00")), None)
            # `key: # note` strips to `key: ` — the emptiness test must
            # ignore the whitespace strip_comment left after the colon.
            if (prev is None
                    or (prev[0] <= indent
                        and (prev[1].rstrip() == "-"
                             or prev[1].rstrip().endswith(":")))):
                block_indent = (prev[0] + 2
                                if prev is not None
                                and prev[1].startswith("- ")
                                else (prev[0] if prev is not None
                                      else indent))
                lines.append(
                    (block_indent, "\x01" + body.lstrip(), True))
                d = re.search(r"[1-9]", lone_ind.group(0))
                content_indent = (block_indent + int(d.group(0))
                                  if d else None)
                continue
        lines.append((indent, body.lstrip(), True))
        # A `|`/`>` value opens a literal block on the deeper lines that
        # follow — `- |`/`- key: |` seq items too (the value after the dash
        # is the indicator itself). The block's scope differs: `key: |`
        # content must sit deeper than the KEY (the key's column in a
        # mapping, or the item's logical indent+2 for `- key: |` — a `tag:`
        # sibling at that level is a key, not content); a bare `- |`
        # scalar item is scoped by the dash's own indent — any deeper
        # line is content, matching PyYAML. An explicit digit (`|2-`)
        # fixes the dedent level at block_indent + d instead of the first
        # content line's indent.
        bci = map_colon(value)
        # The ':' separator only counts when followed by a space or EOL —
        # `key:|`/`key:\t|` are not `key: <indicator>` pairs at all.
        bind = (
            BLOCK_IND_RE.fullmatch(value[bci + 1:].strip())
            if bci != -1 and value[bci + 1:bci + 2] in (" ", "")
            else (None if bci != -1 else BLOCK_IND_RE.fullmatch(value)))
        if inline_comment and not bind:
            # `ref: |- # pin` is legal — the comment trails the indicator
            # and deeper lines are still block content, so the marker
            # must not terminate them (Codex on vendored-resolver review).
            lines.append((indent, "\x00", True))
        if bind:
            block_indent = (indent + 2
                            if seq_item and bci != -1 else indent)
            d = re.search(r"[1-9]", bind.group(0))
            content_indent = (block_indent + int(d.group(0))
                              if d else None)

    if block_indent is not None:
        # A block scalar running to EOF — deferred whitespace-only lines
        # still belong to it (all blank when no content line ever came).
        flush_pending_ws()

    pos = [0]

    def key_of(tok: str):
        return scalar(tok) if tok[:1] in "\"'" else tok

    # "" = blank-line marker, "\x00" = comment marker — both invisible to
    # structure but load-bearing inside a plain-scalar continuation.
    def skip_markers():
        while pos[0] < len(lines) and lines[pos[0]][1] in ("", "\x00"):
            pos[0] += 1

    def block_marker():
        """Consume a \x01-tagged lone-indicator header + its content lines.

        The header carries the effective block indent as its tuple indent —
        content is every line deeper than that."""
        bi, ind = lines[pos[0]][0], lines[pos[0]][1][1:]
        pos[0] += 1
        vals = []
        while (pos[0] < len(lines) and lines[pos[0]][0] > bi
               and lines[pos[0]][1] != "\x00"):
            vals.append((lines[pos[0]][1], lines[pos[0]][2]))
            pos[0] += 1
        return block_scalar(ind, vals)

    def fold_scalar(acc, threshold):
        """Fold plain-scalar continuation lines into acc.

        Non-key content deeper than `threshold` joins with one space.
        A blank ("") line folds to a real '\n' — but only when content
        follows it (trailing blanks before the scalar ends are dropped).
        A "\x00" comment line ENDS the scalar (PyYAML: the comment breaks
        the continuation, so a following indented line is an error).
        A key-shaped line in the continuation region is 'mapping values
        are not allowed here'."""
        pending_nl = 0
        while pos[0] < len(lines):
            txt = lines[pos[0]][1]
            if txt == "":
                pending_nl += 1
                pos[0] += 1
                continue
            if txt == "\x00" or lines[pos[0]][0] <= threshold:
                break
            if key_re.match(txt):
                raise ValueError("mapping values are not allowed here")
            acc = (str(acc) + "\n" * pending_nl
                   + ("" if pending_nl or str(acc).endswith("\n")
                      else " ") + txt)
            pending_nl = 0
            pos[0] += 1
        return acc

    def flow_items(inner: str) -> list[str]:
        # Split a flow list's item text on top-level commas only — a comma
        # inside a quoted scalar or a nested flow belongs to the item.
        items, depth = [], 0
        in_s = in_d = esc = False
        start = sep = 0
        for i, ch in enumerate(inner):
            if esc:
                esc = False
            elif in_d and ch == "\\":
                esc = True
            elif in_d and ch == '"':
                in_d = False
            elif in_s and ch == "'":
                if inner[i + 1:i + 2] == "'":
                    esc = True  # '' escape — skip the second quote too
                else:
                    in_s = False
            elif ch == '"' and not in_s and not inner[sep:i].strip():
                # Quotes only open a quoted region at an item boundary — a
                # " inside an already-started plain scalar is plain text.
                # `sep` tracks the most recent structural opener/comma at
                # ANY depth, so a quote right after `[` or a nested `,`
                # opens a region too.
                in_d = True
            elif ch == "'" and not in_d and not inner[sep:i].strip():
                # Same for ': YAML allows apostrophes in plain scalars, so
                # `editor's-tool` mid-item must not swallow the comma.
                in_s = True
            elif not in_s and not in_d:
                if ch in "[{":
                    depth += 1
                    sep = i + 1
                elif ch in "]}":
                    depth -= 1
                elif ch == ":":
                    sep = i + 1
                elif ch == ",":
                    sep = i + 1
                    if depth == 0:
                        items.append(inner[start:i])
                        start = i + 1
        items.append(inner[start:])
        return items

    def scalar(tok: str):
        tok = tok.strip()
        if not tok:
            raise ValueError("empty scalar")
        if tok.startswith("[") and tok.endswith("]"):
            inner = tok[1:-1].strip()
            if not inner:
                return []
            items = flow_items(inner)
            # A trailing comma is legal YAML — the text after it is empty,
            # not an item. A bare empty item mid-list still fails closed.
            if not items[-1].strip():
                items = items[:-1]
            return [scalar(p) for p in items]
        if tok == "{}":
            return {}
        if tok == "[]":
            return []
        if tok.startswith("{") and tok.endswith("}"):
            # Flow map — `{k: v, ...}`; keys are bare scalars in the
            # supported subset (quoted keys stay fail-closed).
            out_map: dict = {}
            map_items = flow_items(tok[1:-1].strip())
            if map_items and not map_items[-1].strip():
                map_items = map_items[:-1]  # legal trailing comma
            for item in map_items:
                item = item.strip()
                # Quoted keys take JSON form (`"k":v` — no space needed);
                # a PLAIN key's ':' only separates when followed by
                # whitespace or the item's end — `{key:v}` is the single
                # scalar key 'key:v' in YAML, not a mapping.
                m = re.match(
                    r"^(\"(?:[^\"\\]|\\.)*\"|'(?:[^']|'')*')\s*:(.*)$",
                    item, re.S)
                if m:
                    key = scalar(m.group(1))
                    val_tok = m.group(2)
                else:
                    # A plain key is everything up to the ':' separator —
                    # any character except the flow indicators ([ ] { } ,
                    # and the separator itself). `rollout/phase: true` and
                    # `a:b: v` (key 'a:b') are legal YAML; `{key:v}` still
                    # fails to match here because its ':' is followed by
                    # 'v', not whitespace/EOL.
                    m = re.match(
                        r"^([^\[\]{},]+?)\s*:(?:\s+(.*)|)$",
                        item, re.S)
                    if not m:
                        raise ValueError(
                            f"unsupported flow-map item {item!r}")
                    key, val_tok = m.group(1).strip(), m.group(2)
                    if not key:
                        raise ValueError(
                            f"unsupported flow-map item {item!r}")
                if key in out_map:
                    raise ValueError(
                        f"duplicate key {key!r} in flow map")
                out_map[key] = (None if val_tok is None
                                or not val_tok.strip()
                                else scalar(val_tok))
            return out_map
        if tok[0] == '"':
            if not (len(tok) > 1 and tok.endswith('"')):
                raise ValueError(f"unterminated quoted scalar {tok!r}")
            return _dq_decode(tok[1:-1])
        if tok[0] == "'":
            if not (len(tok) > 1 and tok.endswith("'")):
                raise ValueError(f"unterminated quoted scalar {tok!r}")
            return tok[1:-1].replace("''", "'")
        # PyYAML numeric grammar — the resolver's own regexes verbatim.
        # Ints: binary `0b`, legacy `0…` octal, decimal, hex `0x`,
        # sexagesimal `1:2:3` — `0o`/`0X`/`0B` are strings. Floats: the
        # mantissa MUST carry a `.` (so `1e3`/`1e+3` stay strings), the
        # exponent sign is mandatory, `.inf`/`.Inf`/`.INF` are signed,
        # `.nan`/`.NaN`/`.NAN` unsigned (`.Nan`, `-.nan` stay strings).
        sign = -1 if tok[:1] == "-" else 1
        if re.fullmatch(r"[-+]?0b[0-1_]+", tok):
            return sign * int(tok.lstrip("+-").replace("_", ""), 2)
        if re.fullmatch(r"[-+]?0[0-7_]+", tok):
            return sign * int(tok.lstrip("+-").replace("_", ""), 8)
        if re.fullmatch(r"[-+]?(?:0|[1-9][0-9_]*)", tok):
            return sign * int(tok.lstrip("+-").replace("_", ""))
        if re.fullmatch(r"[-+]?0x[0-9a-fA-F_]+", tok):
            return sign * int(tok.lstrip("+-").replace("_", ""), 16)
        if re.fullmatch(r"[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+", tok):
            v = 0
            for part in tok.lstrip("+-").split(":"):
                v = v * 60 + int(part.replace("_", ""))
            return sign * v
        if re.fullmatch(
                r"[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?"
                r"|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?", tok):
            return sign * float(tok.lstrip("+-").replace("_", ""))
        if re.fullmatch(r"[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*",
                        tok):
            # Every field but the LAST is scaled 60^k — the final field
            # stays at unit scale: `1:20.5` = 80.5, `1:02:03.5` = 3723.5
            # (PyYAML's constructor; consumer review of the vendored resolver).
            v = 0.0
            for part in tok.lstrip("+-").split(":"):
                v = v * 60 + float(part.replace("_", ""))
            return sign * v
        if tok.lstrip("+-") in (".inf", ".Inf", ".INF"):
            return math.inf * sign
        if tok in (".nan", ".NaN", ".NAN"):
            return math.nan
        # YAML 1.1 booleans/nulls — PyYAML's resolver regexes accept only
        # lower/Title/UPPER spellings (yes|Yes|YES|…), NOT arbitrary case:
        # `tRuE` and `nUll` stay strings (Devin on #123). Single-letter
        # y/n stay strings too. `requires_scripts: off` still reads False.
        if tok in ("true", "True", "TRUE",
                   "yes", "Yes", "YES", "on", "On", "ON"):
            return True
        if tok in ("false", "False", "FALSE",
                   "no", "No", "NO", "off", "Off", "OFF"):
            return False
        if tok in ("null", "Null", "NULL", "~"):
            return None
        if tok[0] in "[{|>&!%@`":
            raise ValueError(f"unsupported scalar {tok!r}")
        if re.search(r":(?:\s|$)", tok):
            # `a: b` inside a plain scalar is a nested mapping value —
            # PyYAML scanner error, never text ('description: foo: bar').
            raise ValueError(
                f"mapping values are not allowed in a plain scalar: {tok!r}")
        return tok

    def block_scalar(indicator: str, vals: list) -> str:
        # `vals` is (content, terminated) per line — `terminated` is False
        # only for a last line that reached an unterminated EOF, so `|+`/
        # `>+` don't invent a break the source did not carry.
        #
        # Literal `|` joins lines verbatim. Folded `>`: a break between
        # two ordinary non-blank lines becomes a space; every blank line
        # contributes one '\n', but an interior blank followed by an
        # ordinary line shares the break already emitted before it
        # (a\n\nb -> 'a\nb') — it keeps its own only when it is leading,
        # follows a blank or more-indented line, or precedes a blank or
        # more-indented line or the block's end. Breaks adjacent to
        # more-indented lines (still leading-space after dedent) stay
        # newlines. Chomping: `x-` strips trailing newlines, `x+` keeps
        # them all, plain `x` clips to exactly one — and an all-blank
        # block clips to "" (trailing blanks are chomped first).
        if indicator.startswith(">"):
            parts: list[str] = []
            last = len(vals) - 1
            # Whether the nearest non-blank line before the current blank
            # run is an ORDINARY line (not more-indented). The last blank
            # of an interior run shares the break the run-start's line
            # break already supplied; blanks after a more-indented line
            # or at the start of the block keep their own.
            prev_nb_ordinary = False
            for i, (v, term) in enumerate(vals):
                brk = "\n" if term else ""
                if not v:
                    nxt = vals[i + 1][0] if i < last else None
                    nxt_ordinary = bool(nxt) and nxt[:1] not in " \t"
                    if not (nxt_ordinary and prev_nb_ordinary):
                        parts.append(brk)
                else:
                    parts.append(v)
                    if i == last:
                        parts.append(brk)
                    elif not vals[i + 1][0] or v[:1] in " \t" \
                            or vals[i + 1][0][:1] in " \t":
                        parts.append("\n")
                    else:
                        parts.append(" ")
                    prev_nb_ordinary = v[:1] not in " \t"
            text = "".join(parts)
        else:
            text = "".join(v + ("\n" if t else "") for v, t in vals)
        if "-" in indicator[1:]:
            return text.rstrip("\n")
        if "+" in indicator[1:]:
            return text
        # Clip: one trailing break iff the last non-blank content line was
        # actually terminated — `x: |\n  a` (unterminated EOF) yields 'a',
        # while `x: |\n  a\n  ` still yields 'a\n' (a's own break).
        stripped = text.rstrip("\n")
        if not stripped:
            return ""
        last_nl = next((t for v, t in reversed(vals) if v), False)
        return stripped + ("\n" if last_nl else "")

    def parse(indent: int):
        if lines[pos[0]][0] != indent:
            raise ValueError("inconsistent indentation")
        first = lines[pos[0]][1]
        if first.startswith("\x01"):
            # Document rooted at a lone `|`/`>` block scalar.
            return block_marker()
        if first == "-" or first.startswith("- "):
            seq = []
            while pos[0] < len(lines):
                if lines[pos[0]][1] in ("", "\x00"):
                    pos[0] += 1
                    continue
                if (lines[pos[0]][0] != indent
                        or not (lines[pos[0]][1] == "-"
                                or lines[pos[0]][1].startswith("- "))):
                    break
                item = lines[pos[0]][1][1:].lstrip()
                pos[0] += 1
                if not item:
                    skip_markers()
                    if (pos[0] < len(lines)
                            and lines[pos[0]][1].startswith("\x01")):
                        seq.append(block_marker())
                    elif (pos[0] < len(lines)
                          and lines[pos[0]][0] > indent):
                        nxt = lines[pos[0]][1]
                        if (key_re.match(nxt) or nxt == "-"
                                or nxt.startswith("- ")):
                            seq.append(parse(lines[pos[0]][0]))
                        else:
                            # `-` bare item + deeper text — the node may be
                            # a flow collection (`-\n  {k: v}`), a quoted
                            # scalar, or folded plain text. scalar() handles
                            # all three: flow/quoted decode, plain text
                            # returns as-is, `5`/`yes` keep their type.
                            acc = lines[pos[0]][1]
                            pos[0] += 1
                            seq.append(
                                scalar(fold_scalar(acc, indent)))
                            skip_markers()
                            if (pos[0] < len(lines)
                                    and lines[pos[0]][0] > indent):
                                raise ValueError(
                                    "nested structure after scalar")
                    else:
                        seq.append(None)
                    continue
                if BLOCK_IND_RE.fullmatch(item):
                    # `- |` — the scalar item's block is every line deeper
                    # than the dash itself (how the preprocessor scoped
                    # it, and how PyYAML reads it). A comment marker ends
                    # the block — comments are not content.
                    vals = []
                    while (pos[0] < len(lines)
                           and lines[pos[0]][0] > indent
                           and lines[pos[0]][1] != "\x00"):
                        vals.append((lines[pos[0]][1], lines[pos[0]][2]))
                        pos[0] += 1
                    seq.append(block_scalar(item, vals))
                    continue
                km = key_re.match(item)
                if km:
                    d = {}
                    ikey = key_of(km.group(1))
                    iv = km.group(2)
                    if iv is not None and not iv.strip():
                        iv = None  # `- key: # comment` — no scalar value
                    if iv is not None and BLOCK_IND_RE.fullmatch(
                            iv.strip()):
                        # `- key: |` — same indent+2 block scoping as `- |`.
                        vals = []
                        while (pos[0] < len(lines)
                               and lines[pos[0]][0] > indent + 2
                               and lines[pos[0]][1] != "\x00"):
                            vals.append((lines[pos[0]][1], lines[pos[0]][2]))
                            pos[0] += 1
                        d[ikey] = block_scalar(iv.strip(), vals)
                    elif iv is not None:
                        # A multiline plain scalar folds each continuation
                        # line DEEPER THAN THE KEY'S COLUMN (indent+2) into
                        # the value — a sibling key sits AT indent+2.
                        d[ikey] = fold_scalar(scalar(iv), indent + 2)
                    else:
                        skip_markers()
                        if (pos[0] < len(lines)
                                and lines[pos[0]][1].startswith("\x01")):
                            d[ikey] = block_marker()
                        elif (pos[0] < len(lines)
                              and lines[pos[0]][0] > indent):
                            ni, nxt = lines[pos[0]][0], lines[pos[0]][1]
                            if ((nxt == "-" or nxt.startswith("- "))
                                    and ni >= indent + 2):
                                # `- key:` + `- x` at the key column or
                                # deeper — a nested seq value.
                                d[ikey] = parse(ni)
                            elif ni > indent + 2:
                                if key_re.match(nxt):
                                    d[ikey] = parse(ni)
                                else:
                                    # `- key:` + deeper plain text — a
                                    # folded scalar; a leftover at or below
                                    # the key column is a sibling (or an
                                    # orphan the sibling loop rejects).
                                    acc = nxt
                                    pos[0] += 1
                                    # Still a typed node — `- key:\n    1`
                                    # is int 1, not '1'.
                                    d[ikey] = scalar(
                                        fold_scalar(acc, indent + 2))
                            else:
                                # Key at the item's key column — a
                                # sibling, not the value.
                                d[ikey] = None
                        else:
                            d[ikey] = None
                    while pos[0] < len(lines):
                        if lines[pos[0]][1] in ("", "\x00"):
                            pos[0] += 1
                            continue
                        if lines[pos[0]][0] <= indent:
                            break
                        more = parse(lines[pos[0]][0])
                        if not isinstance(more, dict):
                            raise ValueError("nested sequence inside item map")
                        dup = d.keys() & more.keys()
                        if dup:
                            raise ValueError(
                                f"duplicate key {sorted(dup)[0]!r}")
                        d.update(more)
                    seq.append(d)
                else:
                    # `- foo` plain item folds any deeper continuation
                    # line into the scalar (deeper than the DASH's indent).
                    seq.append(fold_scalar(scalar(item), indent))
            return seq
        out = {}
        while pos[0] < len(lines):
            if lines[pos[0]][1] in ("", "\x00"):
                pos[0] += 1
                continue
            if lines[pos[0]][0] != indent:
                break
            km = key_re.match(lines[pos[0]][1])
            if not km:
                raise ValueError(f"unsupported line {lines[pos[0]][1]!r}")
            k, v = key_of(km.group(1)), km.group(2)
            # `key: # comment` strips to `key: ` — a whitespace-only value
            # is NO value (a nested block or null follows), not an empty
            # scalar.
            if v is not None and not v.strip():
                v = None
            if k in out:
                # Duplicate keys silently keep the last value in YAML — a
                # manifest that states a ref twice must be a parse error,
                # not a coin flip on which value won.
                raise ValueError(f"duplicate key {k!r}")
            pos[0] += 1
            if v is not None:
                if BLOCK_IND_RE.fullmatch(v.strip()):
                    # Block scalar: every deeper-indented line is literal
                    # content (even lines shaped like keys or seq items).
                    # A comment marker ends the block.
                    vals = []
                    while (pos[0] < len(lines)
                           and lines[pos[0]][0] > indent
                           and lines[pos[0]][1] != "\x00"):
                        vals.append((lines[pos[0]][1], lines[pos[0]][2]))
                        pos[0] += 1
                    out[k] = block_scalar(v.strip(), vals)
                else:
                    # A plain scalar continues on deeper lines — YAML
                    # folds them with one space (a blank line folds to
                    # '\n'). A leftover deeper line afterwards is mixed
                    # content: reject.
                    out[k] = fold_scalar(scalar(v), indent)
                    skip_markers()
                    if (pos[0] < len(lines) and lines[pos[0]][0] > indent):
                        raise ValueError("nested structure after scalar value")
            else:
                skip_markers()
            if v is None and (pos[0] < len(lines)
                              and lines[pos[0]][1].startswith("\x01")):
                out[k] = block_marker()
            elif v is None and (pos[0] < len(lines)
                                and lines[pos[0]][0] == indent
                                and (lines[pos[0]][1] == "-"
                                     or lines[pos[0]][1]
                                     .startswith("- "))):
                # Indentationless block sequence: `key:` followed by `-`
                # items at the SAME indent is valid YAML (yaml.dump emits
                # it). The seq parser stops at the next non-dash line, so
                # sibling mapping keys are not consumed.
                out[k] = parse(indent)
            elif v is None and pos[0] < len(lines) and lines[pos[0]][0] > indent:
                # `key:` empty followed by deeper plain text is a folded
                # scalar in YAML; a deeper key/seq is a nested structure.
                # `- `-shaped lines only open a sequence in FIRST position
                # — inside a scalar continuation they are literal text.
                if (key_re.match(lines[pos[0]][1])
                        or lines[pos[0]][1] == "-"
                        or lines[pos[0]][1].startswith("- ")):
                    out[k] = parse(lines[pos[0]][0])
                else:
                    acc = lines[pos[0]][1]
                    pos[0] += 1
                    if acc[:1] in "[{\"'":
                        # A deeper flow collection or quoted scalar IS the
                        # value — `requires:\n  [{plugin: ...}]` parses the
                        # list, it is not folded plain text.
                        out[k] = scalar(acc)
                    else:
                        # The scalar's first line sets the content column
                        # but continuations fold at any depth past the
                        # KEY's own indent (`x:\n  a\n a` -> 'a a'). A
                        # next-line scalar is still a typed node —
                        # `version:\n  1` is int 1, `...\n  on` is True —
                        # so the folded text goes through scalar() like
                        # an inline value.
                        out[k] = scalar(fold_scalar(acc, indent))
                    skip_markers()
                    if (pos[0] < len(lines)
                            and lines[pos[0]][0] > indent):
                        raise ValueError("nested structure after scalar")
            elif v is None:
                out[k] = None
        return out

    if not lines:
        return {}
    skip_markers()
    if pos[0] == len(lines):
        return {}
    if lines[pos[0]][1][:1] in "[{":
        # A whole-document flow collection — e.g. frontmatter written as a
        # single `{k: v}` line — parses through scalar directly.
        if any(ln[1] not in ("", "\x00") for ln in lines[pos[0] + 1:]):
            raise ValueError("trailing unparseable structure")
        return scalar(lines[pos[0]][1])
    root = parse(lines[pos[0]][0])
    skip_markers()
    if pos[0] != len(lines):
        raise ValueError("trailing unparseable structure")
    return root


def _yaml_load(text: str):
    """One YAML grammar in every environment: the restricted _mini_yaml
    subset — the vendored resolver has no runtime deps and parses the same
    installed set whether or not PyYAML happens to be present. Richer YAML
    fails closed, never parses differently. A single leading UTF-8 BOM is
    a signature, not content — Windows editors write one and PyYAML skips
    it; leaving it would corrupt the first key (Codex on
    vendored-resolver review)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return _mini_yaml(text)


def _frontmatter(src_bytes: bytes) -> dict:
    m = re.match(rb"\A---\s*\n(.*?)\n---\s*\n", src_bytes, re.S)
    if not m:
        return {}
    try:
        fm = _yaml_load(m.group(1).decode("utf-8", errors="ignore")) or {}
    except Exception:
        # Frontmatter that fails to parse must not read as 'no deps declared' —
        # fail closed so the file is skipped rather than shipped half-gated.
        return {"_unparseable": True}
    return fm if isinstance(fm, dict) else {"_unparseable": True}


def declares_script_deps(src_bytes: bytes) -> bool:
    """True when the file's YAML frontmatter declares script dependencies —
    explicit metadata, since prose heuristics can't distinguish
    "run `scripts/x.py`" from "routing uses `scripts/x.py`"."""
    fm = _frontmatter(src_bytes)
    return fm.get("_unparseable", False) or any(
        fm.get(k) for k in SCRIPT_DEP_KEYS)


def declared_consumer_scripts(src_bytes: bytes) -> set[str]:
    """The set of script paths the file declares are consumer-repository
    provided (consumer_scripts: [...]) — every unbundled scripts/x.py
    invocation must be explicitly listed here to be exempt."""
    fm = _frontmatter(src_bytes)
    out: set[str] = set()
    for k in CONSUMER_SCRIPT_KEYS:
        v = fm.get(k)
        if isinstance(v, (list, tuple)):
            out |= {str(x) for x in v}
    return out


def script_dep_block(plugin_dir: Path, src_bytes: bytes,
                     pinned_scripts: set[str] | None = None,
                     pin_source: tuple[Path, str] | None = None) -> bool:
    """True when the file's script usage cannot run under a resolver install:
    a bundled plugin script (scripts/ isn't materialised), an explicit
    requires_scripts dep, or an unbundled invocation that isn't listed in
    consumer_scripts.

    Under a tag:/sha: pin, `pinned_scripts` carries the scripts/-relative
    paths the PINNED git tree holds — the worktree's is_file() would honour
    ignored/untracked plants and index-hidden deletions the pin never saw.
    `pin_source` = (registry_root, pinned_sha): content-aware gates then
    read the pinned OBJECT's bytes, not the worktree's (a skip-worktree
    edit must not flip a verdict the pin records — Devin on #11,
    round-33 review)."""
    # Content-aware gates probe files under the repo root while the scan
    # runs (Devin on #128, round-25 review).
    global _RESOLVE_ROOT, _PIN_SOURCE
    _RESOLVE_ROOT = plugin_dir
    if pin_source is not None:
        root, sha = pin_source
        try:
            prefix = plugin_dir.relative_to(root).as_posix() + "/"
        except ValueError:
            prefix = ""
        _PIN_SOURCE = (root, sha, prefix)
    try:
        return _script_dep_block(plugin_dir, src_bytes, pinned_scripts)
    finally:
        _RESOLVE_ROOT = None
        _PIN_SOURCE = None


def _script_dep_block(plugin_dir: Path, src_bytes: bytes,
                      pinned_scripts: set[str] | None = None) -> bool:
    sdir = plugin_dir / "scripts"
    declared = declared_consumer_scripts(src_bytes)
    # A POSIX backslash-newline continuation is part of one logical
    # command — remove it up front or `python3 \` + `scripts/x.py` on the
    # next line never matches the invocation regex. The join must be
    # quote- and parity-aware: inside single quotes a backslash is
    # literal, and an even run's last backslash is itself escaped — in
    # both cases the newline still ends the command, and joining anyway
    # would fuse two separate commands' arguments into one window.
    scan = _join_continuations(src_bytes)
    for m in SCRIPT_REF.finditer(scan):
        # A single invocation may carry SEVERAL scripts/ arguments —
        # `bash scripts/first.sh scripts/second.sh` ends its regex match
        # at first.sh, but second.sh is just as much a dependency. Scan
        # the whole command region (bounded by UNQUOTED shell metachars
        # and word-start comments — quote-aware, so "a#b" hides nothing)
        # so every argument reaches the bundled/declared checks.
        window = _cmd_window(scan, m.start())
        # Each ref carries (declared alternatives, bundled probes): any
        # bundled probe hit means the dep is bundled (the resolver cannot
        # materialise scripts/); otherwise at least one declared
        # alternative must appear in consumer_scripts.
        refs: list[tuple[list[str], list[str]]] = []
        # Redirection targets are not dependencies — output/fd/heredoc
        # operators create the target or take a word (`>`, `>>`, `>|`,
        # `>&`, `&>`, `&>>`, `2>`, `<<`, `<<-`, `<<<`, `<&`). An input
        # redirect (`<`, `<>`) still counts — the command reads it.
        redir_spans = _redirection_target_spans(window)
        # Option operands are not invoked scripts — `--directory
        # scripts/site`, `-d scripts/site`, `-dscripts/site` name a
        # directory to serve. Applied to EXTENSIONLESS names only: an
        # operand with a script extension could still be an input file
        # (`--input scripts/data.py`), so it stays gated (fail-closed).
        opt_spans = _option_value_spans(window)
        # Literal text is not an invocation. The match's window starts at
        # the interpreter keyword, so `echo "bash scripts/x.sh"` and
        # `# bash scripts/x.sh` would otherwise pin deps on arguments that
        # only print. `enclosing` is the full command containing the match;
        # a position past its end sits in the trailing comment _cmd_window
        # stopped at, and a head that cannot execute (`echo`, `printf`,
        # `cat`, `grep`, …) makes every argument literal (Devin on
        # vendored-resolver review).
        cs = _command_start(scan, m.start())
        enclosing = _cmd_window(scan, cs)
        # Literal text is not an invocation. `echo "bash scripts/x.sh"`,
        # `# bash scripts/x.sh`, `cat <<E … bash x.sh … E` (inert heredoc
        # bodies) and `$(echo bash x)` all only print or feed text; while
        # `$(bash x)`, `printf 'x' | sh`, `sh <<E` and `python <x.py`
        # DO run — _command_literal descends into each substitution's own
        # head and checks heredoc/pipe context to tell them apart.
        def literal(pos: int) -> bool:
            return _command_literal(scan, pos)

        # A scripts/ path only invokes when it IS the whole shell word —
        # `python -m scripts'-tools'` concatenates to `scripts-tools`, a
        # different argument (Codex on vendored review). Parens are
        # masked before word-splitting so a path inside `$(...)` splits
        # cleanly. A match inside a QUOTED operand still counts: the
        # quote's content is program/source text the command interprets
        # — `sh -c 'bash x'`, `ssh host 'bash x'`, `sed '1e bash x'`,
        # `awk 'BEGIN{system("bash x")}'` all execute what the quoted
        # argument says.
        enc_words = _shell_words(_mask_parens(enclosing))

        def word_member(epos: int, text: bytes) -> bool:
            w = next((w for w in enc_words if w[0] <= epos < w[1]), None)
            if w is None:
                return False
            raw = enclosing[w[0]:w[1]]
            # A word glued to a backtick delimiter is substitution
            # content, not a filename with a tick — `` `cat x` `` runs
            # `cat x` (Devin on #11, round-25c review).
            raw = raw.strip(b"`")
            if not raw:
                return False
            tw = _word_text(raw)
            # Input-redirect glue stays inside the word (`<scripts/x.py`,
            # `<>…`, `0<…`) — `python <scripts/x.py` reads the script —
            # and so does a TRAILING redirect (`scripts/x.py<in`). Strip
            # both before comparing (Devin on vendored-resolver review).
            # Separators QUOTED or escaped inside the word are literal
            # filename bytes — `'x.sh;safe'` names a different file
            # (Devin on #127, round-17 review).
            cand = _operand_text(raw)
            # `$PWD/scripts/x.py`/`${P}/…` and any deeper path tail still
            # names the script — only a bare-prefix concat like
            # `xscripts/` is rejected.
            if cand in (text, b"./" + text) or cand.endswith(b"/" + text):
                # A path inside an argv-wrapper's argv invokes only when
                # the wrapper reaches it — `flock --help sh x` prints
                # help and exits, and a wrapper's OWN operand
                # (`xargs -a scripts/list` is the arg-file, not argv)
                # is never exec'd (Codex on #1393, round-39 review).
                wi0 = enc_words.index(w)
                rdm = re.match(rb"^([0-9]*)(<<<|<<|<>|<&|<)", tw)
                if rdm is not None and rdm.group(1) in (b"", b"0") \
                        and not _has_expansion(raw):
                    # A `<`-glued word feeds fd0 only until a LATER
                    # redirect overrides or closes it — `split -n 1/1
                    # - <x.sh <&-`/`<<<y` never reads x.sh (Devin on
                    # #130/#12, round-49 review — verified live).
                    tgts0: dict = {}
                    _seg_head_args(enclosing, tgts0)
                    if tgts0.get(0) != tw[rdm.end():]:
                        return False
                whi = _effective_head(enc_words, enclosing)
                if whi is not None and whi < 0:
                    # A describe-only head never reaches a trailing
                    # command — `command -v sh x`, `ionice -p $$ sh x`,
                    # `taskset --pid $$ sh x`, `chrt -p $$ sh x` all
                    # read the words as query operands and exit
                    # (Codex on #1393, round-48 review — verified live).
                    return False
                if whi is not None and whi >= 0:
                    wkey = _command_key(
                        enclosing[enc_words[whi][0]:
                                  enc_words[whi][1]])
                    if (wi0 == whi
                            and _sudo_shell_tail(enc_words, enclosing,
                                                 whi)):
                        # A `sudo -s`/`--shell`/`-i`/`--login` tail is
                        # ONE `$SHELL -c` program string — the head
                        # word's text is a command (`sudo -s 'sh
                        # x.sh'` execs x.sh — Devin on #130/#1393,
                        # round-66 review, verified live).
                        return True
                    if wkey in _ARGV_PROGRAM_WRAPPERS:
                        if wkey == b"find":
                            span = _find_action_span(
                                enc_words, whi, wi0, enclosing)
                            if (span is None or _argv_wrap_start(
                                    enc_words, whi, enclosing) is None):
                                return False
                            # Inside the action argv only an exec
                            # position runs the path — argv[0] itself
                            # (`-exec x.sh`), an operand an interpreter
                            # reads as its script (`-exec sh x.sh`),
                            # or a program-text slot (`-exec sh -c x`)
                            # — `-exec echo x.sh` just prints the name
                            # (Devin on #1393, round-41 review —
                            # verified live).
                            s1, s2 = span
                            if wi0 == s1:
                                return True
                            # Resolve the action's EFFECTIVE head —
                            # `env bash x`, `timeout 5 bash x`,
                            # `sudo sh x` all reach the interpreter
                            # behind the wrapper (Devin/Codex/
                            # CodeRabbit on #130/#1393/#1959/#12,
                            # round-42 review — verified live:
                            # EXEC-RAN/TO-RAN).
                            sub = enc_words[s1:s2]
                            ahi = _effective_head(sub, enclosing)
                            if ahi is None or ahi < 0:
                                return False
                            if wi0 - s1 == ahi:
                                return True
                            akey = _command_key(
                                enclosing[sub[ahi][0]:sub[ahi][1]])
                            if akey in _NONEXEC_HEADS:
                                if akey in (b"split", b"csplit"):
                                    # split writes chunk FILES — the
                                    # operand is read, not printed, so
                                    # `-exec split x \; | sh` reaches
                                    # an EMPTY stdout (Devin on #130,
                                    # round-47 review — verified live).
                                    # But `-n K/N` emits the selected
                                    # chunk and `--filter CMD` execs
                                    # the operand's bytes through CMD
                                    # (`-exec split --filter=sh x \;`
                                    # runs x — Devin on #130,
                                    # round-47 — verified live).
                                    aargs = _argv_only(
                                        sub, enclosing, ahi + 1)
                                    afilt, afin, atout, _f, _anc = (
                                        _split_scan(akey, aargs))
                                    # `split IN PREFIX` — the word is
                                    # exec'd only as the INPUT operand
                                    # or inside the filter command; a
                                    # SECOND positional is the output
                                    # prefix — written to, never read
                                    # (`-exec split --filter=sh in x.sh`
                                    # writes x.sh* files — Devin on
                                    # #130, round-49 review — verified
                                    # live).
                                    if not (
                                            afin == cand
                                            or (afilt is not None
                                                and b"scripts/"
                                                in afilt)):
                                        return False
                                    if atout:
                                        return _pipe_to_exec(
                                            scan,
                                            cs + len(enclosing))
                                    if (afilt is not None
                                            and afilt
                                            not in (b"", b"-")
                                            and (afin != b"/dev/null"
                                                 or _anc)):
                                        fp5 = afilt.split(None, 1)
                                        ftok5 = (fp5[0]
                                                 if fp5 else b"")
                                        v5 = ("exec" if (
                                            b"$" in ftok5
                                            or b"`" in ftok5)
                                            else _sub_flow(afilt))
                                        if not ftok5:
                                            v5 = "none"
                                        if v5 != "exec":
                                            # `sh scripts/x.sh` in
                                            # the filter EXECUTES
                                            # the bundled script —
                                            # a dep even with no
                                            # downstream pipe
                                            # (Devin on #1959,
                                            # round-50 review).
                                            role5 = (
                                                _filter_script_role(
                                                    afilt))
                                            if role5 == "exec":
                                                v5 = "exec"
                                            elif (role5
                                                    == "emit"):
                                                # reader head —
                                                # the script's
                                                # bytes reach the
                                                # find pipeline
                                                return _pipe_to_exec(
                                                    scan,
                                                    cs + len(
                                                        enclosing))
                                        if v5 == "exec":
                                            return True
                                        if v5 == "none":
                                            return False
                                        return _pipe_to_exec(
                                            scan,
                                            cs + len(enclosing))
                                    return False
                                # `echo x`/`cat x` print the operand —
                                # a dep only when the find command's
                                # own stdout pipes to an exec head
                                # (`-exec cat x \; | sh` — CodeRabbit
                                # on #1959, round-42 review).
                                return (_operand_is_program(
                                            sub, wi0 - s1, enclosing)
                                        or _pipe_to_exec(
                                            scan,
                                            cs + len(enclosing)))
                            if (akey in _SH_STDIN_HEADS
                                    or akey in _EXEC_OPERAND_FLAGS):
                                # A terminal mode or inert positional
                                # inside the action never reaches the
                                # word — `-exec bash -n x.sh \;`
                                # parses without running, `-exec sh
                                # -s x.sh \;` reads stdin not the
                                # argv, `-exec python3 -V x.py \;`
                                # prints the version (Devin on #1959,
                                # round-66 review — verified live).
                                if _interp_term_flags(
                                        sub, ahi, wi0 - s1,
                                        enclosing):
                                    return False
                                if (akey in _SH_STDIN_HEADS
                                        and not _sh_positional_ok(
                                            sub, ahi, wi0 - s1,
                                            enclosing)):
                                    return False
                                if _operand_is_program(
                                        sub, wi0 - s1, enclosing):
                                    return True
                                # A positional before the interpreter's
                                # program flag is the script FILE —
                                # after it, positional argv ($0…):
                                # `sh -c : x.sh` runs `:` and leaves
                                # x.sh as $0 (Devin on #130, round-42
                                # review — verified live).
                                pflags = _EXEC_OPERAND_FLAGS.get(
                                    akey, frozenset())
                                # A 1-letter program flag inside a
                                # short cluster binds the program the
                                # same — `sh -lc : x.sh` runs `:` and
                                # leaves x.sh as $0 (Devin on #130,
                                # round-44 review — verified live).
                                pfchars = {p[1:] for p in pflags
                                           if len(p) == 2}
                                j = ahi + 1
                                while j < wi0 - s1:
                                    tj = _word_text(
                                        enclosing[sub[j][0]:
                                                  sub[j][1]])
                                    if (tj in pflags
                                            or (len(tj) > 2
                                                and tj[:1] == b"-"
                                                and tj[1:2] != b"-"
                                                and any(c in tj[1:]
                                                        for c in
                                                        pfchars))):
                                        return False
                                    j += 1
                                return True
                            if akey in _READER_PROGRAM_FIRST:
                                # awk/sed/jq positional operands are
                                # DATA files — only a program slot
                                # executes (`awk '{p}' x.sh` prints);
                                # but their bytes still reach a
                                # downstream exec pipe (`-exec awk
                                # '{p}' x.sh \; | sh` — CodeRabbit on
                                # #1959, round-43 — verified live).
                                return (_operand_is_program(
                                            sub, wi0 - s1, enclosing)
                                        or _pipe_to_exec(
                                            scan,
                                            cs + len(enclosing)))
                            # An unlisted head may still be an
                            # interpreter (`-exec tsx x.ts`,
                            # `-exec deno run x`) — fail closed
                            # (CodeRabbit on #1959, round-42 review).
                            return True
                        else:
                            ws = _argv_wrap_start(
                                enc_words, whi, enclosing)
                            # The word AT ws IS the wrapped command —
                            # `xargs ./scripts/x.sh` executes it
                            # (Codex on #130, round-40, verified live).
                            if ws is None or wi0 < ws:
                                return False
                            if (wkey == b"flock"
                                    and _word_text(
                                        enclosing[enc_words[ws][0]:
                                                  enc_words[ws][1]])
                                    .startswith(b"-")):
                                # A dash-shaped argv[0] is a literal
                                # name flock fails to exec — ENOENT,
                                # nothing after it runs (`flock L -n
                                # sh x` — Devin on #130, round-42
                                # review, verified live).
                                return False
                            if wi0 > ws:
                                # Words after the wrapped argv[0] are
                                # the wrapped command's OWN argv —
                                # `flock L echo -c 'sh x'` prints the
                                # string, it never runs (Devin on
                                # #1959, round-51 review — verified
                                # live). Recurse so the wrapped head's
                                # role decides (`flock L sh -c P`
                                # still runs P).
                                sub2 = enc_words[ws:]
                                wh2 = _effective_head(sub2, enclosing)
                                if (wh2 is not None and wh2 >= 0
                                        and wi0 - ws > wh2):
                                    # An inert mode on the wrapped
                                    # interpreter never runs the
                                    # word — `flock L bash -n x.sh`
                                    # parses, `xargs sh -s x.sh`
                                    # reads stdin, `xargs python3 -V
                                    # x.py` prints the version (Devin
                                    # on #1959, round-66 review —
                                    # verified live).
                                    hk0 = _command_key(
                                        enclosing[sub2[wh2][0]:
                                                  sub2[wh2][1]])
                                    if (hk0 in _SH_STDIN_HEADS
                                            or hk0
                                            in _EXEC_OPERAND_FLAGS):
                                        if _interp_term_flags(
                                                sub2, wh2, wi0 - ws,
                                                enclosing):
                                            return False
                                        if (hk0 in _SH_STDIN_HEADS
                                                and not
                                                _sh_positional_ok(
                                                    sub2, wh2,
                                                    wi0 - ws,
                                                    enclosing)):
                                            return False
                                if _operand_is_program(
                                        sub2, wi0 - ws,
                                        enclosing):
                                    return True
                                # An interpreter's positional script
                                # file runs too — `flock L sh x`,
                                # `xargs bash x`, `xargs python3 x`
                                # exec it (Codex on #130/#1959 + Devin
                                # on #130/#1393, round-52 review —
                                # verified live). After a program
                                # flag the positional is argv ($0),
                                # not the script (`flock L sh -c :
                                # x` runs `:`).
                                # The wrapped argv's EFFECTIVE head
                                # decides — `flock L env bash x` /
                                # `xargs env bash x` reach bash
                                # through `env` (Codex on #1393,
                                # round-53 review — verified live).
                                # The word AT the resolved head is the
                                # command itself (exec'd); before it,
                                # the inner wrapper's own argv
                                # (`env VAR=1 x`) is not the command.
                                if wh2 is None or wh2 < 0:
                                    return False
                                if wi0 - ws <= wh2:
                                    return wi0 - ws == wh2
                                hkey = _command_key(
                                    enclosing[sub2[wh2][0]:
                                              sub2[wh2][1]])
                                if (hkey in _SH_STDIN_HEADS
                                        or hkey
                                        in _EXEC_OPERAND_FLAGS):
                                    pflags2 = _EXEC_OPERAND_FLAGS.get(
                                        hkey, frozenset())
                                    pfchars2 = {
                                        p2[1:] for p2 in pflags2
                                        if len(p2) == 2}
                                    j2 = ws + wh2 + 1
                                    while j2 < wi0:
                                        tj2 = _word_text(
                                            enclosing[
                                                enc_words[j2][0]:
                                                enc_words[j2][1]])
                                        if (tj2 in pflags2
                                                or (len(tj2) > 2
                                                    and tj2[:1] == b"-"
                                                    and tj2[1:2] != b"-"
                                                    and any(
                                                        c2 in tj2[1:]
                                                        for c2 in
                                                        pfchars2))):
                                            return False
                                        j2 += 1
                                    return True
                                # Mirror the unwrapped sink verdict
                                # on the WRAPPED head — `flock L head
                                # -n 0 x` and `xargs head -n 0 x` emit
                                # nothing, so the operand's bytes never
                                # reach a stream (Devin on #130,
                                # round-69 review — verified live).
                                if (hkey not in _STDIN_SINK_HEADS
                                        and hkey not in
                                        _EXEC_OPERAND_FLAGS
                                        and hkey not in
                                        _SH_STDIN_HEADS
                                        and _stdin_exec_head(
                                            enclosing[
                                                enc_words[ws][0]:])
                                        == "sink"):
                                    return False
                                if hkey == b"split":
                                    # The wrapped split's INPUT
                                    # positional counts only when the
                                    # chunks stream to stdout (`-n
                                    # K/N`/`l/N` forms or `--filter`);
                                    # a PREFIX or plain run writes
                                    # chunk files — `xargs split x`,
                                    # `flock L split /dev/null x`
                                    # never feed a pipe (Devin on
                                    # #130/#1393, round-69 review —
                                    # verified live). The word binding
                                    # `--filter` IS executed.
                                    sargs = _argv_only(
                                        sub2, enclosing, wh2 + 1)
                                    _sf, sinp, st, fidx, nct = (
                                        _split_scan(b"split", sargs))
                                    wraw = enclosing[w[0]:w[1]]
                                    otxt = _operand_text(wraw)
                                    if (fidx is not None
                                            and _argv_index(
                                                sub2, enclosing,
                                                wh2 + 1, wi0 - ws)
                                            == fidx):
                                        # The filter only runs on a
                                        # live input — `xargs split
                                        # --filter x.sh /dev/null`
                                        # produces no chunks, so CMD
                                        # never starts (Devin on
                                        # #132, round-73 review —
                                        # verified live; mirrors the
                                        # unwrapped gate).
                                        return (
                                            nct and not
                                            _split_closed_input(
                                                _operand_text(sinp)
                                                if sinp is not None
                                                else None,
                                                enclosing)
                                            or not _split_dead_input(
                                                _operand_text(
                                                    sinp)
                                                if sinp
                                                is not None
                                                else None,
                                                enclosing))
                                    if (sinp is None
                                            or otxt
                                            != _operand_text(sinp)):
                                        return False
                                    if _sf is not None:
                                        # `--filter` feeds each
                                        # chunk to CMD's stdin —
                                        # classify what CMD does
                                        # with them like the
                                        # unwrapped scan: `sh` (and
                                        # `cat | sh`, `$(…)` heads)
                                        # EXECUTE the bytes, a
                                        # forwarder (`cat`, `head
                                        # -n 1`) re-emits them to
                                        # split's stdout where the
                                        # downstream pipe decides,
                                        # and `true`/`wc`/`cat >
                                        # chunk` drop or store them
                                        # (Devin + CodeRabbit on
                                        # #132/#1428/#1961/#16,
                                        # round-70 review — verified
                                        # live).
                                        fparts = _sf.split(None, 1)
                                        ftok = (fparts[0]
                                                if fparts else b"")
                                        v3 = ("exec" if (b"$" in ftok
                                                         or b"`"
                                                         in ftok)
                                              else _sub_flow(_sf))
                                        if not ftok:
                                            v3 = "none"
                                        if v3 != "exec":
                                            frole = \
                                                _filter_script_role(
                                                    _sf)
                                            if frole == "exec":
                                                v3 = "exec"
                                            elif frole == "emit":
                                                v3 = "fwd"
                                        if v3 == "exec":
                                            return True
                                        if v3 != "fwd":
                                            return False
                                        return _pipe_to_exec(
                                            scan, cs + len(enclosing))
                                    if not st:
                                        return False
                                    return _pipe_to_exec(
                                        scan, cs + len(enclosing))
                                if (hkey in _NONEXEC_HEADS
                                        and not any(
                                            a <= epos < b
                                            for a, b in
                                            _substitution_spans(
                                                enclosing))
                                        and not _in_expand(
                                            enclosing, epos)):
                                    # A wrapped reader's operand is
                                    # EMITTED text — `xargs cat f |
                                    # sh`, `flock L cat f | sh` run the
                                    # file's bytes through the pipe
                                    # (Codex on #1959, round-68 review
                                    # — verified live). Inside a
                                    # substitution body the bytes go
                                    # to the capture, whose exec-ness
                                    # was already decided.
                                    return _pipe_to_exec(
                                        scan, cs + len(enclosing))
                                if hkey in _NONEXEC_HEADS:
                                    return True
                                return False
                    # split's SECOND positional is the output PREFIX
                    # — `split -n 1/1 - x` names chunks `xaa` and
                    # never reads x (Devin on #1959, round-63 review
                    # — verified live); only the INPUT positional (or
                    # a --filter value) can be a dep.
                    if wkey == b"split":
                        sargs = _argv_only(enc_words, enclosing,
                                           whi + 1)
                        _sf, sinp, _st, fidx, _nct = _split_scan(
                            wkey, sargs)
                        wraw = enclosing[w[0]:w[1]]
                        otxt = _operand_text(wraw)
                        if (sinp is not None
                                and otxt != _operand_text(sinp)
                                and not re.match(
                                    rb"[0-9]*[<>]", wraw)
                                and not (wi0 > 0
                                         and re.fullmatch(
                                             rb"[0-9]*[<>]+&?",
                                             enclosing[
                                                 enc_words[wi0 - 1][0]:
                                                 enc_words[wi0 - 1][1]]))
                                and not (fidx is not None
                                         and _argv_index(
                                             enc_words, enclosing,
                                             whi + 1, wi0) == fidx)):
                            return False
                    # An emit/transform head that aborts on its flags
                    # or ends the stream emits none of the operand's
                    # bytes — `tail --pid nope x | sh`, `tail
                    # --follow=wat x`, `tail -n 0 x`, `head -n 0 x`,
                    # `cat -n x | sh` and `grep -q p x | sh` all feed
                    # sh nothing (the sink classification covers the
                    # abort, zero-limit, and numbering tables —
                    # verified live). Two sets stay ungated: stdin-sink
                    # heads emit their OPERAND onward (`echo x | sh`
                    # prints x for sh to run — "sink" there only means
                    # stdin is ignored), and interpreter heads sink
                    # the pipe but exec their operand (`python -c x`).
                    if (wkey not in _STDIN_SINK_HEADS
                            and wkey not in _EXEC_OPERAND_FLAGS
                            and _stdin_exec_head(enclosing) == "sink"):
                        return False
                    if wkey in _SH_STDIN_HEADS and not _sh_positional_ok(
                            enc_words, whi, wi0, enclosing):
                        # Terminal flags (`-n`/`--version`/`--help`) or
                        # argv past a flag-supplied program (`-s`,
                        # `-c`'s operand, `--`) never read the word —
                        # `bash -s -- -c x`, `bash -c : x` (Devin on
                        # #1393, round-65 review — verified live).
                        # Words after a program FILE stay deps — the
                        # file may read its argv (`bash a.sh x.sh`).
                        return False
                    elif (wkey in _EXEC_OPERAND_FLAGS
                            and wkey not in _SH_STDIN_HEADS):
                        if _interp_term_flags(
                                enc_words, whi, wi0, enclosing):
                            return False
                        if not _operand_is_program(
                                enc_words, wi0, enclosing):
                            # A program flag already consumed the
                            # program word — later positionals are
                            # argv ($0+), not read (`python -c 'P' x`
                            # — same family as the shell `-s` argv
                            # fix, round-65 review).
                            pf3 = _EXEC_OPERAND_FLAGS[wkey]
                            pc3 = {p3[1:] for p3 in pf3
                                   if len(p3) == 2}
                            j3 = whi + 1
                            while j3 < wi0:
                                a3, b3 = enc_words[j3]
                                t3 = _word_text(enclosing[a3:b3])
                                if (t3 in (b"-", b"--")
                                        or not t3.startswith(b"-")):
                                    j3 += 1
                                    continue
                                if t3.startswith(b"--"):
                                    if (t3 == _PYCS_OPT
                                            or t3.startswith(
                                                _PYCS_OPT + b"=")):
                                        # `--check-hash-based-pycs`
                                        # binds an operand — glued or
                                        # next word — and a bad value
                                        # aborts before the program
                                        # (round-67, verified live).
                                        if b"=" in t3:
                                            if (t3.split(b"=", 1)[1]
                                                    not in _PYCS_VALUES):
                                                return False
                                            j3 += 1
                                            continue
                                        if j3 + 1 == wi0:
                                            # our word IS its operand
                                            return False
                                        if (_word_text(enclosing[
                                                enc_words[j3 + 1][0]:
                                                enc_words[j3 + 1][1]])
                                                not in _PYCS_VALUES):
                                            return False
                                        j3 += 2
                                        continue
                                    if (t3[2:].split(b"=", 1)[0]
                                            in pf3):
                                        if (b"=" not in t3
                                                and j3 + 1 == wi0):
                                            # `--eval`'s operand IS
                                            # our word — the program
                                            break
                                        return False
                                    j3 += 1
                                    continue
                                if t3 in _INTERP_OPT_OPERAND.get(
                                        wkey, frozenset()):
                                    # `-X`/`-W` consume a following
                                    # operand word — it never runs
                                    # (round-67, verified live).
                                    if j3 + 1 == wi0:
                                        return False
                                    j3 += 2
                                    continue
                                if t3 in pf3:
                                    if j3 + 1 == wi0:
                                        # `-c`/`-m` consume our word
                                        # as the program operand
                                        break
                                    if (t3 in _EXEC_PROG_FILE_FLAGS
                                            .get(wkey, frozenset())):
                                        # `-m`/`-f` bind a program
                                        # FILE — later argv words
                                        # keep their reference dep
                                        break
                                    # program text bound earlier —
                                    # our word is argv
                                    return False
                                if any(bytes([c3]) in pc3
                                        for c3 in t3[1:]):
                                    return False
                                j3 += 1
                    if (rdm is not None
                            and rdm.group(1) in (b"", b"0")
                            and (wkey in _FILTER_READERS
                                 or wkey in _EMIT_PIPE_READERS)
                            and not _stdin_rebind_counts(
                                wkey,
                                _argv_only(enc_words, enclosing,
                                           whi + 1))):
                        # `head /dev/null <scripts/x.sh` — a named
                        # file operand replaces stdin; the `<` rebind
                        # is opened but never read (Devin on
                        # #1393/#12, round-65 review — verified live).
                        return False
                if wkey in _NONEXEC_FILE_READERS:
                    # `cat`/`grep`/`wc` open the operand FILE — a
                    # bundled read is a dep whether piped or not
                    # (fail-closed; `sudo cat x` runs nothing extra
                    # but still reads x).
                    return True
                if (wkey in _NONEXEC_HEADS
                        and wkey != b"split"
                        and not any(
                            a <= epos < b
                            for a, b in
                            _substitution_spans(enclosing))
                        and not _in_expand(enclosing, epos)
                        and not (any(
                            a <= cs < b
                            for a, b in _substitution_spans(scan))
                            or _in_expand(scan, cs))):
                    # An operand of a non-executing, non-reading head
                    # is emitted text — it runs only when the stream
                    # reaches an interpreter. This is where a WRAPPED
                    # nonexec head lands too: `sudo echo -s x` prints
                    # `-s x` (the `-s` is echo's argument — sudo's
                    # option run ended at `echo`), while `sudo echo
                    # x | sh` emits it onward (Devin on #130, round-68
                    # review — verified live). Inside a `$(`/`<(`/
                    # backtick body the emitted bytes go to the
                    # CAPTURE, whose outer exec-ness the literal gate
                    # already decided — the operand stays a dep there.
                    # `split` keeps its own filter analysis above.
                    # The word's own `;`-sibling may divert fd1 —
                    # `cat x >&2; (true) |& sh` emits on real stderr
                    # (dead) while `(true)`'s `|&` is a different
                    # pipe entirely. The only divert that still lands
                    # on the shared stream is fd1→fd2 inside a `|&`
                    # compound (Devin on #132/#1428, round-77 —
                    # verified live).
                    wa2, wb2 = 0, len(enclosing)
                    cur = 0
                    for s3, e3, k3 in _sub_cmd_seps(enclosing):
                        if k3 in (b";", b"\n", b"&"):
                            if cur <= epos < s3:
                                wa2, wb2 = cur, s3
                                break
                            cur = e3
                    else:
                        if cur <= epos:
                            wa2, wb2 = cur, wb2
                    wseg = enclosing[wa2:wb2]
                    # The word's OWN pipeline stage — not the
                    # sibling's last — decides where its emitted fd1
                    # goes: `(echo bash x >&2 | cat >/dev/null) |&`
                    # puts the word in the `>&2` stage; the last
                    # stage's `>` is irrelevant (Devin on #17/#1963,
                    # round-83 — verified live).
                    wfd = _win_stage_fd1(wseg, epos - wa2)
                    # The word's window may end mid-compound — the
                    # pipe that matters is the GROUP's, past `)`/`}`
                    # (`(echo bash x >&2; t) |&` — Devin on #133,
                    # round-78 — verified live). An inner `|` right
                    # after the word's window means the sibling is a
                    # pipeline — the word's fd1 ends inside the
                    # compound and only the inner LAST stage's output
                    # reaches the outer pipe (`( echo bash x | tr a b
                    # ) | sh` runs transformed text — round-81).
                    # A one-command group's window may end AT its
                    # `)`/`}` — `(echo bash x >&2) |& sh` — so fall
                    # back to scanning from the command start for the
                    # containing closer's pipe (Devin on #1431,
                    # round-83 — verified live).
                    p2g, _pf1, pf2 = _group_pipe_fds(
                        scan, cs + len(enclosing))
                    if p2g < 0:
                        p2g, _pf1, pf2 = _group_pipe_fds(
                            scan, cs + epos)
                    p2 = p2g
                    if _pipe_pos(scan, cs + len(enclosing)) >= 0:
                        p2 = -1
                    if wfd not in (None, _FD_OUT):
                        # fd1→fd2 inside a compound whose fd2 reaches
                        # the pipe (`|&`, or a post-closer `2>&1`
                        # under a plain `|`) bypasses any inner
                        # pipeline onto the merged stream
                        # (`(cat x >&2 | cat >/dev/null) |&` runs x —
                        # Devin on #17, round-82 — verified live).
                        fd2on = p2g >= 0 and pf2 == "pipe"
                        gp = (_group_fd1_prov(scan, p2g)
                              if fd2on else None)
                        if (wfd != _FD_ERR or not fd2on
                                or gp is None or gp[2] > cs + wa2):
                            return False
                        return _pipe_to_exec(scan, p2g)
                    return _pipe_to_exec(
                        scan, p2 if p2 >= 0 else cs + len(enclosing))
                return True
            # A glued non-`-d` short-option operand whose tail is a script
            # IS the invocation (`node -rscripts/preload.js`) — the same
            # predicate the option-operand suppressor uses, inverted
            # (Codex on vendored-resolver review).
            if (tw.startswith(b"-") and not tw.startswith(b"--")
                    and len(tw) > 2 and tw[1:2].isalpha()
                    and b"scripts/" in tw
                    and not _glued_short_hides_path(tw)
                    and not _is_wrap_argv0(
                        enc_words, enc_words.index(w), enclosing)):
                return True
            _qv = raw.split(b"=", 1)[1] if b"=" in raw else b""
            if ((raw[:1] in (b"'", b'"') and len(raw) > 2
                    and re.search(rb"\s", raw[1:-1]))
                    or (raw.startswith(b"--filter=")
                        and ((len(_qv) > 2
                              and _qv[:1] in (b"'", b'"')
                              and re.search(rb"\s", _qv[1:-1]))
                             or b"scripts/" in _qv))):
                # A quoted MULTI-word operand is program text — either
                # the head interprets it (`sh -c 'x;bash y'` splits `;`
                # inside), or it is EMITTED text a downstream exec
                # interprets (`printf 'bash x' | sh` — the round-20
                # check dropped emit heads as well). Only an
                # interpreter's FILENAME operand stays literal —
                # `bash 'x.sh safe'` names a different file (Devin on
                # #1957, round-20/21 review).
                whi = _effective_head(enc_words, enclosing)
                wkey = (_command_key(
                    enclosing[enc_words[whi][0]:enc_words[whi][1]])
                        if whi is not None and whi >= 0 else b"")
                # An argv-wrapper's UTILITY operand is a literal program
                # name, not program text — xargs execs it verbatim, so
                # `xargs -n 5 'bash x.sh'` looks up a binary literally
                # named `bash x.sh` (ENOENT, never runs it).
                wi0 = enc_words.index(w)
                if (_operand_is_program(enc_words, wi0, enclosing)
                        and not (whi is not None and whi >= 0
                                 and _interp_term_flags(
                                     enc_words, whi, wi0, enclosing))):
                    # A terminal flag ahead of the program binding
                    # means the `-c` text is checked, never run
                    # (`bash -n -c 'echo HI x'` — round-65, verified
                    # live).
                    return True
                # Emit-text fallback — the head must ECHO the operand
                # onward (`printf 'bash x' | sh`): stdin execs take a
                # filename (`bash 'x safe'`), exec-flag heads take
                # program-or-file (`perl -eE 'system(…)'` runs program
                # "E" — the operand is a filename, CodeRabbit on #128,
                # round-22), and an argv-wrapper's UTILITY slot is a
                # literal program name (`xargs bash 'x safe'` — Devin
                # on #128, round-22 review).
                ekey = wkey
                abase = (whi + 1
                         if whi is not None and whi >= 0 else wi0)
                if wkey in _ARGV_PROGRAM_WRAPPERS:
                    if wkey == b"find":
                        # `find` runs EVERY -exec/-ok action — the
                        # action that owns the operand, not the first,
                        # decides whether its text is emitted (Devin
                        # on #128, round-26 review — verified live).
                        ws = _find_action_start(
                            enc_words, whi, wi0, enclosing)
                    else:
                        ws = _argv_wrap_start(
                            enc_words, whi, enclosing)
                    if ws is None or wi0 <= ws:
                        ekey = b""
                    else:
                        ekey = _command_key(
                            enclosing[enc_words[ws][0]:
                                      enc_words[ws][1]])
                        abase = ws + 1
                if ekey == b"split":
                    # A `--filter=CMD` operand IS program text split
                    # runs per chunk — its head emits the operand's
                    # bytes through split's own stdout, so `find -exec
                    # split --filter='cat x' F \; | sh` / `xargs split
                    # --filter='cat x' | sh` pipe the script onward
                    # (round-75 — verified live), and the GLUED
                    # `--filter=scripts/x.sh` form executes the script
                    # directly when a chunk materialises (Devin on
                    # #132, round-76 — verified live). Dead input
                    # still suppresses unless a one-part `-n N`
                    # materialises empty chunks, and a CLOSED stdin
                    # (`<&-`) kills even that.
                    eargs = _argv_only(enc_words, enclosing, abase)
                    efilt, efin, _et, efidx, enct = _split_scan(
                        ekey, eargs)
                    if (efidx is not None
                            and _argv_index(
                                enc_words, enclosing,
                                abase, wi0) == efidx
                            and efilt not in (None, b"", b"-")
                            and ((enct
                                  and not _split_closed_input(
                                      efin, enclosing))
                                 or not _split_dead_input(
                                     efin, enclosing))):
                        erole = _filter_script_role(efilt)
                        if erole == "exec":
                            return True
                        if (erole == "emit"
                                and not _stdout_redirected(
                                    enclosing)
                                and _pipe_to_exec(
                                    scan,
                                    cs + len(enclosing))):
                            return True
                    ekey = b""
                # Only a head that echoes its operand onward makes a
                # quoted operand emitted text — EVERY other head treats
                # it literally: `sed -e p 'bash x'` names an INPUT
                # FILE, `awk -f f 'bash x'` too, `ssh -p 22 'bash x'`
                # is a hostname, `node -r 'bash x'` a module path
                # (Devin on #128, round-23 review — verified live).
                # An emit head whose stdout is diverted emits nothing
                # (`echo 'bash x' >/dev/null | sh` — round-28). The
                # emitted bytes still need a downstream exec head —
                # `flock L echo -c 'sh x'` prints `-c sh x` to a
                # terminal, so the string is never run (Devin on
                # #1959, round-51 review — verified live).
                if (ekey in _STDIN_EMIT_HEADS
                        and not _stdout_redirected(enclosing)
                        and _pipe_to_exec(scan, cs + len(enclosing))):
                    return True
                if (ekey in _STDIN_EMIT_HEADS
                        and _win_stage_fd1(
                            enclosing, epos) == _FD_ERR):
                    # A `>&2`-diverted emit still reaches the pipe
                    # when the containing group's fd2 merges —
                    # `(echo 'sh x' >&2 |& cat -n) |& sh` runs the
                    # emitted text, while `| sh` (fd2 left on real
                    # stderr) drops it (Devin on #133, round-87 —
                    # verified live).
                    _gs8 = (cs + 1
                            if enclosing[:1] in (b"(", b"{")
                            else cs + epos)
                    _pg8, _p8a, _p8b = _group_pipe_fds(
                        scan, _gs8)
                    if (_pg8 >= 0 and _p8b == "pipe"
                            and _pipe_to_exec(scan, _pg8)):
                        return True
            # The quoted-span fallback accepts a path inside (a) a
            # DOUBLE-quoted span containing `$(`/`` ` `` — the
            # substitution expands and executes regardless of operand
            # role (`x="$(bash x)"`), or (b) an operand the head parses
            # as PROGRAM text (`sh -c '…'`, `eval '…'`, `sed '1e …'`,
            # `ssh h '…'`). A quoted FILENAME operand stays a literal
            # path — `bash 'x.sh;safe'` names a different file (Devin on
            # #9, round-19).
            # An UNQUOTED heredoc body is data, not argv — `'`/`"` are
            # literal bytes there and only `$(`/backtick regions expand
            # (`it's `sh x`` still runs sh — round-19 review).
            hpos = cs + epos
            for ha, hb, hmode in _heredoc_spans(scan):
                if ha <= hpos < hb and hmode in (
                        _HD_EXPAND, _HD_EXEC):
                    # `_HD_EXEC` bodies are program text — a path inside
                    # an executing substitution of the body is dep bytes
                    # (`'$(bash x)'` still expands; Devin + Codex on
                    # #11/#1382, round-24 review — verified live).
                    return _in_expand(scan[ha:hb], hpos - ha)
            quoted = [span for span in _quoted_spans(raw)
                      if span[0] <= epos - w[0] < span[1]]
            for qa, qb in quoted:
                if (qa > 0 and raw[qa - 1:qa] == b'"'
                        and _in_expand(raw[qa:qb], epos - w[0] - qa)):
                    # The matched path must sit INSIDE an executing
                    # substitution of the double-quoted span —
                    # `bash "x.sh;$(printf safe)"` still opens the
                    # literal `x.sh;safe` name (Devin on #128, round-20).
                    return True
            # The path may sit inside a `<(…)` region — then the INNER
            # head's emit operand lands on an fd the enclosing head can
            # execute (`source <(printf 'bash x')` runs printf's text —
            # Codex on #128, round-25 review — verified live).
            for ra, rb in _substitution_spans(enclosing):
                if not (ra <= epos < rb):
                    continue
                if enclosing[ra:ra + 1] == b"<":
                    inner = enclosing[ra + 2:
                        rb - 1 if enclosing[rb - 1:rb] == b")" else rb]
                    iws = _shell_words(inner)
                    ihi = _effective_head(iws, inner)
                    ikey = (_command_key(
                        inner[iws[ihi][0]:iws[ihi][1]])
                        if ihi is not None and ihi >= 0 else b"")
                    if (ikey in _STDIN_EMIT_HEADS
                            and _span_output_exec(scan, cs + ra)):
                        return True
                break
            if quoted:
                # `split --filter='reader scripts/x.sh'` — the
                # filter's $SHELL -c runs a READER head, which only
                # re-emits the bundled script's bytes into the chunk
                # stream; it is a dep when a downstream exec head
                # consumes them (`--filter='cat x' - | sh` — Devin on
                # #1959, round-50 review — verified live). An
                # interpreter head was already credited as program
                # text by `_operand_is_program` above.
                wi0 = enc_words.index(w)
                whi = _effective_head(enc_words, enclosing)
                wkey = (_command_key(
                    enclosing[enc_words[whi][0]:enc_words[whi][1]])
                        if whi is not None and whi >= 0 else b"")
                if wkey == b"split":
                    aargs = _argv_only(enc_words, enclosing,
                                       whi + 1)
                    afilt, _afin, _atout, fidx, anct = _split_scan(
                        wkey, aargs)
                    if (fidx is not None
                            and _argv_index(enc_words, enclosing,
                                            whi + 1, wi0) == fidx
                            and afilt not in (None, b"", b"-")
                            and ((anct
                                  and not _split_closed_input(
                                      _afin, enclosing))
                                 or not _split_dead_input(
                                     _afin, enclosing))
                            and _filter_script_role(afilt) == "emit"):
                        return _pipe_to_exec(
                            scan, cs + len(enclosing))
            wi0 = enc_words.index(w)
            whi = _effective_head(enc_words, enclosing)
            return (bool(quoted)
                    and _operand_is_program(enc_words, wi0, enclosing)
                    and not (whi is not None and whi >= 0
                             and _interp_term_flags(
                                 enc_words, whi, wi0, enclosing)))

        for n in SCRIPT_NAME.finditer(window):
            if literal(m.start() + n.start()):
                continue
            if any(a <= n.start() and n.end() <= b
                   for a, b in redir_spans):
                continue
            if not word_member(m.start() + n.start() - cs,
                               window[n.start():n.end()]):
                continue
            p = n.group(1).decode("utf-8", errors="ignore")
            if (not re.search(r"\.[A-Za-z0-9_-]+$", p)
                    and any(a <= n.start() and n.end() <= b
                            for a, b in opt_spans)):
                continue
            refs.append(([p], [p]))
        for mod in MODULE_NAME.finditer(window):
            if literal(m.start() + mod.start()):
                continue
            arg_start = (mod.start()
                         + mod.group(0).find(b"scripts"))
            arg_text = (b"scripts." + mod.group(1)
                        if mod.group(1) is not None else b"scripts")
            if not word_member(m.start() + arg_start - cs, arg_text):
                continue
            # `python -m scripts.a.b` runs a/b.py or the package entry
            # a/b/__main__.py — either satisfies the invocation. A bare
            # __init__.py is no entry point: `python -m pkg` needs
            # __main__.py, so only those two paths gate the dep. A bare
            # `python -m scripts` runs scripts/__main__.py directly.
            if mod.group(1) is None:
                refs.append((["__main__.py"], ["__main__.py"]))
            else:
                base = mod.group(1).decode("utf-8", errors="ignore")
                base = base.replace(".", "/")
                refs.append(([base + ".py", base + "/__main__.py"],
                             [base + ".py", base + "/__main__.py"]))
        if not refs:
            continue
        for declared_alts, bundled_probes in refs:
            if any(
                    (name in pinned_scripts
                     if pinned_scripts is not None
                     else (sdir / name).is_file())
                    for name in bundled_probes):
                return True  # bundled dep — resolver cannot satisfy it
            if not any(
                    f"scripts/{name}" in declared
                    or f"./scripts/{name}" in declared
                    or name in declared
                    for name in declared_alts):
                return True  # unbundled + undeclared — would ship broken
    # Emitted sibling bytes can ASSEMBLE an invocation no single
    # source word holds — `(echo -n 'sh '; echo scripts/x.sh) | sh`
    # writes `sh ` then `scripts/x.sh` into ONE glued pipe stream and
    # the shell runs the script, while the source carries no
    # keyword-adjacent ref for SCRIPT_REF to match (Devin on #1431,
    # round-92 — verified live). Scan every top-level `|`'s provable
    # emitted feed: when the emitted program reaching an exec head
    # itself invokes a scripts/ path, gate it bundled-or-declared
    # exactly like a source ref. The scan uses `raw=True` — the
    # byte-faithful stream with NO synthetic newlines — because
    # `_join_emit`'s inserted newline is only an exec-shape device:
    # the real pipe glues writes, so an invocation assembles across
    # piece boundaries (`sh `+`cripts/x.sh` matches; `sh`+`cripts/x.sh`
    # does not — Devin on #133/#17/#1431/#1963, round-93 — verified
    # live). Real newlines stay real command boundaries.
    for _s2, _e2, _k2 in _sub_cmd_seps(scan):
        if (_k2 != b"|" or scan[_s2 - 1:_s2] == b"|"
                or scan[_e2:_e2 + 1] == b"|"):
            continue
        _eb = _emit_feed(scan, _s2, scan[_s2 + 1:_s2 + 2] == b"&",
                         raw=True)
        if _eb is None or b"scripts/" not in _eb:
            continue
        if not _pipe_to_exec(scan, _s2):
            continue
        for _em in SCRIPT_REF.finditer(_eb):
            _rn = SCRIPT_NAME.search(_em.group(0))
            if _rn is None:
                continue
            _p = _rn.group(1).decode("utf-8", errors="ignore")
            if (_p in pinned_scripts
                    if pinned_scripts is not None
                    else (sdir / _p).is_file()):
                return True
            if not (f"scripts/{_p}" in declared
                    or f"./scripts/{_p}" in declared
                    or _p in declared):
                return True
    return False


def _stale_skip(repo_root: Path, plan: "Plan", snapshot) -> str | None:
    """rel_dst of a skipped destination that changed since planning, else
    None. An identical-skip's digest enters the lock verbatim — a file
    edited in between must abort the apply rather than record a stale
    ownership entry (consumer review of the vendored resolver)."""
    want_dig = {rel: d for r in plan.resolved
                for rel, d in r["files"].items()}
    want_mode = {rel: m for r in plan.resolved
                 for rel, m in r["exec"].items()}
    for dst, _why in plan.skips:
        rel_dst = dst.relative_to(repo_root).as_posix()
        want = want_dig.get(rel_dst)
        snap = snapshot(dst)
        if (snap is None or want is None
                or hashlib.sha256(snap[0]).hexdigest() != want
                or snap[1] != want_mode.get(rel_dst)):
            return rel_dst
    return None


@dataclass
class Plan:
    writes: list[tuple[Path, Path]] = field(default_factory=list)   # (src, dst)
    skips: list[tuple[Path, str]] = field(default_factory=list)     # (dst, why)
    conflicts: list[tuple[Path, str]] = field(default_factory=list) # (dst, why)
    removals: list[Path] = field(default_factory=list)
    advisories: list[str] = field(default_factory=list)
    resolved: list[dict] = field(default_factory=list)
    # rel_dst -> (src_sha256, plugin_req, src mode, installed mode) for
    # every planned output — cross-plugin output-path collision detection
    # compares SOURCE modes (the last writer must never win silently);
    # the installed mode is what the lock records, which differs from
    # the source's on the adopt-on-match path.
    planned: dict[str, tuple[str, str, int, int]] = field(
        default_factory=dict)
    # rel_dst -> verified source bytes, captured at plan time so --apply
    # writes what was checksummed instead of re-reading a mutable registry.
    payload: dict[str, bytes] = field(default_factory=dict)
    # rel_dst -> (atime_ns, mtime_ns) captured with the payload — apply
    # must never re-stat a registry source that could vanish mid-apply.
    times: dict[str, tuple[int, int]] = field(default_factory=dict)
    # rel_dsts whose destination was ABSENT at plan time. Apply refuses a
    # tracked destination missing since planning only when planning saw
    # it present — an installed file the consumer deleted is a planned
    # restore, not a concurrent edit (Devin on #123).
    absent: set[str] = field(default_factory=set)
    # Native renderers must use the commit that passed pin validation, never a
    # later HEAD read after another process switches the registry checkout.
    pins: dict[str, str] = field(default_factory=dict)


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        sys.stderr.write(f"FAIL: manifest not found: {path}\n")
        sys.exit(2)
    try:
        data = _yaml_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        sys.stderr.write(f"FAIL: cannot parse ai-manifest.yaml: {e}\n")
        sys.exit(2)
    if not isinstance(data, dict):
        sys.stderr.write("FAIL: ai-manifest.yaml must be a mapping\n")
        sys.exit(2)
    for key in ("version", "universe", "requires"):
        if key not in data:
            sys.stderr.write(f"FAIL: ai-manifest.yaml missing required key: {key}\n")
            sys.exit(2)
    # bool True and float 1.0 both == 1 in Python — the schema version is
    # a literal int or the manifest is malformed, not merely unsupported.
    if type(data["version"]) is not int or data["version"] != 1:
        sys.stderr.write(f"FAIL: unsupported manifest version: {data['version']}\n")
        sys.exit(2)
    if not isinstance(data["requires"], list):
        sys.stderr.write("FAIL: requires must be a list\n")
        sys.exit(2)
    for i, entry in enumerate(data["requires"]):
        # Each entry must be a {plugin: str, ref: str} map — a non-mapping
        # crashes plan_requirement later, and an unquoted `ref: 1.10` parses
        # as the float 1.1, silently resolving a different requirement.
        if (not isinstance(entry, dict)
                or not isinstance(entry.get("plugin"), str)
                or not isinstance(entry.get("ref"), str)):
            sys.stderr.write(
                f"FAIL: requires[{i}] must map string 'plugin' and 'ref' "
                "(quote numeric-looking refs, e.g. ref: \"1.10\")\n")
            sys.exit(2)
        # A block-scalar ref (`ref: |-`/`ref: >`) may carry the clip
        # newline; the version grammar is whitespace-free, so normalise
        # at the boundary instead of rejecting the valid manifest.
        entry["ref"] = entry["ref"].strip()
    surfaces = data.get("surfaces")
    if surfaces is not None and (
            not isinstance(surfaces, list)
            or not all(isinstance(s, str) and s in {
                "claude-code", "devin", "cursor", "codex", "openhands", "amp"
            } for s in surfaces)
            or len(surfaces) != len(set(surfaces))):
        sys.stderr.write("FAIL: surfaces must be unique supported manifest values\n")
        sys.exit(2)
    problem = manifest_minor_problem(data)
    if problem:
        sys.stderr.write(f"FAIL: {problem}\n")
        sys.exit(2)
    return data


# Manifest schema semver: `version` is the MAJOR (1). `schema_version` names
# the minor; absent means "1.0". Minor additions are optional, backward
# compatible fields: every 1.0 manifest (e.g. the one rendered by pack 2.0.0)
# stays valid unchanged. A field from a newer minor requires declaring that
# minor, and an unknown minor fails closed instead of silently ignoring it.
MANIFEST_SCHEMA_MINORS = ("1.0", "1.1")
MANIFEST_1_1_FIELDS = ("channel", "profile", "extension_points", "platform_connection")
MANIFEST_CHANNELS = ("edge", "stable")
_MANIFEST_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_EXTENSION_POINT = re.compile(r"[a-z0-9][a-z0-9-]{0,63}(?:\.[a-z0-9][a-z0-9-]{0,63}){0,3}")


def manifest_minor_problem(data: dict) -> str | None:
    """Return why the manifest's minor-version fields are invalid, or None."""
    minor = data.get("schema_version", "1.0")
    if type(minor) is not str or minor not in MANIFEST_SCHEMA_MINORS:
        return (f"unsupported manifest schema_version: {minor!r} "
                f"(supported: {', '.join(MANIFEST_SCHEMA_MINORS)}; upgrade the pack)")
    used = [key for key in MANIFEST_1_1_FIELDS if key in data]
    if used and minor == "1.0":
        return f"{', '.join(used)} require schema_version: \"1.1\""
    channel = data.get("channel", "stable")
    if channel not in MANIFEST_CHANNELS:
        return f"channel must be one of {', '.join(MANIFEST_CHANNELS)}"
    profile = data.get("profile")
    if "profile" in data and (type(profile) is not str or not _MANIFEST_SLUG.fullmatch(profile)):
        return "profile must be a lowercase slug"
    points = data.get("extension_points", [])
    if (not isinstance(points, list) or len(points) != len(set(map(str, points)))
            or not all(type(p) is str and _EXTENSION_POINT.fullmatch(p) for p in points)):
        return "extension_points must be unique dotted lowercase identifiers"
    connection = data.get("platform_connection")
    if "platform_connection" in data:
        if (not isinstance(connection, dict) or set(connection) - {"enabled", "features"}
                or type(connection.get("enabled")) is not bool):
            return "platform_connection must map a boolean 'enabled' (and optional 'features')"
        features = connection.get("features", [])
        if (not isinstance(features, list) or len(features) != len(set(map(str, features)))
                or not all(type(f) is str and _MANIFEST_SLUG.fullmatch(f) for f in features)):
            return "platform_connection.features must be unique lowercase slugs"
    return None


def manifest_channel(data: dict) -> str:
    """Release channel the consumer follows; stable unless it opts into edge."""
    return data.get("channel", "stable")


def platform_connection_enabled(data: dict) -> bool:
    """Optional hosted platform connection: OFF unless explicitly enabled."""
    connection = data.get("platform_connection")
    return isinstance(connection, dict) and connection.get("enabled") is True


def find_registry_root(path: Path) -> Path:
    """Accept a bare registry/ dir or a checkout that contains one."""
    for cand in (path, path / "registry"):
        if (cand / "plugins.json").is_file():
            return cand
    sys.stderr.write(f"FAIL: no registry/plugins.json under {path}\n")
    sys.exit(2)


def load_plugins_index(registry_root: Path) -> dict[tuple[str, str], dict]:
    index = json.loads((registry_root / "plugins.json").read_text(encoding="utf-8"))
    return {(p["scope"], p["name"]): p for p in index.get("plugins", [])}


def version_satisfies(version: str, ref: str) -> bool:
    """Exact semver or caret range (^x.y -> same major, >=).

    tag:/sha: pins never reach here — they are verified against the actual
    checkout revision in plan_requirement, so a checkout at the wrong commit
    cannot silently satisfy a pin."""
    def parse(v: str) -> tuple[int, ...]:
        parts = v.lstrip("v").split(".")
        return tuple(int(p) for p in parts if p.isdigit())

    def pad(t: tuple[int, ...]) -> tuple[int, int, int]:
        return (t + (0, 0, 0))[:3]

    if ref.startswith("^"):
        want = parse(ref[1:])
        # SemVer caret: the upper bound is the first NONZERO component +1 —
        # ^1.4 → <2.0.0, ^0.1 → <0.2.0, ^0.0.3 → <0.0.4. All-zero constraints
        # bound at their declared width: ^0 → <1.0.0, ^0.0 → <0.1.0.
        padded = pad(want)
        upper = None
        for i, c in enumerate(padded):
            if c:
                upper = padded[:i] + (c + 1,)
                break
        if upper is None:
            upper = tuple(1 if j == len(want) - 1 else 0 for j in range(3))
        have = pad(parse(version))
        return pad(want) <= have < upper
    # Exact refs are padded like caret bounds — the grammar accepts x[.y[.z]],
    # so '1.14' must satisfy a plugin reporting '1.14.0'.
    return pad(parse(version)) == pad(parse(ref))


def git_rev(repo: Path, rev: str) -> str | None:
    """Resolve `rev` to a commit sha inside `repo`, or None when the path is
    not a git checkout (or the rev does not exist)."""
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"{rev}^{{commit}}"],
            capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def collect_component_files(plugin_dir: Path) -> dict[str, list[Path]]:
    out: dict[str, list[Path]] = {}
    for comp in COMPONENT_TARGETS:
        d = plugin_dir / comp
        if d.is_dir():
            out[comp] = sorted(p for p in d.rglob("*") if p.is_file())
    return out


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# Descriptor-relative file ops (O_DIRECTORY/O_NOFOLLOW + dir_fd) — POSIX
# only; Windows takes the path-based fallback.
_HAS_DIRFD = (os.name == "posix" and hasattr(os, "O_DIRECTORY")
              and hasattr(os, "O_NOFOLLOW") and os.supports_dir_fd
              >= {os.open, os.mkdir, os.rename, os.utime, os.chmod,
                  os.unlink, os.stat})


def secure_dir_fd(root: Path, rel: str) -> int:
    """A dir_fd for `rel` beneath `root`, creating missing components.

    Every component is opened O_DIRECTORY|O_NOFOLLOW relative to the fd of
    the component above it — a symlink planted (or swapped in) at ANY level
    raises instead of letting a later write escape the tree. Callers own
    the returned fd. POSIX-only; callers must gate on _HAS_DIRFD."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in rel.split("/") if rel and rel != "." else []:
            try:
                os.mkdir(part, 0o777, dir_fd=fd)
            except FileExistsError:
                pass
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                          dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_source(root: Path, rel: str) -> tuple[bytes, os.stat_result] | None:
    """Read `rel` under `root` without following ANY raced link.

    The resolve-time `resolved_src` check runs BEFORE this read — a
    process that can modify the registry checkout can swap the path (or
    an ANCESTOR dir) for a symlink in between, and `Path.read_bytes()`
    would then ship the link target's bytes (Codex P1 on #1953 and on
    consumer review). Every ancestor is opened `O_DIRECTORY|O_NOFOLLOW`
    descriptor-relative (same walk as destination handling); the leaf
    open uses `O_NOFOLLOW` (`ELOOP` on a swap) + `O_NONBLOCK` (a fifo
    open blocks for a writer BEFORE fstat can reject it). Returns
    (bytes, fstat) — the caller's mode/timestamps come from the SAME
    validated descriptor, so a post-close swap can't mix snapshots
    (CodeRabbit + Codex on #125). None on any failure — the caller
    surfaces a plan conflict."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        if _HAS_DIRFD:
            parts = rel.split("/")
            dfd = os.open(str(root),
                          os.O_RDONLY | os.O_DIRECTORY | nofollow)
            try:
                for part in parts[:-1]:
                    nfd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | nofollow,
                        dir_fd=dfd)
                    os.close(dfd)
                    dfd = nfd
                fd = os.open(parts[-1],
                             os.O_RDONLY | os.O_NONBLOCK | nofollow,
                             dir_fd=dfd)
            finally:
                os.close(dfd)
        else:
            fd = os.open(str(root / rel),
                         os.O_RDONLY | os.O_NONBLOCK | nofollow)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), st
    except OSError:
        return None
    finally:
        os.close(fd)


def _git_dir(repo_root: Path) -> Path | None:
    """The resolved git metadata dir for `repo_root`, or None.

    `git rev-parse --git-dir` handles worktrees (where `.git` is a
    `gitdir:` FILE) and submodule layouts; a directory the caller can
    drop internal state into without dirtying the worktree (Codex P2 on
    #1374 — `.ai/capability-apply.lock` showed up as an
    untracked file in consumer checkouts)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-dir"],
            capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    p = Path(out.stdout.decode(errors="replace").strip())
    if not p.is_absolute():
        p = repo_root / p
    try:
        p = p.resolve()
    except OSError:
        return None
    return p if p.is_dir() else None


@contextlib.contextmanager
def _repo_apply_mutex(repo_root: Path):
    """Serialize concurrent `--apply` runs against the same checkout.

    Two resolvers in one working tree interleave a lost update: both
    read the lock, each applies its own plan, and the last
    `atomic_replace` of the lockfile silently drops the other's
    installs (Devin BUG_0001 on #1953). An exclusive flock on
    `capability-apply.lock` under the GIT METADATA dir (untracked by
    design — the consumer worktree stays clean; `.ai/` is the fallback
    for non-git roots) is held across the whole plan→apply window.
    fcntl is POSIX-only — without it the mutex degrades to a no-op
    rather than refusing to run on that platform."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    git_dir = _git_dir(repo_root)
    if git_dir is not None:
        lock_dir = git_dir
    else:
        lock_dir = repo_root / ".ai"
        if lock_dir.is_symlink():
            # Never create the mutex file through a link — and never
            # proceed UNLOCKED either: on a flock-capable platform an
            # unacquired mutex means concurrent applies lose the
            # ownership check the lockfile snapshot depends on (Devin
            # BUG_0002 on #125, round-7 review).
            raise SystemExit(
                "ai-resolve: refusing to apply — the apply mutex cannot "
                "be taken (.ai is a symlink); fix the checkout or run "
                "from a git worktree")
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise SystemExit(
                "ai-resolve: refusing to apply — the apply-mutex "
                "directory cannot be created; concurrent applies would "
                "be unserialised")
    try:
        fd = os.open(str(lock_dir / "capability-apply.lock"),
                     os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                     0o644)
    except OSError:
        # lock path unroutable (the dir is a file, or the lock path is
        # itself a link) — fail closed rather than apply unsynchronised.
        raise SystemExit(
            "ai-resolve: refusing to apply — the apply mutex cannot be "
            "opened; concurrent applies would be unserialised")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_replace(dst: Path, fill,
                   times: tuple[int, int] | None = None,
                   mode: int | None = None,
                   dfd: int | None = None,
                   before_replace=None) -> None:
    """Install `dst` through an exclusively-created sibling temp + rename.

    tempfile.mkstemp picks a random name with O_EXCL — a consumer cannot
    pre-plant a symlink or hard link there, so writes can never follow a
    link out of the tree. os.replace then unlinks any existing dst entry,
    so a destination hard-linked to a file outside the owned tree keeps
    its shared inode (and the external peer) untouched. Mode/times land on
    the temp BEFORE the swap — a metadata failure leaves the old
    destination intact rather than publishing a 0600 temp, and no
    post-rename chmod ever follows a swapped-in symlink.

    When `dfd` is given (from secure_dir_fd), every syscall is relative to
    the held-open verified directory — even a parent dir swapped for a
    symlink between planning and apply cannot redirect the write.

    `times` is the (atime_ns, mtime_ns) snapshot captured at PLAN time —
    apply must never re-stat the registry source: a source that
    disappears mid-apply would otherwise strand already-written files
    with no lock record.

    `before_replace`, when supplied, validates the destination after temp-file
    preparation and immediately before rename. The caller still coordinates
    writers: validation plus POSIX rename is not an atomic content CAS."""
    if dfd is not None:
        # Descriptor-relative temp — same O_EXCL guarantee as mkstemp but
        # bound to the held-open parent instead of a rewalked path.
        while True:
            tmp_name = f".{dst.name}.{os.urandom(8).hex()}.tmp"
            try:
                tfd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                              0o600, dir_fd=dfd)
                break
            except FileExistsError:
                continue
        try:
            with os.fdopen(tfd, "wb") as f:
                fill(f)
            if times is not None:
                os.utime(tmp_name, ns=times, dir_fd=dfd,
                         follow_symlinks=False)
            if mode is not None:
                os.chmod(tmp_name, mode & 0o777, dir_fd=dfd,
                         follow_symlinks=False)
            if before_replace is not None:
                before_replace()
            os.rename(tmp_name, dst.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        finally:
            try:
                os.unlink(tmp_name, dir_fd=dfd)
            except OSError:
                pass
        return
    fd, tmp_name = tempfile.mkstemp(dir=dst.parent,
                                    prefix=f".{dst.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            fill(f)
        if times is not None:
            # Plan-time snapshot — copystat-style xattrs (including
            # security.capability) never propagate since times and mode
            # are set explicitly.
            os.utime(tmp, ns=times)
        if mode is not None:
            # The PLANNED mask — the source's mode may have drifted between
            # plan and apply; the installed file must match the lock record.
            os.chmod(tmp, mode & 0o777)
        if before_replace is not None:
            before_replace()
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink()


def plan_requirement(req: str, ref: str, universe: str, registry_root: Path,
                     index: dict, repo_root: Path, locked: dict, plan: Plan,
                     write_components: bool = True,
                     locked_exec: dict | None = None,
                     locked_prov: dict | None = None) -> None:
    locked_exec = locked_exec or {}
    locked_prov = locked_prov or {}
    m = REQUIRES_RE.match(req)
    if not m:
        plan.conflicts.append((repo_root / req, "malformed plugin reference"))
        return
    scope, name = m.group(1), m.group(2)

    # Fail-closed scope check — a repo can only reach platform, its own
    # universe, and the local scopes.
    allowed = {"platform", universe} | LOCAL_SCOPES
    if scope not in allowed:
        plan.conflicts.append((
            repo_root / req,
            f"scope '{scope}' is not reachable from universe '{universe}' "
            f"(allowed: platform, {universe}, repo, personal) — refusing",
        ))
        return
    if scope in LOCAL_SCOPES:
        plan.advisories.append(
            f"{req}: repo/personal assets are materialised in place — nothing to fetch")
        return

    pinned = ref.startswith(("sha:", "tag:"))
    if pinned:
        # Verify the pin BEFORE trusting the index — plugins.json is itself a
        # resolution input, and a dirty index could retarget a scope/name.
        want = ref.split(":", 1)[1]
        if ref.startswith("sha:"):
            # sha: must be a literal commit id — rev-parse accepts arbitrary
            # expressions, so sha:HEAD would otherwise always pass.
            if not re.fullmatch(r"[0-9a-fA-F]{7,40}", want):
                plan.conflicts.append((repo_root / req,
                    f"pinned ref '{ref}' — sha: requires a hexadecimal "
                    "commit id"))
                return
            pin_rev = want
        else:
            # git rev-parse accepts revision operators — tag:v2~1 would
            # resolve to refs/tags/v2's PARENT, not a tag named v2~1.
            # check-ref-format rejects ~ ^ : ? * [ \ spaces and "..".
            bad_name = subprocess.run(
                ["git", "check-ref-format", f"tags/{want}"],
                capture_output=True, timeout=10)
            if bad_name.returncode != 0:
                plan.conflicts.append((
                    repo_root / req,
                    f"pinned ref '{ref}' — tag: requires a valid git tag "
                    "name (no revision operators, '..', or spaces)",
                ))
                return
            # tag: resolves strictly under refs/tags/ — tag:main must not
            # satisfy against a branch.
            pin_rev = f"refs/tags/{want}"
        # The registry must BE the checkout (or its registry/ dir) —
        # rev-parse under a registry copied beneath an unrelated repo
        # resolves against the PARENT's refs, verifying the pin against
        # a tree it does not describe.
        top_r = subprocess.run(
            ["git", "-C", str(registry_root), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10)
        if top_r.returncode != 0:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' needs a verifiable git checkout — "
                "the registry source is not a git repository",
            ))
            return
        rr = registry_root.resolve()
        top = Path(top_r.stdout.strip()).resolve()
        if rr != top and rr != top / "registry":
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' needs the registry at a checkout root "
                "or its registry/ dir — a registry nested inside another "
                "repository would verify the pin against the wrong tree",
            ))
            return
        head = git_rev(registry_root, "HEAD")
        if head is None:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' needs a verifiable git checkout — "
                "the registry source is not a git repository",
            ))
            return
        pinned_sha = git_rev(registry_root, pin_rev)
        if pinned_sha is None:
            kind = "tag" if ref.startswith("tag:") else "commit"
            plan.conflicts.append((
                repo_root / req,
                f"pinned {kind} '{want}' does not resolve in the registry "
                "checkout",
            ))
            return
        if pinned_sha != head:
            plan.conflicts.append((
                repo_root / req,
                f"registry checkout is not at the pinned ref '{want}' "
                f"(HEAD {head[:12]}) — check out the pin or use a version range",
            ))
            return
        # HEAD may equal the pin while the worktree is dirty — materialising
        # would copy uncommitted bytes while recording the pinned ref. The
        # check covers the whole registry: plugins.json and every plugin
        # tree are pin inputs.
        dirty = subprocess.run(
            ["git", "-C", str(registry_root), "status", "--porcelain",
             "--untracked-files=all", "--", "."],
            capture_output=True, text=True, timeout=10)
        if dirty.returncode != 0:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' cannot verify worktree cleanliness — "
                "git status failed; refusing to record a pin over "
                "unverifiable bytes",
            ))
            return
        if dirty.stdout.strip():
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' requires a clean worktree — uncommitted "
                "changes under the registry (index and plugin content are "
                "pin inputs)",
            ))
            return
        # porcelain is blind to skip-worktree / assume-unchanged edits —
        # the catalog is a resolution input, so verify the worktree copy
        # byte-for-byte against the pinned object before trusting `index`.
        cat = subprocess.run(
            ["git", "-C", str(registry_root), "show",
             f"{pinned_sha}:./plugins.json"],
            capture_output=True, timeout=10)
        if cat.returncode != 0:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' cannot verify the plugin catalog — "
                "git show <pin>:./plugins.json failed; refusing to resolve "
                "an index the pin cannot vouch for",
            ))
            return
        try:
            live_catalog = (registry_root / "plugins.json").read_bytes()
        except OSError:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}': registry/plugins.json unreadable",
            ))
            return
        if cat.stdout != live_catalog:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}': registry/plugins.json differs from "
                "the pinned object (skip-worktree/assume-unchanged hides "
                "worktree edits from git status) — refusing to install a "
                "catalog the pin never published",
            ))
            return
    else:
        body = ref[1:] if ref.startswith("^") else ref
        if not SEMVER_REF.fullmatch(body):
            plan.conflicts.append((repo_root / req, f"malformed ref '{ref}' — "
                "supported: ^x[.y[.z]], x[.y[.z]], tag:<tag>, sha:<sha>"))
            return

    entry = index.get((scope, name))
    if entry is None:
        plan.conflicts.append((repo_root / req, "not in registry/plugins.json"))
        return
    plugin_dir = registry_root.parent / entry["path"] if not Path(entry["path"]).is_absolute() else Path(entry["path"])
    if not plugin_dir.is_dir():
        plan.conflicts.append((repo_root / req, f"missing plugin dir: {entry['path']}"))
        return
    try:
        # Canonical paths both sides — with a symlinked registry ancestor
        # the lexical relative_to and the resolved tree disagree, so a
        # crafted path could read as inside while resolving outside.
        indexed_rel = plugin_dir.resolve().relative_to(
            registry_root.resolve())
    except ValueError:
        plan.conflicts.append((repo_root / req,
            f"indexed path '{entry['path']}' is outside the registry"))
        return
    if indexed_rel.parts != (scope, name):
        plan.conflicts.append((repo_root / req,
            f"indexed path '{entry['path']}' does not match the requested "
            f"scope/name '{scope}/{name}' — refusing to alias"))
        return
    if plugin_dir.resolve() != plugin_dir:
        # A symlinked plugin dir (or ancestor) aliases another scope's tree —
        # materialising it would distribute the target's content under this
        # plugin's name. Registry lint rejects the same shape at the gate.
        plan.conflicts.append((
            repo_root / req,
            "plugin dir contains a symlink — refusing to materialise through it",
        ))
        return

    manifest_file = plugin_dir / ".claude-plugin" / "plugin.json"
    if pinned:
        # The manifest feeds resolved_version + the lock's sha256 — it is a
        # pin input like any component file, so verify it against the pinned
        # git object too (skip-worktree on THIS file passes every other check
        # while recording modified metadata under the pin's name).
        rel_man = manifest_file.relative_to(registry_root).as_posix()
        try:
            man_blob = subprocess.run(
                ["git", "-C", str(registry_root), "show",
                 f"{pinned_sha}:./{rel_man}"],
                capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            man_blob = None
        if (man_blob is None or man_blob.returncode != 0
                or not manifest_file.is_file()
                or man_blob.stdout != manifest_file.read_bytes()):
            plan.conflicts.append((
                repo_root / req,
                f"{req}: {rel_man} differs from or is absent at the pinned "
                "revision — refusing to record pin metadata from unverifiable bytes",
            ))
            return
    version = None
    if manifest_file.is_file():
        try:
            version = json.loads(manifest_file.read_text(encoding="utf-8"))["version"]
        except (json.JSONDecodeError, KeyError):
            version = None
    # The manifest version is a resolution input: absent/malformed/non-semver
    # values must conflict — silently defaulting to 0.0.0 lets `ref: "0"`
    # satisfy a manifest-less plugin, and parse()'s permissive digit filter
    # would let "1.bad.2" satisfy "1.2".
    if (not isinstance(version, str)
            or not SEMVER_REF.fullmatch(version)):
        plan.conflicts.append((
            repo_root / req,
            f"{req}: .claude-plugin/plugin.json missing, unreadable, or "
            f"carries non-semver version {version!r} — refusing unverifiable "
            "resolution",
        ))
        return
    if not pinned and not version_satisfies(version, ref):
        plan.conflicts.append((
            repo_root / req,
            f"ref '{ref}' not satisfied by registry version {version}",
        ))
        return

    materialised: dict[str, str] = {}
    exec_modes: dict[str, int] = {}
    component_files = (collect_component_files(plugin_dir)
                       if write_components else {})
    pinned_scripts: set[str] | None = None
    pinned_modes: dict[str, str] = {}
    if pinned:
        # Worktree enumeration alone is not authoritative under a pin: a
        # tracked component DELETED while marked skip-worktree leaves status
        # clean and simply never appears in the rglob — the per-file git show
        # would never run on it, materialising an incomplete plugin under the
        # pin's name. Compare the git TREE's file list for each component dir
        # against what the worktree actually holds — enumerated independently
        # of component_files since surface selection may leave that empty.
        # Extra worktree files are already refused per-file below (untracked
        # → no pinned object).
        verify_files = collect_component_files(plugin_dir)
        for comp in COMPONENT_TARGETS:
            rel_dir = (plugin_dir / comp).relative_to(registry_root).as_posix()
            try:
                tree = subprocess.run(
                    ["git", "-C", str(registry_root), "ls-tree", "-r",
                     pinned_sha, "--", rel_dir],
                    capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                tree = None
            if tree is None or tree.returncode != 0:
                plan.conflicts.append((
                    repo_root / req,
                    f"pinned ref '{ref}' cannot enumerate the tracked plugin "
                    "tree — refusing to record a pin over unverifiable state",
                ))
                return
            # '<mode> <type> <sha>\t<path>' — modes are pin inputs too: a
            # skip-worktree exec-bit flip passes the blob comparison while
            # copystat ships the wrong permissions under the pin's name.
            tracked = set()
            for ln in tree.stdout.splitlines():
                if not ln:
                    continue
                meta, _, path = ln.partition("\t")
                tracked.add(path)
                pinned_modes[path] = meta.split(" ", 1)[0]
            present = {
                src.relative_to(registry_root).as_posix()
                for src in verify_files.get(comp, [])
            }
            missing = sorted(tracked - present)
            if missing:
                plan.conflicts.append((
                    repo_root / req,
                    f"{req}: {missing[0]} is tracked at the pinned revision "
                    "but absent from the worktree (skip-worktree deletion?) "
                    "— refusing an incomplete pin",
                ))
                return
        # The bundled-script check inside script_dep_block is a dep decision
        # the pin must also own: read scripts/ from the pinned git tree so an
        # ignored worktree plant or index-hidden deletion cannot flip it
        # while the lock records the same pin.
        rel_sdir = (plugin_dir / "scripts").relative_to(registry_root).as_posix()
        try:
            stree = subprocess.run(
                ["git", "-C", str(registry_root), "ls-tree", "-r",
                 "--name-only", pinned_sha, "--", rel_sdir],
                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            stree = None
        if stree is None or stree.returncode != 0:
            plan.conflicts.append((
                repo_root / req,
                f"pinned ref '{ref}' cannot enumerate the pinned scripts tree "
                "— refusing to make dep decisions on unverifiable state",
            ))
            return
        pinned_scripts = {
            ln[len(rel_sdir) + 1:] for ln in stree.stdout.splitlines()
            if ln and ln.startswith(rel_sdir + "/")
        }
    for comp, files in component_files.items():
        target_root = repo_root / COMPONENT_TARGETS[comp]
        for src in files:
            rel = src.relative_to(plugin_dir / comp)
            dst = target_root / rel
            rel_dst = dst.relative_to(repo_root).as_posix()
            resolved_src = src.resolve()
            if (resolved_src != src
                    or not resolved_src.is_relative_to(plugin_dir)):
                # A symlinked component file (or one behind a linked dir)
                # copies the link target's bytes into the consumer — e.g.
                # agents/leak.md -> /etc/passwd ships /etc/passwd.
                plan.conflicts.append((
                    dst,
                    f"{req}: {rel} is or resolves through a symlink — "
                    "refusing to materialise the link target"))
                continue
            # Anchor the descriptor walk at registry_root, not
            # plugin_dir/comp — a swap on the plugin tree's ancestors
            # between resolved_src and the open would reroute the
            # pathname lookup around the checked root (Codex P1 on
            # #1374, round-7 review).
            got = _read_source(
                registry_root,
                src.relative_to(registry_root).as_posix())
            if got is None:
                plan.conflicts.append((
                    dst,
                    f"{req}: {rel} cannot be read without following a "
                    "link or non-regular file — refusing to materialise "
                    "unverifiable bytes"))
                continue
            src_bytes, src_st = got
            if pinned:
                # Compare against the pinned git OBJECT, not the index or
                # status output: --untracked-files=all is blind to ignored
                # files, and skip-worktree / assume-unchanged index flags
                # let a tracked file's modified worktree bytes pass both
                # checks while not being what the pinned revision holds.
                rel_src = src.relative_to(registry_root).as_posix()
                try:
                    blob = subprocess.run(
                        ["git", "-C", str(registry_root), "show",
                         f"{pinned_sha}:./{rel_src}"],
                        capture_output=True, timeout=10)
                except (OSError, subprocess.SubprocessError):
                    plan.conflicts.append((
                        dst,
                        f"{req}: {rel} cannot be verified against the "
                        "pinned revision — git show failed",
                    ))
                    continue
                if blob.returncode != 0:
                    plan.conflicts.append((
                        dst,
                        f"{req}: {rel} is not tracked at the pinned revision "
                        "(ignored or untracked) — refusing to materialise "
                        "bytes outside the pin",
                    ))
                    continue
                if blob.stdout != src_bytes:
                    plan.conflicts.append((
                        dst,
                        f"{req}: {rel} differs from the pinned git object "
                        "(index flags like skip-worktree can hide the "
                        "divergence) — refusing to materialise",
                    ))
                    continue
                if ((pinned_modes.get(rel_src) == "100755")
                        != bool(src_st.st_mode & 0o111)):
                    plan.conflicts.append((
                        dst,
                        f"{req}: {rel} exec bit differs from the pinned git "
                        "tree (a skip-worktree mode flip hides it from "
                        "status) — refusing to materialise",
                    ))
                    continue
            if (b"CLAUDE_PLUGIN_ROOT" in src_bytes
                    or declares_script_deps(src_bytes)
                    or script_dep_block(
                        plugin_dir, src_bytes, pinned_scripts,
                        (registry_root, pinned_sha)
                        if pinned else None)):
                # Files depending on the plugin install root or on sibling
                # scripts/ cannot run in a resolver install — the resolver
                # does not materialise scripts (surface wiring is a later
                # phase). Shipping them would document commands/skills that
                # fail on invoke.
                plan.advisories.append(
                    f"{req}: {rel} depends on the plugin root or scripts/ — "
                    f"not runnable in resolver mode (needs marketplace install "
                    f"or script wiring); not materialised")
                continue
            # Any symlink in the destination chain — dst itself or an ancestor
            # — makes mkdir/copy2 write through it: outside the repo or across
            # to another locked capability. resolve() != dst proves a link
            # exists regardless of where it points; refuse to write through it.
            if dst.resolve() != dst:
                plan.conflicts.append((
                    dst,
                    "destination path contains a symlink — refusing to materialise "
                    "through it (replace the link with a real directory)",
                ))
                continue
            # Type-check ancestors too — .claude/agents as a plain FILE is
            # not a symlink, passes the checks above, and dst.exists() is
            # False for its children: --apply would copy every earlier file
            # then crash at mkdir(), leaving them materialised without a
            # lock. Reject non-directory ancestors at plan time.
            file_ancestor = None
            for anc in dst.parents:
                if anc == repo_root:
                    break
                if anc.exists() and not anc.is_dir():
                    file_ancestor = anc
                    break
            if file_ancestor is not None:
                plan.conflicts.append((
                    dst,
                    f"destination ancestor {file_ancestor.relative_to(repo_root)} "
                    "is not a directory — refusing to materialise through it",
                ))
                continue
            src_sha = hashlib.sha256(src_bytes).hexdigest()
            if pinned:
                # Under a pin the recorded mode is the pinned TREE's — a
                # worktree chmod on the r/w bits (0644 -> 0600) hides from
                # status AND the blob compare but is not what the pin
                # holds; normalising keeps the install + lock record
                # pin-derived instead of unverified-worktree-derived.
                src_mode = (0o755 if pinned_modes.get(rel_src) == "100755"
                            else 0o644)
                src_exec = src_mode & 0o111
            else:
                src_exec = src_st.st_mode & 0o111
                src_mode = (src_st.st_mode & 0o666) | src_exec
            src_times = (src_st.st_atime_ns, src_st.st_mtime_ns)
            prior = plan.planned.get(rel_dst)
            if prior is not None:
                prior_sha, prior_req, prior_src_mode, prior_install = prior
                # Collide on the providers' SOURCE modes — identical bytes
                # with different masks are order-dependent output. The
                # installed mask is NOT the comparator: an adopted file's
                # entry holds the consumer's own mode, and comparing it
                # against a second provider's source would collide two
                # plugins that agree with each other.
                if prior_sha != src_sha or prior_src_mode != src_mode:
                    plan.conflicts.append((
                        dst,
                        f"output-path collision: {req} provides different content or "
                        f"mode for this path than {prior_req} — refusing to pick a winner",
                    ))
                else:
                    plan.skips.append((dst, f"identical — already provided by {prior_req}"))
                    materialised[rel_dst] = src_sha
                    # The installed file carries the FIRST provider's
                    # install mode — record that, not this provider's.
                    exec_modes[rel_dst] = prior_install
                continue
            # planned keys are file paths only: one plugin shipping
            # .claude/x while another ships .claude/x/y escapes the
            # exact-key check above — --apply would write the file then
            # fail mkdir() on the descendant mid-run, unlocked.
            overlap = next(
                (p for p in plan.planned
                 if p.startswith(rel_dst + "/")
                 or rel_dst.startswith(p + "/")),
                None)
            if overlap is not None:
                plan.conflicts.append((
                    dst,
                    f"output-path collision: {req} plans {rel_dst} which "
                    f"overlaps {overlap} (file vs directory prefix) — "
                    "refusing to materialise",
                ))
                continue
            if not dst.exists():
                plan.absent.add(rel_dst)
            if dst.exists() and not dst.is_file():
                # A directory (or FIFO/socket) at the destination —
                # read_bytes() would crash IsADirectoryError instead of
                # reporting a fail-closed conflict.
                plan.conflicts.append((
                    dst,
                    "destination exists as a non-regular file — refusing to "
                    "overwrite it (remove the directory and re-resolve)",
                ))
                continue
            if dst.exists():
                # 'identical' means bytes AND the any-exec state match — a
                # registry file that gained/lost +x must fall through to the
                # locked drift-repair path, not skip with stale permissions.
                # Exec class is the identity signal here; the full mask is
                # checked separately against the lock record below.
                dst_exec = dst.stat().st_mode & 0o111
                same_exec = bool(dst_exec) == bool(src_exec)
                bytes_match = dst.read_bytes() == src_bytes
                # For a tracked destination the on-disk mode must also match
                # the installed-mode record — a consumer chmod that
                # coincides with a registry chmod is still a local edit.
                rec_exec = locked_exec.get(rel_dst)
                rec_tagged = (isinstance(rec_exec, int)
                              and not isinstance(rec_exec, bool)
                              and rec_exec >= EXEC_TAG)
                exec_consistent = (rel_dst not in locked or rec_exec is None
                                   or _exec_matches(rec_exec,
                                                    dst.stat().st_mode))
                # 'identical' also requires the SOURCE's current mode to be
                # the installed-mode record: a permission-only registry
                # change (0644 -> 0444, same bytes) is registry mode drift,
                # not identity — falling through to the rewrite path keeps
                # the installed copy and the lock record in step. This only
                # gates files the resolver WROTE (in install_prov): their
                # record encodes the source's mode. An adopted file's record
                # encodes the consumer's own mode — comparing it against src
                # would schedule a permanent clobber of a file the consumer
                # owns. A TAGGED record carries the full mask; a legacy
                # untagged one only proves any-exec — under it, r/w-bit
                # drift can't be attributed, so identical requires the full
                # dst mask to equal the source's: ratify neither a possible
                # consumer chmod nor a silent rewrite that would revert it.
                mode_consistent = (
                    rel_dst not in locked or rec_exec is None
                    or rel_dst not in locked_prov
                    or (rec_tagged and _exec_matches(rec_exec, src_mode))
                    or (not rec_tagged
                        and (dst.stat().st_mode & 0o777)
                            == (src_mode & 0o777)))
                if (bytes_match and same_exec and exec_consistent
                        and mode_consistent
                        and rel_dst in locked
                        and locked[rel_dst] is not None
                        and locked[rel_dst] != src_sha):
                    # dst's bytes changed since install — they merely
                    # coincide with the new registry content. Recording
                    # the new digest would claim resolver ownership of a
                    # local edit and let a later --prune delete it; fail
                    # closed and let the operator decide instead.
                    plan.conflicts.append((
                        dst,
                        "materialised file modified since install — its "
                        "bytes now match the registry source, but the local "
                        "edit was never resolver-installed; refusing to "
                        "record ownership of it (delete the file and "
                        "re-resolve, or restore the installed bytes)",
                    ))
                    continue
                if (bytes_match and same_exec and exec_consistent
                        and mode_consistent):
                    plan.skips.append((dst, "identical"))
                    # The lock records the mode of the file actually on
                    # disk — dst's real mask, not the registry source's.
                    # For an adopted untracked file dst is the only truth;
                    # for a tracked identical file dst == record == src.
                    dst_mode = dst.stat().st_mode & 0o777
                    plan.planned[rel_dst] = (src_sha, req, src_mode,
                                             dst_mode)
                    materialised[rel_dst] = src_sha
                    exec_modes[rel_dst] = dst_mode
                elif rel_dst not in locked:
                    plan.conflicts.append((
                        dst,
                        "exists and differs — not lockfile-tracked, refusing to clobber a hand edit",
                    ))
                    continue
                elif locked[rel_dst] is None or sha256(dst) != locked[rel_dst]:
                    plan.conflicts.append((
                        dst,
                        "materialised file modified since install — refusing to clobber a hand "
                        "edit (restore it or delete it and re-resolve)",
                    ))
                    continue
                elif locked_prov.get(rel_dst) in (None, "unknown"):
                    # ADOPTED, or locked before provenance existed: nothing
                    # proves this resolver ever wrote the file — a legacy
                    # lock recorded adopted and installed files alike.
                    # Registry drift must not rewrite a possibly
                    # consumer-owned file nor stamp fresh provenance over
                    # it (a later --prune would then delete it).
                    plan.conflicts.append((
                        dst,
                        "file not provably resolver-installed — the "
                        "registry version changed; delete the file and "
                        "re-resolve to take the registry version, or "
                        "drop the requirement to keep yours",
                    ))
                    continue
                elif (not same_exec or not exec_consistent
                      or not mode_consistent):
                    # Bytes match the install record but the mode state
                    # differs from the source and/or the record — the lock's
                    # installed-mode record distinguishes a local chmod
                    # (refuse) from a registry mode change (repair by
                    # rewriting). No record means the drift cannot be
                    # attributed — fail closed.
                    if (rec_exec is None
                            or not _exec_matches(rec_exec,
                                                 dst.stat().st_mode)):
                        plan.conflicts.append((
                            dst,
                            "exec mode differs from the installed-mode record "
                            "— refusing to clobber a possible local chmod "
                            "(restore the mode or delete the file and "
                            "re-resolve)",
                        ))
                        continue
                    if (not rec_tagged and same_exec
                            and (dst.stat().st_mode & 0o777)
                                != (src_mode & 0o777)):
                        # A legacy any-exec record can't attribute
                        # read/write-bit drift — it only proves the exec
                        # class matched at install. Rewriting to the
                        # registry mask could revert a consumer chmod,
                        # recording 'identical' would ratify it: refuse.
                        plan.conflicts.append((
                            dst,
                            "mode drift beyond the legacy exec record's "
                            "any-executable tracking — the difference "
                            "cannot be attributed (restore the mode or "
                            "delete the file and re-resolve)",
                        ))
                        continue
                    else:
                        # dst mode still matches the install record — the
                        # registry changed mode; repair by rewriting.
                        plan.writes.append((src, dst))
                        plan.planned[rel_dst] = (src_sha, req, src_mode,
                                                 src_mode)
                        plan.payload[rel_dst] = src_bytes
                        plan.times[rel_dst] = src_times
                else:
                    plan.writes.append((src, dst))  # registry drift — update
                    plan.planned[rel_dst] = (src_sha, req, src_mode,
                                             src_mode)
                    plan.payload[rel_dst] = src_bytes
                    plan.times[rel_dst] = src_times
                materialised[rel_dst] = src_sha
                # The identical-skip branch records dst's real mask; every
                # other path installs the source's.
                exec_modes.setdefault(rel_dst, src_mode)
            else:
                plan.writes.append((src, dst))
                plan.planned[rel_dst] = (src_sha, req, src_mode, src_mode)
                plan.payload[rel_dst] = src_bytes
                plan.times[rel_dst] = src_times
                materialised[rel_dst] = src_sha
                exec_modes[rel_dst] = src_mode

    for comp in ("hooks", "scripts", "data", "telemetry"):
        if (plugin_dir / comp).is_dir():
            plan.advisories.append(
                f"{req}: '{comp}/' needs surface wiring (settings merge) — "
                f"not materialised by --apply; see docs/registry.md")

    if pinned:
        plan.pins[req] = pinned_sha
    plan.resolved.append({
        "plugin": req,
        "scope": scope,
        "ref": ref,
        "resolved_version": version,
        "source": entry["path"],
        "files": materialised,
        "exec": exec_modes,
        "sha256": sha256(manifest_file) if manifest_file.is_file() else None,
    })


def load_lock(repo_root: Path) -> tuple[dict, str | None]:
    """(lock doc, error) — a lock that exists but can't be parsed must never
    masquerade as an empty ownership map: --check would report OK while
    resolver-installed files stay behind, and the next --apply would
    overwrite the lock and lose their ownership permanently."""
    p = repo_root / LOCK_PATH
    if not p.is_file():
        return {}, None
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return {}, f"unparseable JSON: {e}"
    if not isinstance(doc, dict):
        return {}, "not a JSON object"
    # Structure validation — a syntactically valid but wrongly-typed lock
    # ({"files": null}, resolved:[1,2]) must fail closed with a repairable
    # conflict, not a TypeError traceback deep in locked_digests.
    files = doc.get("files")
    if "files" in doc:
        if isinstance(files, dict):
            if not all(isinstance(k, str)
                       and (v is None or isinstance(v, str))
                       for k, v in files.items()):
                return {}, "'files' entries must map paths to digests"
        elif isinstance(files, list):
            if not all(isinstance(f, str) for f in files):
                return {}, "'files' list entries must be path strings"
        else:
            return {}, "'files' must be an object or a list"
    resolved = doc.get("resolved")
    if "resolved" in doc and (
            not isinstance(resolved, list)
            or not all(isinstance(r, dict) for r in resolved)):
        return {}, "'resolved' must be a list of plugin objects"
    if isinstance(resolved, list):
        # Nested 'files' maps inside resolved entries feed locked_digests —
        # {"resolved":[{"files":null}]} is valid JSON that TypeErrors there.
        for r in resolved:
            if "files" not in r:
                continue
            rf = r["files"]
            if isinstance(rf, dict):
                ok = all(isinstance(k, str)
                         and (v is None or isinstance(v, str))
                         for k, v in rf.items())
            elif isinstance(rf, list):
                ok = all(isinstance(f, str) for f in rf)
            else:
                ok = False
            if not ok:
                return {}, ("resolved entry 'files' must map paths to "
                            "digests or list path strings")
    provenance = doc.get("provenance")
    if "provenance" in doc and (
            not isinstance(provenance, dict)
            or not all(isinstance(k, str) and isinstance(v, str)
                       for k, v in provenance.items())):
        return {}, "'provenance' must map repo-relative paths to plugin names"
    execmap = doc.get("exec")
    if "exec" in doc and (
            not isinstance(execmap, dict)
            or not all(isinstance(k, str) and isinstance(v, int)
                       for k, v in execmap.items())):
        return {}, "'exec' must map repo-relative paths to exec masks (int)"
    return doc, None


def lock_provenance(lock: dict) -> dict[str, str]:
    """rel path -> the plugin req that installed it, for prune attribution.

    The 'provenance' map is the authority when present — locks written by
    provenance-aware code deliberately omit adopted-on-match files (a file
    the resolver never wrote is never prune-eligible). Backfill from
    resolved[].files only for locks that predate the field. A path present
    only in the top-level 'files' map (a forged or hand-written entry) has
    NO provenance — it is released from tracking, never pruned."""
    prov = lock.get("provenance")
    if isinstance(prov, dict):
        return dict(prov)
    out: dict[str, str] = {}
    # A legacy lock records digests for resolver-written AND adopted-on-
    # match files alike — resolved[].files cannot tell them apart either,
    # so every backfilled entry is 'unknown': prune refuses to unlink what
    # it cannot prove this resolver wrote.
    for r in lock.get("resolved", []):
        rf = r.get("files", {}) if isinstance(r, dict) else {}
        keys = rf.keys() if isinstance(rf, dict) else (
            rf if isinstance(rf, list) else ())
        for k in keys:
            if isinstance(k, str):
                out.setdefault(k, "unknown")
    # Locks written by the shipped resolver before 'provenance' existed hold
    # all ownership in the top-level 'files' map — their resolved[] entries
    # were already serialised without 'files'. Attribute those entries
    # (bounded to resolver-owned roots) so their files stay prune-eligible.
    # The shape is gated on a non-empty resolved[] so a minimal files-only
    # lock (v0/v1 or forged claim) keeps the fail-closed release treatment.
    files_map = lock.get("files")
    resolved_entries = lock.get("resolved")
    if (isinstance(files_map, dict) and isinstance(resolved_entries, list)
            and resolved_entries):
        for k in files_map:
            if (isinstance(k, str)
                    and "/".join(k.split("/")[:2]) in OWNED_ROOTS):
                out.setdefault(k, "unknown")
    return out


def lock_exec_modes(lock: dict) -> dict[str, int]:
    """rel path -> installed mode record, for chmod-drift attribution: the
    lock records the mode the resolver materialised, so a local chmod
    (dst mode != record) is distinguishable from a registry mode change
    (dst mode == record != src mode). Records written by this resolver
    are tagged (EXEC_TAG | full mask); legacy bool/int values are kept
    as-is — they express only an on/off exec state, so drift against
    them compares any-exec or conflicts rather than guesses."""
    execmap = lock.get("exec")
    return dict(execmap) if isinstance(execmap, dict) else {}


def _exec_matches(rec, mode: int) -> bool:
    """Match an installed-mode record against a live st_mode.

    Records this resolver writes are EXEC_TAG-tagged full masks — the
    tag exists so a genuine installed mode of 0 or 0o111 is not mistaken
    for a legacy record. Legacy records — bools and the old any-exec
    masks 0o111/0 — express only an on/off state (git reproduces
    100644/100755 and the umask picks the actual bits), so they compare
    by any-exec."""
    if (isinstance(rec, int) and not isinstance(rec, bool)
            and rec >= EXEC_TAG):
        return (mode & 0o777) == (rec & 0o777)
    return bool(mode & 0o111) == bool(rec)


def _exec_provable(rec, mode: int) -> bool:
    """A prune decision needs the FULL installed mask — a tagged record —
    not the legacy any-exec approximation, and not 'no record at all':
    only a tagged record that still matches the on-disk mode proves the
    file's permissions were never touched since install."""
    return (isinstance(rec, int) and not isinstance(rec, bool)
            and rec >= EXEC_TAG and (rec & 0o777) == (mode & 0o777))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", default="ai-manifest.yaml")
    ap.add_argument("--registry", required=True,
                    help="path to a checkout containing registry/ (e.g. an ai-starter-pack clone)")
    ap.add_argument("--repo-root", default=".")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--check", action="store_true")
    # Explicit no-mutate spelling for wrappers/CI — dry run is the default
    # (absence of --apply/--check), but callers must not have to rely on an
    # implicit mode.
    mode.add_argument("--dry-run", action="store_true")
    ap.add_argument("--prune", action="store_true",
                    help="with --apply, also remove lockfile-tracked files no longer required")
    ap.add_argument("--native-guidance", action="store_true",
                    help="deliver only the shared policy and task procedures to native instruction surfaces; preserve curated capability trees")
    args = ap.parse_args()
    if args.prune and not args.apply:
        ap.error("--prune requires --apply")
    if args.native_guidance and args.prune:
        ap.error("native guidance rollback uses the owning commit, not --prune")

    repo_root = Path(args.repo_root).resolve()
    if args.apply:
        # The mutex must be taken BEFORE the lock is read — the plan
        # that applies is the one the lock snapshot describes.
        with _repo_apply_mutex(repo_root):
            return _run(args, repo_root)
    return _run(args, repo_root)


def _native_guidance_module():
    """Load the bundled helper, independent of unrelated top-level lib packages."""
    spec = importlib.util.spec_from_file_location(
        "_ai_resolve_native_guidance", Path(__file__).resolve().parent / "lib/native_guidance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(args: argparse.Namespace, repo_root: Path) -> int:
    manifest_path = Path(args.manifest)
    if not manifest_path.is_absolute():
        manifest_path = repo_root / manifest_path
    manifest = load_manifest(manifest_path)
    universe = str(manifest["universe"])
    registry_root = find_registry_root(Path(args.registry).resolve())
    index = load_plugins_index(registry_root)
    if args.native_guidance:
        return _native_guidance_module().resolve(
            args, repo_root, sys.modules[__name__], manifest, registry_root, index)
    lock, lock_err = load_lock(repo_root)

    locked_dig = locked_digests(lock)
    plan = Plan()
    # claude-code is the only implemented surface — anything else the
    # manifest selects is advisory until its renderer lands, and a manifest
    # that selects no claude-code must materialise no .claude/ output at all.
    surfaces = manifest.get("surfaces")
    claude_selected = not isinstance(surfaces, list) or "claude-code" in surfaces
    if isinstance(surfaces, list):
        for s in surfaces:
            if s != "claude-code":
                plan.advisories.append(
                    f"surface '{s}' is advisory-only — no renderer yet "
                    "(claude-code is the only implemented surface)")
    install_prov = lock_provenance(lock)
    locked_exec = lock_exec_modes(lock)
    for req in manifest["requires"]:
        plan_requirement(req["plugin"], req["ref"], universe,
                         registry_root, index, repo_root, locked_dig, plan,
                         write_components=claude_selected,
                         locked_exec=locked_exec,
                         locked_prov=install_prov)

    # Orphan detection: lockfile files no longer required. Without --prune an
    # orphan is simply kept (and stays lockfile-tracked) — modified or not.
    # Under --prune a file whose on-disk digest differs from the installed
    # digest (or whose install digest is unknown — v1 locks) may be a hand
    # edit: never unlink it silently, surface it as a conflict.
    current = set()
    for r in plan.resolved:
        current.update(r["files"])
    for f in sorted(locked_dig):
        if f in current:
            continue
        # Containment: the lockfile is data, not authority — a poisoned or
        # legacy-v1 entry (absolute path, .. escape, or anything outside the
        # resolver-owned subtrees — .claude/{skills,agents,commands}) must
        # never steer an unlink outside them. .claude/settings.json and
        # friends are not resolver-owned. Resolve it and fail closed.
        lexical = repo_root / f
        candidate = lexical.resolve()
        # The entry itself may still be a symlink — unlink removes the link,
        # never its target. But a symlink ANCESTOR (.claude/skills/alias ->
        # ../agents) makes unlink traverse the link and delete another
        # capability's file; the parent chain must resolve to itself.
        parent_resolved = lexical.parent.resolve()
        try:
            rel_c = candidate.relative_to(repo_root)
        except ValueError:
            rel_c = None
        if (Path(f).is_absolute() or parent_resolved != lexical.parent
                or rel_c is None
                or "/".join(rel_c.parts[:2]) not in OWNED_ROOTS):
            plan.conflicts.append((
                lexical,
                "lockfile path outside resolver-owned roots or behind a "
                "symlinked directory (.claude/{skills,agents,commands}) — "
                "refusing to act on it "
                "(repair .ai/capability-lock.json manually)",
            ))
            continue
        if f not in install_prov:
            # Never resolver-installed: a pre-existing identical file adopted
            # on sight, a forged claim, or a v1-lock entry. It is the
            # consumer's file — never a prune candidate, never an orphan the
            # resolver tracks; the next lock simply stops watching it.
            plan.advisories.append(
                f"{f}: not resolver-installed — releasing lock tracking "
                "(file kept)")
            continue
        digest = locked_dig[f]
        # Digest checks read THROUGH a symlink (that's what the lock recorded),
        # but removals act on the lexical path — unlinking a symlink entry must
        # remove the link, never its target.
        if (args.prune and install_prov[f] == "unknown"
                and os.path.lexists(lexical)):
            # Backfilled from a pre-provenance legacy lock — the top-level
            # files map never recorded installed-vs-adopted, so the entry may
            # be a consumer file the resolver never wrote. Deletion would be
            # irreversible: refuse and let a human remove it. An already-
            # deleted path falls through to plan.removals — clearing its lock
            # entry unlinks nothing.
            plan.conflicts.append((
                lexical,
                "legacy lock entry with unverifiable provenance — may be an "
                "adopted consumer file; refusing to prune (delete it "
                "manually, then re-resolve)",
            ))
            continue
        if args.prune:
            if (os.path.lexists(lexical) and not lexical.is_file()
                    and not lexical.is_symlink()):
                plan.conflicts.append((
                    lexical,
                    "lockfile-tracked path exists as a non-regular file "
                    "(directory/socket/…) — refusing to prune it",
                ))
            elif lexical.is_symlink():
                # The lock records a resolver-written regular file — a
                # link in its place is a type change even when it resolves
                # to identical bytes (the digest check follows links).
                plan.conflicts.append((
                    lexical,
                    "prune candidate replaced by a symlink — refusing to "
                    "remove a possibly hand-edited path (delete or "
                    "restore it manually, then re-resolve)",
                ))
            elif (lexical.is_file()
                    and (digest is None or sha256(lexical) != digest)):
                plan.conflicts.append((
                    lexical,
                    "prune candidate modified since install — refusing to remove a "
                    "possibly hand-edited file (delete or restore it manually, then re-resolve)",
                ))
            elif (lexical.is_file()
                    and not _exec_provable(locked_exec.get(f),
                                           lexical.stat().st_mode)):
                # Pruning is irreversible — it needs the FULL installed
                # mask, not the legacy any-exec approximation: a consumer
                # chmod of the non-exec bits (0644 -> 0600) leaves the
                # digest AND the any-exec state unchanged, so a missing
                # or untagged record can't prove the file is the one the
                # resolver installed.
                plan.conflicts.append((
                    lexical,
                    "prune candidate has no full installed-mode record to "
                    "verify against — a consumer chmod of the non-exec "
                    "bits is indistinguishable; refusing to remove it "
                    "(delete or restore it manually, then re-resolve)",
                ))
            else:
                plan.removals.append(lexical)
        else:
            plan.removals.append(lexical)

    # A symlinked .ai dir or lock file makes write_text follow the link out of
    # the repo — refuse before any materialisation applies.
    lock_file = repo_root / LOCK_PATH
    if lock_file.resolve() != lock_file:
        plan.conflicts.append((
            lock_file,
            "lockfile destination contains a symlink — refusing to write through it",
        ))
    # Type-check the destination too — --apply copies every planned file
    # BEFORE the lock write; if .ai is a plain file or the lock path is a
    # directory the copy succeeds and the lock fails, leaving materialised
    # files with no ownership record. Reject it at plan time.
    if lock_file.parent.exists() and not lock_file.parent.is_dir():
        plan.conflicts.append((
            lock_file,
            "lockfile parent .ai is not a directory — refusing to materialise "
            "without an ownership path",
        ))
    elif lock_file.exists() and not lock_file.is_file():
        plan.conflicts.append((
            lock_file,
            "lockfile destination is not a regular file — refusing to "
            "materialise without an ownership path",
        ))
    if lock_err:
        plan.conflicts.append((
            lock_file,
            f"capability lock is malformed ({lock_err}) — refusing to infer an "
            f"empty ownership map (repair or delete {LOCK_PATH})",
        ))

    # ---- report ----
    print(f"universe={universe}  registry={registry_root}")
    for r in plan.resolved:
        print(f"  resolve {r['plugin']}@{r['resolved_version']}  ({len(r['files'])} files)")
    for _, dst in plan.writes:
        print(f"  write   {dst}")
    for dst, why in plan.skips[:20]:
        print(f"  skip    {dst} ({why})")
    if len(plan.skips) > 20:
        print(f"  skip    … {len(plan.skips) - 20} more identical")
    for dst in plan.removals:
        print(f"  prune   {dst} {'(will remove)' if args.prune else '(kept — --prune to remove)'}")
    for a in plan.advisories:
        print(f"  note    {a}")
    for dst, why in plan.conflicts:
        print(f"  CONFLICT {dst}: {why}")

    if plan.conflicts:
        print(f"\n{len(plan.conflicts)} conflict(s) — fail-closed, nothing applied")
        return 1

    if args.check:
        drift = [d for _, d in plan.writes]
        # Verify the lock itself, not just file bytes — a consumer whose
        # files match the registry but whose lock is missing or stale has
        # no ownership record: CI would pass, then a later registry update
        # reads the files as untracked hand edits and refuses to update.
        # Expected doc mirrors exactly what --apply would write.
        expected_files = {rel: digest for r in plan.resolved
                          for rel, digest in r["files"].items()}
        for f in plan.removals:
            rel = f.relative_to(repo_root).as_posix()
            expected_files[rel] = locked_dig[rel]
        expected_resolved = [{k: v for k, v in r.items()
                              if k not in ("files", "exec")}
                             for r in plan.resolved]
        expected_written = {dst.relative_to(repo_root).as_posix()
                            for _, dst in plan.writes}
        expected_prov = {}
        for r in plan.resolved:
            for rel in r["files"]:
                if rel in expected_written:
                    expected_prov[rel] = r["plugin"]
                elif rel in install_prov:
                    # Carried record — including 'unknown' backfill, which
                    # must never silently upgrade to a real plugin name.
                    expected_prov[rel] = install_prov[rel]
        for f in plan.removals:
            rel = f.relative_to(repo_root).as_posix()
            if rel in install_prov:
                expected_prov[rel] = install_prov[rel]
        expected_exec = {rel: (mode | EXEC_TAG) for r in plan.resolved
                         for rel, mode in r["exec"].items()}
        for f in plan.removals:
            rel = f.relative_to(repo_root).as_posix()
            if rel in locked_exec:
                expected_exec[rel] = locked_exec[rel]
        lock_missing = not lock_file.is_file()
        expected_lock = {
            "version": 1,
            "universe": universe,
            "resolved": expected_resolved,
            "files": expected_files,
            "provenance": expected_prov,
            "exec": expected_exec,
        }
        lock_stale = lock != expected_lock
        # Kept orphans are still lockfile-tracked: a modified or deleted one
        # is drift, not a pass — the expected-lock comparison is
        # self-referential, so verify on-disk bytes against the recorded
        # digest. A v1-lock orphan with no recorded digest can only be
        # existence-verified; --apply upgrades it to a full record.
        orphan_drift = []
        for f in plan.removals:
            rel = f.relative_to(repo_root).as_posix()
            digest = locked_dig[rel]
            if not os.path.lexists(f):
                orphan_drift.append(f"{rel} (missing)")
                continue
            if f.is_symlink():
                # The lock records a resolver-written regular file — a link in
                # its place is a type change even when it resolves to identical
                # bytes (the digest check follows links; the exec check skips
                # them).
                orphan_drift.append(f"{rel} (replaced by a symlink)")
                continue
            if not f.is_file():
                # A fifo, device, socket or directory in the recorded file's
                # place IS drift — and hashing must never run here: opening
                # a fifo blocks until a writer shows up.
                orphan_drift.append(
                    f"{rel} (replaced by a non-regular file)")
                continue
            if digest is not None:
                try:
                    on_disk = sha256(f)
                except OSError:
                    on_disk = None
                if on_disk != digest:
                    orphan_drift.append(f"{rel} (modified)")
            rec = locked_exec.get(rel)
            if (rec is not None and f.is_file() and not f.is_symlink()
                    and not _exec_matches(rec, f.stat().st_mode)):
                orphan_drift.append(f"{rel} (exec mode changed)")
        if drift or orphan_drift or lock_missing or lock_stale:
            for od in orphan_drift:
                print(f"  drift   {od}")
            if lock_missing:
                print("\nDRIFT: capability lock missing — run --apply to "
                      "establish ownership")
            elif lock_stale:
                print("\nDRIFT: capability lock is stale — run --apply to "
                      "refresh ownership")
            print("\nDRIFT: materialised state differs from registry source")
            return 1
        print("\nOK: materialised state matches registry source")
        return 0

    if args.apply:
        # Probe the lock destination AND every write/removal parent BEFORE
        # materialising anything — a read-only target found mid-apply would
        # strand earlier writes with no ownership record, and the retry
        # would adopt them as local files (the next registry update then
        # conflicts instead of updating).
        probe_dirs = {lock_file.parent} | {dst.parent
                                         for _, dst in plan.writes}
        if args.prune:
            # A missing orphan needs no parent probe — unlinking it is a
            # no-op; only its lock entry is cleared. Probing a read-only
            # parent anyway would block pruning of unrelated files.
            probe_dirs |= {f.parent for f in plan.removals
                           if os.path.lexists(f)}
        pd = lock_file.parent
        dfds: dict[str, int] = {}
        try:
            for pd in sorted(probe_dirs):
                if _HAS_DIRFD:
                    rel_par = pd.relative_to(repo_root).as_posix()
                    # secure_dir_fd creates missing components AND holds the
                    # verified dir open — the write probe lands inside it
                    # without re-walking a path a symlink could redirect.
                    dfds[rel_par] = secure_dir_fd(repo_root, rel_par)
                    pn = f".write-probe.{os.urandom(4).hex()}"
                    pfd = os.open(pn, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                  0o600, dir_fd=dfds[rel_par])
                    os.close(pfd)
                    os.unlink(pn, dir_fd=dfds[rel_par])
                else:
                    pd.mkdir(parents=True, exist_ok=True)
                    probe_fd, probe_name = tempfile.mkstemp(
                        dir=pd, prefix=".write-probe.", suffix=".tmp")
                    os.close(probe_fd)
                    Path(probe_name).unlink()
        except OSError as e:
            for dfd in dfds.values():
                os.close(dfd)
            sys.stderr.write(f"FAIL: cannot write to {pd}: {e}\n")
            return 2

        def parent_fd(p: Path) -> int | None:
            if not _HAS_DIRFD:
                return None
            rel = p.relative_to(repo_root).as_posix()
            if rel not in dfds:
                dfds[rel] = secure_dir_fd(repo_root, rel)
            return dfds[rel]

        # Rollback journal — each entry is (dst, prior_bytes, prior_mode,
        # created_inode); prior_bytes None marks a destination that did
        # not exist before this apply, and created_inode pins its
        # deletion to the inode this resolver created — a name that now
        # resolves to a different file is not ours to unlink. A failure
        # AFTER the first materialised output (a mid write, or the lock
        # write itself) would otherwise leave files the lock never
        # recorded — the next run would adopt them without provenance
        # and a later registry update would conflict on files this
        # resolver actually put there. Restore every touched destination
        # instead: apply is all-or-nothing.
        undo: list[tuple[Path, bytes | None, int | None,
                         tuple[int, int] | None]] = []

        def rollback() -> None:
            for dst, prior, mode, ino, times in reversed(undo):
                try:
                    if prior is None:
                        if ino is not None:
                            try:
                                if _HAS_DIRFD:
                                    cur = os.stat(
                                        dst.name,
                                        dir_fd=parent_fd(dst.parent),
                                        follow_symlinks=False)
                                else:
                                    cur = os.stat(
                                        dst, follow_symlinks=False)
                            except OSError:
                                continue  # already gone — nothing to undo
                            if (cur.st_dev, cur.st_ino) != ino:
                                # The name was renamed/replaced since the
                                # write — unlinking it would delete a file
                                # this run did not create.
                                sys.stderr.write(
                                    "note: rollback left "
                                    f"{dst.relative_to(repo_root).as_posix()}"
                                    " in place — the path no longer resolves"
                                    " to the file this run created\n")
                                continue
                        if _HAS_DIRFD:
                            os.unlink(dst.name,
                                      dir_fd=parent_fd(dst.parent))
                        else:
                            dst.unlink(missing_ok=True)
                    else:
                        if ino is not None:
                            # Compare-and-restore: the inode this run
                            # installed must still own the name — a
                            # concurrent replacement after our write is
                            # not ours to overwrite (Codex on
                            # vendored-resolver review).
                            try:
                                if _HAS_DIRFD:
                                    cur = os.stat(
                                        dst.name,
                                        dir_fd=parent_fd(dst.parent),
                                        follow_symlinks=False)
                                else:
                                    cur = os.stat(
                                        dst, follow_symlinks=False)
                            except OSError:
                                continue
                            if (cur.st_dev, cur.st_ino) != ino:
                                sys.stderr.write(
                                    "note: rollback left "
                                    f"{dst.relative_to(repo_root).as_posix()}"
                                    " in place — the path no longer resolves"
                                    " to the file this run wrote\n")
                                continue
                        # Restore bytes, mode AND the original timestamps —
                        # a fresh inode without `times` would read as a
                        # change to timestamp-based builds and watchers
                        # even though the apply failed.
                        atomic_replace(
                            dst,
                            lambda f, b=prior: f.write(b),
                            times=times,
                            mode=mode,
                            dfd=parent_fd(dst.parent))
                except OSError as re:
                    # Best-effort restore — a write that already failed
                    # (e.g. ENOSPC) will likely fail here too; surface it
                    # but keep unwinding the rest of the journal.
                    sys.stderr.write(
                        f"note: rollback could not restore "
                        f"{dst.relative_to(repo_root).as_posix()}: {re}\n")

        # Pruned files are staged under `.ai-prune-<name>` and kept until
        # the lock commits: restoring is a RENAME BACK (no byte rewrite,
        # no free space needed — a rollback that recreated the file could
        # die on ENOSPC or clobber a path recreated after staging).
        staged: list[tuple[Path, Path, int | None]] = []

        def restore_staged() -> None:
            """Rename each staged prune back to its original name — only
            while that name is still free. A file recreated at the path
            after staging owns it and must not be overwritten."""
            for f_, tmp_, dfd_ in reversed(staged):
                try:
                    if os.path.lexists(f_):
                        continue
                    if _HAS_DIRFD and dfd_ is not None:
                        os.rename(tmp_.name, f_.name,
                                  src_dir_fd=dfd_, dst_dir_fd=dfd_)
                    else:
                        tmp_.rename(f_)
                except OSError:
                    pass

        try:
            def snapshot(d: Path):
                # (bytes, mode, (atime_ns, mtime_ns)) of d's current
                # content WITHOUT following links — None only when d is
                # confirmed ABSENT. A link or
                # non-regular file raises: recording one as 'absent' would
                # journal a bogus prior state, and --apply must abort on a
                # destination swapped in after planning rather than write
                # over it. Any OTHER open error (EACCES, EMFILE, ...)
                # propagates — journaling a failed read as 'absent' would
                # make rollback unlink an existing file. O_NONBLOCK: a
                # destination swapped to a FIFO must not hang the apply
                # waiting on a writer.
                if _HAS_DIRFD:
                    try:
                        fd = os.open(
                            d.name,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=parent_fd(d.parent))
                    except OSError as e:
                        if e.errno == errno.ENOENT:
                            return None
                        if e.errno == errno.ELOOP:
                            raise OSError(
                                "destination is a symlink: "
                                f"{d.relative_to(repo_root).as_posix()}")
                        raise
                    with os.fdopen(fd, "rb") as fh:
                        st = os.fstat(fh.fileno())
                        if not stat.S_ISREG(st.st_mode):
                            raise OSError(
                                "destination is not a regular file: "
                                f"{d.relative_to(repo_root).as_posix()}")
                        return (fh.read(), st.st_mode & 0o777,
                                (st.st_atime_ns, st.st_mtime_ns))
                if d.is_symlink():
                    raise OSError(
                        "destination is a symlink: "
                        f"{d.relative_to(repo_root).as_posix()}")
                try:
                    if d.is_file():
                        st = d.stat()
                        return (d.read_bytes(), st.st_mode & 0o777,
                                (st.st_atime_ns, st.st_mtime_ns))
                except FileNotFoundError:
                    return None
                if os.path.lexists(d):
                    raise OSError(
                        "destination is not a regular file: "
                        f"{d.relative_to(repo_root).as_posix()}")
                return None

            # The registry digests the plan accepted for every written
            # destination — the state a legacy (digest-less) lock entry
            # compares against.
            plan_dig = {rel: d for r in plan.resolved
                        for rel, d in r["files"].items()}
            for src, dst in plan.writes:
                rel_dst = dst.relative_to(repo_root).as_posix()
                if not _HAS_DIRFD:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                snap = snapshot(dst)
                # The snapshot must equal the state the plan accepted:
                # tracked paths were verified byte-for-byte against the
                # lock (digest + installed-mode record), untracked ones
                # were verified absent. Anything else is a concurrent
                # edit — abort rather than silently clobber it.
                want = locked_dig.get(rel_dst)
                rec_mode = locked_exec.get(rel_dst)
                if snap is None:
                    if (rel_dst in locked_dig
                            and rel_dst not in plan.absent):
                        raise OSError(
                            "tracked destination vanished since planning: "
                            f"{rel_dst}")
                elif rel_dst not in locked_dig:
                    raise OSError(
                        "destination changed since planning — refusing to "
                        "clobber a possible concurrent edit: " f"{rel_dst}")
                elif want is None:
                    # Legacy lock rows carry no digest — the state the
                    # plan accepted is 'bytes identical to the registry
                    # source' (a mode-driven repair write). Compare
                    # against the plan's recorded digest, not the absent
                    # lock one; the mode is intentionally unchecked —
                    # differing mode is the reason this write exists
                    # (Devin on vendored-resolver review).
                    if (hashlib.sha256(snap[0]).hexdigest()
                            != plan_dig.get(rel_dst)):
                        raise OSError(
                            "destination changed since planning — refusing "
                            "to clobber a possible concurrent edit: "
                            f"{rel_dst}")
                elif (hashlib.sha256(snap[0]).hexdigest() != want
                        or not (rec_mode is None
                                or _exec_matches(rec_mode, snap[1]))):
                    raise OSError(
                        "destination changed since planning — refusing to "
                        "clobber a possible concurrent edit: " f"{rel_dst}")
                undo.append((dst,
                             snap[0] if snap else None,
                             snap[1] if snap else None, None,
                             snap[2] if snap else None))
                # Write the bytes the plan checksummed, not a fresh read of
                # src — a registry file swapped between plan and apply
                # would otherwise ship content the lock never digested.
                planned = plan.planned.get(rel_dst)
                # The FULL planned mask lands on the temp before the
                # rename — a post-rename chmod could follow a swapped-in
                # symlink.
                atomic_replace(
                    dst,
                    lambda f, b=plan.payload[rel_dst]: f.write(b),
                    times=plan.times.get(rel_dst),
                    mode=(planned[3] if planned is not None else None),
                    dfd=parent_fd(dst.parent))
                # Bind rollback to the inode this write installed —
                # a name swapped to a different file before a rollback
                # must be neither unlinked nor overwritten (new files get
                # compare-and-unlink; updates get compare-and-restore —
                # consumer review of the vendored resolver).
                if _HAS_DIRFD:
                    st = os.stat(dst.name,
                                 dir_fd=parent_fd(dst.parent),
                                 follow_symlinks=False)
                else:
                    st = os.stat(dst, follow_symlinks=False)
                undo[-1] = (dst,
                            snap[0] if snap else None,
                            snap[1] if snap else None,
                            (st.st_dev, st.st_ino),
                            snap[2] if snap else None)
            if args.prune:
                for f in plan.removals:
                    rel_f = f.relative_to(repo_root).as_posix()
                    if not os.path.lexists(f):
                        # Already gone — removal is a lock-entry clear only.
                        # Checking BEFORE snapshot matters twice: snapshot's
                        # parent_fd creates missing directories, so a pruned
                        # file under a deleted dir would resurrect the whole
                        # tree — and fail under a read-only ancestor, which
                        # a no-op removal never needed.
                        continue
                    # Regular files only — a symlink reached removals only
                    # through the kept-path branch, and unlink on it is
                    # never a resolver-approved deletion. Re-stat WITHOUT
                    # following links immediately before the unlink: a
                    # candidate swapped for a symlink or directory after
                    # planning must fail the whole apply (rollback), not
                    # be silently skipped while its lock entry drops.
                    # Bind verification to the directory entry actually
                    # deleted: the digest/mode check would otherwise run on
                    # one inode while os.unlink acts on whatever the name
                    # resolves to when it fires — a concurrent
                    # rename-replace could swap in an unverified file
                    # between the two. POSIX has no compare-and-unlink, so
                    # move the entry to a private name inside the same
                    # directory first: the moved inode is provably the
                    # verified one, and a failed check can put it back.
                    tmp = f.parent / (".ai-prune-" + f.name)
                    if os.path.lexists(tmp):
                        raise OSError(
                            "prune staging name already exists: "
                            f"{tmp.relative_to(repo_root).as_posix()}")
                    dfd = parent_fd(f.parent) if _HAS_DIRFD else None
                    if _HAS_DIRFD:
                        try:
                            os.rename(f.name, tmp.name,
                                      src_dir_fd=dfd, dst_dir_fd=dfd)
                        except OSError as e:
                            if e.errno == errno.ENOENT:
                                continue  # raced deletion — still a no-op
                            raise
                    else:
                        try:
                            f.rename(tmp)
                        except FileNotFoundError:
                            continue  # raced deletion — still a no-op

                    def _restore() -> None:
                        try:
                            # A newcomer that took the original name is
                            # not ours to clobber — leave the moved entry
                            # under its private name; the raise below
                            # aborts the apply either way.
                            if os.path.lexists(f):
                                return
                            if _HAS_DIRFD:
                                os.rename(tmp.name, f.name,
                                          src_dir_fd=dfd,
                                          dst_dir_fd=dfd)
                            else:
                                tmp.rename(f)
                        except OSError:
                            pass

                    try:
                        snap = snapshot(tmp)
                        if snap is not None:
                            # Re-verify against the lock BEFORE unlinking
                            # — the digest/mode check at plan time is a
                            # stale read by now: a hand edit between plan
                            # and apply must abort (and roll back), not
                            # delete the edited file.
                            want_dig = locked_dig.get(rel_f)
                            if (want_dig is None
                                    or hashlib.sha256(snap[0]).hexdigest()
                                    != want_dig
                                    or not _exec_provable(
                                        locked_exec.get(rel_f), snap[1])):
                                raise OSError(
                                    "prune target changed since planning "
                                    "(digest or mode drift) — refusing to "
                                    "remove a possibly hand-edited file: "
                                    f"{rel_f}")
                    except OSError:
                        # A read failure must not strand the file under
                        # its staging name — put it back before the abort
                        # unwinds the rest of the apply.
                        _restore()
                        raise
                    if snap is None:
                        continue  # raced deletion — still a no-op
                    # Keep the staged file until the lock commits — a
                    # failed apply restores it by RENAMING BACK (no byte
                    # rewrite, no free space needed, cannot overwrite a
                    # file recreated at the original name). It never
                    # joins `undo` — the byte-restore path is the bug
                    # class this avoids.
                    staged.append((f, tmp, dfd))
                    print(f"  removed "
                          f"{f.relative_to(repo_root).as_posix()}")
        except OSError as e:
            restore_staged()
            rollback()
            for dfd in dfds.values():
                os.close(dfd)
            sys.stderr.write(f"FAIL: cannot apply: {e}\n")
            return 2
        # Skipped (identical) destinations get their digest copied into the
        # lock without a write — re-verify each one still matches what
        # planning saw, or the lock records a stale ownership entry for a
        # file edited in between (consumer review of the vendored resolver).
        try:
            stale = _stale_skip(repo_root, plan, snapshot)
            if stale is not None:
                raise OSError(
                    "identical destination changed since planning — "
                    "refusing to record a stale lock entry: "
                    f"{stale}")
        except OSError as e:
            restore_staged()
            rollback()
            for dfd in dfds.values():
                os.close(dfd)
            sys.stderr.write(f"FAIL: cannot apply: {e}\n")
            return 2
        new_files = {rel: digest for r in plan.resolved
                     for rel, digest in r["files"].items()}
        if not args.prune:
            # Kept orphans stay lockfile-tracked so a later --apply --prune
            # (or --check) still knows they were installed by the resolver.
            for f in plan.removals:
                rel = f.relative_to(repo_root).as_posix()
                new_files[rel] = locked_dig[rel]
        written = {dst.relative_to(repo_root).as_posix()
                   for _, dst in plan.writes}
        # Provenance = files this resolver wrote THIS run or carried from an
        # earlier install record. A pre-existing file that merely matched the
        # registry content is adopted for drift-watching only — never
        # provenanced, so --prune can never unlink a file the resolver did
        # not put there.
        new_prov = {}
        for r in plan.resolved:
            for rel in r["files"]:
                if rel in written:
                    new_prov[rel] = r["plugin"]
                elif rel in install_prov:
                    # Carried record — 'unknown' legacy backfill stays
                    # 'unknown' until this resolver actually writes the file.
                    new_prov[rel] = install_prov[rel]
        if not args.prune:
            for f in plan.removals:
                rel = f.relative_to(repo_root).as_posix()
                if rel in install_prov:
                    new_prov[rel] = install_prov[rel]
        new_exec = {rel: (mode | EXEC_TAG) for r in plan.resolved
                    for rel, mode in r["exec"].items()}
        if not args.prune:
            for f in plan.removals:
                rel = f.relative_to(repo_root).as_posix()
                if rel in locked_exec:
                    new_exec[rel] = locked_exec[rel]
        lock_doc = {
            "version": 1,
            "universe": universe,
            "resolved": [{k: v for k, v in r.items()
                          if k not in ("files", "exec")} for r in plan.resolved],
            "files": new_files,
            "provenance": new_prov,
            "exec": new_exec,
        }
        lock_file = repo_root / LOCK_PATH
        # Atomic like the component writes — write_text truncates a
        # hard-linked lock's shared inode (external peer), and a crash
        # mid-write would leave a partial ownership record.
        try:
            if not _HAS_DIRFD:
                lock_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_replace(
                lock_file,
                lambda f: f.write(json.dumps(lock_doc, indent=2)
                                  .encode("utf-8") + b"\n"),
                dfd=parent_fd(lock_file.parent))
        except OSError as e:
            # Roll the outputs back too — leaving them on disk untracked
            # would let the next run adopt them without provenance.
            restore_staged()
            rollback()
            for dfd in dfds.values():
                os.close(dfd)
            sys.stderr.write(f"FAIL: cannot write {LOCK_PATH}: {e}\n")
            return 2
        # The lock is committed — staged prunes are now durable. Unlink
        # through the still-open verified dir FD: a parent renamed and
        # replaced by a symlink since staging can't redirect the delete
        # outside the repository (Codex on vendored-resolver review).
        for _f, tmp, _dfd in staged:
            try:
                if _HAS_DIRFD and _dfd is not None:
                    os.unlink(tmp.name, dir_fd=_dfd)
                else:
                    tmp.unlink()
            except OSError as e:
                print("  note: staged prune entry left at "
                      f"{tmp.relative_to(repo_root).as_posix()} ({e})")
        for dfd in dfds.values():
            os.close(dfd)
        if args.prune:
            # Only once the lock is durably written — pruning an emptied
            # parent dir BEFORE this point would leave rollback() unable
            # to recreate the file it is restoring.
            for f in plan.removals:
                d = f.parent
                try:
                    # Revalidate the WHOLE ancestor chain WITHOUT
                    # following links — the verified dir FDs are closed
                    # by now, and `islink(d)` only checks the final
                    # component: `.claude` swapped to a symlink would
                    # make is_dir/iterdir/rmdir act on a `commands`
                    # dir outside repo_root (Codex on vendored-resolver
                    # review).
                    chain = [d] + list(d.parents)
                    chain = chain[:chain.index(repo_root)]
                    while (d != repo_root
                           and not any(os.path.islink(a) for a in chain)
                           and d.is_dir()
                           and not any(d.iterdir())):
                        d.rmdir()
                        d = d.parent
                        chain = chain[1:]
                except OSError:
                    # Best-effort cleanup — a read-only parent (or a
                    # missing orphan's dir) is cosmetic; the lock is
                    # already correct.
                    print("  note: empty-directory cleanup skipped for "
                          f"{d.relative_to(repo_root).as_posix()} "
                          "(permission denied)")
        print(f"\napplied: {len(plan.writes)} write(s), lock -> {LOCK_PATH}")
        return 0

    print(f"\ndry-run: {len(plan.writes)} write(s), {len(plan.skips)} identical, "
          f"{len(plan.removals)} orphaned — pass --apply to materialise")
    return 0


def locked_digests(lock: dict) -> dict[str, str | None]:
    """All lockfile-tracked repo-relative paths -> installed sha256 (or None
    for v1 locks that recorded paths without digests)."""
    out: dict[str, str | None] = {}
    if not lock:
        return out
    files = lock.get("files", {})
    if isinstance(files, dict):
        out.update(files)
    else:
        out.update((f, None) for f in files)
    for r in lock.get("resolved", []):
        rf = r.get("files", {})
        if isinstance(rf, dict):
            for k in rf:
                out.setdefault(k, rf[k])
        else:
            for k in rf:
                out.setdefault(k, None)
    return out


if __name__ == "__main__":
    sys.exit(main())
