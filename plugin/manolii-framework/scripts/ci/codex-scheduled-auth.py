#!/usr/bin/env python3
"""Prepare a disposable access-only login for an admitted scheduled workflow."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from codex_automation_hosted import (
    SCHEDULED_WORKLOAD_SECONDS,
    ProfileError,
    prepare_scheduled_login,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workload", choices=SCHEDULED_WORKLOAD_SECONDS)
    parser.add_argument("policy", type=Path)
    parser.add_argument("home", type=Path)
    args = parser.parse_args()

    token = os.environ.pop("CODEX_AUTOMATION_DOPPLER_TOKEN", "")
    try:
        policy = json.loads(args.policy.read_text(encoding="utf-8"))
        if not isinstance(policy, dict):
            raise ProfileError("profile_scheduled_policy_invalid")
        prepare_scheduled_login(policy, args.home, token, args.workload)
    except ProfileError as exc:
        print(f"Scheduled Codex admission held ({exc})", file=sys.stderr)
        return 3 if str(exc) == "profile_capacity_exhausted" else 2
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Scheduled Codex admission could not be verified", file=sys.stderr)
        return 2

    print("Scheduled Codex access and included allowance verified; no model request made.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
