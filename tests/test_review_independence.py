import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
import review_independence as ri


@pytest.mark.parametrize(("texts", "expected"), [
    (("body\n\nX-Originating-Agent: codex\n",), "codex"),
    (("X-Originating-Agent: amp",), "amp"),
    (("X-Originating-Agent: claude-web",), "claude"),
    (("X-Originating-Agent: cursor-cloud",), "cursor"),
    (("X-Originating-Agent: managed-cli",), ri.UNKNOWN),
    (("X-Originating-Agent: something-new",), ri.UNKNOWN),
    (("X-Originating-Agent: managed-cli", "msg\n\nX-Authoring-Provider: muse_code"), "muse_code"),
    (("X-Authoring-Provider: Muse-Code",), "muse_code"),
    (("X-Originating-Agent: human",), None),
    (("X-Originating-Agent: renovate",), None),
    (("plain human description", None), None),
    ((None, 42), None),
])
def test_authoring_provider(texts, expected):
    assert ri.authoring_provider(*texts) == expected


def test_trailers_must_be_whole_lines():
    assert ri.authoring_provider("see `X-Originating-Agent: codex` in the docs") is None


def test_trailers_with_crlf_line_endings_are_recognised():
    assert ri.authoring_provider("X-Originating-Agent: codex\r\n") == "codex"
    assert ri.authoring_provider("X-Authoring-Provider: muse_code\r\n\r\nbody") == "muse_code"


def test_explicit_trailer_wins_over_origin_and_last_value_wins():
    body = "X-Originating-Agent: codex\nX-Authoring-Provider: claude\nX-Authoring-Provider: muse_code"
    assert ri.authoring_provider(body) == "muse_code"


@pytest.mark.parametrize(("author", "order", "expected"), [
    ("codex", ["codex"], []),
    ("muse_code", ["codex"], ["codex"]),
    ("codex", ["muse_code", "codex"], ["muse_code"]),
    (ri.UNKNOWN, ["codex", "muse_code"], []),
    (None, ["codex"], ["codex"]),
])
def test_reviewers_exclude_the_author(author, order, expected):
    assert ri.reviewers(order, author) == expected


def test_hold_only_when_this_lane_would_review_its_own_change():
    assert ri.hold(["codex"], "X-Originating-Agent: claude-web") is None
    assert ri.hold(["codex"], "no trailers") is None
    # Amp-authored work is reviewed by Codex, never held as its own reviewer.
    assert ri.hold(["codex"], "X-Originating-Agent: amp") is None
    assert ri.hold(["codex"], "X-Originating-Agent: codex") == {
        "state": "held", "reason": ri.REASON, "authoring_provider": "codex"}
    # Unknown author: treated as possibly the reviewer.
    assert ri.hold(["codex"], "X-Originating-Agent: managed-cli")["authoring_provider"] == ri.UNKNOWN


def test_hold_names_the_next_provider_only_when_the_owner_listed_one():
    both = ["codex", "muse_code"]
    assert ri.hold(both, "X-Originating-Agent: codex")["next_provider"] == "muse_code"
    assert "next_provider" not in ri.hold(["codex"], "X-Originating-Agent: codex")
    # The author might be Muse, so no provider is known to be independent.
    assert "next_provider" not in ri.hold(both, "X-Originating-Agent: managed-cli")
    assert ri.hold(both, "X-Originating-Agent: muse") is None


@pytest.mark.parametrize(("texts", "expected"), [
    (["X-Originating-Agent: muse", "fix\n\nX-Originating-Agent: codex"], {"muse_code", "codex"}),
    (["X-Originating-Agent: codex\nX-Originating-Agent: muse"], {"muse_code", "codex"}),
    (["X-Originating-Agent: muse\nX-Authoring-Provider: codex"], {"muse_code", "codex"}),
    (["X-Authoring-Provider: Muse-Code\r\n"], {"muse_code"}),
    # An explicit trailer names an unattributable agent in the same text only.
    (["X-Originating-Agent: managed-cli\nX-Authoring-Provider: codex"], {"codex"}),
    (["X-Originating-Agent: managed-cli", "X-Authoring-Provider: codex"], {ri.UNKNOWN, "codex"}),
    (["plain", None, "X-Originating-Agent: human"], set()),
])
def test_contributors_counts_every_author(texts, expected):
    assert ri.contributors(*texts) == expected


@pytest.mark.parametrize(("texts", "kept"), [
    (["plain", "X-Originating-Agent: codex"], True),
    (["X-Originating-Agent: claude-web", "X-Originating-Agent: codex"], True),
    (["X-Originating-Agent: muse", "X-Originating-Agent: codex"], False),
    (["X-Originating-Agent: managed-cli", "X-Originating-Agent: codex"], False),
    (None, False),
])
def test_next_provider_is_kept_only_when_it_wrote_no_part(texts, kept):
    held = ri.hold(["codex", "muse_code"], "X-Originating-Agent: codex")
    confirmed = ri.confirm_next(held, texts)
    assert ("next_provider" in confirmed) is kept
    assert confirmed["state"] == "held" and confirmed["reason"] == ri.REASON


@pytest.mark.parametrize(("order", "ok"), [
    (["codex"], True), (["muse_code", "codex"], True),
    ([], False), (["codex", "codex"], False), (["Codex"], False), ("codex", False), ([1], False),
    ([{}], False), ([["codex"]], False), ([None], False),
])
def test_valid_order(order, ok):
    assert ri.valid_order(order) is ok


def test_enabled_only_for_exact_true(monkeypatch):
    monkeypatch.delenv("REVIEW_PROVIDER_FAILOVER_ENABLED", raising=False)
    assert ri.enabled() is False
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "1")
    assert ri.enabled() is False
    monkeypatch.setenv("REVIEW_PROVIDER_FAILOVER_ENABLED", "true")
    assert ri.enabled() is True
