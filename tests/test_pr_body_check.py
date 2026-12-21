"""Opt-in PR-body validators run locally against a drafted body."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pr_body_check", ROOT / "scripts/pr-body-check.py")
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)

TRAILER = (
    "import sys\n"
    "text = open(sys.argv[1]).read()\n"
    "sys.exit(0 if 'X-Originating-Agent:' in text else 3)\n"
)


class PrBodyCheckTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        (self.root / "config").mkdir()
        (self.root / ".ai").mkdir()
        (self.root / "trailer.py").write_text(TRAILER)

    def tearDown(self):
        self.dir.cleanup()

    def configure(self, validators):
        config = {"schema_version": 1, "base": "main", "checks": []}
        if validators is not None:
            config["pr_body_validators"] = validators
        (self.root / "config/agent-checks.json").write_text(json.dumps(config))

    def run_check(self, *extra):
        return check.main(["--root", str(self.root), *extra])

    def trailer_validator(self):
        return [{"id": "trailer", "command": [sys.executable, "trailer.py", "{body}"]}]

    def test_no_validators_is_skipped(self):
        self.configure(None)
        self.assertEqual(self.run_check(), 0)

    def test_missing_body_is_skipped_unless_required(self):
        self.configure(self.trailer_validator())
        self.assertEqual(self.run_check(), 0)
        self.assertEqual(self.run_check("--require-body"), 1)

    def test_passing_and_failing_bodies(self):
        self.configure(self.trailer_validator())
        body = self.root / ".ai/pr-body.md"
        body.write_text("Summary\n\nX-Originating-Agent: claude-web\n")
        self.assertEqual(self.run_check(), 0)
        body.write_text("Summary only\n")
        self.assertEqual(self.run_check(), 1)

    def test_placeholder_must_appear_exactly_once(self):
        for command in (["python3", "x.py"], ["python3", "{body}", "{body}"]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                check.validators({"pr_body_validators": [{"id": "a", "command": command}]})

    def test_ids_must_be_unique_and_commands_argv(self):
        dup = [{"id": "a", "command": ["x", "{body}"]}, {"id": "a", "command": ["y", "{body}"]}]
        with self.assertRaises(ValueError):
            check.validators({"pr_body_validators": dup})
        with self.assertRaises(ValueError):
            check.validators({"pr_body_validators": [{"id": "a", "command": "x {body}"}]})
        with self.assertRaises(TypeError):
            check.validators({"pr_body_validators": {"id": "a"}})

    def test_missing_executable_fails_closed(self):
        self.configure([{"id": "gone", "command": ["/nonexistent/validator", "{body}"]}])
        (self.root / ".ai/pr-body.md").write_text("body")
        self.assertEqual(self.run_check(), 1)

    def test_agent_check_contract_accepts_the_optional_key(self):
        spec = importlib.util.spec_from_file_location("agent_check", ROOT / "scripts/agent-check.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        config = {"schema_version": 1, "base": "main", "checks": [],
                  "pr_body_validators": self.trailer_validator()}
        runner.validate_config_contract(config, self.root)


if __name__ == "__main__":
    unittest.main()
