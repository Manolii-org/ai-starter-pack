#!/usr/bin/env python3
"""Regression coverage for the shortened triage-and-prd routing description."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / ".claude/skills/triage-and-prd/SKILL.md"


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
        source = SOURCE.read_text(encoding="utf-8")
        for rel in (
            "plugin/manolii-framework/skills/triage-and-prd/SKILL.md",
            "registry/platform/framework/skills/triage-and-prd/SKILL.md",
        ):
            generated = ROOT / rel
            if generated.is_file():
                self.assertEqual(generated.read_text(encoding="utf-8"), source, rel)


if __name__ == "__main__":
    unittest.main()
