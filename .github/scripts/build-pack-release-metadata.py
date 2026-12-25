#!/usr/bin/env python3
"""Build immutable release metadata and operator-facing notes for a Pack tag."""

import argparse
import datetime as dt
import gzip
import hashlib
import json
import re
import subprocess
from pathlib import Path

TAG_RE = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_COMMITS = 100
MAX_SUBJECT = 200


def parse_tag(value: str) -> tuple[int, int, int]:
    match = TAG_RE.fullmatch(value)
    if not match:
        raise ValueError("tag must be a stable vX.Y.Z Pack release")
    return tuple(int(part) for part in match.groups())


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return result.stdout.strip()


def tag_sort_key(tag: str) -> tuple[int, int, int]:
    return parse_tag(tag)


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    # `git merge-base --is-ancestor` exits 0 when true, 1 when false. Use it
    # directly so we can distinguish "not an ancestor" from a git failure.
    result = subprocess.run(
        [
            "git", "-C", str(repo), "merge-base", "--is-ancestor",
            ancestor, descendant,
        ],
        capture_output=True, text=True, timeout=20,
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    raise subprocess.SubprocessError(
        f"git merge-base --is-ancestor failed: {result.stderr.strip()}"
    )


def previous_stable_tag(repo: Path, tag: str, source_sha: str | None = None) -> str | None:
    target = parse_tag(tag)
    tags = []
    for candidate in git(repo, "tag", "--list", "v*").splitlines():
        try:
            key = tag_sort_key(candidate)
        except ValueError:
            continue
        if key < target:
            tags.append((key, candidate))
    for _key, name in sorted(tags, reverse=True):
        if source_sha is None:
            return name
        try:
            candidate_commit = commit_for_tag(repo, name)
        except (ValueError, subprocess.SubprocessError):
            continue
        if is_ancestor(repo, candidate_commit, source_sha):
            return name
    return None


def commit_for_tag(repo: Path, tag: str) -> str:
    value = git(repo, "rev-parse", f"{tag}^{{commit}}")
    if not SHA_RE.fullmatch(value):
        raise ValueError(f"{tag} does not resolve to one full commit SHA")
    return value


def change_subjects(repo: Path, previous_commit: str | None, source_sha: str) -> tuple[list[str], bool]:
    if previous_commit is None:
        return [], False
    revision = f"{previous_commit}..{source_sha}"
    output = git(repo, "log", "--format=%s", f"--max-count={MAX_COMMITS + 1}", revision)
    rows = [row[:MAX_SUBJECT] for row in output.splitlines() if row.strip()]
    truncated = len(rows) > MAX_COMMITS
    return rows[:MAX_COMMITS], truncated


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_gzip_contents(path: Path) -> str:
    digest = hashlib.sha256()
    with gzip.open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolver_schema_minors(resolver: str) -> list[str]:
    match = re.search(r"^MANIFEST_SCHEMA_MINORS\s*=\s*\(([^)]*)\)", resolver, re.MULTILINE)
    if not match:
        return []
    return re.findall(r"['\"](1\.(?:0|[1-9][0-9]*))['\"]", match.group(1))


def schema_file_minors(schema: dict) -> list[str]:
    versioned = schema.get("properties", {}).get("schema_version")
    if versioned is None:
        return ["1.0"]
    if not isinstance(versioned.get("enum"), list):
        return []
    return [value for value in versioned["enum"] if isinstance(value, str)]


def validate_schema_minors(minors: list[str]) -> list[str]:
    if not minors or len(set(minors)) != len(minors):
        raise ValueError("source manifest schema support cannot be established")
    if any(not re.fullmatch(r"1\.(?:0|[1-9][0-9]*)", value) for value in minors):
        raise ValueError("source manifest schema support is outside major version 1")
    return sorted(minors, key=lambda value: int(value.split(".", 1)[1]))


def manifest_schema_minors(repo: Path, source_sha: str) -> list[str]:
    """Read the source's static manifest-reader support without executing it."""
    try:
        resolver = git(repo, "show", f"{source_sha}:scripts/ai-resolve.py")
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("source does not contain scripts/ai-resolve.py") from exc
    minors = resolver_schema_minors(resolver)
    if not minors:
        try:
            schema = json.loads(git(repo, "show", f"{source_sha}:schemas/ai-manifest.schema.json"))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            raise ValueError("source manifest schema support cannot be established") from exc
        minors = schema_file_minors(schema)
    return validate_schema_minors(minors)


def manifest_minor_text(minors: list[str]) -> str:
    numbers = [int(value.split(".", 1)[1]) for value in minors]
    contiguous = numbers == list(range(numbers[0], numbers[-1] + 1))
    if len(minors) == 1:
        return minors[0]
    if contiguous:
        return f"{minors[0]} through {minors[-1]}"
    return ", ".join(minors)


def compatibility_for(tag: str, minors: list[str]) -> dict:
    major, _, _ = parse_tag(tag)
    return {
        "supported_reader_range": f">={major}.0.0 <{major + 1}.0.0",
        "minimum_compatible_consumer": {
            "pack_release": f"v{major}.0.0",
            "manifest_reader": f"ai-manifest major 1; schema {manifest_minor_text(minors)}",
        },
        "manifest_schema": {
            "major": 1,
            "supported_minors": minors,
            "unknown_minor": "fail_closed",
        },
    }


def optional_hex_digest(value: str | None, label: str) -> str | None:
    if value and not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"{label} must be lowercase hex")
    return value or None


