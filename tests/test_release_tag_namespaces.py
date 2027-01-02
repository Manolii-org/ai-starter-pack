"""Publish immutable annotated tags without moving retained legacy readers."""

from __future__ import annotations

import os
import re
import json
import importlib.util
import hashlib
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/release-tag.yml").read_text(encoding="utf-8"))
STEPS = {s.get("name"): s for s in WORKFLOW["jobs"]["tag"]["steps"]}
APP_TOKEN_STEP = {
    "name": "Mint release App token",
    "id": "app",
    "uses": "actions/create-github-app-token@64ab729a6294000f5aa4a4bc0b73d1f32bc45510",
    "with": {"app-id": "${{ vars.RELEASE_APP_ID }}",
             "private-key": "${{ secrets.RELEASE_APP_PRIVATE_KEY }}",
             "permission-contents": "write"},
}


def _validate(tag: str) -> int:
    script = STEPS["Validate tag format"]["run"]
    return subprocess.run(["bash", "-c", script], env={"PATH": os.defpath, "TAG": tag},
                          capture_output=True, text=True).returncode


@pytest.mark.parametrize("tag", [
    "v1.23.0", "v2.0.0", "email-capture-v0.2.6", "feature-controls-v0.1.0",
    "feature-controls-v0.2.0-rc.1", "email-capture-v1.0.0-beta.2", "v10.0.0",
    "feature-controls-v1.0.0-rc.0",
])
def test_accepts_pack_and_component_tags(tag: str) -> None:
    assert _validate(tag) == 0


@pytest.mark.parametrize("tag", [
    "v1", "v1.23", "1.23.0", "v1.23.0-rc.1", "email-capture-0.2.6", "other-v1.0.0",
    "email-capture-v0.2", "feature-controls-v0.1.0-dev.1", "v1.23.0\nv2", "",
    # Non-canonical numbers (Codex review, PR #237): the component release
    # tooling's semver regex rejects leading zeroes, so the tag must too.
    "feature-controls-v01.2.3", "feature-controls-v1.2.3-rc.01", "email-capture-v0.02.6", "v01.23.0",
])
def test_refuses_everything_else(tag: str) -> None:
    assert _validate(tag) != 0


_CURL_STUB = r'''
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
url = next(value for value in args if value.startswith('https://'))
method = args[args.index('-X') + 1] if '-X' in args else 'GET'
payload = json.loads(args[args.index('-d') + 1]) if '-d' in args else None
header = sys.stdin.read()
entry = {'method': method, 'url': url, 'payload': payload, 'argv': args,
         'header_valid': header == 'Authorization: Bearer ' + os.environ['GH_TOKEN'] + '\n'}
with Path(os.environ['FIXTURE_CALLS']).open('a') as out:
    out.write(json.dumps(entry) + '\n')
if not entry['header_valid']:
    raise SystemExit(22)
config = json.loads(os.environ['FIXTURE_RESPONSES'])
def git(*argv, data=None):
    return subprocess.run(['git', *argv], cwd=os.environ['FIXTURE_REPO'],
                          input=data, text=True, capture_output=True, check=True).stdout.strip()
try:
    if method == 'GET' and '/contents/.github/scripts/build-pack-release-metadata.py' in url:
        raw = os.environ.get('FIXTURE_RAW_TOOLING', '')
        if '-o' in args:
            Path(args[args.index('-o') + 1]).write_text(raw)
        else:
            sys.stdout.write(raw)
        raise SystemExit(0)
    if method == 'GET' and '/contents/pack.manifest.yml?ref=' in url:
        if config.get('fail') == 'version':
            raise SystemExit(22)
        print(config.get('manifest', 'version: "' + os.environ['TAG'][1:] + '"   # note'))
        raise SystemExit(0)
    if method == 'GET' and url.endswith('/commits/main'):
        if config.get('fail') == 'resolve':
            raise SystemExit(22)
        result = {'sha': config.get('resolve_sha', git('rev-parse', 'main'))}
    elif method == 'GET' and '/compare/' in url:
        if config.get('fail') == 'compare':
            raise SystemExit(22)
        assert url.startswith('https://api.github.com/repos/fixture/release/compare/')
        assert url.endswith('...main?per_page=1')
        base = url.split('/compare/', 1)[1].split('...', 1)[0]
        behind, ahead = map(int, git('rev-list', '--left-right', '--count', base + '...main').split())
        if behind:
            status = 'diverged' if ahead else 'behind'
        else:
            status = 'ahead' if ahead else 'identical'
        result = {'behind_by': behind, 'status': status}
    elif method == 'POST' and url.endswith('/git/tags'):
        if config.get('fail') == 'tag':
            raise SystemExit(22)
        if 'tag_sha' in config:
            result = {'sha': config['tag_sha']}
        else:
            value = ('object ' + payload['object'] + '\ntype commit\ntag ' + payload['tag']
                     + '\ntagger Release Fixture <release@example.test> 1760000000 +0000\n\n'
                     + payload['message'] + '\n')
            result = {'sha': git('mktag', data=value)}
    elif method == 'POST' and url.endswith('/git/refs'):
        if config.get('fail') == 'ref':
            raise SystemExit(22)
        # The actual GitHub create-ref API is new-only. A collision cannot
        # become an overwrite or be retried through PATCH.
        git('update-ref', payload['ref'], payload['sha'], '0' * 40)
        if config.get('fail') == 'ref_after_write':
            raise SystemExit(22)
        result = {'ref': payload['ref'], 'object': {'sha': payload['sha']}}
    elif method == 'PATCH' and '/git/refs/tags/' in url:
        # Deliberately model the former force writer for the negative control.
        ref = 'refs/tags/' + url.rsplit('/', 1)[1]
        git('update-ref', ref, payload['sha'])
        result = {'ref': ref, 'object': {'sha': payload['sha']}}
    else:
        raise SystemExit(22)
    print(json.dumps(result))
except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
    raise SystemExit(22)
'''


