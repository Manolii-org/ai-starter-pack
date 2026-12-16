#!/usr/bin/env python3
"""Route a first-attempt release request from the protected Pack branch."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from lib.release_subject import SCHEMA, SHA, production_approval_route, release_id

STABLE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
MANUAL_ENVIRONMENT = "release"
STANDING_ENVIRONMENT = "release-standing"
QUALIFICATION_WORKFLOWS = {
    "ci.yml": {"Validate project", "Build", "Workflow Outcome Contract"},
    "secret-scan.yml": {"Detect Secrets"},
    "plugin-eval-gate.yml": {"eval-gate"},
}


def github_read(repository, path):
    response = subprocess.run(
        ["gh", "api", f"repos/{repository}/{path}"],
        check=True, capture_output=True, text=True, timeout=15,
    )
    return json.loads(response.stdout)


def archive_digest(sha, tag):
    archive = subprocess.run(
        ["git", "archive", "--format=tar", f"--prefix=ai-starter-pack-{tag}/", sha],
        check=True, capture_output=True, timeout=30,
    )
    return "sha256:" + hashlib.sha256(archive.stdout).hexdigest()



def qualified_release(subject, read):
    repository, sha = subject["repository"], subject["source_sha"]
    for workflow, required in QUALIFICATION_WORKFLOWS.items():
        history = read(
            repository, f"actions/workflows/{workflow}/runs?branch=main&event=push&head_sha={sha}&per_page=10",
        )
        if history["total_count"] != 1 or len(history["workflow_runs"]) != 1:
            raise ValueError(f"Missing or ambiguous candidate run for {workflow}")
        run = history["workflow_runs"][0]
        if (run["path"] != f".github/workflows/{workflow}" or run["head_sha"] != sha
                or run["head_branch"] != "main" or run["event"] != "push"
                or run["head_repository"]["full_name"].lower() != repository.lower()
                or type(run["id"]) is not int or run["id"] <= 0
                or type(run["run_attempt"]) is not int or run["run_attempt"] <= 0
                or (run["status"], run["conclusion"]) != ("completed", "success")):
            raise ValueError(f"The exact main run for {workflow} has not passed")
        result = read(repository, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
        jobs = [job for job in result["jobs"] if job["name"] in required]
        if (len(result["jobs"]) != result["total_count"] or len(jobs) != len(required)
                or {job["name"] for job in jobs} != required
                or any(job["run_id"] != run["id"] or job["run_attempt"] != run["run_attempt"]
                       or job["head_sha"] != sha or (job["status"], job["conclusion"]) != ("completed", "success")
                       for job in jobs)):
            raise ValueError(f"Required candidate checks are incomplete for {workflow}")
        print(f"Verified {workflow} run {run['id']} attempt {run['run_attempt']} for {sha}.")
    ref = read(repository, "git/ref/heads/main")
    if (ref["ref"] != "refs/heads/main" or ref["object"]["type"] != "commit"
            or ref["object"]["sha"] != sha):
        raise ValueError("Main moved during release qualification")
    return release_id(subject)


def route(env, profile, read=github_read, digest=archive_digest):
    if env["GITHUB_EVENT_NAME"] != "workflow_dispatch" or env["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Pack releases require a dispatch on main")
    if env.get("PACK_STANDING_ENABLED") != "true":
        return MANUAL_ENVIRONMENT, "", ""

    source = env["GITHUB_SHA"]
    policy = env["GITHUB_WORKFLOW_SHA"]
    tag = env["TAG"]
    if (env["GITHUB_REF_PROTECTED"] != "true" or not SHA.fullmatch(source)
            or policy != source):
        raise ValueError("Standing releases require the current protected release workflow")
    if (env["GITHUB_RUN_ATTEMPT"] != "1" or not STABLE_TAG.fullmatch(tag)
            or env["REQUESTED_SHA"] not in ("", source)):
        return MANUAL_ENVIRONMENT, "", ""

    repository = env["GITHUB_REPOSITORY"]
    requester = int(env["GITHUB_ACTOR_ID"])
    subject = {
        "schema": SCHEMA, "repository": repository, "target": tag, "source_sha": source,
        "artifact_digest": digest(source, tag), "migrations": [],
        "compatibility_order": ["artifact", "migrations", "verification"],
        "verification": ["tag-source", "archive-checksum", "provenance-attestation"],
        "recovery": {"action": "none", "artifact_digest": None, "migrations": [], "verification": []},
        "policy_sha": policy, "workflow_sha": policy,
    }
    organization = profile.get("organization") if isinstance(profile, dict) else None
    approved_actor = (isinstance(organization, str) and organization.lower() == repository.split("/", 1)[0].lower()
                      and requester in profile.get("actor_ids", ()))
    release_hold = env.get("PACK_RELEASE_HOLD", "false") != "false"
    proof = qualified_release(subject, read) if approved_actor and not release_hold else None
    result = production_approval_route(
        subject, trusted_profile=profile, policy_sha=policy, requester_id=requester,
        qualified_release_id=proof, automatic_writer_ready=True, release_hold=release_hold,
    )
    if result == "human":
        return MANUAL_ENVIRONMENT, "", ""
    if result != "automatic":
        raise ValueError("The protected release policy held this request")

    environment = read(repository, f"environments/{STANDING_ENVIRONMENT}")
    branches = read(repository, f"environments/{STANDING_ENVIRONMENT}/deployment-branch-policies")
    expected_branch = {"custom_branch_policies": True, "protected_branches": False}
    if (environment["name"] != STANDING_ENVIRONMENT
            or environment["deployment_branch_policy"] != expected_branch
            or {rule["type"] for rule in environment["protection_rules"]} != {"branch_policy"}
            or branches["total_count"] != 1
            or [(row["type"], row["name"]) for row in branches["branch_policies"]] != [("branch", "main")]):
        raise ValueError("Standing release environment must admit exactly main with the reviewed branch policy")
    return STANDING_ENVIRONMENT, source, subject["artifact_digest"].removeprefix("sha256:")


def main():
    try:
        profile = None
        if os.environ.get("PACK_STANDING_ENABLED") == "true":
            profile = json.loads(Path("config/workflow-owner-approvals.json").read_text())
        environment, source, digest = route(os.environ, profile)
    except ValueError as exc:
        if type(exc) is ValueError:
            print(f"Release qualification held. {exc}")
        raise SystemExit("Release route could not be verified. No publishing job was admitted.") from None
    except (KeyError, TypeError, OSError, subprocess.SubprocessError):
        raise SystemExit("Release route could not be verified. No publishing job was admitted.") from None
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"environment={environment}\nsource_sha={source}\narchive_sha256={digest}\n")
    print(f"Selected {environment} approval path.")


if __name__ == "__main__":
    main()
