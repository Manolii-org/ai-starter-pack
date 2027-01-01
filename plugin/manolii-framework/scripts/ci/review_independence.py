"""Reviewer independence for the subscription automation review lane.

A provider must never be the sole reviewer of a pull request it authored.
This lane reviews with the Codex subscription, so a Codex-authored change is
held with reason ``review_independence_wait`` and left to the independent
legs (native review bots, CodeRabbit, a human). The hold is advisory: the
lane never fails a check. When the owner's ``review_providers`` order names
another provider, the hold carries the first one as ``next_provider``. The
caller confirms it with ``confirm_next`` before handing the change over.

Authorship comes from the pull request body and head commit message, both
untrusted data used only for this decision:

* ``X-Authoring-Provider: <provider>`` (explicit, wins), else
* ``X-Originating-Agent: <agent>`` mapped to its provider. An agent whose
  provider cannot be named (for example ``managed-cli``, which runs either
  subscription) is ``unknown`` and treated as possibly the reviewer.

No signal, or a human/dependency-bot origin, is a human change and is
reviewed as before. A forged trailer can only withhold this advisory review;
the independent legs still gate merge.

Off unless the caller passes ``REVIEW_PROVIDER_FAILOVER_ENABLED=true``.
"""

from __future__ import annotations

import os
import re

REASON = "review_independence_wait"
REVIEWER = "codex"
DEFAULT_ORDER = ("codex",)
UNKNOWN = "unknown"
PROVIDER = re.compile(r"[a-z0-9_]{1,32}")
_EXPLICIT = re.compile(r"^X-Authoring-Provider:[ \t]*([A-Za-z0-9_-]{1,32})[ \t]*$", re.MULTILINE)
_ORIGIN = re.compile(r"^X-Originating-Agent:[ \t]*([A-Za-z0-9_.-]{1,40})[ \t]*$", re.MULTILINE)
HUMAN_ORIGINS = frozenset({"human", "renovate", "dependabot"})
ORIGIN_PROVIDER = {
    "amp": "amp",
    "codex": "codex",
    "claude-cli": "claude",
    "claude-web": "claude",
    "claude-routine": "claude",
    "sonnet-sdk": "claude",
    "cursor": "cursor",
    "cursor-cloud": "cursor",
    "devin": "devin",
    "muse": "muse_code",
    "muse-code": "muse_code",
    "muse_code": "muse_code",
}


def enabled() -> bool:
    return os.environ.get("REVIEW_PROVIDER_FAILOVER_ENABLED") == "true"


def _last(pattern: re.Pattern, texts: tuple) -> str | None:
    found = None
    for text in texts:
        if isinstance(text, str):
            # CR before LF (CRLF trailers) would skip $ in MULTILINE; normalise first.
            for match in pattern.finditer(text.replace("\r\n", "\n")):
                found = match.group(1).lower()
    return found


def authoring_provider(*texts: object) -> str | None:
    """The authoring provider, ``unknown`` for an unattributable agent, or None for a human."""
    explicit = _last(_EXPLICIT, texts)
    if explicit is not None:
        explicit = explicit.replace("-", "_")
        return explicit if PROVIDER.fullmatch(explicit) else UNKNOWN
    origin = _last(_ORIGIN, texts)
    if origin is None or origin in HUMAN_ORIGINS:
        return None
    return ORIGIN_PROVIDER.get(origin, UNKNOWN)


def contributors(*texts: object) -> set:
    """Every provider that wrote part of the change, with ``unknown`` for an unnamed one.

    Each text (the pull request body, one commit message) is read on its own, so
    a later author never hides an earlier one. A text's explicit trailer names
    the provider behind an unattributable agent in that same text only.
    """
    found = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        text = text.replace("\r\n", "\n")
        explicit = {authoring_provider(m.group(0)) for m in _EXPLICIT.finditer(text)}
        origins = {authoring_provider(m.group(0)) for m in _ORIGIN.finditer(text)}
        found |= explicit | (origins - {UNKNOWN} if explicit else origins)
    return found - {None}


def history_texts(body: object, commits: object, head_sha: str) -> list | None:
    """The pull request body and every commit message, or None when incomplete."""
    # GitHub lists at most 250 commits; a list that reaches the cap may be cut.
    if not isinstance(commits, list) or not 0 < len(commits) < 250:
        return None
    messages = [(c.get("commit") or {}).get("message") if isinstance(c, dict) else None for c in commits]
    if not all(isinstance(m, str) for m in messages) or commits[-1].get("sha") != head_sha:
        return None
    return [body, *messages]


def may_have_written(provider: str | None, texts: list | None) -> bool:
    """True unless the whole history shows that ``provider`` wrote no part of the change.

    ``texts`` is None when the history could not be read completely. An unnamed
    author might be ``provider``, so it also counts.
    """
    authors = {UNKNOWN} if texts is None else contributors(*texts)
    return UNKNOWN in authors or provider in authors


def confirm_next(held: dict, texts: list | None) -> dict:
    """Keep ``next_provider`` only when that provider wrote no part of the change."""
    if may_have_written(held.get("next_provider"), texts):
        return {key: value for key, value in held.items() if key != "next_provider"}
    return held


def reviewers(order, author: str | None) -> list[str]:
    """Review providers in order, without the author (none when the author is unknown)."""
    if author == UNKNOWN:
        return []
    return [provider for provider in order if provider != author]


def valid_order(order: object) -> bool:
    # Per-element string check first; set() on non-hashables would raise before the
    # string check could reject the value through the expected policy-invalid branch.
    return (isinstance(order, list) and bool(order)
            and all(isinstance(p, str) and PROVIDER.fullmatch(p) for p in order)
            and len(order) == len(set(order)))


def hold(order, *texts: object) -> dict | None:
    """None when this lane may review; otherwise the held result to return."""
    author = authoring_provider(*texts)
    others = reviewers(order, author)
    if author is None or REVIEWER in others:
        return None
    held = {"state": "held", "reason": REASON, "authoring_provider": author}
    if others:
        held["next_provider"] = others[0]
    return held
