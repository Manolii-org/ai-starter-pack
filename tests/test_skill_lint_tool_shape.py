#!/usr/bin/env python3
"""Tests for skill-lint tool-list frontmatter shape validation (P4).

Closes the bug class where `disallowed-tools: Edit, Write` shipped as a
comma-separated scalar string (PR #1677, hand-fixed in #1692) with no linter
to catch it.
"""
import importlib.util as _ilu
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_SPEC = _ilu.spec_from_file_location("skill_lint", _SCRIPTS / "skill-lint.py")
skill_lint = _ilu.module_from_spec(_SPEC)
# Register before exec so dataclass field(default_factory=...) can resolve __module__.
sys.modules["skill_lint"] = skill_lint
_SPEC.loader.exec_module(skill_lint)


def _fm(tool_block: str) -> str:
    return (
        "---\n"
        "name: x\n"
        "description: A sufficiently long description for routing purposes here.\n"
        f"{tool_block}\n"
        "---\n"
        "Body text.\n"
    )


class TestValidateToolKeyShapes(unittest.TestCase):
    def _rules(self, text):
        return [(f.severity, f.rule) for f in skill_lint.validate_tool_key_shapes(text)]

    def test_comma_string_is_error(self):
        self.assertIn(
            ("error", "tool-list-comma-string"),
            self._rules(_fm("disallowed-tools: Edit, Write, NotebookEdit")),
        )

    def test_block_list_ok(self):
        self.assertEqual(
            skill_lint.validate_tool_key_shapes(_fm("disallowed-tools:\n  - Edit\n  - Write")),
            [],
        )

    def test_flow_list_ok(self):
        self.assertEqual(skill_lint.validate_tool_key_shapes(_fm("tools: [Read, Grep]")), [])

    def test_inline_scalar_is_warning(self):
        self.assertIn(("warning", "tool-list-inline-scalar"), self._rules(_fm("tools: Read")))

    def test_empty_no_items_is_warning(self):
        text = (
            "---\nname: x\ndescription: " + "d" * 40 + "\n"
            "allowed-tools:\nmodel: haiku\n---\nBody.\n"
        )
        self.assertIn(("warning", "tool-list-empty"), self._rules(text))

    def test_nested_key_not_misread(self):
        # An indented mapping key named like a tool key must not be flagged.
        self.assertEqual(
            skill_lint.validate_tool_key_shapes(_fm("metadata:\n  tools: Read, Write")),
            [],
        )

    def test_no_frontmatter_returns_empty(self):
        self.assertEqual(skill_lint.validate_tool_key_shapes("no frontmatter here"), [])


class TestLintIntegration(unittest.TestCase):
    def test_skill_with_comma_string_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "myskill"
            d.mkdir()
            p = d / "SKILL.md"
            p.write_text(_fm("disallowed-tools: Edit, Write"), encoding="utf-8")
            rep = skill_lint.lint_skill(p)
        self.assertFalse(rep.passed)
        self.assertTrue(any(f.rule == "tool-list-comma-string" for f in rep.findings))

    def test_command_frontmatter_tools_only_flags_comma(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cmd.md"
            p.write_text(_fm("disallowed-tools: Edit, Write"), encoding="utf-8")
            rep = skill_lint.lint_frontmatter_tools(p)
        self.assertFalse(rep.passed)
        self.assertTrue(any(f.rule == "tool-list-comma-string" for f in rep.findings))

    def test_command_block_list_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cmd.md"
            p.write_text(_fm("disallowed-tools:\n  - Edit\n  - Write"), encoding="utf-8")
            rep = skill_lint.lint_frontmatter_tools(p)
        self.assertTrue(rep.passed)


class TestValidatorReviewHardening(unittest.TestCase):
    """PR #1706 review fixes — comment stripping, quoted flow scalars, bundled items."""

    def _rules(self, text):
        return [(f.severity, f.rule) for f in skill_lint.validate_tool_key_shapes(text)]

    def test_trailing_comment_not_flagged(self):
        self.assertEqual(
            skill_lint.validate_tool_key_shapes(_fm("tools: [Read, Grep] # core tools")), []
        )

    def test_quoted_flow_list_is_error(self):
        # A quoted "[A, B]" is a scalar string, not a real YAML list → reject.
        self.assertIn(
            ("error", "tool-list-comma-string"),
            self._rules(_fm('allowed-tools: "[Read, Grep]"')),
        )

    def test_comma_bundled_block_item_is_error(self):
        self.assertIn(
            ("error", "tool-list-comma-item"),
            self._rules(_fm("disallowed-tools:\n  - Edit, Write")),
        )

    def test_comment_before_block_items_ok(self):
        text = _fm("disallowed-tools:\n  # the destructive ones\n  - Edit\n  - Write")
        self.assertEqual(skill_lint.validate_tool_key_shapes(text), [])


if __name__ == "__main__":
    unittest.main()
