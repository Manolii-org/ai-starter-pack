#!/usr/bin/env python3
"""Workflow wiring contracts for the pack-owned skill quality linter."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestSkillQualityWorkflow(unittest.TestCase):
    def test_reusable_workflow_uses_pinned_pack_linter(self):
        text = (ROOT / ".github/workflows/skill-quality-reusable.yml").read_text(encoding="utf-8")
        self.assertIn("repository: Manolii-org/ai-starter-pack", text)
        self.assertIn("scripts/skill-lint.py", text)
        self.assertIn('[[ "$PACK_REF" =~ ^[0-9a-f]{40}$ ]]', text)
        self.assertIn("--root \"$GITHUB_WORKSPACE\"", text)

    def test_warnings_do_not_fail_and_errors_do(self):
        text = (ROOT / ".github/workflows/skill-quality-reusable.yml").read_text(encoding="utf-8")
        self.assertIn('if [ "$lint_status" -eq 2 ]; then', text)
        self.assertIn('if [ "$lint_status" -eq 1 ]; then', text)
        self.assertIn('::warning::skill-lint reported non-blocking warnings', text)

    def test_pack_ci_runs_changed_file_quality_lint(self):
        text = (ROOT / ".github/workflows/plugin-eval-gate.yml").read_text(encoding="utf-8")
        self.assertIn("Skill and command quality lint", text)
        self.assertIn("./scripts/skill-lint.py --root \"$GITHUB_WORKSPACE\"", text)
        self.assertIn('if [ "$rc" -eq 2 ]; then', text)
        self.assertIn('if [ "$rc" -eq 1 ]; then', text)

    def test_reusable_matrix_mentions_workflow(self):
        text = (ROOT / ".github/workflows/REUSABLE-WORKFLOWS.md").read_text(encoding="utf-8")
        self.assertIn("**skill-quality-reusable**", text)
        self.assertIn("`pack_ref` (req)", text)


if __name__ == "__main__":
    unittest.main()