def _git(repo: Path, *args: str) -> str:
    env = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _repository(root: Path) -> tuple[Path, str, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main")
    _git(repo, "config", "user.name", "Release Fixture")
    _git(repo, "config", "user.email", "release@example.test")
    (repo / "reader.txt").write_text("retained reader\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "retained")
    retained = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v1")
    _git(repo, "tag", "-a", "v1.0.0", "-m", "Retained immutable release")
    (repo / "reader.txt").write_text("new reader\n")
    _git(repo, "commit", "-qam", "selected")
    return repo, retained, _git(repo, "rev-parse", "HEAD")


def _publish(root: Path, repo: Path, tag: str, *, sha: str = "", notes: str = "",
             responses: dict | None = None, workflow: dict | None = None) -> dict:
    root.mkdir(exist_ok=True)
    calls = root / "calls.jsonl"
    output = root / "output"
    output.write_text("")
    stub = root / "curl"
    stub.write_text("#!" + sys.executable + "\n" + _CURL_STUB)
    stub.chmod(0o700)
    # Generated at runtime: a complete synthetic token-shaped sentinel,
    # never a real credential or a static exception in the secret scanner.
    token = "gh" + "s_" + "q" * 36
    env = {"PATH": str(root) + os.pathsep + os.defpath, "TAG": tag, "SHA": sha,
           "NOTES": notes, "REPO": "fixture/release", "GH_TOKEN": token,
           "GITHUB_OUTPUT": str(output), "FIXTURE_REPO": str(repo),
           "FIXTURE_CALLS": str(calls), "FIXTURE_RESPONSES": json.dumps(responses or {}),
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "APP_ID": "123456", "HAS_KEY": "true"}
    results = []
    for step in (WORKFLOW if workflow is None else workflow)["jobs"]["tag"]["steps"]:
        if "run" not in step:
            # The only reviewed non-shell step mints the release App token,
            # which the fixture supplies as GH_TOKEN.
            if step != APP_TOKEN_STEP:
                raise AssertionError("unreviewed non-shell tag writer")
            continue
        proc = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True,
                              text=True, timeout=15)
        results.append(proc)
        if proc.returncode:
            break
        for line in output.read_text().splitlines():
            if line.startswith("sha="):
                env["SHA"] = line.removeprefix("sha=")
    records = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    text = "".join(p.stdout + p.stderr for p in results)
    if token in text or token in json.dumps(records):
        raise AssertionError("synthetic bearer exposed outside stdin header")
    return {"returncode": results[-1].returncode, "calls": records,
            "output": output.read_text(), "stdout_stderr": text}


@pytest.mark.parametrize("tag", ["v1.2.3", "v2.0.0", "email-capture-v0.3.0",
                                  "feature-controls-v0.3.0-rc.1"])
def test_pack_and_component_publication_preserve_all_retained_readers(tmp_path, tag):
    repo, retained, selected = _repository(tmp_path)
    old_tag = _git(repo, "rev-parse", "refs/tags/v1.0.0")
    result = _publish(tmp_path / "api", repo, tag)
    assert result["returncode"] == 0
    assert result["output"] == f"sha={selected}\n"
    assert _git(repo, "cat-file", "-t", "refs/tags/" + tag) == "tag"
    assert _git(repo, "rev-parse", tag + "^{}") == selected
    assert _git(repo, "rev-parse", "refs/tags/v1") == retained
    assert _git(repo, "rev-parse", "refs/tags/v1.0.0") == old_tag
    assert _git(repo, "show", "v1:reader.txt") == "retained reader"
    assert _git(repo, "tag", "-l", "v2") == ""
    expected_reads = ["GET"] * 3 if tag.startswith("v") else ["GET"]
    assert [c["method"] for c in result["calls"]] == expected_reads + ["POST", "POST"]
    assert result["calls"][-1]["payload"]["ref"] == "refs/tags/" + tag
    assert all(c["header_valid"] for c in result["calls"])


def test_explicit_source_and_literal_notes_are_not_reinterpreted(tmp_path):
    repo, retained, _ = _repository(tmp_path)
    marker = tmp_path / "must-not-exist"
    notes = f"quote '\" and newline\n$(touch {marker})"
    result = _publish(tmp_path / "api", repo, "v3.0.0", sha=retained, notes=notes)
    assert result["returncode"] == 0 and not marker.exists()
    assert [c["method"] for c in result["calls"]] == ["GET", "GET", "POST", "POST"]
    assert result["calls"][1]["url"].endswith("/contents/pack.manifest.yml?ref=" + retained)
    assert result["calls"][2]["payload"] == {
        "tag": "v3.0.0", "message": notes, "object": retained, "type": "commit"}
    assert _git(repo, "rev-parse", "v3.0.0^{}") == retained


def test_existing_immutable_tag_collision_never_overwrites_or_falls_back(tmp_path):
    repo, retained, selected = _repository(tmp_path)
    old = _git(repo, "rev-parse", "refs/tags/v1.0.0")
    result = _publish(tmp_path / "api", repo, "v1.0.0", sha=selected)
    assert result["returncode"] != 0 and result["output"] == ""
    assert _git(repo, "rev-parse", "refs/tags/v1.0.0") == old
    assert _git(repo, "rev-parse", "refs/tags/v1") == retained
    assert [c["method"] for c in result["calls"]] == ["GET", "GET", "POST", "POST"]


@pytest.mark.parametrize(("tag", "allowed"), [("v3.0.0", False), ("feature-controls-v0.3.0-rc.1", True)])
def test_release_source_ancestry_applies_only_to_stable_pack_tags(tmp_path, tag, allowed):
    repo, _, _ = _repository(tmp_path)
    _git(repo, "switch", "-qc", "candidate")
    _git(repo, "commit", "-qm", "candidate", "--allow-empty")
    source = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    result = _publish(tmp_path / "api", repo, tag, sha=source)
    if allowed:
        assert result["returncode"] == 0
        assert _git(repo, "rev-parse", tag + "^{}") == source
        assert [c["method"] for c in result["calls"]] == ["POST", "POST"]
    else:
        assert result["returncode"] != 0 and result["output"] == ""
        assert _git(repo, "tag", "-l", tag) == ""
        assert [c["method"] for c in result["calls"]] == ["GET"]
        assert "source commit must be reachable from main" in result["stdout_stderr"]


@pytest.mark.parametrize("manifest", ['version: "1.2.2"', 'version: "1.2.30"', "version: 1.2.3", "", 'version: "1.2.3"\nversion: "1.2.4"'],
                         ids=["older", "longer", "unquoted", "missing", "two-versions"])
def test_pack_release_needs_its_version_in_the_files(tmp_path, manifest):
    repo, _, _ = _repository(tmp_path)
    result = _publish(tmp_path / "api", repo, "v1.2.3", responses={"manifest": manifest})
    assert result["returncode"] != 0 and result["output"] == ""
    assert "does not say 1.2.3" in result["stdout_stderr"]
    assert _git(repo, "tag", "-l", "v1.2.3") == ""
    assert all(c["method"] == "GET" for c in result["calls"])


@pytest.mark.parametrize("bad", ["a" * 39, "A" * 40, "a" * 40 + "\n",
                                 "a" * 40 + "\n" + "b" * 40, "main", "gh" + "s_" + "q" * 36],
                         ids=["short", "uppercase", "trailing-newline", "two-lines", "branch", "synthetic-token"])
def test_supplied_sha_must_be_one_complete_token_before_any_api_call(tmp_path, bad):
    repo, _, _ = _repository(tmp_path)
    result = _publish(tmp_path / "api", repo, "v1.2.3", sha=bad)
    assert result["returncode"] != 0 and result["calls"] == [] and result["output"] == ""


def test_invalid_tag_never_echoes_an_accidentally_supplied_synthetic_token(tmp_path):
    repo, _, _ = _repository(tmp_path)
    result = _publish(tmp_path / "api", repo, "gh" + "s_" + "q" * 36)
    assert result["returncode"] != 0 and result["calls"] == [] and result["output"] == ""


@pytest.mark.parametrize("field", ["resolve_sha", "tag_sha"])
@pytest.mark.parametrize("bad", [None, True, "a" * 39, "a" * 40 + "\n",
                                 "a" * 40 + "\n" + "b" * 40, "gh" + "s_" + "q" * 36],
                         ids=["null", "boolean", "short", "trailing-newline", "two-lines", "synthetic-token"])
def test_api_identity_requires_full_raw_token_before_shell_normalization(tmp_path, field, bad):
    repo, retained, _ = _repository(tmp_path)
    result = _publish(tmp_path / "api", repo, "v1.2.3", responses={field: bad})
    assert result["returncode"] != 0 and result["output"] == ""
    assert _git(repo, "tag", "-l", "v1.2.3") == ""
    assert _git(repo, "rev-parse", "refs/tags/v1") == retained
    assert not any(c["url"].endswith("/git/refs") for c in result["calls"])


@pytest.mark.parametrize("phase", ["resolve", "compare", "version", "tag", "ref"])
def test_api_failure_is_failed_evidence_without_alias_fallback(tmp_path, phase):
    repo, retained, _ = _repository(tmp_path)
    result = _publish(tmp_path / "api", repo, "v1.2.3", responses={"fail": phase})
    assert result["returncode"] != 0 and result["output"] == ""
    assert _git(repo, "tag", "-l", "v1.2.3") == ""
    assert _git(repo, "rev-parse", "refs/tags/v1") == retained
    assert not any(c["method"] in {"PATCH", "DELETE"} for c in result["calls"])


def test_ambiguous_ref_response_never_becomes_pass_or_overwrite_recovery(tmp_path):
    repo, retained, selected = _repository(tmp_path)
    first = _publish(tmp_path / "first", repo, "v1.2.3", responses={"fail": "ref_after_write"})
    assert first["returncode"] != 0 and first["output"] == ""
    published = _git(repo, "rev-parse", "refs/tags/v1.2.3")
    assert _git(repo, "rev-parse", "v1.2.3^{}") == selected
    second = _publish(tmp_path / "second", repo, "v1.2.3", notes="changed retry")
    assert second["returncode"] != 0 and second["output"] == ""
    assert _git(repo, "rev-parse", "refs/tags/v1.2.3") == published
    assert _git(repo, "rev-parse", "refs/tags/v1") == retained
    assert not any(c["method"] in {"PATCH", "DELETE"} for c in first["calls"] + second["calls"])


def test_missing_release_app_fails_before_any_api_call(tmp_path):
    repo, _retained, _selected = _repository(tmp_path)
    gate = STEPS["Require the release App"]["run"]
    for app_id, has_key in (("", "true"), ("123456", "false"), ("", "false")):
        proc = subprocess.run(["bash", "-c", gate], capture_output=True, text=True, timeout=10,
                              env={"PATH": os.defpath, "APP_ID": app_id, "HAS_KEY": has_key})
        assert proc.returncode != 0
        assert "Release App not configured" in proc.stderr
    assert STEPS["Require the release App"]["env"] == {
        "APP_ID": "${{ vars.RELEASE_APP_ID }}",
        "HAS_KEY": "${{ secrets.RELEASE_APP_PRIVATE_KEY != '' }}"}


def test_immutable_release_uploads_both_assets_before_publication(tmp_path):
    publish = WORKFLOW["jobs"]["publish"]
    step = next(s for s in publish["steps"] if s.get("name") == "Create release with generated notes")
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$GH_ARGS"\n')
    gh.chmod(0o755)
    args = tmp_path / "args"
    summary = tmp_path / "summary"
    name = "ai-starter-pack-v2.2.0.tar.gz"
    metadata = "ai-starter-pack-v2.2.0-release-metadata.json"
    notes = "ai-starter-pack-v2.2.0-release-notes.md"
    subprocess.run(["bash", "-c", step["run"]], check=True, timeout=10,
                   env={"PATH": f"{tmp_path}:{os.defpath}", "GH_ARGS": str(args),
                        "GITHUB_STEP_SUMMARY": str(summary), "NAME": name,
                        "METADATA": metadata, "NOTES": notes,
                        "TAG": "v2.2.0", "REPO": "example/pack", "SHA": "a" * 40})
    # gh creates releases with assets as drafts and only publishes after upload.
    assert args.read_text().splitlines() == [
        "release", "create", "v2.2.0", name, f"{name}.sha256", metadata, notes,
        "--repo", "example/pack", "--verify-tag", "--generate-notes", "--latest", "--title", "v2.2.0"]
    assert "Release v2.2.0 published" in summary.read_text()
    assert f"Release metadata: `{metadata}`; version notes: `{notes}`" in summary.read_text()
    assert "--signer-workflow example/pack/.github/workflows/release-tag.yml" in summary.read_text()
    assert "--source-ref refs/heads/main" in summary.read_text()


def test_publish_builds_release_metadata_from_exact_source():
    publish = WORKFLOW["jobs"]["publish"]
    checkout = publish["steps"][0]
    tooling = next(s for s in publish["steps"] if s.get("name") == "Resolve trusted release tooling")
    metadata = next(s for s in publish["steps"] if s.get("name") == "Build release metadata")
    assert checkout["with"]["ref"] == "${{ needs.tag.outputs.tagged_sha }}"
    assert checkout["with"]["fetch-depth"] == 0
    assert tooling["env"] == {
        "WORKFLOW_SHA": "${{ github.workflow_sha }}",
        "GH_TOKEN": "${{ github.token }}",
        "REPO": "${{ github.repository }}",
    }
    assert 'git fetch --quiet origin "$WORKFLOW_SHA"' not in tooling["run"]
    assert 'git show "$WORKFLOW_SHA:.github/scripts/build-pack-release-metadata.py"' in tooling["run"]
    assert "application/vnd.github.raw+json" in tooling["run"]
    assert "printf 'Authorization: Bearer %s\\n' \"$GH_TOKEN\" | curl" in tooling["run"]
    assert "persist-credentials" not in tooling["run"]
    assert "python3 -m py_compile .release-tooling/build-pack-release-metadata.py" in tooling["run"]
    assert metadata["env"] == {
        "TAG": "${{ inputs.tag }}",
        "SHA": "${{ needs.tag.outputs.tagged_sha }}",
        "REPO": "${{ github.repository }}",
        "NAME": "${{ steps.archive.outputs.name }}",
        "CONTENT_SHA256": "${{ needs.prepare.outputs.archive_sha256 }}",
    }
    run = metadata["run"]
    assert "python3 .release-tooling/build-pack-release-metadata.py" in run
    assert "python3 .github/scripts/build-pack-release-metadata.py" not in run
    assert '--source-sha "$SHA"' in run
    assert '--archive-contents-sha256 "$CONTENT_SHA256"' in run
    assert '--repo-checkout "$PWD"' in run
    assert "release-metadata.json" in run and "release-notes.md" in run


def test_trusted_release_tooling_fallback_uses_authenticated_raw_api(tmp_path):
    repo, _retained, _selected = _repository(tmp_path)
    publish = WORKFLOW["jobs"]["publish"]
    tooling = next(s for s in publish["steps"] if s.get("name") == "Resolve trusted release tooling")
    calls = tmp_path / "tooling-calls.jsonl"
    stub = tmp_path / "curl"
    stub.write_text("#!" + sys.executable + "\n" + _CURL_STUB)
    stub.chmod(0o700)
    token = "gh" + "s_" + "q" * 36
    trusted = (ROOT / ".github/scripts/build-pack-release-metadata.py").read_text()
    env = {
        "PATH": str(tmp_path) + os.pathsep + os.defpath,
        "WORKFLOW_SHA": "f" * 40,
        "GH_TOKEN": token,
        "REPO": "fixture/release",
        "FIXTURE_REPO": str(repo),
        "FIXTURE_CALLS": str(calls),
        "FIXTURE_RESPONSES": "{}",
        "FIXTURE_RAW_TOOLING": trusted,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        ["bash", "-c", tooling["run"]], cwd=repo, env=env,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / ".release-tooling/build-pack-release-metadata.py").read_text() == trusted
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["header_valid"] is True
    assert token not in result.stdout + result.stderr + json.dumps(records)


@pytest.mark.parametrize("standing", [False, True])
def test_release_archive_identifies_selected_commit(tmp_path, standing):
    repo, retained, head = _repository(tmp_path)
    assert retained != head
    publish = WORKFLOW["jobs"]["publish"]
    archive = next(s for s in publish["steps"] if s.get("name") == "Build source archive")
    name = "ai-starter-pack-v2.2.0.tar.gz"
    digest = hashlib.sha256(subprocess.check_output(
        ["git", "archive", "--format=tar", "--prefix=ai-starter-pack-v2.2.0/", retained], cwd=repo,
    )).hexdigest() if standing else ""
    subprocess.run(
        ["bash", "-c", archive["run"]], check=True, timeout=10, cwd=repo,
        env={"PATH": os.defpath, "TAG": "v2.2.0", "SHA": retained,
             "EXPECTED_ARCHIVE_SHA": digest, "GITHUB_OUTPUT": str(tmp_path / "output")},
    )
    with tarfile.open(repo / name, "r:gz") as source:
        assert source.pax_headers["comment"] == retained
        with source.extractfile("ai-starter-pack-v2.2.0/reader.txt") as reader:
            assert reader.read() == b"retained reader\n"


def test_dispatch_and_outcome_contract_remain_automatic_and_scoped():
    inputs = WORKFLOW[True]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"tag", "sha", "notes"}
    assert inputs["tag"]["required"] is True
    assert inputs["sha"]["default"] == inputs["notes"]["default"] == ""
    tag = WORKFLOW["jobs"]["tag"]
    assert set(WORKFLOW["jobs"]) == {"prepare", "tag", "publish", "security-diff", "outcome"}
    assert tag["concurrency"]["cancel-in-progress"] is False
    assert tag["concurrency"]["group"].endswith("inputs.tag }}")
    assert tag["timeout-minutes"] == 5
    assert [s["name"] for s in tag["steps"]] == [
        "Validate tag format", "Require the release App", "Mint release App token", "Create tag ref"]
    assert "env" not in tag and "GH_TOKEN" not in STEPS["Validate tag format"]["env"]
    # Release identity: tags are written with the release App token only.
    assert STEPS["Create tag ref"]["env"]["GH_TOKEN"] == "${{ steps.app.outputs.token }}"
    assert "secrets.GITHUB_TOKEN" not in yaml.safe_dump(tag)
    assert WORKFLOW["permissions"] == {"contents": "read"}
    assert tag["needs"] == "prepare"
    publish = WORKFLOW["jobs"]["publish"]
    assert publish["permissions"] == {"contents": "read", "id-token": "write", "attestations": "write"}
    writer_environment = (
        "${{ github.run_attempt == '1' && github.actor == github.triggering_actor && "
        "needs.prepare.outputs.environment == 'release-standing' && 'release-standing' || 'release' }}"
    )
    assert " ".join(tag["environment"].split()) == writer_environment
    assert " ".join(publish["environment"].split()) == writer_environment
    assert "if" not in tag
    assert publish["if"] == "needs.tag.result == 'success' && startsWith(inputs.tag, 'v')"
    assert publish["needs"] == ["prepare", "tag"]
    assert WORKFLOW["jobs"]["prepare"]["permissions"] == {
        "actions": "read", "contents": "read", "deployments": "read",
    }
    assert WORKFLOW["jobs"]["security-diff"]["permissions"] == {"contents": "read"}
    assert WORKFLOW["jobs"]["outcome"]["needs"] == "tag"
    assert "FAILED: 'failure'" in WORKFLOW["jobs"]["outcome"]["steps"][0]["with"]["script"]
    contract = json.loads((ROOT / "config/workflow-outcomes.json").read_text())
    release = contract["workflows"][".github/workflows/release-tag.yml"]
    assert release["load_bearing_steps"] == {"tag": ["Validate tag format", "Create tag ref"]}
    assert release["load_bearing_jobs"] == ["tag"]
    assert release["outcome_reporter_job"] == "outcome"
    assert release["outcomes"] == ["EXECUTED", "FAILED"]



