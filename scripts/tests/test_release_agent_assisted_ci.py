"""Synthetic release conformance cases for the portable CI contracts and volume store."""

import hashlib
import hmac
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

CONTRACT_DIR = Path(__file__).resolve().parents[1] / "ci"
sys.path.insert(0, str(CONTRACT_DIR))

from agent_ci_contracts import (
    AdvisoryProposal,
    CheckRun,
    ReplayBinding,
    qualify_push,
    receive_github_pr,
    reserve_advisory,
)
from agent_ci_state import Store

HEAD = "1" * 40
BASE = "2" * 40
DIGEST = "f" * 64
DELIVERY_ID = "00000000-0000-0000-0000-000000000001"
RUN = CheckRun(123, 10, 100, 7, 1, "push", "staging", HEAD, "completed", "success")
CLI_SPEC = importlib.util.spec_from_file_location("agent_ci_qualification", CONTRACT_DIR / "agent-ci-qualification.py")
assert CLI_SPEC and CLI_SPEC.loader
CLI = importlib.util.module_from_spec(CLI_SPEC)
sys.modules[CLI_SPEC.name] = CLI
CLI_SPEC.loader.exec_module(CLI)


class StoreTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "owner.db"
        self.store = Store(self.path)

    def github_pr(self, **overrides):
        payload = {
            "repository": {"id": 123, "full_name": "Example/product"},
            "action": "reopened",
            "pull_request": {
                "number": 1,
                "head": {"sha": HEAD, "ref": "topic", "repo": {"id": 123}},
                "base": {"sha": BASE, "ref": "main", "repo": {"id": 123}},
                "state": "open", "draft": False,
                "body": "private fixture content",
            },
        }
        payload.update(overrides.pop("payload", {}))
        body = json.dumps(payload).encode()
        key = b"synthetic-test-registration"
        signature = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
        inputs = {
            "registration": "existing-installation", "allowed_repo": "Example/product",
            "repository_id": 123, "key": key, "kind": "pull_request",
            "delivery_id": DELIVERY_ID, "signature": signature, "body": body,
        }
        inputs.update(overrides)
        return receive_github_pr(self.store, **inputs)

    def test_commit_before_acknowledgment_and_independent_recovery(self):
        self.assertTrue(self.github_pr())
        self.store = Store(self.path)
        self.assertFalse(self.github_pr())
        scheduled = 10**10
        with patch("agent_ci_state.time.time", return_value=scheduled):
            claim = self.store.claim_delivery()
            self.assertEqual(claim.event["head_sha"], HEAD)
            self.assertNotIn("body", claim.event)
            self.assertTrue(self.store.finish_delivery(claim, decision=None, retry_seconds=3))
        self.store = Store(self.path)
        with patch("agent_ci_state.time.time", return_value=scheduled + 2):
            self.assertIsNone(self.store.claim_delivery())
        with patch("agent_ci_state.time.time", return_value=scheduled + 3):
            retry = self.store.claim_delivery()
            self.assertNotEqual(retry.fence, claim.fence)
            self.assertFalse(self.store.finish_delivery(claim, decision="eligible"))
            self.assertTrue(self.store.finish_delivery(retry, decision="eligible"))
            self.assertIsNone(self.store.claim_delivery())

    def test_database_failure_prevents_acknowledgment(self):
        with sqlite3.connect(self.path) as db:
            db.execute(
                """CREATE TRIGGER fail_write BEFORE INSERT ON delivery
                   BEGIN SELECT RAISE(ABORT, 'volume failure'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.github_pr()
        self.assertIsNone(self.store.claim_delivery())
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TRIGGER fail_write")
        self.assertTrue(self.github_pr())

    def test_process_exit_after_commit_before_acknowledgment(self):
        result = subprocess.run(
            [
                sys.executable, "-c",
                (
                    "import os, sys\n"
                    "from pathlib import Path\n"
                    "sys.path.insert(0, sys.argv[1])\n"
                    "from agent_ci_state import Store\n"
                    "Store(Path(sys.argv[2])).ingest('hook', 'delivery', 'candidate', {'test': True})\n"
                    "os._exit(17)"
                ),
                str(CONTRACT_DIR), str(self.path),
            ],
            check=False, timeout=10,
        )
        self.assertEqual(result.returncode, 17)
        self.assertFalse(self.store.ingest("hook", "delivery", "candidate", {"test": True}))
        claim = self.store.claim_delivery()
        self.assertEqual(claim.event, {"test": True})

    def test_signature_scope_and_delivery_conflict(self):
        for overrides in (
            {"signature": "sha256=" + "a" * 64},
            {"repository_id": 456},
            {"allowed_repo": "Other/product"},
            {"payload": {"action": "edited", "review": {"id": 4}}},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.github_pr(**overrides)
        self.assertIsNone(self.store.claim_delivery())
        self.assertTrue(self.github_pr())
        with self.assertRaisesRegex(ValueError, "different evidence"):
            self.github_pr(payload={"action": "synchronize"})

    def test_late_review_and_revocation_stay_independent_of_delivery_dedup(self):
        self.assertTrue(self.github_pr())
        self.assertTrue(self.github_pr(
            delivery_id="00000000-0000-0000-0000-000000000002",
            kind="pull_request_review",
            payload={"action": "dismissed", "review": {"id": 50}},
        ))
        with patch("agent_ci_state.time.time", return_value=10**10):
            first = self.store.claim_delivery(lease_seconds=2)
            self.assertIsNone(self.store.claim_delivery())
        with patch("agent_ci_state.time.time", return_value=10**10 + 3):
            replacement = self.store.claim_delivery()
            self.assertEqual(first.delivery_id, replacement.delivery_id)
            self.assertFalse(self.store.finish_delivery(first, decision="eligible"))
            self.assertTrue(self.store.finish_delivery(replacement, decision="superseded"))
            revoke = self.store.claim_delivery()
            self.assertEqual(revoke.event["action"], "dismissed")
            self.assertEqual(revoke.event["review_id"], 50)

    def test_other_authenticated_github_event_needs_no_pr_action(self):
        body = json.dumps({"repository": {"id": 123, "full_name": "Example/product"}}).encode()
        signature = "sha256=" + hmac.digest(b"synthetic-test-registration", body, "sha256").hex()
        self.assertIsNone(self.github_pr(kind="push", body=body, signature=signature))
        self.assertIsNone(self.store.claim_delivery())

    def test_lost_response_holds_budget_and_reads_exact_provider_id(self):
        self.store.configure_budget("model", "canary", 10)
        admitted = self.store.reserve("model", "case-a", "canary", units=7, concurrent=2)
        self.assertEqual(admitted.status, "reserved")
        self.store = Store(self.path)
        self.assertEqual(self.store.reserve("model", "case-a", "canary", units=7, concurrent=2).status, "uncertain")
        self.assertEqual(self.store.reserve("model", "case-b", "canary", units=4, concurrent=2).status, "over_budget")
        self.assertEqual(self.store.unsettled("model")[0]["fence"], admitted.fence)
        self.assertTrue(self.store.record_provider_id(admitted.fence, "provider-1"))
        self.assertFalse(self.store.resolve(admitted.fence, state="accepted", provider_id="wrong-id"))
        self.assertTrue(self.store.resolve(admitted.fence, state="accepted", provider_id="provider-1"))
        self.assertEqual(len(self.store.unsettled("model")), 1)
        self.assertTrue(self.store.resolve(admitted.fence, state="accepted", provider_id="provider-1", actual=2))
        self.assertEqual(self.store.reserve("model", "case-a", "canary", units=7, concurrent=2).provider_id, "provider-1")
        self.assertEqual(self.store.reserve("model", "case-b", "canary", units=4, concurrent=2).status, "reserved")

    def test_definitive_rejection_retries_under_new_fence_and_spend_limit(self):
        self.store.configure_budget("sandbox", "canary", 8)
        admitted = self.store.reserve("sandbox", "case", "canary", units=8, concurrent=1)
        with self.assertRaises(ValueError):
            self.store.resolve(admitted.fence, state="no_effect")
        self.assertTrue(self.store.resolve(admitted.fence, state="no_effect", actual=2))
        self.assertEqual(self.store.reserve("sandbox", "case", "canary", units=8, concurrent=1).status, "over_budget")
        replacement = self.store.reserve("sandbox", "case", "canary", units=6, concurrent=1)
        self.assertNotEqual(replacement.fence, admitted.fence)
        self.assertFalse(self.store.resolve(admitted.fence, state="accepted", provider_id="late-id"))

    def test_rejection_with_recorded_provider_id_settles_and_releases_budget(self):
        self.store.configure_budget("model", "canary", 10)
        admitted = self.store.reserve("model", "case-a", "canary", units=8, concurrent=1)
        self.assertTrue(self.store.record_provider_id(admitted.fence, "provider-1"))
        self.assertFalse(self.store.resolve(admitted.fence, state="no_effect", actual=0, provider_id="other"))
        self.assertTrue(self.store.resolve(admitted.fence, state="no_effect", actual=0, provider_id="provider-1"))
        replacement = self.store.reserve("model", "case-b", "canary", units=10, concurrent=1)
        self.assertEqual(replacement.status, "reserved")
        self.assertNotEqual(replacement.fence, admitted.fence)

    def test_contending_workers_cannot_double_reserve_and_rollback_drains(self):
        self.store.configure_budget("sandbox", "canary", 8)
        ready = Barrier(2)

        def reserve():
            ready.wait(timeout=5)
            return self.store.reserve("sandbox", "case", "canary", units=5, concurrent=1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reserve) for _ in range(2)]
            outcomes = [future.result(timeout=10) for future in futures]
        self.assertCountEqual([item.status for item in outcomes], ["reserved", "uncertain"])
        self.store.set_paused("sandbox", True)
        self.store = Store(self.path)
        self.assertEqual(self.store.reserve("sandbox", "other", "canary", units=1, concurrent=1).status, "paused")
        pending = self.store.unsettled("sandbox")
        self.assertEqual(len(pending), 1)
        self.assertTrue(self.store.resolve(pending[0]["fence"], state="accepted", provider_id="existing", actual=3))
        self.store.set_paused("sandbox", False)
        self.assertEqual(self.store.reserve("sandbox", "case", "canary", units=5, concurrent=1).status, "accepted")

    def test_advisory_modes_limits_freshness_and_one_claim(self):
        self.store.configure_budget("publish", "canary", 2)
        proposal = AdvisoryProposal("advisory", "pull/1", DIGEST, "The synthetic fixture is unavailable.")

        def reserve(candidate=proposal, mode="active", readback=lambda: DIGEST):
            return reserve_advisory(
                self.store, candidate, mode=mode, lane="publish", window="canary",
                expected_target="pull/1", read_authorization=readback, concurrent=2,
            )

        def unexpected_read():
            self.fail("disabled publication read authority")

        self.assertEqual(reserve(mode="shadow", readback=unexpected_read).status, "shadow")
        self.assertEqual(reserve(mode="off", readback=unexpected_read).status, "off")
        self.assertEqual(reserve(replace(proposal, operation="noop"), readback=unexpected_read).status, "noop")
        self.assertEqual(reserve(readback=lambda: None).status, "stale_or_unapproved")
        for invalid in (
            replace(proposal, operation="merge"), replace(proposal, target="pull/2"),
            replace(proposal, message="€" * 2000),
        ):
            with self.assertRaises(ValueError):
                reserve(invalid)
        self.assertEqual(self.store.unsettled("publish"), [])
        self.assertEqual(reserve().status, "reserved")
        self.assertEqual(reserve().status, "uncertain")


class EvidenceTests(unittest.TestCase):
    def qualify(self, runs, current_sha=HEAD):
        return qualify_push(
            repository_id=123, branch="staging", source_sha=HEAD, current_sha=current_sha,
            workflow_ids=(10, 11), runs=runs,
        )

    def test_wait_reject_supersede_and_accept_latest_exact_attempt(self):
        other = replace(RUN, workflow_id=11, run_id=101)
        pending = replace(other, run_attempt=2, status="in_progress", conclusion=None)
        self.assertEqual(self.qualify([RUN]).outcome, "waiting")
        self.assertEqual(self.qualify([pending, other, RUN]).outcome, "waiting")
        failed = replace(pending, status="completed", conclusion="failure")
        self.assertEqual(self.qualify([other, RUN, failed]).outcome, "rejected")
        self.assertEqual(self.qualify([other, RUN], current_sha=BASE).outcome, "superseded")
        proof = self.qualify([other, RUN, RUN])
        self.assertEqual(proof.outcome, "qualified")
        self.assertEqual(proof.evidence, (RUN, other))

    def test_foreign_run_and_conflicting_attempt_are_rejected(self):
        for invalid in (replace(RUN, event="pull_request"), replace(RUN, repository_id=1), replace(RUN, head_sha=BASE)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.qualify([invalid])
        with self.assertRaises(ValueError):
            self.qualify([RUN, replace(RUN, conclusion="cancelled")])

    def test_replay_reuse_includes_deployment_fixture_and_effective_settings(self):
        binding = ReplayBinding(
            repository_id=123, pull_request=1, head_sha=HEAD, base_sha=BASE, project_id="test-project",
            deployment_id="deploy-1", fixture_digest=DIGEST, configuration_digest=DIGEST,
            policy_digest=DIGEST, toolchain_digest=DIGEST, test_identity="journey", source_artifact_digest=DIGEST,
        )
        changed_values = (
            replace(binding, deployment_id="deploy-2"), replace(binding, project_id="other-project"),
            replace(binding, fixture_digest="e" * 64), replace(binding, configuration_digest="e" * 64),
            replace(binding, policy_digest="e" * 64), replace(binding, pull_request=2),
        )
        for changed in changed_values:
            with self.subTest(changed=changed):
                self.assertNotEqual(binding.digest(), changed.digest())

    def test_github_readback_checks_listing_scope_and_ref_again(self):
        path = ".github/workflows/ci.yml"
        workflow = {
            "repository": {"id": 123}, "workflow_id": 10, "id": 100, "run_attempt": 1,
            "run_number": 7, "event": "push", "head_branch": "staging", "head_sha": HEAD,
            "status": "completed", "conclusion": "success", "path": path,
        }
        job = {
            "name": "test", "run_id": 100, "run_attempt": 1, "head_sha": HEAD,
            "status": "completed", "conclusion": "success",
        }
        pin = CLI.WorkflowPin(10, path, BASE, ("test",))
        tree_sha = "8" * 40

        def observe(ref_after=HEAD, count=1, *, tree=tree_sha, commit=HEAD, blob=BASE, run=workflow, jobs=(job,)):
            refs = iter([HEAD, ref_after])

            def read(path):
                if path == "repos/Example/product":
                    return {"id": 123}
                if path == "repos/Example/product/git/ref/heads/staging":
                    return {"object": {"sha": next(refs)}}
                if path == f"repos/Example/product/git/commits/{HEAD}":
                    return {"sha": commit, "tree": {"sha": tree}}
                if path == f"repos/Example/product/contents/.github/workflows/ci.yml?ref={HEAD}":
                    return {"type": "file", "sha": blob}
                if path == "repos/Example/product/actions/runs/100/attempts/1/jobs?per_page=100":
                    return {"total_count": len(jobs), "jobs": jobs}
                self.assertEqual(
                    path, f"repos/Example/product/actions/workflows/10/runs?branch=staging&event=push&head_sha={HEAD}&per_page=10",
                )
                return {"total_count": count, "workflow_runs": [run]}

            return CLI.observe(
                repository="Example/product", repository_id=123, branch="staging",
                source_sha=HEAD, pins=CLI.QualificationPins(tree_sha, (pin,)), read_json=read,
            )

        self.assertEqual(observe().outcome, "qualified")
        self.assertEqual(observe(BASE).outcome, "superseded")
        with self.assertRaisesRegex(ValueError, "approved source tree"):
            observe(tree=BASE)
        with self.assertRaisesRegex(ValueError, "approved source tree"):
            observe(commit=BASE)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            observe(count=2)
        with self.assertRaisesRegex(ValueError, "reviewed workflow bytes"):
            observe(blob=HEAD)
        with self.assertRaisesRegex(ValueError, "requested workflow"):
            observe(run={**workflow, "path": ".github/workflows/another.yml"})
        self.assertEqual(observe(jobs=()).outcome, "rejected")
        self.assertEqual(observe(jobs=({**job, "conclusion": "skipped"},)).outcome, "rejected")
        with self.assertRaisesRegex(ValueError, "exact workflow attempt"):
            observe(jobs=({**job, "run_attempt": 2},))

    def test_github_qualification_pin_file_requires_source_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pins.json"
            path.write_text(json.dumps({"schema_version": 1, "workflows": []}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "pin schema"):
                CLI.read_pins(path)
            path.write_text(json.dumps({"schema_version": 2, "source_tree_sha": BASE, "workflows": []}), encoding="utf-8")
            self.assertEqual(CLI.read_pins(path), CLI.QualificationPins(BASE, ()))


if __name__ == "__main__":
    unittest.main()
