#!/usr/bin/env python3
"""muse_review_leg.py — Muse Code PR review as an auto-merge reviewer leg.

Muse Code is the fallback reviewer of the Codex review function: when the
default-branch `Codex Trusted Review Worker` finds the Codex subscription low on
capacity, its Muse fallback job (`scripts/ci/muse_review_worker.py`) posts ONE
formal PR review per comparison as `github-actions[bot]`:

  * `event=COMMENT` with a `clean` publication when Muse found nothing blocking;
  * `event=REQUEST_CHANGES` with a `blocking` publication otherwise.

This module turns the PR's reviews into a verdict for one exact head SHA:

  block    — a trusted Muse review on the head requests changes or publishes a
             blocking verdict (a veto; always honoured, even beside malformed
             evidence, until a maintainer dismisses that review)
  satisfy  — a trusted, well-formed clean Muse review on the head
  none     — no usable Muse evidence; the gate keeps its other legs

A Muse verdict is its own leg. It never uses or imitates a Codex or CodeRabbit
marker, phrase or identity, and those reviewers' evidence never satisfies it.

Trust is author identity + exact head + a typed publication line written by the
publisher (never by the model), not prose alone:

  <!-- muse-pr-review:v1 -->
  <!-- muse-pr-review-publication-v1 {"complete":true,"findings":0,"head":"<sha>",
       "model":"<model>","result":"<sha256>","verdict":"clean"} -->

and, for a clean verdict, a line that OPENS with CLEAN_PHRASE (model text is
rendered on single list lines, so it cannot supply that line).

A clean review must also say something about the change (`explained`): one with
no findings whose summary is empty or a stub, such as "Placeholder", is `none`.

Each review also records the comparison it covered:

  <!-- muse-pr-review-comparison <base sha>...<head sha> -->

A consumer that passes the PR's current base commit (`--base-sha`) accepts a
clean review only for the recorded comparison. With repository access, a
forward base move also counts if GitHub proves the same merge base with
the head. Legacy reviews without that record cannot grant approval. A veto blocks
whatever base it covered. Without `--base-sha` the leg is head-bound, as before.

Reads the PR reviews JSON array (`GET /pulls/{n}/reviews`) on stdin and prints
exactly one verdict. Malformed input -> `none`. Exit 0 always.
"""
from __future__ import annotations

import argparse
import functools
import http.client
import json
import os
import re
import sys
import time
import urllib.request

MARKER = "<!-- muse-pr-review:v1 -->"
PUBLICATION_PREFIX = "<!-- muse-pr-review-publication-v1 "
COMPARISON_PREFIX = "<!-- muse-pr-review-comparison "
CLEAN_PHRASE = "Muse Code found no blocking issues on this commit."
AUTHOR = "github-actions[bot]"
AUTHOR_ID = 41898282
VERDICTS = ("clean", "blocking")
MIN_SUMMARY_WORDS = 5  # Distinct words. A stub such as "Placeholder" or "No issues found." has fewer.
_PUBLICATION_KEYS = {"complete", "findings", "head", "model", "result", "verdict"}
_SHA = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PUBLICATION = re.compile(r"^<!-- muse-pr-review-publication-v1 (\{[^\n]*\}) -->$", re.MULTILINE)


def _valid_fields(data: dict) -> bool:
    checks = (
        data["complete"] is True,
        data["verdict"] in VERDICTS,
        isinstance(data["head"], str) and bool(_SHA.fullmatch(data["head"])),
        isinstance(data["result"], str) and bool(_DIGEST.fullmatch(data["result"])),
        isinstance(data["model"], str) and bool(data["model"]),
        type(data["findings"]) is int and data["findings"] >= 0,
    )
    return all(checks)


def publication(body: str) -> dict | None:
    """The single typed publication line, or None when absent/ambiguous/malformed."""
    if not isinstance(body, str) or body.count(PUBLICATION_PREFIX) != 1:
        return None
    lines = _PUBLICATION.findall(body)
    if len(lines) != 1:
        return None
    try:
        data = json.loads(lines[0])
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != _PUBLICATION_KEYS or not _valid_fields(data):
        return None
    return data


def comparison_line(base: str, head: str) -> str:
    """The publisher-rendered record of the exact comparison a Muse review covered."""
    return f"{COMPARISON_PREFIX}{base}...{head} -->"


def recorded_base(body: str, head: str) -> str:
    """Only one publisher line can bind a comparison. Ignore quoted model lines."""
    if not isinstance(body, str):
        return ""
    lines = [line for line in body.splitlines() if line.startswith(COMPARISON_PREFIX)]
    if len(lines) != 1:
        return ""
    base = lines[0][len(COMPARISON_PREFIX):][:40]
    return base if _is_sha(base) and lines[0] == comparison_line(base, head) else ""


def covers(body: str, base: str, head: str, advanced=None) -> bool:
    """A matching tip is free. A later tip needs proof of an unchanged diff."""
    recorded = recorded_base(body, head)
    return bool(recorded and (recorded == base or (advanced and advanced(recorded, base))))


