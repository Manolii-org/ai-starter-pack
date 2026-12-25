#!/usr/bin/env python3
"""Preview a Copier pack upgrade in a disposable copy of the current repository."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

MAX_DIFF_BYTES = 1_000_000


def run(args, cwd=None, check=True):
    return subprocess.run(args, cwd=cwd, check=check, capture_output=True, text=True, timeout=30)


def output(args, cwd=None):
    return run(args, cwd).stdout.strip()


def git(root, *args):
    return output(["git", "-C", str(root), *args])


def ensure_clean_project(path):
    root = Path(git(path, "rev-parse", "--show-toplevel")).resolve()
    if root != path.resolve():
        raise ValueError("run from the repository root")
    if not (root / ".copier-answers.yml").is_file():
        raise ValueError(".copier-answers.yml is missing")
    if git(root, "status", "--porcelain"):
        raise ValueError("commit or stash all changes before previewing an upgrade")
    return root


def export_head(root, destination):
    subprocess.run(
        ["git", "-C", str(root), "--work-tree", str(destination), "checkout-index", "-f", "-a"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    run(["git", "init", "-q", "-b", "main"], cwd=destination)
    run(["git", "add", "-A"], cwd=destination)
    run([
        "git", "-c", "user.name=Pack Upgrade Preview", "-c", "user.email=pack-upgrade-preview@example.invalid",
        "commit", "-qm", "preview base",
    ], cwd=destination)


def copier_update(destination, target, timeout):
    command = ["copier", "update", "--defaults"]
    if target:
        command.extend(["--vcs-ref", target])
    try:
        return subprocess.run(command, cwd=destination, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ValueError("copier is not installed; install Copier 9.x first") from None


def answer_scalar(root, key):
    for line in (root / ".copier-answers.yml").read_text().splitlines():
        if line.startswith(f"{key}:"):
            value = line.split(":", 1)[1].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                return value[1:-1]
            return value
    return None


def numstat_rows(destination):
    text = git(destination, "diff", "--numstat")
    rows = []
    for line in text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            rows.append({"added": parts[0], "deleted": parts[1], "path": parts[2]})
    return rows


def bounded_diff(destination, include_diff):
    if not include_diff:
        return "", False
    proc = subprocess.run(
        ["git", "-C", str(destination), "diff", "--binary"],
        check=True, capture_output=True, timeout=30,
    )
    payload = proc.stdout
    truncated = len(payload) > MAX_DIFF_BYTES
    return payload[:MAX_DIFF_BYTES].decode("utf-8", errors="replace"), truncated


def mark_untracked_intent(destination):
    proc = subprocess.run(
        ["git", "-C", str(destination), "ls-files", "--others", "--exclude-standard", "-z"],
        check=True, capture_output=True, timeout=30,
    )
    paths = [path for path in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if path]
    for start in range(0, len(paths), 200):
        run(["git", "-C", str(destination), "add", "--intent-to-add", "--", *paths[start:start + 200]])


def preview(root, target, include_diff, timeout):
    with tempfile.TemporaryDirectory(prefix="pack-upgrade-preview-") as temporary:
        replica = Path(temporary) / root.name
        replica.mkdir()
        export_head(root, replica)
        result = copier_update(replica, target, timeout)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise ValueError("copier update preview failed" + (f": {detail[-1]}" if detail else ""))
        mark_untracked_intent(replica)
        rows = numstat_rows(replica)
        diff, truncated = bounded_diff(replica, include_diff)
        return {
            "current_commit": git(root, "rev-parse", "HEAD"),
            "current_pin": answer_scalar(root, "_commit"),
            "target": target or "copier update default",
            "changed": bool(rows),
            "changed_files": len(rows),
            "files": rows,
            "diff": diff,
            "diff_truncated": truncated,
        }


def text_report(result, include_diff):
    lines = [
        "Pack upgrade preview",
        f"current_commit: {result['current_commit']}",
        f"current_pin: {result['current_pin']}",
        f"target: {result['target']}",
        f"changed: {str(result['changed']).lower()}",
        f"changed_files: {result['changed_files']}",
    ]
    for row in result["files"]:
        lines.append(f"{row['added']}\t{row['deleted']}\t{row['path']}")
    if include_diff and result["diff"]:
        lines.extend(["", result["diff"]])
        if result["diff_truncated"]:
            lines.append("[diff truncated at 1 MiB]")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="template tag, commit or branch to preview; default is the template's update head")
    parser.add_argument("--check", action="store_true", help="exit 1 when the preview would change files")
    parser.add_argument("--diff", action="store_true", help="include the bounded patch in the report")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON")
    parser.add_argument("--timeout", type=int, default=300, help="copier timeout in seconds")
    args = parser.parse_args()
    try:
        root = ensure_clean_project(Path.cwd())
        result = preview(root, args.target, args.diff, args.timeout)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"pack upgrade preview failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(text_report(result, args.diff), end="")
    return 1 if args.check and result["changed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
