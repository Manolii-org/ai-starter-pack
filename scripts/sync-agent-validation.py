#!/usr/bin/env python3
"""Render one CI-economy policy onto native agent instruction surfaces.

Only the named block is managed; local ownership, release rules and settings
are preserved. Run --check in an existing CI job, never a new solo micro-job.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

BEGIN = "<!-- agent-validation:begin -->"
END = "<!-- agent-validation:end -->"
STATE_DIRECTORY = ".ai/agent-checks/"


def owner_ignores_state(root: Path) -> bool:
    """Use the winning repository rule, without local or global excludes."""
    if not (root / ".git").exists():
        return False
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
    directory = STATE_DIRECTORY.encode()
    result = subprocess.run(
        ["git", "-c", f"core.excludesFile={os.devnull}", "check-ignore", "-v", "-z", "--no-index", "--stdin"],
        cwd=root, env=env, input=directory + b"\0", capture_output=True, timeout=15,
    )
    if result.returncode == 1:
        return False
    fields = result.stdout.split(b"\0")
    if result.returncode != 0 or len(fields) != 5 or fields[3] != directory:
        raise ValueError("could not determine the repository ignore rule for local validation state")
    return fields[0] in {b".gitignore", b".ai/.gitignore"} and not fields[2].startswith(b"!")


def outputs(root: Path, policy: str | None = None) -> dict[Path, str]:
    policy = (policy if policy is not None else (root / "docs/agent-validation.md").read_text(encoding="utf-8")).strip()
    block = f"{BEGIN}\n\n{policy}\n\n{END}"
    root_claude = root / "CLAUDE.md"
    claude = Path("CLAUDE.md") if root_claude.is_file() and not root_claude.is_symlink() else Path(".claude/CLAUDE.md")
    claude_paths = [claude]
    for rel in (Path("CLAUDE.md"), Path(".claude/CLAUDE.md")):
        path = root / rel
        if rel == claude or (not path.exists() and not path.is_symlink()):
            continue
        if path.resolve() != path or path.is_symlink():
            # An alias of the regular primary receives the same update without
            # any write through the link. Every other linked surface is refused.
            primary = root / claude
            if (path.is_symlink() and path.parent.resolve() == path.parent
                    and primary.is_file() and not primary.is_symlink()
                    and primary.resolve() == primary and path.resolve() == primary):
                continue
            raise ValueError(f"linked instruction surface: {rel}")
        previous = path.read_text(encoding="utf-8")
        if BEGIN in previous or END in previous:
            claude_paths.append(rel)
    paths = [Path("AGENTS.md"), *claude_paths, Path(".cursor/rules/agent-validation.mdc")]
    result = {}
    for rel in paths:
        path = root / rel
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"linked instruction surface: {rel}")
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        if old.count(BEGIN) != old.count(END) or old.count(BEGIN) > 1:
            raise ValueError(f"incomplete/duplicate managed block: {rel}")
        if BEGIN in old:
            start, stop = old.index(BEGIN), old.index(END) + len(END)
            if stop < start:
                raise ValueError(f"reversed managed block: {rel}")
            new = old[:start] + block + old[stop:]
        else:
            # Put required guidance first, before large local instructions can
            # consume a host's instruction budget. Preserve YAML frontmatter.
            if rel.suffix == ".mdc" and not old:
                old = "---\ndescription: Shared local validation and economical CI\nalwaysApply: true\n---\n"
            if old.startswith("---\n"):
                boundary = old.find("\n---\n", 3)
                if boundary < 0:
                    raise ValueError(f"unterminated frontmatter: {rel}")
                boundary += 5
                new = old[:boundary] + "\n" + block + "\n\n" + old[boundary:]
            else:
                new = block + "\n\n" + old
        result[path] = new.rstrip() + "\n"
    ignore, nested_ignore = root / ".gitignore", root / ".ai/.gitignore"
    for path in (ignore, nested_ignore):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"linked {path.relative_to(root)}")
    if not owner_ignores_state(root):
        # The deepest existing file wins when the owner has conflicting rules.
        if nested_ignore.is_file():
            ignore = nested_ignore
        rule = STATE_DIRECTORY if ignore.parent == root else "/agent-checks/"
        previous = ignore.read_bytes().decode("utf-8") if ignore.is_file() else ""
        last_rule = previous.removesuffix("\n").rsplit("\n", 1)[-1].removesuffix("\r")
        if last_rule != rule:
            ending = "" if not previous or previous.endswith("\n") else "\n"
            result[ignore] = previous + ending + "\n# Local agent validation receipts and dependency state\n" + rule + "\n"
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    root = args.repo_root.resolve()
    try:
        planned = outputs(root)  # validate the entire batch before writes
        def current_text(path: Path) -> str:
            if path.name == ".gitignore":
                return path.read_bytes().decode("utf-8")
            return path.read_text(encoding="utf-8")
        stale = [p for p, data in planned.items()
                 if not p.is_file() or current_text(p) != data]
        for path in stale:
            print(f"{'STALE' if args.check else 'UPDATE'} {path.relative_to(root)}")
        if args.check or args.dry_run:
            return int(args.check and bool(stale))
        for path in stale:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(planned[path].encode("utf-8"))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"AGENT-VALIDATION-BLOCKED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