@pytest.fixture
def standing_route(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("plan_pack_release", ROOT / ".github/scripts/plan-pack-release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sha = "a" * 40
    event = {
        "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true", "GITHUB_SHA": sha, "GITHUB_WORKFLOW_SHA": sha,
        "TAG": "v2.3.1", "REQUESTED_SHA": "", "GITHUB_REPOSITORY": "example/pack",
        "GITHUB_RUN_ATTEMPT": "1", "PACK_STANDING_ENABLED": "true", "GITHUB_ACTOR_ID": "101",
    }
    profile = {"schema_version": 1, "organization": "example", "actor_ids": [101]}

    def read(repo, path):
        assert repo == "example/pack"
        for run_id, (workflow, required) in enumerate(module.QUALIFICATION_WORKFLOWS.items(), 1):
            if path.startswith(f"actions/workflows/{workflow}/runs?"):
                assert f"head_sha={sha}" in path
                return {"total_count": 1, "workflow_runs": [{
                    "id": run_id, "path": f".github/workflows/{workflow}", "head_sha": sha,
                    "head_branch": "main", "event": "push", "head_repository": {"full_name": repo},
                    "status": "completed", "conclusion": "success", "run_attempt": 1,
                }]}
            if path == f"actions/runs/{run_id}/attempts/1/jobs?per_page=100":
                return {"total_count": len(required), "jobs": [{
                    "name": name, "run_id": run_id, "run_attempt": 1, "head_sha": sha,
                    "status": "completed", "conclusion": "success",
                } for name in required]}
        if path == "git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": sha}}
        if path.endswith("/deployment-branch-policies"):
            return {"total_count": 1, "branch_policies": [{"name": "main", "type": "branch"}]}
        assert path == "environments/release-standing"
        return {"name": "release-standing", "protection_rules": [{"type": "branch_policy"}],
                "deployment_branch_policy": {"custom_branch_policies": True, "protected_branches": False}}

    return module, event, profile, read


