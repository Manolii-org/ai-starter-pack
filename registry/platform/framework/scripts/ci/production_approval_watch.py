"""Notify approvers about waiting production runs; optionally cancel superseded waiting runs.

A production run that enters `waiting` (an environment approval gate) gets one
notification comment on a tracking issue after a grace period, mentioning the
caller-supplied approvers. With `--sweep-superseded`, a waiting run is listed as
superseded when a newer waiting run of the same workflow, branch and
environment exists and contains its commit (compare status `ahead` or
`identical`). Only `--apply` writes: it posts the notices and cancels the
superseded runs. Runs in any other status are never cancelled, and no workflow
file changes, so reviewed workflow bindings stay valid.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

MARKER = "<!-- production-approval-watch:v1 -->"
RUN_MARKER = re.compile(r"<!-- production-approval-watch:v1 run=(\d+) -->")
LABEL = "approval-waiting"
LABEL_COLOR = "D93F0B"
LABEL_TEXT = "Production runs waiting for environment approval."
ISSUE_TITLE = "Production approvals waiting"
SAFE_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SAFE_WORKFLOW = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml\Z")
SAFE_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
CONTAINS = {"ahead", "identical"}
UNSAFE_TEXT = re.compile(r"[^A-Za-z0-9._/-]")
RUN_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/\d+")
NOTICE_LOOKBACK_DAYS = 31  # GitHub expires a waiting deployment after 30 days


def safe_text(value):
    """Branch and environment names are untrusted: keep them inert in Markdown."""
    return UNSAFE_TEXT.sub("?", value or "")[:120]


def parse_time(value):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def split_list(value, pattern, what):
    items = [item.strip() for item in (value or "").split(",") if item.strip()]
    bad = [item for item in items if not pattern.fullmatch(item)]
    if bad:
        raise SystemExit(f"invalid {what}: {', '.join(bad)}")
    return items


def waiting_since(run, environments):
    """Earliest wait start among the run's pending environments, else the run's update time."""
    starts = [parse_time(env.get("wait_timer_started_at")) for env in environments]
    starts = [s for s in starts if s]
    return min(starts) if starts else parse_time(run.get("updated_at") or run.get("created_at"))


def env_names(environments):
    return sorted({((env.get("environment") or {}).get("name") or "") for env in environments} - {""})


def matches_environment(environments, wanted):
    return not wanted or wanted in env_names(environments)


def notice_due(entry, notified, now, after_minutes):
    return entry["run_id"] not in notified and (now - entry["since"]).total_seconds() >= after_minutes * 60


def superseded_candidates(entries):
    """Pairs (older, newer) of waiting runs sharing workflow, branch and environments."""
    groups = {}
    for entry in entries:
        key = (entry["workflow"], entry["branch"], tuple(entry["environments"]))
        groups.setdefault(key, []).append(entry)
    pairs = []
    for group in groups.values():
        group.sort(key=lambda e: (e["created"], e["run_id"]))
        newest = group[-1]
        pairs.extend((older, newest) for older in group[:-1] if older["sha"] != newest["sha"])
    return pairs


def notice_text(entry, approvers, now):
    hours = round((now - entry["since"]).total_seconds() / 3600, 1)
    mention = " ".join("@" + login for login in approvers)
    lead = (mention + ": ") if mention else ""
    environments = ", ".join(safe_text(name) for name in entry["environments"]) or "an environment"
    return (
        f"<!-- production-approval-watch:v1 run={int(entry['run_id'])} -->\n"
        f"{lead}`{entry['workflow']}` run {int(entry['run_id'])} for `{safe_text(entry['sha'][:7])}` "
        f"on `{safe_text(entry['branch'])}` has waited {hours} h for approval in `{environments}`.\n"
        f"{entry['url'] if RUN_URL.fullmatch(entry['url'] or '') else ''}\n"
    )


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

    def pages(self, route, key=None, limit=500):
        rows = []
        for page in range(1, 6):
            batch = self.call(f"{route}{'&' if '?' in route else '?'}per_page=100&page={page}")
            items = batch.get(key, []) if key else batch
            rows.extend(items)
            if len(items) < 100 or len(rows) >= limit:
                break
        return rows[:limit]


def waiting_entries(github, workflows, environment):
    entries = []
    for workflow in workflows:
        runs = github.pages(f"/actions/workflows/{workflow}/runs?status=waiting", key="workflow_runs")
        for run in runs:
            pending = github.call(f"/actions/runs/{run['id']}/pending_deployments") or []
            if not matches_environment(pending, environment):
                continue
            entries.append({
                "run_id": run["id"], "workflow": workflow, "branch": run.get("head_branch") or "",
                "sha": run.get("head_sha") or "", "created": parse_time(run.get("created_at")),
                "since": waiting_since(run, pending), "environments": env_names(pending),
                "url": run.get("html_url") or "",
            })
    return entries


def contains(github, older_sha, newer_sha):
    route = "/compare/" + urllib.parse.quote(older_sha, safe="") + "..." + urllib.parse.quote(newer_sha, safe="")
    return (github.call(route) or {}).get("status") in CONTAINS


def still_waiting(github, entry):
    return (github.call(f"/actions/runs/{int(entry['run_id'])}") or {}).get("status") == "waiting"


def tracking_issue(github, create):
    issues = github.pages(f"/issues?state=open&labels={LABEL}", limit=100)
    for issue in issues:
        if MARKER in (issue.get("body") or "") and "pull_request" not in issue:
            return issue["number"]
    if not create:
        return None
    try:
        github.call("/labels", method="POST", data={"name": LABEL, "color": LABEL_COLOR, "description": LABEL_TEXT})
    except urllib.error.HTTPError as exc:
        if exc.code != 422:  # 422: label already exists
            raise
    body = MARKER + "\nOne comment per production run that waits past the notice threshold. Close when empty."
    return github.call("/issues", method="POST", data={"title": ISSUE_TITLE, "body": body, "labels": [LABEL]})["number"]


def notified_runs(github, issue, now):
    """Run ids already noticed. Only recent comments matter: a wait expires after 30 days."""
    if issue is None:
        return set()
    since = (now - timedelta(days=NOTICE_LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = set()
    for comment in github.pages(f"/issues/{issue}/comments?since={since}", limit=500):
        found.update(int(m) for m in RUN_MARKER.findall(comment.get("body") or ""))
    return found


def post_notices(github, entries, args, approvers, now):
    """Return the runs due a notice; with --apply, post one comment for each."""
    if not entries:
        return []
    issue = tracking_issue(github, create=False)
    notified = notified_runs(github, issue, now)
    due = [e for e in entries if notice_due(e, notified, now, args.notify_after_minutes)]
    if args.apply and due:
        issue = issue or tracking_issue(github, create=True)
        for entry in due:
            github.call(f"/issues/{issue}/comments", method="POST", data={"body": notice_text(entry, approvers, now)})
    return due


def sweep_superseded(github, entries, apply):
    """Return verified superseded pairs; with apply, cancel each older run still waiting."""
    superseded = []
    for older, newer in superseded_candidates(entries):
        if not contains(github, older["sha"], newer["sha"]):
            continue
        superseded.append((older, newer))
        # Re-read both runs just before acting: either may have been approved meanwhile.
        if apply and still_waiting(github, older) and still_waiting(github, newer):
            github.call(f"/actions/runs/{int(older['run_id'])}/cancel", method="POST")
    return superseded


def watch(github, args, now):
    workflows = split_list(args.workflows, SAFE_WORKFLOW, "workflow file")
    approvers = split_list(args.approvers, SAFE_LOGIN, "approver login")
    if not workflows:
        raise SystemExit("at least one workflow file is required")
    entries = waiting_entries(github, workflows, args.environment)
    due = post_notices(github, entries, args, approvers, now)
    superseded = sweep_superseded(github, entries, args.apply) if args.sweep_superseded else []
    return entries, due, superseded


def render(entries, due, superseded, *, apply, now):
    mode = "apply" if apply else "report"
    lines = [f"## Production approval watch ({mode})", ""]
    if not entries:
        lines.append("No production run is waiting for approval.")
    for entry in entries:
        hours = round((now - entry["since"]).total_seconds() / 3600, 1)
        lines.append(f"- run {entry['run_id']} `{entry['workflow']}` `{entry['sha'][:7]}` on `{entry['branch']}`: "
                     f"waiting {hours} h in {', '.join(entry['environments']) or '?'}")
    if due:
        lines += ["", "Notice due: " + ", ".join(str(e["run_id"]) for e in due)]
    if superseded:
        lines += ["", "Superseded waiting runs (" + ("cancelled" if apply else "would cancel") + "): "
                  + ", ".join(f"{o['run_id']} (by {n['run_id']})" for o, n in superseded)]
    if not apply:
        lines += ["", "Report mode: nothing was posted or cancelled."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflows", required=True, help="Comma-separated workflow file names.")
    parser.add_argument("--environment", default="", help="Only runs waiting on this environment.")
    parser.add_argument("--approvers", default="", help="Comma-separated GitHub logins to mention.")
    parser.add_argument("--notify-after-minutes", type=float, default=30)
    parser.add_argument("--sweep-superseded", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    github = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    now = datetime.now(UTC)
    entries, due, superseded = watch(github, args, now)
    text = render(entries, due, superseded, apply=args.apply, now=now)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
