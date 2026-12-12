#!/usr/bin/env python3
"""Regression coverage for the shortened triage-and-prd routing description."""

import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / ".claude/skills/triage-and-prd/SKILL.md"

GENERATED_COPIES = (
    "plugin/manolii-framework/skills/triage-and-prd/SKILL.md",
    "registry/platform/framework/skills/triage-and-prd/SKILL.md",
)


def _is_source_checkout(root: Path) -> bool:
    return (root / "scripts/build-plugin.py").is_file() and (
        root / "scripts/build-registry.py"
    ).is_file()


def _assert_generated_copies_match(root: Path) -> None:
    if not _is_source_checkout(root):
        return
    source = (root / ".claude/skills/triage-and-prd/SKILL.md").read_text(encoding="utf-8")
    for rel in GENERATED_COPIES:
        generated = root / rel
        if not generated.is_file():
            raise AssertionError(f"generated copy missing in source checkout: {rel}")
        if generated.read_text(encoding="utf-8") != source:
            raise AssertionError(f"generated copy drifted from source: {rel}")


def _description(text: str) -> str:
    match = re.search(r'^description:\s*"(.*)"\s*$', text, re.MULTILINE)
    if not match:
        raise AssertionError("description frontmatter missing")
    return match.group(1)


class TestTriagePrdDescription(unittest.TestCase):
    def test_description_is_within_routing_cap(self):
        desc = _description(SOURCE.read_text(encoding="utf-8"))
        self.assertLessEqual(len(desc), 400)

    def test_triggering_tokens_survive_shortening(self):
        desc = _description(SOURCE.read_text(encoding="utf-8")).lower()
        for token in (
            "non-engineer product owner",
            "load-bearing",
            "data-model/schema",
            "sign-in/session/access",
            "payment/subscription",
            "deployable service",
            "prd",
            "stay silent",
            "ordinary product work",
        ):
            self.assertIn(token, desc)

    def test_generated_copies_match_after_build(self):
        # This is a source consistency contract, not a substitute for running
        # build-plugin/build-registry in the change that edits the skill.
        # Generated artifacts are intentionally excluded from consumer renders,
        # so this check is active only in the pack source checkout.
        _assert_generated_copies_match(ROOT)

    def test_source_checkout_requires_generated_copies(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "scripts").mkdir()
            (root / "scripts/build-plugin.py").write_text("", encoding="utf-8")
            (root / "scripts/build-registry.py").write_text("", encoding="utf-8")
            skill = root / ".claude/skills/triage-and-prd/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("description: \"x\"\n", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "generated copy missing"):
                _assert_generated_copies_match(root)


if __name__ == "__main__":
    unittest.main()