def test_standing_route_binds_the_exact_owner_source_and_archive(standing_route):
    module, event, profile, read = standing_route
    digest = lambda sha, tag: "sha256:" + "d" * 64
    assert module.route(event, profile, read, digest) == ("release-standing", "a" * 40, "d" * 64)


@pytest.mark.parametrize("changed", [
    {"PACK_STANDING_ENABLED": "false"}, {"GITHUB_ACTOR_ID": "202"}, {"GITHUB_RUN_ATTEMPT": "2"},
    {"TAG": "feature-controls-v0.2.0-rc.1"}, {"REQUESTED_SHA": "b" * 40},
])
def test_other_requests_keep_the_existing_native_approval(standing_route, changed):
    module, event, profile, _ = standing_route
    def read(*args):
        pytest.fail("manual fallback accessed the standing environment")
    assert module.route(event | changed, profile, read, lambda *args: "sha256:" + "d" * 64) == ("release", "", "")


@pytest.mark.parametrize("changed", [
    {"GITHUB_REF_PROTECTED": "false"}, {"GITHUB_WORKFLOW_SHA": "b" * 40},
    {"GITHUB_REF": "refs/heads/topic"}, {"PACK_RELEASE_HOLD": "true"},
    {"GITHUB_REPOSITORY": "other/pack"},
])
def test_standing_route_stops_when_authority_is_unqualified(standing_route, changed):
    module, event, profile, read = standing_route
    with pytest.raises(ValueError):
        module.route(event | changed, profile, read, lambda *args: "sha256:" + "d" * 64)


