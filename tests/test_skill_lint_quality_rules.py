#!/usr/bin/env python3
"""Coverage for the pack-owned skill and command quality rules."""

import importlib.util as _ilu
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SPEC = _ilu.spec_from_file_location("skill_lint", _SCRIPTS / "skill-lint.py")
skill_lint = _ilu.module_from_spec(_SPEC)
sys.modules["skill_lint"] = skill_lint
_SPEC.loader.exec_module(skill_lint)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _command(body: str, description: str = "Run an operational workflow safely.") -> str:
    return f"---\ndescription: {description}\n---\n{body}\n"


class TestDescriptionCap(unittest.TestCase):
    def test_skill_description_over_400_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(
                Path(tmp),
                "skills/example/SKILL.md",
                "---\nname: example\ndescription: " + "x" * 401 + "\n---\nBody.\n",
            )
            report = skill_lint.lint_skill(path)
        self.assertIn("description-too-long", {f.rule for f in report.findings})
        self.assertTrue(report.passed)

    def test_folded_description_over_400_warns(self):
        long_part = "x" * 210
        text = (
            "---\nname: example\ndescription: >-\n"
            f"  {long_part}\n  {long_part}\n"
            "---\nBody.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "skills/example/SKILL.md", text)
            report = skill_lint.lint_skill(path)
        self.assertIn("description-too-long", {f.rule for f in report.findings})

    def test_literal_multiline_description_is_parsed(self):
        text = (
            "---\nname: example\ndescription: |\n"
            "  Route operational workflow changes safely.\n"
            "  Use when deployment state is affected.\n"
            "---\nBody.\n"
        )
        fm, _body = skill_lint.parse_frontmatter(text)
        self.assertIsNotNone(fm)
        self.assertIn("deployment state", fm["description"])
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "skills/example/SKILL.md", text)
            report = skill_lint.lint_skill(path)
        self.assertNotIn("description-too-short", {f.rule for f in report.findings})
        self.assertNotIn("description-too-long", {f.rule for f in report.findings})

    def test_command_description_over_400_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "commands/run.md", _command("Body.", "x" * 401))
            report = skill_lint.lint_command(path)
        self.assertIn("description-too-long", {f.rule for f in report.findings})
        self.assertTrue(report.passed)


class TestCommandBodyLimit(unittest.TestCase):
    def test_command_over_500_body_lines_warns_but_does_not_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp), "commands/run.md", _command("\n".join(f"line {i}" for i in range(501))))
            report = skill_lint.lint_command(path)
        self.assertIn("command-body-too-long", {f.rule for f in report.findings})
        self.assertTrue(report.passed)
        self.assertTrue(any(f.severity == "warning" for f in report.findings))


class TestProcedureRules(unittest.TestCase):
    def test_numbered_steps_need_verification_command_and_error_table(self):
        body = """## Workflow

1. Run the migration.
2. Review the result.
"""
        findings = skill_lint.procedure_findings(body)
        rules = {f.rule for f in findings}
        self.assertIn("step-verification-missing", rules)
        self.assertIn("step-command-missing", rules)
        self.assertIn("error-recovery-table-missing", rules)

    def test_complete_numbered_procedure_passes_heuristics(self):
        body = """## Workflow

1. Run `python3 scripts/example.py --check` and verify the output says `ok`.
2. Run `pytest tests/test_example.py` and confirm the expected tests pass.

| Error | Recovery | Action |
|---|---|---|
| Migration fails | Stop | Inspect the error |
"""
        self.assertEqual(skill_lint.procedure_findings(body), [])

    def test_workflow_heading_without_numbered_steps_warns(self):
        rules = {f.rule for f in skill_lint.procedure_findings("## Workflow\n\nUse judgement.\n")}
        self.assertIn("numbered-steps-missing", rules)


class TestPackLayoutDiscovery(unittest.TestCase):
    def test_plugin_layout_is_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root, "skills/example/SKILL.md", "---\nname: example\ndescription: sufficiently long routing description\n---\nBody.\n")
            _write(root, "commands/run.md", _command("Body."))
            class Args:
                staged = False
                paths: ClassVar[list] = []
                frontmatter_tools_only = False
            old_root = skill_lint.REPO_ROOT
            skill_lint.REPO_ROOT = root
            try:
                targets = skill_lint.collect_targets(Args())
            finally:
                skill_lint.REPO_ROOT = old_root
        self.assertEqual({p.name for p in targets}, {"run.md", "SKILL.md"})


if __name__ == "__main__":
    unittest.main()
