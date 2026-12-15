#!/usr/bin/env python3
"""Read exact staging-push workflow qualification through the owning GitHub connection."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from agent_ci_contracts import SHA, CheckRun, Qualification, qualify_push

SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
WORKFLOW_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml")


@dataclass(frozen=True)
class WorkflowPin:
    workflow_id: int
    path: str
    blob_sha: str
    required_jobs: tuple[str, ...]


@dataclass(frozen=True)
class QualificationPins:
    source_tree_sha: str
    workflows: tuple[WorkflowPin, ...]


def read_pins(path: Path) -> QualificationPins:
    with path.open("rb") as stream:
        content = stream.read(16_385)
    if len(content) > 16_384:
        raise ValueError("workflow pin file is too large")
    config = json.loads(content)
    if not isinstance(config, dict) or config.get("schema_version") != 2:
        raise ValueError("invalid workflow pin schema")
    return QualificationPins(
        source_tree_sha=config["source_tree_sha"],
        workflows=tuple(WorkflowPin(**row) for row in config["workflows"]),
    )


def read_github(path: str) -> dict:
    result = subprocess.run(
        ["gh", "api", "--method", "GET", path],
        capture_output=True, encoding="utf-8", check=True, timeout=15,
    )
    return json.loads(result.stdout)


def verify_jobs(read_json, repo_path: str, pin: WorkflowPin, run: CheckRun) -> bool:
    endpoint = f"{repo_path}/actions/runs/{run.run_id}/attempts/{run.run_attempt}/jobs?per_page=100"
    response = read_json(endpoint)
    jobs = response["jobs"]
    if type(response["total_count"]) is not int or response["total_count"] != len(jobs):
        raise ValueError("incomplete GitHub jobs listing")
    required = set(pin.required_jobs)
    successful = set()
    seen = set()
    for job in jobs:
        name = job["name"]
        if name not in required:
            continue
        if (
            name in seen or job["run_id"] != run.run_id or job["run_attempt"] != run.run_attempt
            or job["head_sha"] != run.head_sha
        ):
            raise ValueError("ambiguous required job for exact workflow attempt")
        seen.add(name)
        if job["status"] == "completed" and job["conclusion"] == "success":
            successful.add(name)
    return successful == required


def observe(
    *, repository: str, repository_id: int, branch: str, source_sha: str,
    pins: QualificationPins, read_json=read_github,
) -> Qualification:
    workflow_ids = tuple(pin.workflow_id for pin in pins.workflows)
    if (
        not SLUG.fullmatch(repository) or any(part in {".", ".."} for part in repository.split("/"))
        or not branch or any(char.isspace() for char in branch)
        or not SHA.fullmatch(source_sha) or not SHA.fullmatch(pins.source_tree_sha)
        or type(repository_id) is not int or repository_id < 1
        or not 1 <= len(workflow_ids) <= 8
        or any(type(value) is not int or value < 1 for value in workflow_ids)
        or len(set(workflow_ids)) != len(workflow_ids)
    ):
        raise ValueError("invalid GitHub qualification scope")
    for pin in pins.workflows:
        if (
            not WORKFLOW_PATH.fullmatch(pin.path) or not SHA.fullmatch(pin.blob_sha)
            or not isinstance(pin.required_jobs, (tuple, list))
            or not 1 <= len(pin.required_jobs) <= 64
            or any(not isinstance(name, str) or not 0 < len(name) <= 256 for name in pin.required_jobs)
            or len(set(pin.required_jobs)) != len(pin.required_jobs)
        ):
            raise ValueError("invalid workflow definition or required job pin")
    repo_path = f"repos/{repository}"
    if read_json(repo_path)["id"] != repository_id:
        raise ValueError("GitHub repository differs from owning configuration")
    ref_path = f"{repo_path}/git/ref/heads/{quote(branch, safe='')}"
    if read_json(ref_path)["object"]["sha"] != source_sha:
        return Qualification("superseded")
    commit = read_json(f"{repo_path}/git/commits/{source_sha}")
    if commit["sha"] != source_sha or commit["tree"]["sha"] != pins.source_tree_sha:
        raise ValueError("candidate source differs from the approved source tree")
    query = urlencode({"branch": branch, "event": "push", "head_sha": source_sha, "per_page": 10})
    records = []
    for pin in pins.workflows:
        definition = read_json(f"{repo_path}/contents/{pin.path}?ref={source_sha}")
        if definition["type"] != "file" or definition["sha"] != pin.blob_sha:
            raise ValueError("candidate workflow differs from reviewed workflow bytes")
        response = read_json(f"{repo_path}/actions/workflows/{pin.workflow_id}/runs?{query}")
        runs = response["workflow_runs"]
        if type(response["total_count"]) is not int or response["total_count"] != len(runs):
            raise ValueError("incomplete GitHub workflow run listing")
        for run in runs:
            if run["workflow_id"] != pin.workflow_id or run["path"] != pin.path:
                raise ValueError("workflow run differs from requested workflow")
            records.append(CheckRun(
                run["repository"]["id"], pin.workflow_id, run["id"], run["run_number"],
                run["run_attempt"], run["event"], run["head_branch"], run["head_sha"],
                run["status"], run["conclusion"],
            ))
    decision = qualify_push(
        repository_id=repository_id, branch=branch, source_sha=source_sha,
        current_sha=source_sha, workflow_ids=workflow_ids, runs=records,
    )
    if decision.outcome == "qualified":
        jobs_valid = all(
            verify_jobs(read_json, repo_path, pin, run)
            for pin, run in zip(pins.workflows, decision.evidence, strict=True)
        )
        if not jobs_valid:
            decision = Qualification("rejected", decision.evidence)
    if read_json(ref_path)["object"]["sha"] != source_sha:
        return Qualification("superseded")
    return decision


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--repository-id", required=True, type=int)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--workflow-pins", required=True, type=Path)
    args = parser.parse_args()
    try:
        decision = observe(
            repository=args.repository, repository_id=args.repository_id, branch=args.branch,
            source_sha=args.source_sha, pins=read_pins(args.workflow_pins),
        )
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print("GitHub qualification readback failed or returned inconsistent evidence", file=sys.stderr)
        return 1
    print(json.dumps(asdict(decision), sort_keys=True))
    return 0 if decision.outcome == "qualified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