def test_standing_route_refuses_unrestricted_branch_policy(standing_route):
    module, event, profile, read = standing_route
    def wrong_branch(repo, path):
        response = read(repo, path)
        if path.endswith("/deployment-branch-policies"):
            response["branch_policies"][0]["name"] = "*"
        return response
    with pytest.raises(ValueError, match="admit exactly main"):
        module.route(event, profile, wrong_branch, lambda *args: "sha256:" + "d" * 64)



@pytest.mark.parametrize("change", ["pending-run", "wrong-head", "skipped-build", "main-moved"])
def test_standing_route_requires_independent_candidate_checks(standing_route, change):
    module, event, profile, read = standing_route

    def unqualified(repo, path):
        result = read(repo, path)
        if path.startswith("actions/workflows/ci.yml/runs?"):
            if change == "pending-run":
                result["workflow_runs"][0]["status"] = "queued"
            if change == "wrong-head":
                result["workflow_runs"][0]["head_sha"] = "b" * 40
        if change == "skipped-build" and path == "actions/runs/1/attempts/1/jobs?per_page=100":
            next(job for job in result["jobs"] if job["name"] == "Build")["conclusion"] = "skipped"
        if change == "main-moved" and path == "git/ref/heads/main":
            result["object"]["sha"] = "b" * 40
        assert "/environments/" not in f"/{path}"
        return result

    with pytest.raises(ValueError, match="has not passed|incomplete|Main moved"):
        module.route(event, profile, unqualified, lambda *args: "sha256:" + "d" * 64)



