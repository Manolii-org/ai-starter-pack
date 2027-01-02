"""Expression-context contract for the reusable secret-scan workflow."""
import hashlib
import os
from pathlib import Path
import subprocess
import tarfile

import pytest
import yaml


WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / ".github/workflows/secret-scan-reusable.yml"
)


def test_optional_license_is_promoted_before_step_conditions():
    """Step-level conditions must use env because GitHub forbids secrets there."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "GITLEAKS_LICENSE: ${{ secrets.GITLEAKS_LICENSE }}" in text
    assert "if: ${{ secrets.GITLEAKS_LICENSE" not in text
    # The three gitleaks steps branch on the promoted env value (and, since the
    # engine input, on engine == 'gitleaks').
    assert text.count("if: ${{ inputs.engine == 'gitleaks' && env.GITLEAKS_LICENSE") == 3


def test_oss_install_runs_on_ubuntu_slim_without_sudo():
    """ubuntu-slim is root and has no sudo binary. A bare sudo install fails the required Detect Secrets job."""
    text = WORKFLOW.read_text(encoding="utf-8")
    install = text.split("Install gitleaks (OSS binary fallback)", 1)[1].split("Run Gitleaks (OSS binary)", 1)[0]
    assert 'if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi' in install
    assert "$SUDO install -m 0755 gitleaks /usr/local/bin/gitleaks" in install
    assert "sudo install gitleaks /usr/local/bin/gitleaks" not in install


def _install(tmp_path, version, sha256):
    """Run the real install step with a stand-in download. Returns the result and whether gitleaks was installed."""
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["gitleaks"]["steps"]
    step = next(s for s in steps if s.get("name") == "Install gitleaks (OSS binary fallback)")
    (tmp_path / "gitleaks").write_text("#!/bin/sh\n", encoding="utf-8")
    with tarfile.open(tmp_path / "served.tar.gz", "w:gz") as archive:
        archive.add(tmp_path / "gitleaks", arcname="gitleaks")
    (tmp_path / "gitleaks").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {
        "curl": f'cp "{tmp_path}/served.tar.gz" gitleaks.tar.gz',
        "install": f'touch "{tmp_path}/installed"',
        "sudo": 'exec "$@"',
        "gitleaks": "exit 0",
    }.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    if sha256 == "served":
        sha256 = hashlib.sha256((tmp_path / "served.tar.gz").read_bytes()).hexdigest()
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "VERSION": version, "SHA256": sha256}
    result = subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    return result, (tmp_path / "installed").exists()


@pytest.mark.parametrize(("version", "sha256"), [("default", ""), ("default", "0" * 64), ("9.9.9", "0" * 64)])
def test_a_download_that_does_not_match_is_not_installed(tmp_path, version, sha256):
    """The stand-in archive is not the real release, so the built-in checksum must refuse it."""
    if version == "default":
        doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        version = doc.get("on", doc.get(True))["workflow_call"]["inputs"]["gitleaks_version"]["default"]
    result, installed = _install(tmp_path, version, sha256)
    assert result.returncode != 0
    assert "gitleaks.tar.gz: FAILED" in result.stdout
    assert not installed


def test_another_version_installs_with_its_checksum(tmp_path):
    result, installed = _install(tmp_path, "9.9.9", "served")
    assert result.returncode == 0, result.stderr
    assert installed
    assert "::warning::" not in result.stdout


def test_another_version_without_a_checksum_still_installs_and_warns(tmp_path):
    """Callers that already set a version keep working."""
    result, installed = _install(tmp_path, "9.9.9", "")
    assert result.returncode == 0, result.stderr
    assert installed
    assert "::warning::gitleaks 9.9.9 was installed without a checksum" in result.stdout


def test_the_packs_own_scan_verifies_its_download():
    text = (WORKFLOW.parent / "secret-scan.yml").read_text(encoding="utf-8")
    install = text.split("Install gitleaks (OSS binary)", 1)[1].split("Run gitleaks", 1)[0]
    assert install.index("curl") < install.index("sha256sum -c -") < install.index("tar -xzf")


@pytest.mark.parametrize("hidden_by", ["attribute", "nul"])
def test_files_git_treats_as_binary_reach_the_scanner(tmp_path, hidden_by):
    """gitleaks reads `git log -p`. Run the real step and check that output."""
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["gitleaks"]["steps"]
    names = [s.get("name") for s in steps]
    step = steps[names.index("Show every file to gitleaks")]
    assert step["if"] == "${{ inputs.engine == 'gitleaks' }}"
    for scan in ("Run Gitleaks (licensed action)", "Run Gitleaks (OSS binary)"):
        assert names.index("Show every file to gitleaks") < names.index(scan)

    def git(*args):
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
        return subprocess.run(command, cwd=tmp_path, check=True, capture_output=True).stdout

    git("init", "-q")
    (tmp_path / "planted.cfg").write_bytes((b"\0" if hidden_by == "nul" else b"") + b"harmless-marker\n")
    if hidden_by == "attribute":
        (tmp_path / ".gitattributes").write_text("planted.cfg binary\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "planted")
    assert b"harmless-marker" not in git("log", "-p", "-U0", "--full-history", "--all")
    subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, check=True, timeout=30)
    assert b"harmless-marker" in git("log", "-p", "-U0", "--full-history", "--all")