def _merge_base(answer) -> str:
    commit = answer.get("merge_base_commit") if isinstance(answer, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    return sha if _is_sha(sha) else ""


def base_advanced(admitted: str, live: str, head: str, compare) -> bool:
    """Require both a forward move and the same merge base with the head.

    A forward move alone can absorb earlier commits in a stack, shrinking
    the PR diff. Missing or malformed compare responses never prove reuse.
    """
    if not all(_is_sha(sha) for sha in (admitted, live, head)):
        return False
    moved = compare(admitted, live)
    if not isinstance(moved, dict) or moved.get("status") != "ahead":
        return False
    before = _merge_base(compare(admitted, head))
    return bool(before) and before == _merge_base(compare(live, head))


def _has_clean_line(body: str) -> bool:
    return any(line.strip() == CLEAN_PHRASE for line in body.splitlines())


def distinct_words(text: str) -> int:
    """How many different words of two or more letters the text has."""
    return len({word.casefold() for word in re.findall(r"[^\W\d_]{2,}", text)})


def explained(body: str) -> bool:
    """False only for a clean review with no findings and a stub summary: it shows no work."""
    data = publication(body)
    if data is None:
        return False
    summary = next((line[2:] for line in body.splitlines() if line.startswith("> ")), "")
    return (data["verdict"] != "clean" or data["findings"] > 0
            or distinct_words(summary) >= MIN_SUMMARY_WORDS)


def _trusted(review: dict) -> bool:
    user = review.get("user")
    return (isinstance(user, dict) and user.get("login") == AUTHOR and user.get("type") == "Bot"
            and type(user.get("id")) is int and user["id"] == AUTHOR_ID)


def _is_candidate(review, head_sha: str) -> bool:
    if not isinstance(review, dict):
        return False
    body = review.get("body")
    return (review.get("commit_id") == head_sha and isinstance(body, str) and MARKER in body
            and _trusted(review))  # Another identity can neither satisfy nor veto this leg.


def _candidates(reviews: list, head_sha: str) -> tuple[list, bool]:
    """(trusted Muse reviews on the head, ambiguous) -- ambiguous on bad or conflicting ids.

    Every trusted copy is kept, so a veto in any of them still reaches `_blocks`.
    """
    found, seen, ambiguous = [], {}, False
    for review in reviews:
        if not _is_candidate(review, head_sha):
            continue
        found.append(review)
        rid = review.get("id")
        if type(rid) is not int or rid <= 0 or seen.setdefault(rid, review) != review:
            ambiguous = True
    return found, ambiguous


def _blocks(review: dict) -> bool:
    if review.get("state") == "DISMISSED":
        return False  # A maintainer's dismissal lifts the veto; it never becomes a pass.
    data = publication(review["body"])
    return review.get("state") == "CHANGES_REQUESTED" or bool(data and data["verdict"] == "blocking")


def _clean(review: dict, head_sha: str) -> bool:
    data = publication(review["body"])
    return bool(review.get("state") in ("COMMENTED", "APPROVED") and data and data["head"] == head_sha
                and data["verdict"] == "clean" and _has_clean_line(review["body"])
                and explained(review["body"]))


def _is_sha(value) -> bool:
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("Comparison redirect refused")


def comparison_lookup(repo: str, token: str):
    """Bound compare requests for older tips. Never follow credential redirects."""
    deadline = time.monotonic() + 12
    opener = urllib.request.build_opener(_NoRedirect)

    @functools.lru_cache(maxsize=32)
    def compare(older, newer):
        remaining = deadline - time.monotonic()
        if not token or remaining <= 0 or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            return None
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/compare/{older}...{newer}?per_page=1",
            headers={"Authorization": f"Bearer {token}", "User-Agent": "muse-review-leg"},
        )
        try:
            with opener.open(request, timeout=min(remaining, 4)) as response:
                return json.loads(response.read(8_000_000))
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            return None

    return compare


_UNBOUND = object()  # Distinguish omitted legacy arguments from a missing live SHA.


def _covered(clean, head_sha, base_sha, compare) -> bool:
    if base_sha is _UNBOUND:
        return bool(clean)
    if any(covers(r["body"], base_sha, head_sha) for r in clean):
        return True
    if not compare:
        return False

    def advanced(older, newer):
        return base_advanced(older, newer, head_sha, compare)

    return any(covers(r["body"], base_sha, head_sha, advanced) for r in reversed(clean))


def muse_verdict(reviews, head_sha: str, base_sha=_UNBOUND, compare=None) -> str:
    """Omitting the base retains head-only compatibility. An empty live base fails closed."""
    if not isinstance(reviews, list) or not _is_sha(head_sha):
        return "none"
    candidates, ambiguous = _candidates(reviews, head_sha)
    if any(_blocks(review) for review in candidates):
        return "block"  # A veto wins even if the live base is unreadable.
    if ambiguous or (base_sha is not _UNBOUND and not _is_sha(base_sha)):
        return "none"
    clean = [r for r in candidates if _clean(r, head_sha)]
    return "satisfy" if _covered(clean, head_sha, base_sha, compare) else "none"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--base-sha", default=_UNBOUND,
                        help="the PR's current base commit; binds a clean review to that comparison")
    args = parser.parse_args(argv)
    try:
        reviews = json.load(sys.stdin)
    except (ValueError, RecursionError):
        reviews = None
    token = os.environ.get("GH_CI_READ_TOKEN") or os.environ.get("GH_TOKEN", "")
    print(muse_verdict(reviews, args.head_sha, args.base_sha, comparison_lookup(args.repo, token)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
