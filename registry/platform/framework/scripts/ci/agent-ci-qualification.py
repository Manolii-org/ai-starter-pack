#!/usr/bin/env python3
"""Read exact staging-push workflow qualification through the owning GitHub connection."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict
from urllib.parse import quote, urlencode

from agent_ci_contracts import SHA, CheckRun, Qualification, qualify_push


SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def read_github(path: str) -> dict:
    result = subprocess.run(
        ["gh", "api", "--method", "GET", path],
        capture_output=True, encoding="utf-8", check=True, timeout=15,
    )
    return json.loads(result.stdout)


def observe(
    *, repository: str, repository_id: int, branch: str, source_sha: str,
    workflow_ids: tuple[int, ...], read_json=read_github,
) -> Qualification:
    if (
        not SLUG.fullmatch(repository) or any(part in {".", ".."} for part in repository.split("/"))
        or not branch or any(char.isspace() for char in branch)
        or not SHA.fullmatch(source_sha) or type(repository_id) is not int or repository_id < 1
        or not 1 <= len(workflow_ids) <= 8
        or any(type(value) is not int or value < 1 for value in workflow_ids)
        or len(set(workflow_ids)) != len(workflow_ids)
    ):
        raise ValueError("invalid GitHub qualification scope")
    repo_path = f"repos/{repository}"
    if read_json(repo_path)["id"] != repository_id:
        raise ValueError("GitHub repository differs from owning configuration")
    ref_path = f"{repo_path}/git/ref/heads/{quote(branch, safe='')}"
    if read_json(ref_path)["object"]["sha"] != source_sha:
        return Qualification("superseded")
    query = urlencode({"branch": branch, "event": "push", "head_sha": source_sha, "per_page": 10})
    records = []
    for workflow_id in workflow_ids:
        response = read_json(f"{repo_path}/actions/workflows/{workflow_id}/runs?{query}")
        runs = response["workflow_runs"]
        if type(response["total_count"]) is not int or response["total_count"] != len(runs):
            raise ValueError("incomplete GitHub workflow run listing")
        for run in runs:
            if run["workflow_id"] != workflow_id:
                raise ValueError("workflow run differs from requested workflow")
            records.append(CheckRun(
                run["repository"]["id"], workflow_id, run["id"], run["run_number"],
                run["run_attempt"], run["event"], run["head_branch"], run["head_sha"],
                run["status"], run["conclusion"],
            ))
    current = read_json(ref_path)["object"]["sha"]
    return qualify_push(
        repository_id=repository_id, branch=branch, source_sha=source_sha,
        current_sha=current, workflow_ids=workflow_ids, runs=records,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--repository-id", required=True, type=int)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--workflow-id", action="append", required=True, type=int)
    args = parser.parse_args()
    try:
        decision = observe(
            repository=args.repository, repository_id=args.repository_id, branch=args.branch,
            source_sha=args.source_sha, workflow_ids=tuple(args.workflow_id),
        )
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print("GitHub qualification readback failed or returned inconsistent evidence", file=sys.stderr)
        return 1
    print(json.dumps(asdict(decision), sort_keys=True))
    return 0 if decision.outcome == "qualified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
