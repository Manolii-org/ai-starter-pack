"""Tests for .github/scripts/build-pack-release-metadata.py."""

import gzip
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/build-pack-release-metadata.py"
SCHEMA = json.loads((ROOT / "schemas/pack-release-metadata.v1.schema.json").read_text())
spec = importlib.util.spec_from_file_location("pack_release_metadata", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content)
    subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", message],
        check=True,
    )
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def released_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-qb", "main"], check=True)
    (repo / "scripts").mkdir()
    (repo / "schemas").mkdir()
    resolver = repo / "scripts/ai-resolve.py"
    resolver.write_text("# fixture resolver before schema minors\n")
    (repo / "schemas/ai-manifest.schema.json").write_text('{"type":"object","properties":{}}\n')
    subprocess.run(
        ["git", "-C", str(repo), "add", "scripts/ai-resolve.py", "schemas/ai-manifest.schema.json"],
        check=True,
    )
    first = commit(repo, "README.md", "one\n", "initial release")
    subprocess.run(["git", "-C", str(repo), "tag", "v2.0.0", first], check=True)
    resolver.write_text('MANIFEST_SCHEMA_MINORS = ("1.0", "1.1")\n')
    subprocess.run(["git", "-C", str(repo), "add", "scripts/ai-resolve.py"], check=True)
    second = commit(repo, "feature.txt", "feature\n", "add feature")
    subprocess.run(["git", "-C", str(repo), "tag", "v2.1.0", second], check=True)
    head = commit(repo, "fix.txt", "fix\n", "fix release metadata")
    return repo, second, head


def run_builder(repo: Path, source: str, tmp_path: Path, *extra: str):
    archive = tmp_path / "ai-starter-pack-v2.2.0.tar.gz"
    archive.write_bytes(gzip.compress(b"synthetic archive"))
    contents_sha256 = hashlib.sha256(b"synthetic archive").hexdigest()
    metadata = tmp_path / "metadata.json"
    notes = tmp_path / "notes.md"
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--tag", "v2.2.0", "--source-sha", source,
            "--repository", "example/pack", "--archive", str(archive),
            "--archive-contents-sha256", contents_sha256, "--metadata-output", str(metadata),
            "--notes-output", str(notes), "--repo-checkout", str(repo),
            "--generated-at", "2026-12-24T00:00:00Z", *extra,
        ],
        capture_output=True,
        text=True,
    )
    return result, metadata, notes, archive


def test_release_metadata_contains_distribution_contract(released_repo, tmp_path):
    repo, previous, head = released_repo
    result, metadata_path, notes_path, archive = run_builder(repo, head, tmp_path)
    assert result.returncode == 0, result.stderr
    metadata = json.loads(metadata_path.read_text())
    jsonschema.validate(metadata, SCHEMA, format_checker=jsonschema.FormatChecker())
    assert metadata["release"]["previous_pin"] == {
        "tag": "v2.1.0", "immutable_source_revision": previous,
    }
    assert metadata["source"]["immutable_revision"] == head
    assert metadata["package"]["archive_sha256"] == module.sha256_file(archive)
    assert metadata["package"]["archive_contents_sha256"] == hashlib.sha256(b"synthetic archive").hexdigest()
    assert metadata["compatibility"]["supported_reader_range"] == ">=2.0.0 <3.0.0"
    assert metadata["compatibility"]["minimum_compatible_consumer"]["pack_release"] == "v2.0.0"
    assert metadata["upgrade"]["command"] == f'copier update --vcs-ref="{head}" --defaults'
    assert metadata["upgrade"]["resolver"] == (
        "from the consumer repository, run `python3 scripts/ai-resolve.py "
        f"--registry <pack-checkout> --check` with `<pack-checkout>` checked out at `{head}`"
    )
    assert metadata["changes"]["summary"] == ["fix release metadata"]
    assert metadata["changes"]["comparison_basis"].startswith("tag-to-tag ancestor comparison")
    notes = notes_path.read_text()
    for text in (
        "Supported reader range", "Minimum compatible consumer", "Previous pin",
        "fix release metadata", "--registry <pack-checkout> --check",
    ):
        assert text in notes


