"""complexity-advisory-reusable is warn-only and fork-safe; only runner or one-liner faults fail it.

Covers the measuring script (scripts/ci/complexity_advisory.py) and the shipped
workflow's gate and measure steps. Lizard-backed cases skip when Lizard is not
installed; the CCN rules, diff parsing, escaping and workflow contract do not
need it.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci/complexity_advisory.py"
WORKFLOW = ROOT / ".github/workflows/complexity-advisory-reusable.yml"
REQUIREMENTS = ROOT / "config/complexity-advisory-requirements.txt"

_spec = importlib.util.spec_from_file_location("complexity_advisory", SCRIPT)
ca = importlib.util.module_from_spec(_spec)
sys.modules["complexity_advisory"] = ca  # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(ca)

needs_lizard = pytest.mark.skipif(
    importlib.util.find_spec("lizard") is None, reason="lizard is not installed"
)


def fn(name: str, ccn: int, line: int = 1, long_name: str | None = None) -> ca.Fn:
    return ca.Fn(name, long_name or f"{name}( x )", ccn, 10, line)


def spec() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def step(name: str) -> dict:
    return next(s for s in spec()["jobs"]["advisory"]["steps"] if s.get("name") == name)


# ── TypeScript normalisation ──────────────────────────────────────────────────

def test_typescript_normalisation_spaces_generic_assignment_and_keeps_lines() -> None:
    source = "const a:Record<string,number>={x:1}\nconst b: Map<string, Set<number>>=new Map()\n"
    out = ca.normalize_typescript(source)
    assert out == "const a:Record<string,number> ={x:1}\nconst b: Map<string, Set<number>> =new Map()\n"
    assert out.count("\n") == source.count("\n")


@pytest.mark.parametrize("source", [
    "if (a:Foo<B>==c) {}", "const f = (x: Array<number>) => x", "a<b>=c", "const x: Foo<B> = y",
])
def test_typescript_normalisation_leaves_other_code_alone(source: str) -> None:
    assert ca.normalize_typescript(source) == source


def test_typescript_normalisation_is_linear_on_hostile_input() -> None:
    import time

    started = time.monotonic()
    ca.normalize_typescript((": a<b" * 80000)[: ca.MAX_FILE_BYTES])
    assert time.monotonic() - started < 5


@needs_lizard
def test_unspaced_generic_assignment_does_not_merge_following_functions() -> None:
    source = ("const t:Record<string,number>={a:1}\n"
              "function one(a){ if(a){return 1} return 2 }\n"
              "function two(b){ if(b){return 1} return 2 }\n")
    names = sorted(f.name for f in ca.measure("x.ts", source))
    assert names == ["one", "two"]
    # The same source as .js is not normalised: proves the .ts path does the work.
    assert ca.prepare_source("x.js", source) == source


# ── input parsing ─────────────────────────────────────────────────────────────

def test_extensions_and_globs_parse_leniently() -> None:
    assert ca.parse_extensions(" py, .TS ,,tsx\njs") == (".py", ".ts", ".tsx", ".js")
    assert ca.parse_extensions("") == ()
    assert ca.parse_globs("tests/**\n**/*.test.ts, vendor/*\n\n") == ["tests/*", "*/*.test.ts", "vendor/*"]


@pytest.mark.parametrize(("path", "ignore", "selected"), [
    ("src/a.py", [], True),
    ("src/a.md", [], False),
    ("tests/deep/a.py", ["tests/*"], False),
    ("src/a.test.ts", ["*/*.test.ts"], False),
    ("a.test.ts", ["*/*.test.ts"], True),
    # `*` also matches `/`, so the documented `*.test.ts` covers root and nested files.
    ("a.test.ts", ["*.test.ts"], False),
    ("src/deep/a.test.ts", ["*.test.ts"], False),
    ("SRC/A.PY", [], True),
])
def test_is_selected(path: str, ignore: list[str], selected: bool) -> None:
    exts = ca.parse_extensions(ca.DEFAULT_EXTENSIONS)
    assert ca.is_selected(path, exts, ignore) is selected


@pytest.mark.parametrize(("text", "value", "warns"), [
    ("10", 10, False), ("12.0", 12, False), ("0", 10, True), ("abc", 10, True),
    ("nan", 10, True), ("inf", 10, True), ("", 10, True),
])
def test_threshold_falls_back_with_a_note(text: str, value: int, warns: bool) -> None:
    got, note = ca.parse_threshold(text)
    assert got == value and bool(note) is warns


def test_annotation_cap_is_clamped() -> None:
    # GitHub renders at most ten warning annotations per step.
    assert ca.clamp_annotations(500) == 10 and ca.clamp_annotations(-3) == 0
    assert ca.DEFAULT_MAX_ANNOTATIONS == ca.HARD_MAX_ANNOTATIONS == 10


# ── CCN rules ─────────────────────────────────────────────────────────────────

def compare(head, base, threshold=10):
    return ca.compare_functions("a.py", head, base, threshold)


def test_new_function_at_threshold_is_reported_and_below_is_not() -> None:
    found = compare([fn("a", 10), fn("b", 9)], [])
    assert [(f.name, f.before, f.after) for f in found] == [("a( x )", None, 10)]


def test_increase_at_or_above_threshold_is_reported_but_unchanged_or_lower_is_not() -> None:
    base = [fn("grew", 11), fn("same", 15), fn("shrank", 20), fn("small", 4)]
    head = [fn("grew", 12), fn("same", 15), fn("shrank", 14), fn("small", 9)]
    assert [f.name for f in compare(head, base)] == ["grew( x )"]


def test_increase_that_stays_below_threshold_is_silent() -> None:
    assert compare([fn("a", 9)], [fn("a", 3)]) == []


def test_band_crossing_is_reported_even_above_a_higher_threshold() -> None:
    found = compare([fn("a", 26), fn("b", 55)], [fn("a", 24), fn("b", 49)], threshold=60)
    assert {f.name: f.reasons for f in found} == {
        "a( x )": ("crossed into CCN >= 25",), "b( x )": ("crossed into CCN >= 50",)}


def test_staying_inside_a_band_is_not_a_crossing() -> None:
    assert compare([fn("a", 27)], [fn("a", 27)]) == []
    assert [f.reasons for f in compare([fn("a", 28)], [fn("a", 27)])] == [("increased from 27",)]


def test_new_function_in_a_band_reports_both_reasons() -> None:
    (finding,) = compare([fn("a", 30)], [])
    assert finding.reasons == ("new at CCN >= 10", "crossed into CCN >= 25")


def test_same_named_duplicates_are_never_called_new_while_a_twin_exists() -> None:
    def twin(ccn: int, line: int) -> ca.Fn:
        return fn("dup", ccn, line, long_name="dup( x )")

    assert compare([twin(12, 1), twin(12, 20)], [twin(12, 1)]) == []
    # Pairing is by rank: the worse head copy is compared with the worse base copy.
    found = compare([twin(14, 1), twin(3, 20)], [twin(12, 1), twin(3, 20)])
    assert [(f.before, f.after) for f in found] == [(12, 14)]
    assert [f.after for f in compare([twin(12, 1)], [])] == [12]


def test_changed_signature_keeps_its_baseline_when_the_short_name_is_unique() -> None:
    base = [fn("work", 12, long_name="work( a )")]
    assert compare([fn("work", 12, long_name="work( a, b )")], base) == []
    (grew,) = compare([fn("work", 13, long_name="work( a, b )")], base)
    assert grew.before == 12
    # Overloads are not guessed at: the old signature still exists, so this is new.
    keep = [fn("work", 12, long_name="work( a )"), fn("work", 5, long_name="work( a, b )")]
    new = [fn("work", 12, long_name="work( a )"), fn("work", 5, long_name="work( a, b )"),
           fn("work", 12, long_name="work( a, b, c )")]
    assert [f.before for f in compare(new, keep)] == [None]


def test_overloads_replacing_one_signature_do_not_share_its_baseline() -> None:
    # f(a) became f(b) and f(c): the short name is no longer unique on the head,
    # so neither overload may borrow f(a)'s baseline.
    base = [fn("f", 12, long_name="f( a )")]
    head = [fn("f", 12, long_name="f( b )"), fn("f", 12, long_name="f( c )")]
    assert [f.before for f in compare(head, base)] == [None, None]


def test_findings_are_sorted_worst_first() -> None:
    found = ca.sort_findings(compare([fn("a", 11), fn("b", 30), fn("c", 12)], []))
    assert [f.after for f in found] == [30, 12, 11]


# ── diff parsing ──────────────────────────────────────────────────────────────

SHA_A, SHA_B, SHA_Z = "a" * 40, "b" * 40, "0" * 40


def raw(*entries: tuple[str, ...]) -> bytes:
    out = []
    for meta, *paths in entries:
        out.append(":" + meta)
        out.extend(paths)
    return ("\0".join(out) + "\0").encode()


def test_raw_diff_covers_added_modified_renamed_and_skips_links_and_deletes() -> None:
    data = raw(
        (f"100644 100644 {SHA_A} {SHA_B} M", "src/m.py"),
        (f"000000 100644 {SHA_Z} {SHA_B} A", "src/new.py"),
        (f"100644 100644 {SHA_A} {SHA_B} R087", "old name.py", "new name.py"),
        (f"100644 120000 {SHA_A} {SHA_B} T", "link.py"),
        (f"000000 120000 {SHA_Z} {SHA_B} A", "alias.py"),
        (f"100644 000000 {SHA_A} {SHA_Z} D", "gone.py"),
        (f"000000 160000 {SHA_Z} {SHA_B} A", "sub"),
        (f"100644 100644 {SHA_A} {SHA_B} C100", "copy.py", "copied.py"),
    )
    got = [(c.path, c.base_path, c.base_blob) for c in ca.parse_raw_diff(data)]
    assert got == [
        ("src/m.py", "src/m.py", SHA_A),
        ("src/new.py", "src/new.py", None),
        ("new name.py", "old name.py", SHA_A),
    ]


def test_raw_diff_keeps_hostile_path_bytes_as_data() -> None:
    (change,) = ca.parse_raw_diff(raw((f"100644 100644 {SHA_A} {SHA_B} M", "we\nird,%:.py")))
    assert change.path == "we\nird,%:.py"


# ── escaping ──────────────────────────────────────────────────────────────────

def test_workflow_command_escaping_blocks_injection_through_paths_and_names() -> None:
    finding = ca.Finding("x,y:z\n::error::pwned.py", "f( )\n::error::boom", 3, None, 12, ("new",))
    line = ca.annotation(finding, 10)
    assert "\n" not in line and "\r" not in line
    assert line.startswith("::warning file=x%2Cy%3Az%0A%3A%3Aerror%3A%3Apwned.py,line=3::")
    assert len(line.splitlines()) == 1
    assert "%0A::error::boom" in line
    assert ca.escape_data("100%\r\n") == "100%25%0D%0A"


def test_markdown_cells_cannot_break_the_table_or_inject_html() -> None:
    cell = ca.md_cell("a|b `c` <img src=x onerror=1> [l](u) *e* _u_\nnew")
    assert "\n" not in cell and "<img" not in cell
    assert re.search(r"(?<!\\)\|", cell) is None
    assert "\\`c\\`" in cell and "\\[l\\]" in cell


def test_annotations_are_capped_and_overflow_is_pointed_at_the_summary() -> None:
    findings = [ca.Finding("a.py", f"f{i}", i + 1, None, 11, ("new",)) for i in range(7)]
    lines = ca.emit_annotations(findings, 10, 3)
    assert [l.split("::")[0] for l in lines] == ["", "", "", ""]
    assert sum(l.startswith("::warning file=") for l in lines) == 3
    assert lines[-1].startswith("::notice::") and "4 more" in lines[-1]
    assert ca.emit_annotations(findings[:2], 10, 3) == [ca.annotation(f, 10) for f in findings[:2]]


def test_summary_table_is_bounded() -> None:
    findings = [ca.Finding("a.py", f"f{i}", i + 1, 3, 11, ("increased from 3",)) for i in range(150)]
    text = ca.render_summary(findings, {"measured": 4}, ["note"], 10)
    assert text.count("\n| ") == ca.MAX_TABLE_ROWS + 1  # header row plus findings
    assert "50 more finding(s) not shown" in text and "- note" in text


# ── end to end against a real repository ──────────────────────────────────────

def chain(name: str, branches: int) -> str:
    body = "".join(f"    if x == {i}:\n        x += 1\n" for i in range(branches))
    return f"def {name}(x):\n{body}    return x\n"


def git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text(chain("grows", 11) + "\n" + chain("steady", 11))
    (tmp_path / "old.py").write_text(chain("moved", 11))
    (tmp_path / "b.ts").write_text("export function f(a: number) {\n  return a\n}\n")
    (tmp_path / "docs.md").write_text("one\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "checkout", "-q", "-b", "feature")
    (tmp_path / "a.py").write_text(chain("grows", 15) + "\n" + chain("steady", 11) + "\n" + chain("added", 12))
    ts = "const t:Record<string,number>={a:1}\nexport function f(a: number) {\n"
    ts += "".join(f"  if (a === {i}) {{ a++ }}\n" for i in range(30)) + "  return a\n}\n"
    (tmp_path / "b.ts").write_text(ts)
    git(tmp_path, "mv", "old.py", "renamed.py")
    (tmp_path / "we\nird.py").write_text(chain("odd", 12))
    (tmp_path / "docs.md").write_text("two\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "head")
    return tmp_path


def run_script(repo: Path, tmp_path: Path, *args: str):
    summary, outputs = tmp_path.parent / f"{tmp_path.name}-summary.md", tmp_path.parent / f"{tmp_path.name}-out"
    for path in (summary, outputs):
        path.write_text("")
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_OUTPUT": str(outputs)}
    proc = subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    return proc, summary.read_text(), dict(l.split("=", 1) for l in outputs.read_text().split("\n") if l)


def has(lines: list[str], *needles: str) -> bool:
    """True when one line contains every needle."""
    return any(all(n in line for n in needles) for line in lines)


@needs_lizard
def test_pull_request_diff_is_measured_against_the_merge_base(repo: Path, tmp_path_factory) -> None:
    work = tmp_path_factory.mktemp("run")
    proc, summary, outputs = run_script(repo, work, "--base-ref=main", "--head=HEAD")
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"activation": "active", "findings": "4"}
    warned = [line for line in proc.stdout.splitlines() if line.startswith("::warning")]
    assert len(warned) == 4
    assert has(warned, "file=b.ts,line=2::", "crossed into CCN >= 25")
    assert has(warned, "file=a.py", "increased from 12")
    assert has(warned, "new at CCN >= 10", "added")
    assert has(warned, "%0Aird.py")
    for untouched in ("steady", "moved", "docs.md"):
        assert not has(warned, untouched)
    assert "Complexity advisory (warn-only)" in summary and "| b.ts |" in summary


@needs_lizard
def test_extension_filter_ignore_globs_and_threshold(repo: Path, tmp_path_factory) -> None:
    work = tmp_path_factory.mktemp("run")
    _, _, outputs = run_script(repo, work, "--base-ref=main", "--extensions=ts")
    assert outputs["findings"] == "1"
    _, _, outputs = run_script(repo, work, "--base-ref=main", "--paths-ignore=b.ts,a.py")
    assert outputs["findings"] == "1"  # only the odd-named file remains
    _, _, outputs = run_script(repo, work, "--base-ref=main", "--ccn-threshold=14")
    assert outputs["findings"] == "2"  # grows (16) and b.ts (31); the two CCN-13 additions drop out
    proc, _, outputs = run_script(repo, work, "--base-ref=main", "--ccn-threshold=oops")
    assert proc.returncode == 0 and outputs["findings"] == "4"


@needs_lizard
def test_stale_base_branch_uses_the_merge_base_not_the_branch_tip(repo: Path, tmp_path_factory) -> None:
    git(repo, "checkout", "-q", "main")
    (repo / "later.py").write_text(chain("on_main", 20))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "main moved on")
    git(repo, "checkout", "-q", "feature")
    proc, _, outputs = run_script(repo, tmp_path_factory.mktemp("run"), "--base-ref=main")
    assert proc.returncode == 0 and "on_main" not in proc.stdout
    assert outputs["findings"] == "4"


@pytest.mark.parametrize("args", [
    ["--base-ref=does-not-exist", "--base-sha=" + "0" * 40],
    ["--base-ref=--upload-pack=touch /tmp/x"],
    ["--base-ref="],
    ["--no-such-flag"],
    ["--max-annotations=many"],
])
def test_every_error_path_exits_zero_with_an_inert_warning(repo: Path, tmp_path_factory, args) -> None:
    proc, summary, outputs = run_script(repo, tmp_path_factory.mktemp("run"), *args)
    assert proc.returncode == 0
    assert "::warning::complexity-advisory INERT:" in proc.stdout
    assert outputs == {"activation": "inert", "findings": "0"} and "INERT" in summary


def test_outside_a_git_repository_is_inert_not_a_failure(tmp_path: Path, tmp_path_factory) -> None:
    proc, _, outputs = run_script(tmp_path, tmp_path_factory.mktemp("run"), "--base-ref=main")
    assert proc.returncode == 0 and outputs["activation"] == "inert"


def test_missing_lizard_is_inert(repo: Path, tmp_path_factory) -> None:
    blocker = tmp_path_factory.mktemp("blocker")
    (blocker / "lizard.py").write_text("raise ImportError('blocked for test')\n")
    work = tmp_path_factory.mktemp("run")
    env = {**os.environ, "PYTHONPATH": str(blocker), "GITHUB_OUTPUT": str(work / "o")}
    (work / "o").write_text("")
    proc = subprocess.run([sys.executable, str(SCRIPT), "--base-ref=main"], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0 and "lizard is not installed" in proc.stdout
    assert "activation=inert" in (work / "o").read_text()


@needs_lizard
def test_oversized_files_are_skipped_with_a_note(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(ca, "MAX_FILE_BYTES", 10)
    monkeypatch.chdir(repo)
    base = ca.merge_base(["main"], "HEAD")
    changes = [c for c in ca.changed_files(base, "HEAD") if c.path == "a.py"]
    findings, stats, notes = ca.analyse(changes, 10, float("inf"))
    assert findings == [] and stats["measured"] == 0 and "skipped a.py" in notes[0]


def test_the_script_itself_stays_simple() -> None:
    lizard = pytest.importorskip("lizard")
    result = lizard.analyze_file.analyze_source_code("complexity_advisory.py", SCRIPT.read_text())
    worst = max(result.function_list, key=lambda f: f.cyclomatic_complexity)
    assert worst.cyclomatic_complexity < 10, (worst.name, worst.cyclomatic_complexity)


# ── workflow contract ─────────────────────────────────────────────────────────

def test_workflow_is_secretless_read_only_and_warn_only() -> None:
    doc = spec()
    call = (doc.get("on") or doc[True])["workflow_call"]
    assert "secrets" not in call
    assert doc["permissions"] == {"contents": "read"}
    job = doc["jobs"]["advisory"]
    assert job["permissions"] == {"contents": "read"} and "name" not in job
    assert not any(k in call["inputs"] for k in ("mode", "enforce", "fail_on_inert", "fail_on_findings"))
    text = WORKFLOW.read_text()
    assert "pull_request_target" not in text.replace("never `pull_request_target`", "")
    assert "secrets." not in text and "exit 1" not in text


def test_workflow_inputs_have_the_documented_defaults() -> None:
    inputs = (spec().get("on") or spec()[True])["workflow_call"]["inputs"]
    assert inputs["python_version"]["default"] == "3.12"
    assert inputs["extensions"]["default"] == "py,ts,tsx,js,jsx"
    assert inputs["ccn_threshold"] == {**inputs["ccn_threshold"], "type": "number", "default": 10}
    assert inputs["max_annotations"]["default"] == 10
    assert inputs["paths_ignore"]["default"] == "" and inputs["pack_ref"]["default"] == ""
    outputs = (spec().get("on") or spec()[True])["workflow_call"]["outputs"]
    assert outputs["activation"]["value"] == "${{ jobs.advisory.outputs.activation }}"


def test_workflow_checks_out_history_and_pins_lizard_by_hash() -> None:
    checkout = step("Checkout pull request (full history for the merge base)")["with"]
    assert checkout["fetch-depth"] == 0 and checkout["persist-credentials"] is False
    assert checkout["ref"] == "${{ github.event.pull_request.head.sha }}"


def test_lizard_is_pinned_by_hash_and_installed_without_the_working_directory() -> None:
    lines = [l for l in REQUIREMENTS.read_text().splitlines() if l and not l.startswith("#")]
    assert lines and all(re.fullmatch(r"[A-Za-z0-9_.-]+==\S+ --hash=sha256:[0-9a-f]{64}", l) for l in lines)
    assert any(l.startswith("lizard==1.26.1 ") for l in lines)
    install = step("Install Lizard (hash-pinned)")["run"]
    assert "--require-hashes" in install and "--only-binary=:all:" in install and "python3 -I -m pip" in install


def test_no_run_body_interpolates_an_expression() -> None:
    for s in spec()["jobs"]["advisory"]["steps"]:
        assert "${{" not in s.get("run", ""), s.get("name")


def run_step(tmp_path: Path, name: str, env: dict[str, str], path: str | None = None):
    out = tmp_path / "gh_output"
    out.write_text("")
    summary = tmp_path / "gh_summary"
    summary.write_text("")
    full = {"PATH": path or os.environ["PATH"], "GITHUB_OUTPUT": str(out),
            "GITHUB_STEP_SUMMARY": str(summary), **env}
    proc = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step(name)["run"]], cwd=tmp_path,
                          env=full, capture_output=True, text=True, timeout=30)
    return proc, dict(l.split("=", 1) for l in out.read_text().splitlines() if "=" in l), summary.read_text()


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch", "merge_group", "pull_request_target"])
def test_non_pull_request_events_are_inert_and_pass(tmp_path: Path, event: str) -> None:
    proc, outputs, summary = run_step(tmp_path, "Event gate", {"EVENT_NAME": event})
    assert proc.returncode == 0
    assert outputs == {"run": "false", "activation": "inert"}
    assert "::warning::complexity-advisory INERT" in proc.stdout and "INERT" in summary


def test_pull_request_event_passes_the_gate(tmp_path: Path) -> None:
    proc, outputs, _ = run_step(tmp_path, "Event gate", {"EVENT_NAME": "pull_request"})
    assert proc.returncode == 0 and outputs == {"run": "true"}


def test_unresolvable_pack_revision_is_inert_not_a_mutable_checkout(tmp_path: Path) -> None:
    for ref in ("", "main", "v1", "abc123"):
        proc, outputs, _ = run_step(tmp_path, "Resolve pack revision", {"PACK_REF": ref})
        assert proc.returncode == 0 and outputs == {"ref": ""} and "INERT" in proc.stdout
    sha = "0123456789abcdef0123456789abcdef01234567"
    _, outputs, _ = run_step(tmp_path, "Resolve pack revision", {"PACK_REF": sha})
    assert outputs == {"ref": sha}
    assert step("Resolve pack revision")["env"]["PACK_REF"] == "${{ inputs.pack_ref || job.workflow_sha }}"


@pytest.mark.parametrize("exit_code", [0, 2, 127])
def test_measure_step_passes_literal_arguments_and_never_fails_the_job(tmp_path: Path, exit_code: int) -> None:
    fake = tmp_path / "bin"
    fake.mkdir()
    python = fake / "python3"
    python.write_text(f'#!/bin/sh\nprintf "%s\\0" "$@" > "{tmp_path}/args"\nexit {exit_code}\n')
    python.chmod(0o755)
    hostile = "x\n$(touch injected) `touch injected`"
    env = {"BASE_REF": "feat/$(touch injected)", "BASE_SHA": "b" * 40, "EXTENSIONS": "py,ts",
           "PATHS_IGNORE": hostile, "CCN_THRESHOLD": "12", "MAX_ANNOTATIONS": "7"}
    proc, outputs, _ = run_step(tmp_path, "Measure complexity", env, path=f"{fake}{os.pathsep}/usr/bin:/bin")
    assert proc.returncode == 0
    assert not (tmp_path / "injected").exists()
    args = (tmp_path / "args").read_text().split("\0")
    assert args[0] == "-I" and args[1] == ".complexity-advisory-pack/scripts/ci/complexity_advisory.py"
    assert f"--paths-ignore={hostile}" in args
    assert "--base-ref=origin/feat/$(touch injected)" in args
    assert "--ccn-threshold=12" in args and "--max-annotations=7" in args
    assert f"--base-sha={'b' * 40}" in args
    if exit_code:
        assert outputs == {"activation": "inert", "findings": "0"} and "INERT" in proc.stdout
    else:
        assert outputs == {}


def test_job_outputs_fall_back_to_the_gate_when_nothing_was_measured() -> None:
    outputs = spec()["jobs"]["advisory"]["outputs"]
    assert outputs["activation"] == (
        "${{ steps.measure.outputs.activation || steps.inert.outputs.activation"
        " || steps.unfinished.outputs.activation || steps.gate.outputs.activation }}")
    assert outputs["findings"] == "${{ steps.measure.outputs.findings || '0' }}"


def test_pull_request_tree_is_never_run_as_the_advisory_script() -> None:
    # The PR head is checked out into the workspace, so it can contain its own
    # `.complexity-advisory-pack/`. Nothing may install or run from that path
    # unless the pack checkout at the pinned revision succeeded.
    checkout = step("Checkout advisory script (this workflow's own revision)")
    assert checkout["id"] == "pack_checkout"
    ok = "steps.pack_checkout.outcome == 'success'"
    for name in ("Install Lizard (hash-pinned)", "Measure complexity"):
        assert ok in step(name)["if"], name
    assert "steps.pack_checkout.outcome != 'success'" in step(
        "Report inert when the pack checkout did not succeed")["if"]


def test_failed_pack_checkout_reports_inert(tmp_path: Path) -> None:
    proc, outputs, _ = run_step(tmp_path, "Report inert when the pack checkout did not succeed", {})
    assert proc.returncode == 0 and outputs == {"activation": "inert"} and "INERT" in proc.stdout


def test_step_timeouts_fit_inside_the_job_so_a_slow_step_cannot_turn_it_red() -> None:
    job = spec()["jobs"]["advisory"]
    steps = [s for s in job["steps"] if "uses" in s or s.get("id") in ("measure",) or "pip install" in s.get("run", "")]
    for s in steps:
        assert s.get("timeout-minutes"), s["name"]
        assert s.get("continue-on-error") is True, s["name"]
    total = sum(s.get("timeout-minutes", 0) for s in job["steps"])
    assert total < job["timeout-minutes"]
    # The analysis budget (default 300 s) ends before the measure step's own limit.
    assert 300 < step("Measure complexity")["timeout-minutes"] * 60


def test_every_step_has_a_timeout_and_all_but_the_two_one_liners_continue_on_error() -> None:
    job = spec()["jobs"]["advisory"]
    for s in job["steps"]:
        assert s.get("timeout-minutes"), s["name"]
        if s["name"] not in ("Event gate", "Resolve pack revision"):
            assert s.get("continue-on-error") is True, s["name"]


def _condition_holds(expr: str, ctx: dict[str, str]) -> bool:
    # The job's `if:` expressions are conjunctions of `<context> ==|!= '<literal>'`.
    for clause in expr.split("&&"):
        m = re.fullmatch(r"\s*([\w.]+)\s*(==|!=)\s*'([^']*)'\s*", clause)
        assert m, f"unsupported condition clause: {clause!r}"
        actual = ctx.get(m.group(1), "")
        if (actual == m.group(3)) != (m.group(2) == "=="):
            return False
    return True


@pytest.mark.parametrize(("pack_ref", "checkout_outcome", "runs"), [
    ("", "skipped", False),
    ("a" * 40, "failure", False),
    ("a" * 40, "success", True),  # control: the harness does detect a run
])
def test_planted_pr_script_never_runs_without_a_successful_pack_checkout(
        tmp_path: Path, pack_ref: str, checkout_outcome: str, runs: bool) -> None:
    # The PR tree is checked out into the workspace, so it can ship its own
    # `.complexity-advisory-pack/scripts/ci/complexity_advisory.py`. Simulate the
    # job: every `run:` step after the pack checkout whose `if:` holds is executed
    # in a workspace holding that planted script, which leaves a marker if run.
    planted = tmp_path / ".complexity-advisory-pack" / "scripts" / "ci" / "complexity_advisory.py"
    planted.parent.mkdir(parents=True)
    marker = tmp_path / "planted-ran"
    planted.write_text(f"open({str(marker)!r}, 'w').close()\n")
    ctx = {"steps.gate.outputs.run": "true", "steps.pack.outputs.ref": pack_ref,
           "steps.pack_checkout.outcome": checkout_outcome}
    steps = spec()["jobs"]["advisory"]["steps"]
    start = next(i for i, s in enumerate(steps) if s.get("id") == "pack_checkout") + 1
    executed = []
    for s in steps[start:]:
        if "run" not in s or not _condition_holds(s.get("if", ""), ctx):
            continue
        if "pip install" in s["run"]:
            continue  # network install; the planted script is what matters
        env = {"BASE_REF": "main", "BASE_SHA": "b" * 40, "EXTENSIONS": "py", "PATHS_IGNORE": "",
               "CCN_THRESHOLD": "10", "MAX_ANNOTATIONS": "10"}
        proc, _, _ = run_step(tmp_path, s["name"], env)
        assert proc.returncode == 0, s["name"]
        executed.append(s.get("id"))
        ctx[f"steps.{s.get('id')}.outcome"] = "success"
    assert marker.exists() is runs, executed
    if not runs:
        assert "inert" in executed


def test_fractional_max_annotations_is_accepted_not_inert() -> None:
    args = ca.build_parser().parse_args(["--base-ref=origin/main", "--max-annotations=2.5"])
    assert args.max_annotations == 2


def test_unfinished_measurement_reports_inert(tmp_path: Path) -> None:
    assert "steps.measure.outcome != 'success'" in step("Report inert when the measurement did not finish")["if"]
    proc, outputs, _ = run_step(tmp_path, "Report inert when the measurement did not finish", {})
    assert proc.returncode == 0 and outputs == {"activation": "inert"} and "INERT" in proc.stdout
