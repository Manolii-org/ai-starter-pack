#!/usr/bin/env python3
"""Unit tests for redacted fail-open papercut capture."""

import http.client
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "log-papercut.py"
spec = importlib.util.spec_from_file_location("log_papercut", MODULE_PATH)
log_papercut = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = log_papercut
spec.loader.exec_module(log_papercut)


class TestLogPapercut(unittest.TestCase):
    def run_capture(self, tmpdir, summary, env=None, post_result=(True, "http-200")):
        argv = [
            "--summary", summary,
            "--category", "flaky-tool",
            "--surface", "devin",
            "--root", tmpdir,
        ]
        environ = {"MESH_ENABLED": "true", "MESH_ENDPOINT": "https://mesh.example.invalid", "MESH_BEARER_AGENT": "x"}
        if env is not None:
            environ = env
        with patch.object(log_papercut, "post_mesh", return_value=post_result) as post:
            rc = log_papercut.main(argv, environ)
        path = Path(tmpdir) / ".ai/papercuts.jsonl"
        return rc, path, post

    def test_redacts_secret_shapes_before_local_and_mesh_capture(self):
        suffix = "abcdefghij" * 3
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, path, post = self.run_capture(
                tmpdir,
                "Retry loop exposed credential=abc123 and ghp_" + suffix + " in output",
            )
            self.assertEqual(rc, 0)
            row = json.loads(path.read_text().strip())
            self.assertNotIn("abc123", row["summary"])
            self.assertNotIn("ghp_", row["summary"])
            self.assertIn("[redacted]", row["summary"])
            detail = post.call_args.args[2]
            self.assertNotIn("credential=abc123", json.dumps(detail))
            self.assertNotIn("MESH_BEARER_AGENT", json.dumps(detail))

    def test_redacts_space_bearer_and_github_token_prefixes(self):
        suffix = "abcdefghij" * 3
        text = " ".join([
            "Authorization: Bearer opaque-example-value",
            "trace_ghs_" + suffix,
            "gho_" + suffix,
            "ghu_" + suffix,
            "ghr_" + suffix,
        ])
        cleaned = log_papercut.clean_text(text, log_papercut.MAX_SUMMARY)
        self.assertNotIn("opaque-example-value", cleaned)
        self.assertNotIn("trace_ghs_", cleaned)
        for prefix in ("gho_", "ghu_", "ghr_"):
            self.assertNotIn(prefix, cleaned)
        self.assertGreaterEqual(cleaned.count("[redacted]"), 5)

    def test_mesh_http_protocol_error_is_fail_open_after_local_write(self):
        with tempfile.TemporaryDirectory():
            with patch.object(
                log_papercut.urllib.request,
                "urlopen",
                side_effect=http.client.BadStatusLine("malformed"),
            ):
                ok, status = log_papercut.post_mesh(
                    "https://mesh.example.invalid",
                    "runtime-secret",
                    {"summary": "safe"},
                )
            self.assertFalse(ok)
            self.assertEqual(status, "BadStatusLine")

    def test_skill_command_uses_plugin_root_with_consumer_fallback(self):
        repo_root = Path(__file__).resolve().parents[2]
        skill = (repo_root / ".claude/skills/log-papercut/SKILL.md").read_text(encoding="utf-8")
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT:-.}/scripts/log-papercut.py"', skill)
        self.assertIn("consumer repository as the working directory", skill)

    def test_skill_defines_boundary_handoff_owners(self):
        repo_root = Path(__file__).resolve().parents[2]
        skill = (repo_root / ".claude/skills/log-papercut/SKILL.md").read_text(encoding="utf-8")
        for handoff in ("`/doctor`", "`/reflect`", "`insight-miner`", "`docs/tool-traps.md`"):
            self.assertIn(handoff, skill)
        self.assertIn("Stop after capture", skill)

    def test_session_id_uses_canonical_claude_hook_variable(self):
        self.assertEqual(
            log_papercut.session_id({"CLAUDE_CODE_SESSION_ID": "claude-sess"}),
            "claude-sess",
        )

    def test_mesh_enabled_defaults_on_unless_explicitly_false(self):
        self.assertTrue(log_papercut.mesh_enabled({}))
        self.assertTrue(log_papercut.mesh_enabled({"MESH_ENABLED": "true"}))
        self.assertFalse(log_papercut.mesh_enabled({"MESH_ENABLED": "false"}))

    def test_mesh_disabled_still_writes_local_spill_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, path, post = self.run_capture(
                tmpdir,
                "The wrapper required a second manual retry",
                env={"MESH_ENABLED": "false"},
                post_result=(False, "unused"),
            )
            self.assertEqual(rc, 0)
            self.assertTrue(path.is_file())
            post.assert_not_called()

    def test_mesh_failure_is_fail_open(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, path, post = self.run_capture(
                tmpdir,
                "The same approval prompt appeared in every session",
                post_result=(False, "TimeoutError"),
            )
            self.assertEqual(rc, 0)
            self.assertTrue(path.is_file())
            post.assert_called_once()

    def test_summary_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, path, _post = self.run_capture(tmpdir, "x" * 800)
            row = json.loads(path.read_text().strip())
            self.assertEqual(rc, 0)
            self.assertLessEqual(len(row["summary"]), log_papercut.MAX_SUMMARY)

    def test_dry_run_prints_event_without_local_or_mesh_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            argv = [
                "--summary", "The same manual workaround appeared twice",
                "--category", "wrong-default",
                "--root", tmpdir,
                "--dry-run",
            ]
            with patch.object(log_papercut, "post_mesh") as post:
                rc = log_papercut.main(argv, {"MESH_ENABLED": "true", "MESH_ENDPOINT": "https://mesh.example.invalid", "MESH_BEARER_AGENT": "x"})
            self.assertEqual(rc, 0)
            self.assertFalse((Path(tmpdir) / ".ai/papercuts.jsonl").exists())
            post.assert_not_called()

    def test_invalid_mesh_endpoint_is_fail_closed_to_spill(self):
        self.assertFalse(log_papercut.valid_mesh_endpoint("http://example.invalid"))
        self.assertFalse(log_papercut.valid_mesh_endpoint("https://user@example.invalid"))
        ok, status = log_papercut.post_mesh("http://example.invalid", "runtime-secret", {"summary": "safe"})
        self.assertFalse(ok)
        self.assertEqual(status, "invalid-endpoint")

    def test_post_uses_mesh_telemetry_wire_shape_timeout_and_no_secret_in_body(self):
        event = {
            "schema": log_papercut.SCHEMA,
            "summary": "safe",
            "session_id": "sess-1",
            "repo": "Manolii-org/ai-starter-pack",
        }

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.object(log_papercut.urllib.request, "urlopen", return_value=Response()) as opener:
            ok, status = log_papercut.post_mesh("https://mesh.example.invalid", "runtime-secret", event)
        self.assertTrue(ok)
        self.assertEqual(status, "http-200")
        request = opener.call_args.args[0]
        body = json.loads(request.data.decode())
        self.assertNotIn("runtime-secret", request.data.decode())
        self.assertEqual(body["event_type"], "tool_call")
        self.assertEqual(body["session_id"], "sess-1")
        self.assertEqual(body["scope_id"], "project:ai-starter-pack")
        self.assertEqual(body["agent_name"], "papercut")
        self.assertEqual(body["status"], "completed")
        self.assertEqual(body["detail"]["schema"], log_papercut.SCHEMA)
        self.assertNotEqual(body["event_type"], "agent_papercut")
        self.assertEqual(opener.call_args.kwargs["timeout"], 10)


if __name__ == "__main__":
    unittest.main()
