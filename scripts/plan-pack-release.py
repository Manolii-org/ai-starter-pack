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
    result = production_approval_route(
        subject, trusted_profile=profile, policy_sha=policy, requester_id=requester,
        qualified_release_id=release_id(subject), automatic_writer_ready=True,
        release_hold=env.get("PACK_RELEASE_HOLD", "false") != "false",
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
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        raise SystemExit("Release route could not be verified. No publishing job was admitted.") from None
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"environment={environment}\nsource_sha={source}\narchive_sha256={digest}\n")
    print(f"Selected {environment} approval path.")


if __name__ == "__main__":
    main()