def test_owning_release_check_selects_publication_inputs_without_preparation(tmp_path):
    spec = importlib.util.spec_from_file_location("release_selection_core", ROOT / "scripts/agent-check.py")
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    config = json.loads((ROOT / "config/agent-checks.json").read_text())
    recipe = next(c for c in config["checks"] if c["id"] == "release-manifest-contract")
    assert recipe["timeout_seconds"] == 180
    assert recipe["environment"] == "release-contract-python"
    assert any("test_release_*.py" in command for command in recipe["commands"])
    assert any("tests/test_release_tag_namespaces.py" in command for command in recipe["commands"])
    assert any("tests/test_pack_release_metadata.py" in command for command in recipe["commands"])
    paths = [".github/workflows/release-tag.yml", ".github/scripts/plan-pack-release.py",
             ".github/scripts/build-pack-release-metadata.py", "schemas/pack-release-metadata.v1.schema.json",
             "tests/test_pack_release_metadata.py",
             "config/workflow-owner-approvals.json", "tests/test_release_tag_namespaces.py",
             "tests/test_hydrate_assessment.py", "tests/test_workflow_security.py",
             "tests/test_renovate_config.py", "README.md", "default.json",
             ".github/workflows/REUSABLE-WORKFLOWS.md", "docs/renovate-preset.md",
             "docs/node-runtime-support.md", "docs/contracts/integration-admission.md",
             "config/workflow-outcomes.json", ".github/workflows/integration-admission-reusable.yml",
             "scripts/tests/test_lint_workflow_outcomes.py"]
    repo = tmp_path / "selection"
    repo.mkdir()
    for name in [*paths, "unrelated.txt"]:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("unchanged synthetic source\n")
    _git(repo, "init", "-q", "--initial-branch=main")
    _git(repo, "config", "user.name", "Selection Fixture")
    _git(repo, "config", "user.email", "selection@example.test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "synthetic inputs")
    for name in [*paths, "unrelated.txt"]:
        path = repo / name
        path.write_text("changed synthetic source\n")
        plan = core.plan_for(repo, config, "HEAD")
        assert plan["paths"] == [name]
        selected = {c["id"] for c in plan["checks"]}
        assert ("release-manifest-contract" in selected) is (name != "unrelated.txt")
        path.write_text("unchanged synthetic source\n")
    assert not (repo / ".ai").exists(), "selection cannot mint a validation or preparation receipt"


def test_tag_is_annotated_with_optional_notes() -> None:
    run = STEPS["Create tag ref"]["run"]
    assert "/git/tags" in run and "os.environ['NOTES'] or 'Release '" in run
    assert STEPS["Create tag ref"]["env"]["NOTES"] == "${{ inputs.notes }}"


def test_documented_shadow_exception_matches_actual_tag_gate_and_paired_commit(tmp_path):
    assessment = yaml.safe_load((ROOT / ".github/workflows/pr-assessment-reusable.yml").read_text())
    inputs = assessment[True]["workflow_call"]["inputs"]
    assert inputs["jev_judge_shadow"]["default"] == "off"
    steps = [step for job in assessment["jobs"].values() for step in job.get("steps", [])]
    gate = next(step for step in steps if step.get("id") == "jev_gate")
    assert "inputs.jev_judge_shadow == 'on'" in gate["if"]
    assert "vars.JEV_ENABLED_JUDGE_FINDING_SHADOW == 'true'" in gate["if"]
    assert "env" in gate and gate["env"] == {"PACK_REF": "${{ inputs.pack_ref }}"}
    for index, (ref, expected) in enumerate((("a" * 40, False), ("v1.25.1", True), ("main", False))):
        output = tmp_path / ("shadow-gate-" + str(index))
        result = subprocess.run(["bash", "-c", gate["run"]], capture_output=True, text=True, timeout=10,
                                env={"PATH": os.defpath, "PACK_REF": ref, "GITHUB_OUTPUT": str(output)})
        assert result.returncode == 0
        assert (output.exists() and output.read_text() == "ok=true\n") is expected
    # Real Git distinguishes a verified immutable tag/uses pair from an alias mismatch.
    repo, retained, selected = _repository(tmp_path)
    _git(repo, "tag", "-a", "v1.25.1", "-m", "Synthetic immutable patch release", selected)
    assert _git(repo, "rev-parse", "v1.25.1^{}") == selected
    assert _git(repo, "rev-parse", "v1^{}") == retained != selected
    assert _validate("v1.25.1") == 0 and _validate("v1") != 0
    guide = (ROOT / ".github/workflows/REUSABLE-WORKFLOWS.md").read_text()
    exception = " ".join(guide.split("#### Opt-in Jev shadow exception", 1)[1].split("The hydration list", 1)[0].split())
    for claim in ("`off` by default", "rejects a raw", "owning adoption agent must automatically",
                  "full patch release tag", "same commit", "Hold a mismatched pair",
                  "raw-SHA path is not implemented"):
        assert claim in exception
    assert "pack_ref: v1.25.1" in exception
    assert "321810f558463b2363d3372d669efcd3ea8283ec" in exception
    assert "legacy gate accepts their shape" in exception


def test_legacy_preset_guidance_requires_automatic_paired_adoption_without_manager_promise():
    preset = json.loads((ROOT / "default.json").read_text())
    manager = next(manager for manager in preset["customManagers"]
                   if "pack_ref" in manager["description"])
    pattern = re.compile(re.sub(r"\(\?<([A-Za-z][A-Za-z0-9_]*)>", r"(?P<\1>", manager["matchStrings"][0]))
    line = "pack_ref: " + "a" * 40 + " # v1.25.1"
    assert pattern.search(line).groupdict() == {"currentDigest": "a" * 40, "currentValue": "v1.25.1"}
    assert not pattern.search("pack_ref: v1.25.1")
    # A preset without this manager cannot promise a paired hydration-pin update.
    legacy_managers = [item for item in preset["customManagers"] if item is not manager]
    assert not any("pack_ref" in item.get("description", "") for item in legacy_managers)
    readme = (ROOT / "README.md").read_text()
    pins = " ".join(readme.split("## Consumer pins", 1)[1].split("### Tag namespaces", 1)[0].split())
    for claim in ("preset revision containing the `pack_ref` manager", "older `#v1.25.1` preset does not include",
                  "a workflow-pin update alone does not update", "owning adoption agent must automatically",
                  "both pins together in one adoption PR", "same release commit", "not evidence that every consumer"):
        assert claim in pins
    assert "full patch release-tag exception" in pins and "shadow stays off by default" in pins
    assert "#opt-in-jev-shadow-exception" in pins and "For ordinary SHA-form inputs" in pins
    assert not re.search(r"(?i)(?:must|need to|should) update[^.]*manually", pins)
