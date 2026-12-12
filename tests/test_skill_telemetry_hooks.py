#!/usr/bin/env python3
"""Hook coverage for metadata-only skill invocation telemetry."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin" / "manolii-framework"
RUNTIME_ROOT = PLUGIN if (PLUGIN / "scripts" / "skill_telemetry.py").is_file() else ROOT
HOOKS_ROOT = RUNTIME_ROOT / "hooks" if RUNTIME_ROOT == PLUGIN else RUNTIME_ROOT / ".claude" / "hooks"
sys.path.insert(0, str(RUNTIME_ROOT / "scripts"))

import skill_telemetry  # noqa: E402  # sys.path selects plugin/canonical source before import


class PackSkillTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pack-skill-telemetry-")
        self.consumer = Path(self.tmp.name)
        self.telemetry = self.consumer / "telemetry"
        self._old_env = os.environ.copy()
        os.environ.update({
            "CLAUDE_PROJECT_DIR": str(self.consumer),
            "CLAUDE_PLUGIN_ROOT": str(RUNTIME_ROOT),
            "MESH_TELEMETRY_DIR": str(self.telemetry),
            "MESH_SCOPE_ID": "project:test",
            "MESH_ENDPOINT": "",
            "MESH_BEARER_AGENT": "",
        })
        os.environ.pop("MESH_ENABLED", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self.tmp.cleanup()

    def rows(self, session_id):
        path = self.telemetry / f"{session_id}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_skill_artifact_gets_blob_version(self):
        event = skill_telemetry.emit_invocation(
            repo_root=self.consumer,
            skill="agent-validation",
            invoked_by="agent",
            provider="claude",
            session_id="direct-sess",
            remote=False,
        )
        self.assertIsNotNone(event)
        row = self.rows("direct-sess")[0]
        self.assertEqual(row["agent_name"], "skill:agent-validation")
        self.assertEqual(row["detail"]["artifact_type"], "skill")
        self.assertRegex(row["detail"]["version_sha"], r"^[0-9a-f]{40}$")

    def test_skill_artifact_keeps_plugin_qualified_name(self):
        event = skill_telemetry.emit_invocation(
            repo_root=self.consumer,
            skill="manolii-framework:agent-validation",
            invoked_by="agent",
            provider="claude",
            session_id="direct-sess-qual",
            remote=False,
        )
        self.assertIsNotNone(event)
        row = self.rows("direct-sess-qual")[0]
        self.assertEqual(row["agent_name"], "skill:manolii-framework:agent-validation")
        self.assertEqual(row["detail"]["skill"], "manolii-framework:agent-validation")
        self.assertEqual(row["detail"]["artifact_type"], "skill")

    def test_post_tool_hook_captures_agent_skill_invocation(self):
        payload = {
            "session_id": "post-sess",
            "tool_name": "Skill",
            "tool_input": {"skill": "adaptable-development", "args": "never emit"},
            "tool_response": {"success": True},
        }
        proc = subprocess.run(
            [sys.executable, str(HOOKS_ROOT / "post-tool.py")],
            input=json.dumps(payload),
            check=False,
            text=True,
            capture_output=True,
            timeout=15,
            cwd=str(self.consumer),
            env=os.environ.copy(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.rows("post-sess")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["detail"]["invoked_by"], "agent")
        self.assertEqual(rows[0]["status"], "completed")
        self.assertNotIn("never emit", json.dumps(rows[0]))

    def test_user_prompt_hook_captures_typed_command_without_args(self):
        payload = {"session_id": "prompt-sess", "prompt": "/audit-diff secret arguments"}
        proc = subprocess.run(
            [sys.executable, str(HOOKS_ROOT / "user-prompt.py")],
            input=json.dumps(payload),
            check=False,
            text=True,
            capture_output=True,
            timeout=15,
            cwd=str(self.consumer),
            env=os.environ.copy(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.rows("prompt-sess")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["agent_name"], "skill:audit-diff")
        self.assertEqual(row["detail"]["invoked_by"], "user")
        self.assertEqual(row["detail"]["artifact_type"], "command")
        self.assertNotIn("secret arguments", json.dumps(row))

    def test_canonical_user_prompt_hook_works_without_plugin_root(self):
        command_dir = self.consumer / ".claude" / "commands"
        command_dir.mkdir(parents=True)
        (command_dir / "audit-diff.md").write_text("# audit diff\n", encoding="utf-8")
        env = os.environ.copy()
        env.pop("CLAUDE_PLUGIN_ROOT", None)
        payload = {"session_id": "prompt-no-plugin", "prompt": "/audit-diff secret arguments"}
        proc = subprocess.run(
            [sys.executable, str(ROOT / ".claude" / "hooks" / "user-prompt.py")],
            input=json.dumps(payload),
            check=False,
            text=True,
            capture_output=True,
            timeout=15,
            cwd=str(self.consumer),
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.rows("prompt-no-plugin")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["detail"]["invoked_by"], "user")
        self.assertNotIn("secret arguments", json.dumps(rows[0]))

    def test_classify_message_records_numeric_cost_snapshot_for_later_hooks(self):
        payload = {
            "session_id": "cost-sess",
            "prompt": "please review this change carefully",
            "transcript_path": str(self.consumer / "missing-transcript.jsonl"),
        }
        proc = subprocess.run(
            [sys.executable, str(RUNTIME_ROOT / "scripts" / "classify-message.py")],
            input=json.dumps(payload),
            check=False,
            text=True,
            capture_output=True,
            timeout=15,
            cwd=str(self.consumer),
            env=os.environ.copy(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        digest = hashlib.sha256(b"cost-sess").hexdigest()[:32]
        snapshot = self.consumer / ".ai" / "spend-cache" / f"session-cost-{digest}.json"
        self.assertTrue(snapshot.is_file(), proc.stderr)
        row = json.loads(snapshot.read_text(encoding="utf-8"))
        self.assertEqual(row["cost_usd_cumulative"], 0.0)
        self.assertIn("recorded_at", row)

    def test_bare_slash_prompt_is_not_an_invocation(self):
        for prompt in ("/", "/   "):
            self.assertEqual(skill_telemetry.slash_candidate(prompt), "")
            self.assertIsNone(skill_telemetry.emit_from_user_prompt(
                {"session_id": "bare-slash", "prompt": prompt},
                repo_root=self.consumer,
                remote=False,
            ))
        self.assertEqual(self.rows("bare-slash"), [])

    def test_mesh_kill_switch_zero_writes(self):
        os.environ["MESH_ENABLED"] = "false"
        self.assertIsNone(skill_telemetry.emit_invocation(
            repo_root=self.consumer,
            skill="adaptable-development",
            invoked_by="agent",
            session_id="off-sess",
            remote=False,
        ))
        self.assertFalse(self.telemetry.exists())


if __name__ == "__main__":
    unittest.main()
