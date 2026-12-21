#!/usr/bin/env python3
"""Run the owner's opt-in PR-body validators against a drafted PR body.

Owners list validators under ``pr_body_validators`` in config/agent-checks.json:

    "pr_body_validators": [
      {"id": "routing-trailer",
       "command": ["python3", "scripts/lint-agent-routing.py", "--check-pr-body", "{body}"]}
    ]

``{body}`` must appear exactly once and is replaced by the absolute path of the
drafted body (default ``.ai/pr-body.md``). With no validators, or no drafted
body, the run passes and says it was skipped; ``--require-body`` makes a missing
body fail. Commands run without a shell from the repository root. The result is
advisory local feedback before opening or editing a PR; CI remains the gate.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

PLACEHOLDER = "{body}"
TIMEOUT_SECONDS = 120


def validators(config: dict) -> list[dict]:
    entries = config.get("pr_body_validators", [])
    if not isinstance(entries, list):
        raise TypeError("pr_body_validators must be an array")
    seen = set()
    for entry in entries:
        _validate_entry(entry, seen)
    return entries


def _valid_argv(command) -> bool:
    return isinstance(command, list) and bool(command) and all(isinstance(s, str) and s for s in command)


def _validate_entry(entry, seen: set) -> None:
    if not isinstance(entry, dict):
        raise TypeError("pr_body_validators entries must be objects")
    identifier = entry.get("id")
    if not isinstance(identifier, str) or not identifier or identifier in seen:
        raise ValueError("pr_body_validators ids must be nonempty and unique")
    seen.add(identifier)
    if not _valid_argv(entry.get("command")):
        raise ValueError(f"{identifier}: command must be a nonempty argv array")
    if sum(part.count(PLACEHOLDER) for part in entry["command"]) != 1:
        raise ValueError(f"{identifier}: command must contain {PLACEHOLDER} exactly once")


def run_one(root: Path, entry: dict, body: Path) -> tuple[str, int, str]:
    argv = [part.replace(PLACEHOLDER, str(body)) for part in entry["command"]]
    try:
        done = subprocess.run(argv, cwd=root, capture_output=True, text=True,
                              timeout=TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return entry["id"], 1, f"{type(exc).__name__}: {exc}"
    return entry["id"], done.returncode, (done.stdout + done.stderr).strip()


def run_all(root: Path, entries: list[dict], body: Path) -> int:
    failed = 0
    for identifier, code, output in (run_one(root, entry, body) for entry in entries):
        print(f"PR-BODY-CHECK {identifier}: {'PASS' if code == 0 else f'FAIL ({code})'}")
        if code and output:
            print(output[-2000:])
        failed += bool(code)
    print("PR-BODY-CHECK-PASSED" if not failed else f"PR-BODY-CHECK-FAILED: {failed} validator(s)")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--body", type=Path, default=Path(".ai/pr-body.md"))
    parser.add_argument("--require-body", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    entries = validators(json.loads((root / "config/agent-checks.json").read_text(encoding="utf-8")))
    if not entries:
        print("PR-BODY-CHECK-SKIPPED: no pr_body_validators configured")
        return 0
    body = args.body if args.body.is_absolute() else root / args.body
    if not body.is_file():
        print(f"PR-BODY-CHECK-{'FAILED' if args.require_body else 'SKIPPED'}: no drafted body at {body}")
        return int(args.require_body)
    return run_all(root, entries, body)


if __name__ == "__main__":
    sys.exit(main())