def test_compatibility_is_derived_from_the_archived_source(released_repo, tmp_path):
    repo, _previous, head = released_repo
    first = git(repo, "rev-parse", "v2.0.0^{commit}")

    current_result, current_metadata_path, _notes, _archive = run_builder(repo, head, tmp_path)
    assert current_result.returncode == 0, current_result.stderr
    current = json.loads(current_metadata_path.read_text())
    assert current["compatibility"]["manifest_schema"]["supported_minors"] == ["1.0", "1.1"]
    assert current["compatibility"]["minimum_compatible_consumer"]["manifest_reader"] == (
        "ai-manifest major 1; schema 1.0 through 1.1"
    )

    old_tmp = tmp_path / "old-source"
    old_tmp.mkdir()
    old_result, old_metadata_path, old_notes_path, _archive = run_builder(repo, first, old_tmp)
    assert old_result.returncode == 0, old_result.stderr
    old = json.loads(old_metadata_path.read_text())
    assert old["compatibility"]["manifest_schema"]["supported_minors"] == ["1.0"]
    assert old["compatibility"]["minimum_compatible_consumer"]["manifest_reader"] == (
        "ai-manifest major 1; schema 1.0"
    )
    assert "schema 1.0 through 1.1" not in old_notes_path.read_text()


def test_previous_pin_never_selects_a_newer_tag(released_repo, tmp_path):
    repo, previous, head = released_repo
    newer = commit(repo, "newer.txt", "newer\n", "future patch")
    subprocess.run(["git", "-C", str(repo), "tag", "v2.3.0", newer], check=True)
    result, metadata_path, _notes, _archive = run_builder(repo, head, tmp_path)
    assert result.returncode == 0, result.stderr
    metadata = json.loads(metadata_path.read_text())
    assert metadata["release"]["previous_pin"] == {
        "tag": "v2.1.0", "immutable_source_revision": previous,
    }