def generated_timestamp(value: str | None) -> str:
    if value:
        if not value.endswith("Z"):
            raise ValueError("generated-at must be UTC ISO time ending in Z")
        dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def select_previous_pin(repo: Path, tag: str, source: str, override: str | None) -> tuple[str | None, str | None]:
    if override:
        if parse_tag(override) >= parse_tag(tag):
            raise ValueError("explicit previous tag must be a lower stable Pack release")
        commit = commit_for_tag(repo, override)
        if not is_ancestor(repo, commit, source):
            raise ValueError("explicit previous tag is not an ancestor of the release source")
        return override, commit
    previous_tag = previous_stable_tag(repo, tag, source)
    return previous_tag, commit_for_tag(repo, previous_tag) if previous_tag else None


def resolve_inputs(args: argparse.Namespace) -> dict:
    repo = args.repo_checkout.resolve()
    parse_tag(args.tag)
    archive = args.archive.resolve()
    if not SHA_RE.fullmatch(args.source_sha):
        raise ValueError("source SHA must be one full lowercase commit SHA")
    if not archive.is_file():
        raise ValueError("source archive is missing")
    source = git(repo, "rev-parse", f"{args.source_sha}^{{commit}}")
    if source != args.source_sha:
        raise ValueError("source SHA is not a commit in this checkout")
    archive_contents_sha256 = optional_hex_digest(args.archive_contents_sha256, "archive contents SHA256")
    if archive_contents_sha256 and sha256_gzip_contents(archive) != archive_contents_sha256:
        raise ValueError("archive contents do not match the qualified source digest")
    previous_tag, previous_commit = select_previous_pin(repo, args.tag, source, args.previous_tag)
    return {
        "repo": repo,
        "archive": archive,
        "source": source,
        "archive_contents_sha256": archive_contents_sha256,
        "previous_tag": previous_tag,
        "previous_commit": previous_commit,
        "manifest_schema_minors": manifest_schema_minors(repo, source),
        "generated_at": generated_timestamp(args.generated_at),
    }


