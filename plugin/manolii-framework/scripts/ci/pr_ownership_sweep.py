"""Label agent PRs that have no follow-through owner or have gone idle.

Ownership is the existing `<!-- follow-through-owner:v1 -->` declaration,
counted only when the PR author or github-actions[bot] wrote it, at the start
of the PR body or of a comment. The sweep never closes, comments on, dispatches
or re-owns a PR: it applies `needs-owner` to ready agent PRs without an owner
after a grace period, `parked` to drafts idle past a threshold, and lists
long-idle drafts as close candidates for a human. Report mode writes nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime

OWNER_MARKER = "<!-- follow-through-owner:v1 -->"
ACTIONS_BOT_ID = 41898282
NEEDS_OWNER = "needs-owner"
PARKED = "parked"
LABELS = {
    NEEDS_OWNER: ("FBCA04", "Agent PR has no follow-through owner declaration."),
    PARKED: ("C5DEF5", "Draft agent PR idle past the parking threshold."),
}
SAFE_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
MAX_PULLS = 200


def parse_time(value):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def hours_between(start, end):
    return (end - start).total_seconds() / 3600


def is_agent_branch(ref, prefixes):
    return any(ref.startswith(prefix) for prefix in prefixes)


def declares_owner(text, author_id, writer_id):
    """Only the PR author or the Actions bot can declare custody."""
    return (text or "").startswith(OWNER_MARKER) and writer_id in {author_id, ACTIONS_BOT_ID}


def has_owner(pr, comments):
    author = (pr.get("user") or {}).get("id")
    if declares_owner(pr.get("body"), author, author):
        return True
    return any(declares_owner(c.get("body"), author, (c.get("user") or {}).get("id")) for c in comments)


def _labels(pr):
    return {(item or {}).get("name") for item in pr.get("labels") or []}


def classify(pr, *, owned, last_activity, now, owner_hours, park_days, close_days):
    """Return (action, detail) for one agent PR. Actions are label-only."""
    if pr.get("draft"):
        idle_days = hours_between(last_activity, now) / 24
        if idle_days > close_days:
            return "close_candidate", round(idle_days, 1)
        if idle_days > park_days:
            return "park", round(idle_days, 1)
        return "active_draft", round(idle_days, 1)
    if owned:
        return ("clear_needs_owner" if NEEDS_OWNER in _labels(pr) else "owned"), None
    age_hours = hours_between(parse_time(pr.get("created_at")) or now, now)
    if age_hours > owner_hours:
        return "needs_owner", round(age_hours, 1)
    return "grace", round(age_hours, 1)


def label_changes(pr, action):
    """Labels to add and remove; already-correct PRs produce no write."""
    present = _labels(pr)
    add = {"needs_owner": NEEDS_OWNER, "park": PARKED, "close_candidate": PARKED}.get(action)
    remove = NEEDS_OWNER if action == "clear_needs_owner" else None
    return ([add] if add and add not in present else []), ([remove] if remove and remove in present else [])


class GitHub:
    def __init__(self, repository, token):
        if not SAFE_SLUG.fullmatch(repository) or not token:
            raise SystemExit("repository or token unavailable")
        self.repository, self.token = repository, token

    def call(self, route, *, method="GET", data=None):
        if not route.startswith("/") or "://" in route:
            raise SystemExit("route must be a repository-relative API path")
        request = urllib.request.Request(
            "https://api.github.com/repos/" + self.repository + route,
            method=method,
            data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
        )
        # Fixed https://api.github.com/repos/<validated slug> prefix (checked above).
        with urllib.request.urlopen(request, timeout=30) as response:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected
            raw = response.read()
            return json.loads(raw) if raw else {}

    def pages(self, route, limit=MAX_PULLS):
        rows = []
        for page in range(1, 11):
            batch = self.call(f"{route}{'&' if '?' in route else '?'}per_page=100&page={page}")
            rows.extend(batch)
            if len(batch) < 100 or len(rows) >= limit:
                return rows[:limit]
        return rows[:limit]


def last_activity(github, pr):
    commits = github.pages(f"/pulls/{pr['number']}/commits", limit=250)
    dates = [parse_time(pr.get("created_at"))]
    if commits:
        dates.append(parse_time(((commits[-1].get("commit") or {}).get("committer") or {}).get("date")))
    return max(d for d in dates if d)


def ensure_label(github, name):
    color, description = LABELS[name]
    try:
        github.call("/labels", method="POST", data={"name": name, "color": color, "description": description})
    except urllib.error.HTTPError as exc:
        if exc.code != 422:  # 422: label already exists
            raise


def apply_changes(github, number, add, remove):
    for name in add:
        ensure_label(github, name)
        github.call(f"/issues/{number}/labels", method="POST", data={"labels": [name]})
    for name in remove:
        github.call(f"/issues/{number}/labels/{name}", method="DELETE")


def sweep_one(github, pr, args, now):
    draft = bool(pr.get("draft"))
    comments = [] if draft else github.pages(f"/issues/{pr['number']}/comments", limit=300)
    action, detail = classify(pr, owned=has_owner(pr, comments),
                              last_activity=last_activity(github, pr) if draft else None, now=now,
                              owner_hours=args.owner_hours, park_days=args.park_days,
                              close_days=args.close_days)
    add, remove = label_changes(pr, action)
    if args.apply and (add or remove):
        apply_changes(github, pr["number"], add, remove)
    return {"number": pr["number"], "action": action, "detail": detail, "add": add, "remove": remove}


def sweep(github, args, now):
    prefixes = [p.strip() for p in args.prefixes.split(",") if p.strip()]
    return [sweep_one(github, pr, args, now) for pr in github.pages("/pulls?state=open")
            if is_agent_branch((pr.get("head") or {}).get("ref") or "", prefixes)]


REPORTED = {"needs_owner", "park", "close_candidate", "clear_needs_owner"}


def change_text(row):
    return ", ".join([f"+{x}" for x in row["add"]] + [f"-{x}" for x in row["remove"]]) or "no change"


def render(results, *, apply):
    lines = [f"## Agent PR ownership sweep ({'apply' if apply else 'report'})", ""]
    lines += [f"- #{row['number']}: {row['action']} ({row['detail']}) {change_text(row)}"
              for row in results if row["action"] in REPORTED]
    candidates = [f"#{row['number']}" for row in results if row["action"] == "close_candidate"]
    if candidates:
        lines += ["", "Close candidates for a human decision (never closed automatically): " + ", ".join(candidates)]
    if not apply:
        lines += ["", "Report mode: no labels were changed."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefixes", default="claude/,codex/,cursor/,devin/,managed/,muse/,amp/")
    parser.add_argument("--owner-hours", type=float, default=4)
    parser.add_argument("--park-days", type=float, default=7)
    parser.add_argument("--close-days", type=float, default=30)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    github = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    results = sweep(github, args, datetime.now(UTC))
    text = render(results, apply=args.apply)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
