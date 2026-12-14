"""Provider-facing validation for the opt-in agent-assisted CI adapters."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass

from agent_ci_state import Admission, Store

SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DELIVERY_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
PR_ACTIONS = {
    "pull_request": frozenset({
        "opened", "reopened", "synchronize", "ready_for_review", "converted_to_draft",
        "closed", "edited", "labeled", "unlabeled",
    }),
    "pull_request_review": frozenset({"submitted", "edited", "dismissed"}),
}


def verify_hmac_sha256(body: bytes, signature: str, key: bytes, *, prefix: str = "") -> None:
    """Validate the raw provider body before parsing or acknowledging it."""
    if not key or not 0 < len(body) <= 1024 * 1024:
        raise ValueError("ineligible delivery body or registration")
    if not signature.startswith(prefix) or not SHA256.fullmatch(signature[len(prefix):]):
        raise ValueError("invalid delivery signature")
    expected = hmac.digest(key, body, "sha256").hex()
    if not hmac.compare_digest(signature[len(prefix):], expected):
        raise ValueError("invalid delivery signature")


def receive_github_pr(
    store: Store,
    *,
    registration: str,
    allowed_repo: str,
    repository_id: int,
    key: bytes,
    kind: str,
    delivery_id: str,
    signature: str,
    body: bytes,
) -> bool | None:
    """Project and persist authenticated PR events before any HTTP acceptance."""
    verify_hmac_sha256(body, signature, key, prefix="sha256=")
    if not DELIVERY_ID.fullmatch(delivery_id):
        raise ValueError("invalid GitHub delivery ID")
    payload = json.loads(body)
    try:
        repository = payload["repository"]
        if (
            type(repository["id"]) is not int
            or repository["id"] != repository_id
            or repository["full_name"].casefold() != allowed_repo.casefold()
        ):
            raise ValueError("GitHub repository outside registration")
        actions = PR_ACTIONS.get(kind)
        if actions is None:
            return None
        action = payload["action"]
        if action not in actions:
            return None
        if ("review" in payload) != (kind == "pull_request_review"):
            raise ValueError("GitHub event header disagrees with the payload")
        pr = payload["pull_request"]
        number = pr["number"]
        head = pr["head"]["sha"]
        base = pr["base"]["sha"]
        head_repo = pr["head"]["repo"]
        head_repo_id = head_repo["id"] if head_repo is not None else None
        base_repo_id = pr["base"]["repo"]["id"]
        state, draft = pr["state"], pr["draft"]
        base_ref, head_ref = pr["base"]["ref"], pr["head"]["ref"]
        if (
            type(number) is not int or number < 1
            or (head_repo is not None and (type(head_repo_id) is not int or head_repo_id < 1))
            or type(base_repo_id) is not int or base_repo_id != repository_id
            or state not in {"open", "closed"} or type(draft) is not bool
            or any(not isinstance(ref, str) or not 0 < len(ref) <= 256 for ref in (base_ref, head_ref))
            or not SHA.fullmatch(head) or not SHA.fullmatch(base)
        ):
            raise ValueError("invalid GitHub PR identity")
        event = {
            "kind": kind, "action": action, "repo": allowed_repo, "repo_id": repository_id,
            "pr": number, "head_sha": head, "base_sha": base, "head_repo_id": head_repo_id,
            "state": state, "draft": draft, "base_ref": base_ref, "head_ref": head_ref,
        }
        if kind == "pull_request_review":
            review_id = payload["review"]["id"]
            if type(review_id) is not int or review_id < 1:
                raise ValueError("invalid GitHub review ID")
            event["review_id"] = review_id
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid GitHub PR delivery") from exc
    return store.ingest(registration, delivery_id, f"{repository_id}/{number}/{head}", event)


@dataclass(frozen=True)
class CheckRun:
    repository_id: int
    workflow_id: int
    run_id: int
    run_number: int
    run_attempt: int
    event: str
    branch: str
    head_sha: str
    status: str
    conclusion: str | None


@dataclass(frozen=True)
class Qualification:
    outcome: str
    evidence: tuple[CheckRun, ...] = ()


def qualify_push(
    *, repository_id: int, branch: str, source_sha: str, current_sha: str,
    workflow_ids: tuple[int, ...], runs: list[CheckRun],
) -> Qualification:
    """Evaluate an exact branch head from authoritative latest workflow readbacks."""
    if (
        type(repository_id) is not int or repository_id < 1 or not branch
        or not SHA.fullmatch(source_sha) or not SHA.fullmatch(current_sha)
        or not workflow_ids or len(set(workflow_ids)) != len(workflow_ids)
        or any(type(identifier) is not int or identifier < 1 for identifier in workflow_ids)
    ):
        raise ValueError("invalid qualification scope")
    if source_sha != current_sha:
        return Qualification("superseded")
    matched = {}
    run_ids = {}
    attempts = {}
    workflow_numbers = {}
    for run in runs:
        if (
            run.repository_id != repository_id or run.workflow_id not in workflow_ids
            or run.event != "push" or run.branch != branch or run.head_sha != source_sha
            or any(type(value) is not int or value < 1 for value in (run.run_id, run.run_number, run.run_attempt))
        ):
            raise ValueError("run identity outside qualification scope")
        prior_id = run_ids.setdefault(run.run_id, (run.workflow_id, run.run_number))
        if prior_id != (run.workflow_id, run.run_number):
            raise ValueError("conflicting workflow run identity")
        rank = (run.run_number, run.run_attempt)
        if workflow_numbers.setdefault((run.workflow_id, run.run_number), run.run_id) != run.run_id:
            raise ValueError("conflicting workflow run number")
        if attempts.setdefault((run.run_id, run.run_attempt), run) != run:
            raise ValueError("conflicting workflow attempt evidence")
        prior = matched.get(run.workflow_id)
        if prior is None or rank > (prior.run_number, prior.run_attempt):
            matched[run.workflow_id] = run
    evidence = tuple(matched[workflow_id] for workflow_id in workflow_ids if workflow_id in matched)
    if any(run.status == "completed" and run.conclusion != "success" for run in evidence):
        return Qualification("rejected", evidence)
    if len(evidence) != len(workflow_ids) or any(run.status != "completed" for run in evidence):
        return Qualification("waiting", evidence)
    return Qualification("qualified", evidence)


@dataclass(frozen=True)
class ReplayBinding:
    repository_id: int
    pull_request: int
    head_sha: str
    base_sha: str
    project_id: str
    deployment_id: str
    fixture_digest: str
    configuration_digest: str
    policy_digest: str
    toolchain_digest: str
    test_identity: str
    source_artifact_digest: str

    def digest(self) -> str:
        if any(type(value) is not int or value < 1 for value in (self.repository_id, self.pull_request)):
            raise ValueError("invalid replay repository or pull request")
        if any(not SHA.fullmatch(sha) for sha in (self.head_sha, self.base_sha)):
            raise ValueError("invalid replay revision")
        if any(not SHA256.fullmatch(digest) for digest in (
            self.fixture_digest, self.configuration_digest, self.policy_digest, self.toolchain_digest,
            self.source_artifact_digest,
        )):
            raise ValueError("invalid replay artifact, configuration, or fixture digest")
        if not all(0 < len(value) <= 256 for value in (self.project_id, self.deployment_id, self.test_identity)):
            raise ValueError("invalid replay target or test")
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class AdvisoryProposal:
    operation: str
    target: str
    evidence_digest: str
    message: str


def reserve_advisory(
    store: Store,
    proposal: AdvisoryProposal,
    *,
    mode: str,
    lane: str,
    window: str,
    expected_target: str,
    read_authorization: Callable[[], str | None],
    concurrent: int,
) -> Admission:
    """Admit an advisory only after the trusted owner re-reads scope and evidence."""
    if mode not in {"off", "shadow", "active"}:
        raise ValueError("invalid publishing mode")
    if (
        proposal.operation not in {"advisory", "noop"}
        or proposal.target != expected_target or not 0 < len(proposal.target) <= 128
        or not SHA256.fullmatch(proposal.evidence_digest)
        or not proposal.message.strip() or len(proposal.message.encode()) > 4096
    ):
        raise ValueError("invalid advisory proposal")
    if mode != "active" or proposal.operation == "noop":
        return Admission("noop" if proposal.operation == "noop" else mode)
    if read_authorization() != proposal.evidence_digest:
        return Admission("stale_or_unapproved")
    return store.reserve(
        lane, f"advisory/{proposal.target}/{proposal.evidence_digest}",
        window, units=1, concurrent=concurrent,
    )
