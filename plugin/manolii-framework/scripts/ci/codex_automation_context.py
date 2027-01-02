"""Bounded inert guest metadata; never host authentication or execution proof."""

import bisect
import json
import os
from pathlib import Path
import re
import stat

CONTEXT = Path("/input/codex-automation.json")
SCHEMA = "codex-automation-context/v1"
FIELDS = frozenset({"schema", "repository", "pull_request", "base_sha", "head_sha", "role",
                    "data_sensitivity", "reasoning_effort", "controller_run_id",
                    "controller_run_attempt", "selected_roles"})
ROLES = frozenset({"assessment", "triage", "critic", "judge", "implementation", "autofix"})
# Optional, and absent means none, so hosts that predate them stay valid:
# owner-declared paths left out of the model-reviewed diff, and the required
# security roles this transport may run for this change.
OPTIONAL_FIELDS = frozenset({"review_exclude_paths", "subscription_security_roles"})
# The required security roles that an owner can move to the subscription: each
# reads only the diff. ``sast-scan`` and ``security-deep-dive`` judge scanner
# evidence that this transport does not carry, so they are always held.
SUBSCRIPTION_SECURITY_ROLES = frozenset({"security-boundary-test", "shell-security"})
MAX_GLOBS = 32
MAX_GLOB_CHARS = 200
# Never excluded, whatever the owner's globs say: CI, agent and instruction
# surfaces stay in front of the reviewers and the classifier's deployment floor.
PROTECTED_PREFIXES = (".github/", ".claude/", ".ai/", ".cursor/", ".codex/", ".agents/", ".gemini/",
                      ".windsurf/")
PROTECTED_NAMES = frozenset({"AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md", "GEMINI.md",
                             ".cursorrules", "CODEOWNERS", ".coderabbit.yaml", ".mcp.json"})
PROTECTED_DIRS = frozenset(prefix.rstrip("/") for prefix in PROTECTED_PREFIXES)


def valid_glob(glob):
    # Printable ASCII without JSON-escaped characters: 32 globs of 200
    # characters always serialise into the 16 KiB context the guest accepts.
    return (isinstance(glob, str) and 1 <= len(glob) <= MAX_GLOB_CHARS
            and not any(c < " " or c > "~" or c in "\"\\" for c in glob))


def valid_globs(globs):
    # Only reads the workflow-admission lint recognises (any/len/isinstance):
    # this runs on the privileged prepare path.
    return (isinstance(globs, list) and len(globs) <= MAX_GLOBS
            and not any(not valid_glob(g) for g in globs) and len({*globs}) == len(globs))


def _segment_match(pattern, text):
    """``*`` and ``?`` within one path segment; iterative, no regex backtracking
    (the matched names are attacker-chosen)."""
    p = t = 0
    star = mark = -1
    while t < len(text):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif p < len(pattern) and (pattern[p] == "?" or pattern[p] == text[t]):
            p += 1
            t += 1
        elif star >= 0:
            mark += 1
            t, p = mark, star + 1
        else:
            return False
    return not pattern[p:].strip("*")


def _advance(segment, last, reach, parts):
    """``reach[j]``: the pattern so far matches the first ``j`` path segments.
    ``**`` is zero or more segments, but at least one when it ends the glob
    (``docs/**`` is the tree below ``docs``, not a file named ``docs``)."""
    if segment != "**":
        return [False] + [reach[j - 1] and _segment_match(segment, parts[j - 1]) for j in range(1, len(parts) + 1)]
    out, seen = [], False
    for ok in reach:
        before, seen = seen, seen or ok
        out.append(before if last else seen)
    return out


def glob_matches(glob, path):
    parts = path.split("/")
    reach = [True] + [False] * len(parts)
    segments = glob.split("/")
    for index, segment in enumerate(segments):
        reach = _advance(segment, index == len(segments) - 1, reach, parts)
    return reach[-1]


def review_protected(path):
    """True for a path that must stay in the reviewed diff: a protected file
    name, or a protected directory name at any level (a bare file or link named
    like a protected directory included)."""
    parts = path.split("/")
    return parts[-1] in PROTECTED_NAMES or any(part in PROTECTED_DIRS for part in parts)


