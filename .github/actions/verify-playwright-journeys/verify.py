#!/usr/bin/env python3
"""Verify selected browser journeys from Playwright JSON reports."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
from failure_class import is_setup_location


def read_requirements(raw: str) -> list[dict[str, str]]:
    requirements = json.loads(raw)
    if not isinstance(requirements, list) or not requirements:
        raise ValueError("expected a nonempty JSON array of journey selectors")
    fields = {"project", "file", "title"}
    for requirement in requirements:
        if not isinstance(requirement, dict) or not requirement.keys() <= fields:
            raise ValueError("each selector accepts project, file, and title")
        if not isinstance(requirement.get("project"), str) or any(
            not isinstance(value, str) or (key != "project" and not value.strip())
            for key, value in requirement.items()
        ):
            raise ValueError("each selector needs a project and nonempty file or title values")
    return requirements


def iter_tests(suites):
    for suite in suites:
        for spec in suite.get("specs", []):
            for test in spec["tests"]:
                if not is_setup_location(project=test["projectName"], file=spec["file"]):
                    yield spec, test
        yield from iter_tests(suite.get("suites", []))


def read_tests(paths):
    for path in paths:
        with Path(path).open(encoding="utf-8") as report:
            data = json.load(report)
        if not isinstance(data.get("suites"), list) or not isinstance(data.get("stats"), dict):
            raise ValueError("invalid Playwright report")
        yield from iter_tests(data["suites"])


def status_for(selector, tests):
    matches = [
        test
        for spec, test in tests
        if test["projectName"] == selector["project"]
        and ("file" not in selector or spec["file"] == selector["file"])
        and ("title" not in selector or spec["title"] == selector["title"])
    ]
    if not matches:
        return "missing"
    if selector.get("title") and len(matches) != 1:
        return "ambiguous"

    retried = False
    for test in matches:
        results = test["results"]
        if (
            test["expectedStatus"] != "passed"
            or test["status"] not in {"expected", "flaky"}
            or not results
            or results[-1]["status"] != "passed"
        ):
            continue
        if test["status"] == "expected" and len(results) == 1:
            return "passed"
        retried = True
    return "passed on retry" if retried else "did not pass"


def verify(raw_requirements, paths):
    selectors = read_requirements(raw_requirements)
    try:
        if not paths:
            raise ValueError("missing report")
        tests = list(read_tests(paths))
        return [(selector, status_for(selector, tests)) for selector in selectors]
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
        return [(selector, "report unavailable") for selector in selectors]


def display(selector):
    # A selector may be supplied by a pull request. Keep it on one summary row.
    name = " / ".join(
        selector[field] or "(default project)"
        for field in ("project", "file", "title")
        if field in selector
    )
    return "".join(
        char if char.isalnum() or char in " /-._()" else " " for char in name
    )[:220]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("advisory", "required"), required=True)
    parser.add_argument("--journeys", required=True, help="JSON array of selectors")
    parser.add_argument("--report", action="append", default=[])
    args = parser.parse_args()

    try:
        results = verify(args.journeys, args.report)
    except ValueError:
        results = []
    passed = sum(status in {"passed", "passed on retry"} for _, status in results)
    retried = sum(status == "passed on retry" for _, status in results)
    verified = bool(results) and passed == len(results)
    lines = [
        f"Playwright journeys: {passed}/{len(results)} verified ({retried} passed on retry)."
        if results else "Playwright journeys: invalid or empty journey selectors."
    ]
    lines.extend(f"- {display(selector)} — {status}" for selector, status in results)
    print("\n".join(lines))

    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write("\n## Playwright journey evidence\n\n" + "\n".join(lines) + "\n")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"verified={str(verified).lower()}\n")
    if not verified:
        level = "error" if args.mode == "required" else "warning"
        print(f"::{level}::Selected Playwright journeys could not be verified.")
    return int(args.mode == "required" and not verified)


if __name__ == "__main__":
    raise SystemExit(main())
