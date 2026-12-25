import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/pack-upgrade-preview.py"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(cwd, message):
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", message],
        check=True, capture_output=True, text=True,
    )


def make_template(tmp_path):
    template = tmp_path / "template"
    template.mkdir()
    (template / "copier.yml").write_text('name:\n  type: str\n  default: demo\n')
    (template / ".copier-answers.yml.jinja").write_text("{{ _copier_answers|to_nice_yaml -}}\n")
    (template / "file.txt.jinja").write_text("version one {{ name }}\n")
    git(template, "init", "-q", "-b", "main")
    git(template, "add", "-A")
    commit(template, "v1")
    git(template, "tag", "v1.0.0")
    return template


def advance_template(template):
    (template / "file.txt.jinja").write_text("version two {{ name }}\n")
    (template / "added.txt.jinja").write_text("added fixture\n")
    (template / ".ai").mkdir()
    (template / ".ai/repo-context.yaml.jinja").write_text("repo: demo/{{ _folder_name }}\n")
    git(template, "add", "file.txt.jinja", "added.txt.jinja", ".ai/repo-context.yaml.jinja")
    commit(template, "v2")
    git(template, "tag", "v2.0.0")


def adopt(template, tmp_path):
    project = tmp_path / "consumer-repo"
    subprocess.run(
        ["copier", "copy", "--defaults", "--quiet", "--vcs-ref=v1.0.0", str(template), str(project)],
        check=True, capture_output=True, text=True,
    )
    git(project, "init", "-q", "-b", "main")
    git(project, "add", "-A")
    commit(project, "adopt")
    return project


def preview(project, *args):
    return subprocess.run(
        ["python3", str(SCRIPT), *args],
        cwd=project, capture_output=True, text=True, timeout=30,
    )


def test_preview_reports_upgrade_without_mutating_project(tmp_path):
    template = make_template(tmp_path)
    advance_template(template)
    project = adopt(template, tmp_path)
    before = git(project, "status", "--porcelain")

    first = preview(project, "--target", "v2.0.0", "--check", "--diff")
    second = preview(project, "--target", "v2.0.0", "--check")

    assert first.returncode == 1
    assert second.returncode == 1
    assert "current_pin: v1.0.0" in first.stdout
    assert "changed: true" in first.stdout
    assert "file.txt" in first.stdout
    assert "added.txt" in first.stdout
    assert ".ai/repo-context.yaml" in first.stdout
    assert "-version one demo" in first.stdout
    assert "+version two demo" in first.stdout
    assert "+added fixture" in first.stdout
    assert "+repo: demo/consumer-repo" in first.stdout
    assert (project / "file.txt").read_text() == "version one demo\n"
    assert git(project, "status", "--porcelain") == before


def test_preview_check_passes_when_already_at_target(tmp_path):
    template = make_template(tmp_path)
    project = adopt(template, tmp_path)
    result = preview(project, "--target", "v1.0.0", "--check")
    assert result.returncode == 0
    assert "changed: false" in result.stdout


def test_preview_refuses_dirty_project(tmp_path):
    template = make_template(tmp_path)
    project = adopt(template, tmp_path)
    (project / "file.txt").write_text("local edit\n")
    result = preview(project, "--target", "v1.0.0")
    assert result.returncode == 1
    assert "commit or stash" in result.stderr