# The guest names at most this many excluded paths, in at most this much
# escaped JSON; beyond either it excludes nothing and reviews the full diff.
MAX_EXCLUDED_PATHS = 1000
MAX_EXCLUDED_REPORT_CHARS = 256 * 1024


def exclusion_report_fits(names):
    """Whether ``names`` (``str``) fit the exclusion budget the guest applies."""
    names = list(names)
    return len(names) <= MAX_EXCLUDED_PATHS and len(json.dumps(names)) <= MAX_EXCLUDED_REPORT_CHARS


def changed_ancestors(names, sep="/"):
    """Changed names (``str`` or raw ``bytes``) that are a parent of another one.

    A changed path that is also the parent of another changed path (a file in
    one revision, a directory in the other) is never excluded: Git's exclusion
    pathspec would also drop its descendants, protected ones included.

    Only changed names are returned (callers test changed names against the
    result), so no intermediate prefix is ever built: sorted order puts a
    name's descendants directly after ``name + sep``."""
    ordered = sorted(set(names))
    found = set()
    for name in ordered:
        probe = name + sep
        i = bisect.bisect_left(ordered, probe)
        if i < len(ordered) and ordered[i].startswith(probe):
            found.add(name)
    return found


def review_excluded(globs, path):
    """True when an owner glob matches ``path`` and it is not protected."""
    return bool(globs) and not review_protected(path) and any(glob_matches(g, path) for g in globs)


def _pairs(rows):
    value = {}
    for k, v in rows:
        if k in value:
            raise ValueError("subscription_context_unavailable")
        value[k] = v
    return value


def _constant(_value):
    raise ValueError("subscription_context_unavailable")


def valid_security_roles(roles):
    return (isinstance(roles, list) and not any(not isinstance(v, str) for v in roles)
            and len({*roles}) == len(roles) and not {*roles} - SUBSCRIPTION_SECURITY_ROLES)


def _valid_lists(value):
    roles = value["selected_roles"]
    return (isinstance(roles, list) and len(roles) <= 100
            and all(isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", v) for v in roles)
            and len(set(roles)) == len(roles)
            and valid_globs(value.get("review_exclude_paths", []))
            and valid_security_roles(value.get("subscription_security_roles", []))
            and not set(value.get("subscription_security_roles", [])) - set(roles))


def read_context(path=CONTEXT, environ=None):
    env = os.environ if environ is None else environ
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o222 or info.st_size > 16384:
            raise ValueError("invalid context input")
        raw = path.read_bytes()
        if len(raw) > 16384:
            raise ValueError("context exceeds limit")
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)
    except (OSError, ValueError, RecursionError):
        raise ValueError("subscription_context_unavailable") from None
    if (
        not isinstance(value, dict) or set(value) - OPTIONAL_FIELDS != FIELDS
        or value.get("schema") != SCHEMA
        or not isinstance(value.get("repository"), str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value["repository"])
        or any(type(value.get(k)) is not int or value[k] <= 0
               for k in ("pull_request", "controller_run_id", "controller_run_attempt"))
        or any(not isinstance(value.get(k), str) or not re.fullmatch(r"[a-f0-9]{40}", value[k])
               for k in ("base_sha", "head_sha"))
        or not isinstance(value.get("role"), str) or value["role"] not in ROLES
        or value.get("data_sensitivity") not in ("public", "internal")
        or value.get("reasoning_effort") not in ("medium", "xhigh")
    ):
        raise ValueError("subscription_context_invalid")
    if not _valid_lists(value):
        raise ValueError("subscription_context_invalid")
    expected = {"repository": "GITHUB_REPOSITORY", "pull_request": "PR_NUMBER",
                "base_sha": "PR_BASE_SHA", "head_sha": "PR_HEAD_SHA",
                "controller_run_id": "GITHUB_RUN_ID", "controller_run_attempt": "GITHUB_RUN_ATTEMPT"}
    if any(env.get(k) != str(value[field]) for field, k in expected.items()):
        raise ValueError("subscription_context_revision_mismatch")
    return value