def test_previous_pin_skips_a_lower_tag_that_is_not_a_source_ancestor(released_repo, tmp_path):
    repo, _previous, head = released_repo
    subprocess.run(["git", "-C", str(repo), "tag", "-d", "v2.1.0"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-qc", "diverged", "v2.0.0"], check=True)
    diverged = commit(repo, "diverged.txt", "diverged\n", "diverged release line")
    subprocess.run(["git", "-C", str(repo), "tag", "v2.1.0", diverged], check=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "main"], check=True)
    result, metadata_path, _notes, _archive = run_builder(repo, head, tmp_path)
    assert result.returncode == 0, result.stderr
    metadata = json.loads(metadata_path.read_text())
    assert metadata["release"]["previous_pin"]["tag"] == "v2.0.0"


def test_explicit_lower_ancestor_previous_tag_is_accepted(released_repo, tmp_path):
    repo, _previous, head = released_repo
    first = git(repo, "rev-parse", "v2.0.0^{commit}")
    result, metadata_path, _notes, _archive = run_builder(repo, head, tmp_path, "--previous-tag", "v2.0.0")
    assert result.returncode == 0, result.stderr
    metadata = json.loads(metadata_path.read_text())
    assert metadata["release"]["previous_pin"] == {
        "tag": "v2.0.0", "immutable_source_revision": first,
    }


def test_explicit_previous_tag_rejects_newer_or_equal_versions(released_repo, tmp_path):
    repo, _previous, head = released_repo
    newer = commit(repo, "newer.txt", "newer\n", "future patch")
    subprocess.run(["git", "-C", str(repo), "tag", "v2.3.0", newer], check=True)
    for override in ("v2.2.0", "v2.3.0"):
        result, _metadata, _notes, _archive = run_builder(repo, head, tmp_path, "--previous-tag", override)
        assert result.returncode != 0
        assert "lower stable Pack release" in result.stderr


def test_explicit_previous_tag_rejects_a_lower_nonancestor(released_repo, tmp_path):
    repo, _previous, head = released_repo
    subprocess.run(["git", "-C", str(repo), "tag", "-d", "v2.1.0"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-qc", "diverged", "v2.0.0"], check=True)
    diverged = commit(repo, "diverged.txt", "diverged\n", "diverged release line")
    subprocess.run(["git", "-C", str(repo), "tag", "v2.1.0", diverged], check=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-q", "main"], check=True)
    result, _metadata, _notes, _archive = run_builder(repo, head, tmp_path, "--previous-tag", "v2.1.0")
    assert result.returncode != 0
    assert "not an ancestor" in result.stderr


def test_empty_change_range_is_not_reported_as_a_missing_previous_pin(released_repo, tmp_path):
    repo, _previous, head = released_repo
    subprocess.run(["git", "-C", str(repo), "tag", "-d", "v2.1.0"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "tag", "v2.1.0", head], check=True)
    result, metadata_path, notes_path, _archive = run_builder(repo, head, tmp_path)
    assert result.returncode == 0, result.stderr
    metadata = json.loads(metadata_path.read_text())
    assert metadata["release"]["previous_pin"]["immutable_source_revision"] == head
    assert metadata["changes"]["summary"] == []
    notes = notes_path.read_text()
    assert "No new commits since the previous pin `v2.1.0`" in notes
    assert "no previous stable pin" not in notes


def test_builder_rejects_archive_contents_digest_mismatch(released_repo, tmp_path):
    repo, _previous, head = released_repo
    result, _metadata, _notes, _archive = run_builder(
        repo, head, tmp_path, "--archive-contents-sha256", "a" * 64,
    )
    assert result.returncode != 0
    assert "archive contents do not match" in result.stderr


def test_builder_rejects_non_commit_source(released_repo, tmp_path):
    repo, _previous, _head = released_repo
    result, _metadata, _notes, _archive = run_builder(repo, "f" * 40, tmp_path)
    assert result.returncode != 0
    assert "release metadata could not be built" in result.stderr


def test_builder_rejects_malformed_tag(released_repo, tmp_path):
    repo, _previous, head = released_repo
    result, metadata, notes, archive = run_builder(repo, head, tmp_path)
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT), "--tag", "v2.2.0-rc.1", "--source-sha", head,
            "--repository", "example/pack", "--archive", str(archive),
            "--metadata-output", str(metadata), "--notes-output", str(notes), "--repo-checkout", str(repo),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "stable vX.Y.Z" in result.stderr


def test_first_release_has_no_previous_pin(tmp_path):
    repo = tmp_path / "first"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-qb", "main"], check=True)
    (repo / "scripts").mkdir()
    (repo / "schemas").mkdir()
    (repo / "scripts/ai-resolve.py").write_text('MANIFEST_SCHEMA_MINORS = ("1.0",)\n')
    (repo / "schemas/ai-manifest.schema.json").write_text('{"type":"object","properties":{}}\n')
    subprocess.run(
        ["git", "-C", str(repo), "add", "scripts/ai-resolve.py", "schemas/ai-manifest.schema.json"],
        check=True,
    )
    head = commit(repo, "README.md", "one\n", "initial release")
    result, metadata_path, notes_path, _archive = run_builder(repo, head, tmp_path)
    assert result.returncode == 0, result.stderr
    metadata = json.loads(metadata_path.read_text())
    jsonschema.validate(metadata, SCHEMA, format_checker=jsonschema.FormatChecker())
    assert metadata["release"]["previous_pin"] is None
    assert metadata["changes"]["summary"] == []
    assert "Previous pin: none" in notes_path.read_text()