def build(args: argparse.Namespace) -> tuple[dict, str]:
    resolved = resolve_inputs(args)
    subjects, truncated = change_subjects(resolved["repo"], resolved["previous_commit"], resolved["source"])
    package_sha = sha256_file(resolved["archive"])
    previous_tag = resolved["previous_tag"]
    previous_commit = resolved["previous_commit"]
    metadata = {
        "schema_version": 1,
        "release": {
            "kind": "ai-starter-pack",
            "tag": args.tag,
            "version": args.tag.removeprefix("v"),
            "repository": args.repository,
            "generated_at": resolved["generated_at"],
            "previous_pin": (
                {"tag": previous_tag, "immutable_source_revision": previous_commit}
                if previous_tag and previous_commit else None
            ),
        },
        "compatibility": compatibility_for(args.tag, resolved["manifest_schema_minors"]),
        "source": {
            "immutable_revision": resolved["source"],
            "verification": "the workflow archive is built from this exact commit; its uncompressed digest is compared when qualified-release evidence is available",
        },
        "package": {
            "archive_name": resolved["archive"].name,
            "archive_sha256": package_sha,
            "archive_contents_sha256": resolved["archive_contents_sha256"],
        },
        "upgrade": {
            "command": f'copier update --vcs-ref="{resolved["source"]}" --defaults',
            "resolver": (
                "from the consumer repository, run `python3 scripts/ai-resolve.py "
                f"--registry <pack-checkout> --check` with `<pack-checkout>` checked out at `{resolved['source']}`"
            ),
            "rollback": "git revert the upgrade commit, or restore the previous workflow caller SHA and version comment; do not use a Copier downgrade",
        },
        "changes": {
            "summary": subjects,
            "commit_count_reported": len(subjects),
            "truncated": truncated,
            "comparison_basis": "tag-to-tag ancestor comparison; previous_pin is not evidence that the prior tag was published as a GitHub Release",
        },
    }
    notes = render_notes(metadata)
    return metadata, notes


def render_notes(metadata: dict) -> str:
    release = metadata["release"]
    compatibility = metadata["compatibility"]
    package = metadata["package"]
    upgrade = metadata["upgrade"]
    previous = release["previous_pin"]
    lines = [
        f"# AI Starter Pack {release['tag']}",
        "",
        "## Release identity",
        "",
        f"- Immutable source revision: `{metadata['source']['immutable_revision']}`",
        f"- Package: `{package['archive_name']}`",
        f"- Package SHA256: `{package['archive_sha256']}`",
        f"- Previous pin: `{previous['tag']}` at `{previous['immutable_source_revision']}`" if previous else "- Previous pin: none",
        "- Comparison basis: tag-to-tag ancestor comparison; the previous pin is not evidence that the prior tag was published as a GitHub Release.",
        "",
        "## Compatibility",
        "",
        f"- Supported reader range: `{compatibility['supported_reader_range']}`",
        f"- Minimum compatible consumer: `{compatibility['minimum_compatible_consumer']['pack_release']}`",
        f"- Manifest reader: {compatibility['minimum_compatible_consumer']['manifest_reader']}",
        "",
        "## Upgrade",
        "",
        "```bash",
        upgrade["command"],
        "```",
        "",
        upgrade["resolver"] + ".",
        "",
        "Rollback: " + upgrade["rollback"] + ".",
        "",
        "## Change summary",
        "",
    ]
    if metadata["changes"]["summary"]:
        lines.extend(f"- {row}" for row in metadata["changes"]["summary"])
        if metadata["changes"]["truncated"]:
            lines.append(f"- … truncated after {MAX_COMMITS} commits")
    else:
        if previous is None:
            lines.append("- No commit summary is available because this release has no previous stable pin in the checkout.")
        else:
            lines.append(f"- No new commits since the previous pin `{previous['tag']}`.")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-contents-sha256")
    parser.add_argument("--previous-tag")
    parser.add_argument("--generated-at")
    parser.add_argument("--metadata-output", type=Path, required=True)
    parser.add_argument("--notes-output", type=Path, required=True)
    parser.add_argument("--repo-checkout", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        metadata, notes = build(args)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"release metadata could not be built: {exc}") from None
    args.metadata_output.write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    args.notes_output.write_text(notes, encoding="utf-8")
    print(json.dumps({
        "metadata": str(args.metadata_output),
        "notes": str(args.notes_output),
        "previous_pin": metadata["release"]["previous_pin"],
        "commits": metadata["changes"]["commit_count_reported"],
    }, sort_keys=True))


if __name__ == "__main__":
    main()
