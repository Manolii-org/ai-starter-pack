"""Test suite for Copier template rendering (copier.yml)."""
import concurrent.futures
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(
    not (ROOT / "copier.yml").exists(),
    reason="template source absent (rendered instance)"
)

# Feature flags control optional surfaces through conditional copier `_exclude`
# entries. Literal Jinja filenames remain forbidden because Copier used to copy
# them as invalid brace-containing paths.
FEATURE_FLAGS = (
    "oss_routing",
    "browserbase",
    "codex_adversarial",
    "kl_integration",
    "langfuse_telemetry",
    "mesh_telemetry",
)


def render(dst, **data):
    """Render template to dst directory. Bool values as 'true'/'false' strings."""
    cmd = [
        sys.executable,
        "-m",
        "copier",
        "copy",
        "--defaults",
        "--quiet",
        "--vcs-ref=HEAD",
    ]
    for k, v in data.items():
        cmd.append(f"--data={k}={v}")
    cmd.extend([str(ROOT), str(dst)])
    subprocess.run(cmd, check=True)


def file_set(d):
    """Return set of relative POSIX paths under d, excluding .copier-answers.yml."""
    result = set()
    for p in Path(d).rglob("*"):
        if p.is_file():
            relpath = p.relative_to(d)
            if relpath.name != ".copier-answers.yml":
                result.add(relpath.as_posix())
    return result


def file_sha(p):
    """Compute SHA256 of file."""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        h.update(f.read())
    return h.hexdigest()


@pytest.fixture(scope="session")
def default_render(tmp_path_factory):
    """Render unbranded default template (cached across test session)."""
    dst = tmp_path_factory.mktemp("default")
    render(dst)
    return dst


@pytest.fixture(scope="session")
def branded_render(tmp_path_factory):
    """Render branded template (cached across test session)."""
    dst = tmp_path_factory.mktemp("branded")
    render(dst, install_mode="branded")
    return dst


# Section §8-N2: Blind-sed corruption defect-class lint.
# Post-render validation: assert no doubled-backslash escapes, restricted tier leaks, or OSS-only markers.
DOUBLED_BACKSLASH_ESCAPE_RE = re.compile(r"\\\\[nrt]")


def _template_source_for(relpath):
    """Template file a rendered path came from, or None if it is generated.

    Copier renders `x` from `x` or from `x.jinja`; anything else (e.g.
    .copier-answers.yml) has no source counterpart.
    """
    direct = ROOT / relpath
    if direct.is_file():
        return direct
    jinja = ROOT / f"{relpath}.jinja"
    return jinja if jinja.is_file() else None


def _escape_occurrences(text):
    """Every doubled-backslash escape with its surrounding context, in order.

    Context, not a count. A bare count is blind to three real corruptions the
    §8-N2 defect class covers: the render deleting one escape while adding
    another elsewhere (net zero), rewriting `\\n` into `\\t` in place, and
    moving an escape to a different line. Each leaves the total unchanged.
    """
    return [
        (m.group(0), text[max(0, m.start() - 40):m.end() + 40])
        for m in DOUBLED_BACKSLASH_ESCAPE_RE.finditer(text)
    ]


def test_no_render_corruption(default_render):
    """Post-render corruption lint: verify no blind-sed artifacts remain.

    Covers §8-N2 defect class: doubled backslash escapes, tier-mixing, OSS-only markers.

    The doubled-backslash check is RENDER-RELATIVE, not absolute. The defect
    class is "rendering mangled a backslash", so the test asserts the rendered
    file's escapes are IDENTICAL — same sequences, same surrounding context, same
    order — to its template source's. An absolute scan cannot express that:
    `\\n` is legitimate, unremarkable content in ordinary source files — a
    docstring quoting a Python string literal (tests/test_run_judge_review_lookup.py)
    and a JSON fixture holding an escaped newline (tests/test_tier_reusables.py)
    both carry one, and both were flagged as "corruption" while their rendered
    and source escapes were identical. That false positive made this test
    permanently red on main, and a permanently red lint is a disabled lint.

    Comparing occurrences rather than totals is deliberate: `rendered <= source`
    passes a render that swaps one escape for another, which is exactly the
    corruption this guard claims to detect. Files with no template source
    (generated output) keep the strict zero-tolerance check.
    """
    for p in default_render.rglob("*"):
        if not p.is_file():
            continue
        try:
            text = p.read_text(errors="ignore")
        except OSError:
            continue
        assert "(not OSS)" not in text, f"{p} contains '(not OSS)' marker"
        assert "restricted/restricted" not in text, f"{p} contains tier-mixing 'restricted/restricted'"

        rendered_escapes = _escape_occurrences(text)
        source = _template_source_for(p.relative_to(default_render))
        source_escapes = (
            _escape_occurrences(source.read_text(errors="ignore")) if source else []
        )
        # No early return on an empty RENDERED list. The invariant is equality,
        # so a render that deletes or collapses the source's only escape is a
        # violation too — and skipping straight past it was exactly the case an
        # `if not rendered_escapes: continue` waved through.
        if not rendered_escapes and not source_escapes:
            continue
        assert rendered_escapes == source_escapes, (
            f"{p} doubled-backslash escapes differ from the template source "
            f"(rendered={[e for e, _ in rendered_escapes]}, "
            f"source={[e for e, _ in source_escapes]}); "
            f"source={source or 'GENERATED (none permitted)'}"
        )


def test_default_render_clean(default_render):
    """Verify rendered output contains no unrendered placeholders or scaffolding."""
    # Check for unrendered Jinja markers
    for p in default_render.rglob("*"):
        if not p.is_file():
            continue
        try:
            text = p.read_text(errors="ignore")
        except OSError:
            # Unreadable file (permissions/special) — content scan does not apply.
            continue
        assert "{{ATTRIBUTION_LINE}}" not in text, f"{p.name} has unrendered {{{{ATTRIBUTION_LINE}}}}"

    # Check paths don't contain Jinja conditionals or .jinja suffix
    for p in file_set(default_render):
        assert "{% if" not in p, f"Path contains unrendered Jinja: {p}"
        assert not p.endswith(".jinja"), f"Path ends with .jinja suffix: {p}"

    # Check internal scaffolding absent
    scaffolding = {
        "pack.manifest.yml",
        ".brand",
        "scripts/render-pack.py",
        "copier.yml",
        ".copier-answers.yml.jinja",
        "tests/test_node_runtime_contract.py",
    }
    for scaffold in scaffolding:
        assert not (default_render / scaffold).exists(), f"Scaffolding leaked: {scaffold}"

    # Check .copier-answers.yml IS present
    assert (default_render / ".copier-answers.yml").exists(), ".copier-answers.yml missing"


def test_email_capture_framework_renders(default_render):
    """The portable executable, contracts, and CI interface ship together."""
    expected = {
        "bin/email-capture",
        "email_capture/core.py",
        "email_capture/cli.py",
        "schemas/email-capture/profile.schema.json",
        "schemas/email-capture/normalized-message.schema.json",
        ".github/workflows/email-capture-conformance.yml",
        ".github/workflows/email-capture-live-conformance.yml",
        ".claude/commands/email-capture.md",
        ".codex/commands/email-capture.md",
        ".cursor/commands/email-capture.md",
    }
    missing = expected - file_set(default_render)
    assert not missing, f"rendered email-capture framework is incomplete: {sorted(missing)}"
    assert (default_render / "bin/email-capture").stat().st_mode & 0o111


def test_upgrade_preview_command_ships(default_render):
    assert (default_render / "scripts/pack-upgrade-preview.py").is_file()


def test_feature_flags_gate_optional_surfaces(default_render):
    """Disabled flags omit optional files; enabling all flags restores them."""
    with tempfile.TemporaryDirectory() as tmpdir:
        flags_dst = Path(tmpdir) / "all-flags"
        flags_dst.mkdir()
        render(flags_dst, **{flag: "true" for flag in FEATURE_FLAGS})
        flags_files = file_set(flags_dst)
        default_files = file_set(default_render)

        optional = {
            "docs/us-oss-eligibility-matrix.md",
            ".claude/skills/om-fact-capture/SKILL.md",
            ".claude/skills/om-readiness/SKILL.md",
            ".claude/skills/om-staff-answer/SKILL.md",
            ".claude/skills/om-handover/SKILL.md",
            "docs/knowledge-layer-access.md",
            ".claude/commands/browse.md",
            ".claude/commands/nav-record.md",
            ".claude/commands/nav-replay.md",
            ".claude/agents/codex-adversarial.md",
            "mesh-contract.yaml.template",
        }
        assert not (optional & default_files), "default render leaked disabled features"
        assert optional <= flags_files, "all-flags render omitted enabled features"
        assert flags_files - default_files == optional


def test_pack_terminal_fixture_suite_is_not_rendered(default_render):
    """Producer parity fixtures need artifact trees that consumers do not ship."""
    assert not (default_render / "tests/test_session_terminal_callers.py").exists()
    assert (default_render / "scripts/session-unfinished-work-check.py").read_bytes() == (
        ROOT / "scripts/session-unfinished-work-check.py").read_bytes()


def test_rendered_release_workflow_ships_helper_without_pack_roster(default_render, branded_render, tmp_path):
    for mode, rendered in (("default", default_render), ("branded", branded_render)):
        planner = rendered / ".github/scripts/plan-pack-release.py"
        assert planner.is_file()
        assert (rendered / ".github/scripts/build-pack-release-metadata.py").is_file()
        assert not (rendered / "config/workflow-owner-approvals.json").exists()
        assert (rendered / "scripts/lib/release_subject.py").is_file()
        output = tmp_path / mode
        subprocess.run(
            [sys.executable, "-B", str(planner)], cwd=rendered, check=True, timeout=15,
            env=os.environ | {
                "PYTHONPATH": "scripts", "PACK_STANDING_ENABLED": "false",
                "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
                "GITHUB_OUTPUT": str(output),
            },
        )
        assert output.read_text().splitlines() == ["environment=release", "source_sha=", "archive_sha256="]


def test_cost_profile_lean_omits_measured_waste_callers(default_render):
    """cost_profile=lean drops the two callers measured as pure spend (L-3/L-7)
    while keeping the rest of the CI surface byte-identical to standard."""
    lean_only = {
        ".github/workflows/monitor-litellm.yml",
    }
    default_files = file_set(default_render)
    assert lean_only <= default_files, "standard profile must still ship the caller"
    assert ".github/workflows/mutation-testing-diff.yml" not in default_files, \
        "mutation-testing-diff was retired estate-wide and must not ship"
    with tempfile.TemporaryDirectory() as tmpdir:
        dst = Path(tmpdir) / "lean"
        dst.mkdir()
        render(dst, cost_profile="lean")
        lean_files = file_set(dst)
        assert not (lean_only & lean_files), "lean render leaked excluded callers"
        assert default_files - lean_files == lean_only


def test_rendered_readme_counts_match_rendered_tree():
    """Every advertised component count describes the selected render."""
    cases = [
        ({}, {"Hooks": 5, "Commands": 51, "Skills": 46, "Agents": 27,
              "Scripts": 74, "Husky": 3, "CI": 50, "Docs": 49}),
        ({flag: "true" for flag in FEATURE_FLAGS},
         {"Hooks": 5, "Commands": 54, "Skills": 50, "Agents": 28,
              "Scripts": 74, "Husky": 3, "CI": 50, "Docs": 51}),
        ({"cost_profile": "lean"},
         {"Hooks": 5, "Commands": 51, "Skills": 46, "Agents": 27,
              "Scripts": 74, "Husky": 3, "CI": 49, "Docs": 49}),
        ({"codex_review": "false"},
         {"Hooks": 5, "Commands": 51, "Skills": 46, "Agents": 27,
              "Scripts": 74, "Husky": 3, "CI": 42, "Docs": 49}),
        ({"isolation_profile": "strict"},
         {"Hooks": 5, "Commands": 51, "Skills": 46, "Agents": 27,
              "Scripts": 71, "Husky": 3, "CI": 38, "Docs": 49}),
        ({"isolation_profile": "strict", "cost_profile": "lean"},
         {"Hooks": 5, "Commands": 51, "Skills": 46, "Agents": 27,
              "Scripts": 71, "Husky": 3, "CI": 38, "Docs": 49}),
    ]

    def check(case):
        flags, expected = case
        with tempfile.TemporaryDirectory() as tmpdir:
            dst = Path(tmpdir) / "render"
            dst.mkdir()
            render(dst, **flags)
            readme = (dst / "README-STARTER-PACK.md").read_text(encoding="utf-8")
            locations = {
                "Hooks": (".claude/hooks", "files"),
                "Commands": (".claude/commands", "files"),
                "Skills": (".claude/skills", "dirs"),
                "Agents": (".claude/agents", "files"),
                "Scripts": ("scripts", "files"),
                "Husky": (".husky", "files"),
                "CI": (".github/workflows", "files"),
                "Docs": ("docs", "files"),
            }
            for label, count in expected.items():
                directory, unit = locations[label]
                entries = list((dst / directory).iterdir())
                actual = sum(p.is_dir() if unit == "dirs" else p.is_file() for p in entries)
                assert actual == count, f"test expectation drift for {label}"
                assert re.search(rf"\*\*{label}\*\*.*\({actual} {unit}\)", readme)

    # The independent Copier renders dominate this lane; parallelism preserves
    # the assertions while keeping each validation command inside its budget.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(cases)) as pool:
        list(pool.map(check, cases))


def test_validation_layout_distribution_boundary(default_render, branded_render):
    """Ship the opt-in installer/guide, without its Pack-only synthetic suite."""
    for rendered in (default_render, branded_render):
        for rel in ("scripts/install-agent-validation.py", "docs/agent-validation-layout.md"):
            assert (rendered / rel).read_bytes() == (ROOT / rel).read_bytes()
        assert not (rendered / "scripts/tests/test_agent_validation_layout.py").exists()
        for pack_only in ("scripts/tests/test_source_scope_boundary.py", "scripts/tests/test_source_projection.py",
                          "scripts/lib/source_projection.py", "scripts/lib/source_executor.py",
                          "scripts/tests/test_source_executor.py", "docs/source-only-execution.md",
                          "scripts/source-adapter-probe.py", "scripts/tests/test_source_adapter_probe.py"):
            assert not (rendered / pack_only).exists()
        assert not (rendered / "tests/test_assessment_sast_failure.py").exists()
        # The existing default validation bundle remains available to callers.
        assert (rendered / "scripts/tests/test_agent_check.py").is_file()


def test_subscription_guest_distribution_boundary(default_render, branded_render):
    """Ship the accepted guest closure, without its Pack-only test command."""
    paths = (
        "scripts/ci/codex_automation_adapter.py", "scripts/ci/codex_automation_context.py",
        "scripts/ci/codex_subscription_text.py", "scripts/ci/codex_text_response.py",
        "scripts/ci/codex_review_models.py", "scripts/lib/subscription_guest.py",
        "scripts/lib/agent_capabilities.py", "scripts/run-pr-classifier.py",
        "scripts/run-specialists.py", "scripts/run-broad-agents.py", "scripts/run-judge.py",
    )
    for rendered in (default_render, branded_render):
        for relative in paths:
            assert (rendered / relative).read_bytes() == (ROOT / relative).read_bytes()
        assert not (rendered / "tests/test_codex_automation_adapter.py").exists()
        config = json.loads((rendered / "config/agent-checks.json").read_text())
        assert "subscription-automation-text-contract" not in {c["id"] for c in config["checks"]}

def test_source_scope_distribution_holds_before_reads_and_preserves_legacy_failure(tmp_path, default_render, branded_render):
    """Actual rendered code holds opaque bytes; absent scope still executes checks."""
    for rendered in (default_render, branded_render):
        for relative in ("scripts/agent-check.py", "scripts/install-agent-validation.py",
                         "scripts/qa/finalise-gate.py", "schemas/source-scope-policy.v1.schema.json",
                         "docs/source-scope-boundary.md"):
            assert (rendered / relative).read_bytes() == (ROOT / relative).read_bytes()

    owner = tmp_path / "synthetic-owner"
    (owner / "src").mkdir(parents=True)
    (owner / "config").mkdir()
    (owner / ".ai").mkdir()
    (owner / "opaque").mkdir()
    (owner / "src/value.py").write_text("value = 1\n")
    (owner / "opaque/sentinel.bin").write_bytes(b"synthetic opaque fixture\n")
    (owner / ".gitignore").write_text(".ai/agent-checks/\n")
    config = {"schema_version": 1, "base": "origin/main", "environments": [],
              "checks": [{"id": "existing-failure", "paths": ["src/*"],
                          "commands": [[sys.executable, "-c", "raise SystemExit(17)"]]}]}
    (owner / "config/agent-checks.json").write_text(json.dumps(config))
    # Only synthetic files enter this real Git repository. No ambient Git routes
    # or credentials are needed for either the metadata probe or failing check.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1"})
    for args in (("init", "-q"), ("config", "user.name", "Synthetic Fixture"),
                 ("config", "user.email", "fixture@example.invalid"), ("add", "."),
                 ("-c", "commit.gpgsign=false", "commit", "-qm", "Synthetic source"),
                 ("update-ref", "refs/remotes/origin/main", "HEAD")):
        subprocess.run(["git", *args], cwd=owner, env=env, check=True, capture_output=True, timeout=30)
    (owner / "src/value.py").write_text("value = 2\n")
    runner = default_render / "scripts/agent-check.py"
    legacy = subprocess.run([sys.executable, "-B", str(runner), "--repo-root", str(owner), "--no-cache"],
                            cwd=owner, env=env, capture_output=True, text=True, timeout=30)
    assert legacy.returncode == 1, legacy.stdout + legacy.stderr
    receipt = json.loads((owner / ".ai/agent-checks/receipt.json").read_text())
    assert receipt["outcome"] == "failed"
    (owner / ".ai/source-scope-policy.json").write_text("deliberately unreadable as policy content")
    wrapper = r"""
import importlib.util,sys
from pathlib import Path
runner,root=map(Path,sys.argv[1:3])
def audit(event,args):
    if event == 'open' and isinstance(args[0],(str,bytes)):
        if Path(args[0]).absolute().is_relative_to(root):
            raise AssertionError('owner bytes opened before source-scope refusal')
sys.addaudithook(audit)
spec=importlib.util.spec_from_file_location('rendered_boundary_runner',runner)
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
raise SystemExit(module.main(['--repo-root',str(root),'--no-cache']))
"""
    held = subprocess.run([sys.executable, "-B", "-c", wrapper, str(runner), str(owner)],
                          cwd=owner, env=env, capture_output=True, text=True, timeout=30)
    assert held.returncode == 4, held.stdout + held.stderr
    assert "AGENT-CHECK-SOURCE-SCOPE-HELD" in held.stderr
    assert json.loads((owner / ".ai/agent-checks/receipt.json").read_text()) == receipt


def test_release_capability_distribution_boundary(default_render, branded_render):
    """Ship runtime readers, omit pack maintenance, and run a consumer check."""
    paths = (
        "docs/agent-assisted-ci.md",
        "scripts/ci/agent-ci-qualification.py",
        "scripts/ci/agent_ci_contracts.py",
        "scripts/ci/agent_ci_state.py",
        "docs/coordinated-releases.md",
        "docs/contracts/component-map.md",
        "docs/contracts/integration-admission.md",
        "config/component-map.example.json",
        "schemas/component-map.v1.schema.json",
        "scripts/ci/component_map.py",
        "scripts/ci/integration_admission.py",
        "schemas/release-manifest.v1.schema.json",
        "schemas/release-manifest.v2.schema.json",
        "schemas/release-source-policy.v1.schema.json",
        "schemas/release-adoption.v1.schema.json",
        ".github/actions/component-impact/action.yml",
        ".github/actions/validate-release-manifest/action.yml",
        ".github/actions/validate-release-manifest/release_manifest.py",
        ".github/actions/validate-release-manifest/release_state.py",
        ".github/actions/validate-release-manifest/github_approval.py",
    )
    for rendered in (default_render, branded_render):
        for rel in paths:
            assert (rendered / rel).read_bytes() == (ROOT / rel).read_bytes()
        maintenance_paths = list((ROOT / "scripts/tests").glob("test_release_*.py"))
        # Finalise-gate assertions are maintainer-only too: the portable
        # six-file installer does not ship that optional QA helper.
        assert ROOT / "scripts/tests/test_release_validation_gate.py" in maintenance_paths
        maintenance_paths += list((ROOT / "scripts/tests/fixtures").glob("release-manifest.v*.json"))
        maintenance_paths.append(ROOT / "scripts/tests/fixtures/release-manifest.c435.py")
        registry_cases = list((ROOT / "tests").glob("_registry_cases_*.py"))
        assert registry_cases, "the registry case inventory must not become vacuous"
        maintenance_paths += registry_cases
        maintenance_paths += [ROOT / path for path in ("scripts/ci/native_owner_recipe.py",
                              ".github/workflows/native-owner-recipe.yml", "docs/native-owner-recipe.md",
                              "tests/test_native_owner_recipe.py")]
        assert maintenance_paths, "the pack maintenance inventory must not become vacuous"
        for path in maintenance_paths:
            assert not (rendered / path.relative_to(ROOT)).exists()
        config = json.loads((rendered / "config/agent-checks.json").read_text())
        assert all(c["id"] not in {"release-manifest-contract", "feature-controls", "feature-controls-distribution", "assessment-sast-failure-contract", "subscription-automation-text-contract", "registry-bootstrap-contract", "source-qualification-contract", "native-owner-recipe-contract", "installer-layout-contract", "watch-continuity-contract"} for c in config["checks"])
        assert all(e["id"] not in {"release-contract-python", "feature-controls-python"} for e in config["environments"])
        fixture = ROOT / "scripts/tests/fixtures/release-manifest.v1.json"
        release_id = json.loads(fixture.read_text())["release_id"]
        validator = rendered / ".github/actions/validate-release-manifest/release_manifest.py"
        result = subprocess.run(
            [sys.executable, str(validator), "--manifest", str(fixture),
             "--expected-release-id", release_id, "--dry-run"],
            cwd=rendered, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "authority=none" in result.stdout
        vector_fixture = ROOT / "scripts/tests/fixtures/release-manifest.v2.json"
        vector_id = json.loads(vector_fixture.read_text())["release_id"]
        vector_result = subprocess.run(
            [sys.executable, str(validator), "--manifest", str(vector_fixture),
             "--expected-release-id", vector_id, "--dry-run"],
            cwd=rendered, capture_output=True, text=True, timeout=30,
        )
        assert vector_result.returncode == 0, vector_result.stdout + vector_result.stderr
        assert "authority=none" in vector_result.stdout
        # Rendered consumers receive the opt-in reader/schema, without adopting
        # any actual owner's foreign source grant or provider credentials.
        policy_program = """
import copy, json, runpy, sys
r = runpy.run_path(sys.argv[1])
value = json.load(open(sys.argv[2]))['subject']
value['profile_version'] = 'exact-code-v1'
source = {'repo':'shared-fixture/runner-image','sha':'7'*40,'tree':'8'*40}
policy = {'schema_version':1,'repo':'example/product','entity':'example',
          'control_sha':'b'*40,'capability_sha':'c'*40,'profile_version':'exact-code-v1',
          'allowed_code_sources':[source]}
value['components'][0]['source'] = copy.deepcopy(source)
value['policy_sha256'] = r['digest'](policy)
value['qualifications'][0]['tested_subject_sha256'] = r['digest'](r['qualification_subject'](value))
record = r['prepare'](value, schema_version=2, trusted_source_policy=policy)
assert r['validate'](record, trusted_source_policy=policy) == record
try:
    r['validate'](record)
except r['ManifestError']:
    pass
else:
    raise AssertionError('default consumer reader admitted foreign source')
value['databases'][0]['source'] = copy.deepcopy(source)
value['qualifications'][0]['tested_subject_sha256'] = r['digest'](r['qualification_subject'](value))
try:
    r['prepare'](value, schema_version=2, trusted_source_policy=policy)
except r['ManifestError']:
    pass
else:
    raise AssertionError('consumer reader admitted foreign database')
"""
        policy_result = subprocess.run(
            [sys.executable, "-c", policy_program, str(validator), str(vector_fixture)],
            cwd=rendered, capture_output=True, text=True, timeout=30,
        )
        assert policy_result.returncode == 0, policy_result.stdout + policy_result.stderr
        # Exercise the same discovery seam that previously collected the leaked
        # vector tests, then positively run an intentionally portable unit test.
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        discovery = subprocess.run(
            [sys.executable, "-c", "import unittest; suite=unittest.TestLoader().discover('scripts/tests', pattern='test_release_*.py'); assert suite.countTestCases() == 0"],
            cwd=rendered, capture_output=True, text=True, timeout=30, env=env,
        )
        assert discovery.returncode == 0, discovery.stdout + discovery.stderr
        portable = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "scripts/tests",
             "-p", "test_agent_check.py", "-k", "test_execute_and_reuse_only_identical_candidate", "-q"],
            cwd=rendered, capture_output=True, text=True, timeout=30, env=env,
        )
        assert portable.returncode == 0, portable.stdout + portable.stderr
        assert "Ran 1 test" in portable.stderr, "the positive consumer smoke must execute"


def test_component_map_rendered_install_upgrade_repeat_and_downgrade(tmp_path):
    """Upgrade real rendered consumers, repeat without drift and revert to the prior pin."""
    old_ref = "4b0295e4f85ab9b62f9b498f53394c04e1d77d3c"
    fixture_old = "v99.0.0"
    fixture_new = "v99.0.1"
    fixtures = ROOT / "scripts/tests/fixtures/component-map"
    shapes = ("simple-app", "workspace", "api-worker", "mobile-client", "validation-only")
    template = tmp_path / "template"
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    def template_git(*args):
        result = subprocess.run(["git", "-C", str(template), *args], env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, f"template git {args}: {result.stdout}{result.stderr}"
        return result.stdout.strip()

    clone = subprocess.run(
        ["git", "clone", "--quiet", "--no-hardlinks", str(ROOT), str(template)],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert clone.returncode == 0, clone.stdout + clone.stderr
    template_git("tag", fixture_old, old_ref)
    template_git("tag", fixture_new, "HEAD")

    old_render = tmp_path / "old-render"
    render_old = subprocess.run(
        [sys.executable, "-m", "copier", "copy", "--defaults", "--quiet", f"--vcs-ref={fixture_old}", str(template), str(old_render)],
        capture_output=True, text=True, timeout=180,
    )
    assert render_old.returncode == 0, render_old.stdout + render_old.stderr
    assert not (old_render / "scripts/ci/component_map.py").exists()

    def exercise(name):
        project = tmp_path / f"consumer-{name}"
        shutil.copytree(old_render, project)

        def git(*args):
            result = subprocess.run(["git", *args], cwd=project, env=env, capture_output=True, text=True, timeout=60)
            assert result.returncode == 0, f"{name} git {args}: {result.stdout}{result.stderr}"
            return result.stdout.strip()

        def copier(*args):
            result = subprocess.run(
                [sys.executable, "-m", "copier", *args],
                cwd=project, env=env, capture_output=True, text=True, timeout=180,
            )
            assert result.returncode == 0, f"{name} copier {args}: {result.stdout}{result.stderr}"

        def component_cli(*args):
            result = subprocess.run(
                [sys.executable, "scripts/ci/component_map.py", *map(str, args)],
                cwd=project, env=env, capture_output=True, text=True, timeout=30,
            )
            assert result.returncode == 0, f"{name} component map {args}: {result.stdout}{result.stderr}"

        git("init", "-q", "-b", "main")
        git("add", ".")
        git("commit", "-qm", "old render")
        old_answers = (project / ".copier-answers.yml").read_bytes()

        copier("update", "--defaults", "--quiet", f"--vcs-ref={fixture_new}")
        script = project / "scripts/ci/component_map.py"
        assert script.exists()
        git("add", ".")
        git("commit", "-qm", "upgrade pack")
        upgrade_commit = git("rev-parse", "HEAD")

        fixture = fixtures / name
        (project / "config").mkdir(exist_ok=True)
        shutil.copy2(fixture / "component-map.json", project / "config/component-map.json")
        if (fixture / "contracts").is_dir():
            shutil.copytree(fixture / "contracts", project / "contracts", dirs_exist_ok=True)
        map_path = project / "config/component-map.json"
        generated_path = project / "config/integration-admission.json"
        component_cli("compile", "--root", project, "--map", map_path, "--output", generated_path)
        component_cli("validate", "--root", project, "--map", map_path,
                      "--generated", generated_path, "--check-generated")
        git("add", ".")
        git("commit", "-qm", "adopt component map")

        copier("update", "--defaults", "--quiet", f"--vcs-ref={fixture_new}")
        assert git("status", "--porcelain") == "", f"{name}: repeat upgrade produced a diff"

        git("revert", "--no-edit", upgrade_commit)
        assert not script.exists(), f"{name}: rollback retained the new runtime"
        assert map_path.exists(), f"{name}: rollback discarded project-owned map state"
        assert generated_path.exists(), f"{name}: rollback discarded project-owned generated evidence"
        assert (project / ".copier-answers.yml").read_bytes() == old_answers
        assert git("status", "--porcelain") == ""
        return name

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(shapes)) as pool:
        assert sorted(pool.map(exercise, shapes)) == sorted(shapes)


def test_security_audit_tests_run_in_rendered_consumers(default_render, branded_render):
    """Portable evidence checks run without the pack's excluded build artifacts."""
    for rendered in (default_render, branded_render):
        assert not (rendered / "pack.manifest.yml").exists()
        before = file_set(rendered)
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_security_audit_evidence.py"],
            cwd=rendered, capture_output=True, text=True, timeout=30,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert re.search(r"\b\d+ passed, 1 skipped\b", result.stdout)
        assert file_set(rendered) == before, "consumer checks must preserve shared render fixtures"


def test_brand_answers_match_overlays(branded_render, default_render):
    """Load .copier-answers.yml and verify brand fields match .brand/*.yml."""
    for render_dir, mode in [(branded_render, "branded"), (default_render, "unbranded")]:
        answers_file = render_dir / ".copier-answers.yml"
        answers = yaml.safe_load(answers_file.read_text())

        overlay = yaml.safe_load((ROOT / ".brand" / f"{mode}.yml").read_text())
        brand_values = overlay.get("brand", {})

        for key in ("ecosystem_name", "attribution_line", "org_name"):
            expected = brand_values.get(key, "")
            actual = answers.get(key, "")
            assert actual == expected, (
                f"{mode}: {key} mismatch. "
                f"Expected '{expected}', got '{actual}'"
            )


def test_branded_attribution(branded_render, default_render):
    """Verify branded canary.md has attribution; default does not."""
    branded_canary = branded_render / ".claude" / "commands" / "canary.md"
    assert branded_canary.exists(), "branded canary.md missing"
    branded_text = branded_canary.read_text()
    assert "Based on proven patterns from the Manolii ecosystem." in branded_text, (
        "branded canary.md missing expected attribution"
    )

    default_canary = default_render / ".claude" / "commands" / "canary.md"
    assert default_canary.exists(), "default canary.md missing"
    default_text = default_canary.read_text()
    assert "Manolii" not in default_text, "default canary.md contains 'Manolii'"
    assert "{{" not in default_text, "default canary.md contains unrendered Jinja"


@pytest.mark.parametrize("base_ref", ["origin/trunk", "master"])
def test_agent_validation_base_uses_owner_ref(tmp_path, default_render, base_ref):
    """A real rendered CLI plans correctly with remote or local owner refs."""
    canonical = json.loads((ROOT / "config/agent-checks.json").read_text())
    canonical["checks"] = [c for c in canonical["checks"] if c["id"] not in {"release-manifest-contract", "feature-controls", "feature-controls-distribution", "assessment-sast-failure-contract", "subscription-automation-text-contract", "registry-bootstrap-contract", "source-qualification-contract", "native-owner-recipe-contract", "installer-layout-contract", "watch-continuity-contract"}]
    canonical["environments"] = [e for e in canonical["environments"] if e["id"] not in {"release-contract-python", "feature-controls-python"}]
    pack_only_paths = {"scripts/tests/test_source_scope_boundary.py", "scripts/tests/test_source_projection.py",
                       "scripts/lib/source_projection.py", "scripts/lib/source_executor.py",
                       "scripts/tests/test_source_executor.py", "docs/source-only-execution.md",
                       ".github/workflows/plugin-eval-gate.yml", "scripts/source-adapter-probe.py",
                       "scripts/tests/test_source_adapter_probe.py"}
    pack_only_commands = [["python3", "-m", "unittest", "discover", "-s", "scripts/tests", "-p", name, "-v"]
                          for name in ("test_source_scope_boundary.py", "test_source_projection.py", "test_source_executor.py",
                                       "test_source_adapter_probe.py")]
    owner_check = next(check for check in canonical["checks"] if check["id"] == "agent-validation-contract")
    owner_check["paths"] = [path for path in owner_check["paths"] if path not in pack_only_paths]
    owner_check["commands"] = [command for command in owner_check["commands"] if command not in pack_only_commands]
    owner_check["tools"] = [tool for tool in owner_check["tools"] if tool not in {"bwrap", "cc"}]
    assert owner_check["tools"] == ["python", "git"]
    assert owner_check["commands"] == [["python3", "scripts/sync-agent-validation.py", "--check"],
                                        ["python3", "-m", "unittest", "discover", "-s", "scripts/tests", "-p", "test_agent_check.py", "-v"]]
    assert json.loads((default_render / "config/agent-checks.json").read_text()) == canonical
    dst = tmp_path / "custom-integration"
    render(dst, agent_validation_base=base_ref)
    assert json.loads((dst / "config/agent-checks.json").read_text()) == {**canonical, "base": base_ref}
    assert not (dst / "config/agent-checks.json.jinja").exists()
    env = runpy.run_path(str(ROOT / "scripts/agent-check.py"))["git_environment"]()
    branch = base_ref.removeprefix("origin/")
    for args in (("init", "-q", "--initial-branch=" + branch),
                 ("config", "user.email", "fixture@example.invalid"),
                 ("config", "user.name", "Fixture"), ("add", "."),
                 ("commit", "-qm", "rendered integration fixture")):
        subprocess.run(["git", *args], cwd=dst, env=env, check=True, capture_output=True)
    expected = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=dst, env=env, text=True).strip()
    if base_ref.startswith("origin/"):
        subprocess.run(["git", "update-ref", "refs/remotes/" + base_ref, "HEAD"],
                       cwd=dst, env=env, check=True)
    else:
        assert not subprocess.check_output(["git", "remote"], cwd=dst, env=env).strip()
    policy = dst / "docs/agent-validation.md"
    policy.write_text(policy.read_text() + "\nFixture policy change.\n")
    result = subprocess.run([sys.executable, "scripts/agent-check.py", "--plan"],
                            cwd=dst, env=env, check=True, capture_output=True, text=True)
    plan = json.loads(result.stdout)
    assert plan["base"] == expected
    assert plan["paths"] == ["docs/agent-validation.md"]
    policy_check = next(c for c in canonical["checks"] if c["id"] == "agent-validation-contract")
    assert [c["commands"] for c in plan["checks"]] == [policy_check["commands"]]


@pytest.mark.parametrize("has_native_lock", [True, False])
def test_skip_if_exists_contract(has_native_lock):
    """Verify _skip_if_exists in copier.yml and behavioural guarantee."""
    copier_config = yaml.safe_load((ROOT / "copier.yml").read_text())
    skip_if_exists = set(copier_config.get("_skip_if_exists", []))

    expected = {"CLAUDE.md", ".claude/model-routing.json", ".claude/mcp.json", ".claude/hooks/session-start.sh", ".ai/repo-context.yaml", ".github/CODEOWNERS", "ai-manifest.yaml", "config/agent-checks.json", "scripts/ci/codex-review-worker.json", "scripts/ci/codex-automation-worker.json",
                # QA framework owner config + host hook files (docs/qa-framework.md)
                "config/qa.json", ".cursor/hooks.json", ".codex/hooks.json",
                ".githooks/pre-push"}
    assert skip_if_exists == expected, (
        f"_skip_if_exists mismatch.\n"
        f"Expected: {expected}\n"
        f"Got: {skip_if_exists}"
    )

    # Behavioural test: local file survives overwrite
    with tempfile.TemporaryDirectory() as tmpdir:
        dst = Path(tmpdir)
        render(dst)

        # Write sentinel to a skip_if_exists file
        claude_file = dst / "CLAUDE.md"
        claude_file.write_text("LOCAL\n")
        session_hook = dst / ".claude/hooks/session-start.sh"
        session_hook.write_text("#!/bin/sh\necho LOCAL\n")
        recipes = dst / "config/agent-checks.json"
        recipes.write_text('{"owner": "local"}\n')
        manifest = dst / "ai-manifest.yaml"
        manifest.write_text('requires: [{plugin: platform/framework, ref: "1.14.0"}]\n')
        codeowners = dst / ".github/CODEOWNERS"
        codeowners.write_text("* @local/reviewers\n")
        native_lock = dst / ".ai/native-guidance-lock.json"
        if has_native_lock:
            native_lock.write_text('{"ref":"1.14.0","resolved_version":"1.14.0"}\n')
        else:
            native_lock.unlink(missing_ok=True)
        settings = dst / ".claude/settings.json"
        settings.write_text("{}\n")
        review_policy = dst / "scripts/ci/codex-review-worker.json"
        review_policy.write_text('{"enabled":true,"identity":"instance-owned-fixture"}\n')

        # Re-render with --overwrite
        cmd = [
            sys.executable,
            "-m",
            "copier",
            "copy",
            "--defaults",
            "--quiet",
            "--overwrite",
            "--vcs-ref=HEAD",
            "--data=agent_validation_base=origin/trunk",
            str(ROOT),
            str(dst),
        ]
        subprocess.run(cmd, check=True)

        # Sentinel should survive
        assert review_policy.read_text() == '{"enabled":true,"identity":"instance-owned-fixture"}\n'
        assert claude_file.read_text() == "LOCAL\n"
        assert session_hook.read_text() == "#!/bin/sh\necho LOCAL\n"
        assert recipes.read_text() == '{"owner": "local"}\n'
        assert manifest.read_text() == 'requires: [{plugin: platform/framework, ref: "1.14.0"}]\n'
        assert codeowners.read_text() == "* @local/reviewers\n"
        if has_native_lock:
            assert native_lock.read_text() == '{"ref":"1.14.0","resolved_version":"1.14.0"}\n'
        else:
            assert not native_lock.exists()
        # The lifecycle migration is deliberately outside the instance-owned
        # hook, so an update still wires cleanup for existing consumers.
        assert "guard_check.py --clear-session-unfreezes" in settings.read_text()
        assert review_policy.read_text() == '{"enabled":true,"identity":"instance-owned-fixture"}\n'
        assert claude_file.read_text() == "LOCAL\n", "CLAUDE.md was overwritten"

        # But other files should be updated
        agents_file = dst / ".claude" / "agents" / "architecture-impact.md"
        assert agents_file.exists(), "AGENTS.md-like file missing after overwrite"


def test_scaffold_does_not_copy_maintainer_native_receipt(default_render):
    """Native installation evidence is created by the consumer's resolver."""
    assert not (default_render / ".ai/native-guidance-lock.json").exists()


@pytest.mark.parametrize("has_native_lock", [True, False])
def test_copier_update_preserves_consumer_native_receipt_state(tmp_path, has_native_lock):
    """An actual local tagged-template update preserves optional native adoption."""
    template = tmp_path / "template"
    template.mkdir()
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
           "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}

    def git_at(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], env=env)

    # The fixture contains only source-owned configuration and dependency state;
    # no install hooks, network remotes, workflows or runtime services are used.
    paths = ("copier.yml", ".copier-answers.yml.jinja", "ai-manifest.yaml", ".ai/native-guidance-lock.json")
    for name in paths:
        target = template / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git_at(ROOT, "show", f"2bea23fcaf4d976c30bd8f499cd209649f361867:{name}"))
    git_at(template, "init", "-b", "main")
    git_at(template, "add", ".")
    git_at(template, "commit", "-m", "Fixture old template")
    git_at(template, "tag", "v1.0.0")
    destination = tmp_path / "consumer"
    subprocess.run([sys.executable, "-m", "copier", "copy", "--defaults", "--quiet",
                    "--vcs-ref=v1.0.0", str(template), str(destination)], check=True, env=env)
    lock = destination / ".ai/native-guidance-lock.json"
    if not has_native_lock:
        lock.unlink()
    original_lock = lock.read_bytes() if has_native_lock else None
    original_manifest = (destination / "ai-manifest.yaml").read_bytes()
    git_at(destination, "init", "-b", "main")
    git_at(destination, "add", ".")
    git_at(destination, "commit", "-m", "Fixture consumer adoption state")
    for name in paths:
        (template / name).write_bytes((ROOT / name).read_bytes())
    git_at(template, "add", ".")
    git_at(template, "commit", "-m", "Fixture new template")
    git_at(template, "tag", "v2.0.0")
    subprocess.run([sys.executable, "-m", "copier", "update", "--defaults", "--quiet",
                    "--vcs-ref=v2.0.0"], cwd=destination, check=True, env=env)
    assert (destination / "ai-manifest.yaml").read_bytes() == original_manifest
    assert (lock.read_bytes() if lock.exists() else None) == original_lock
    answers = yaml.safe_load((destination / ".copier-answers.yml").read_text())
    assert answers["_commit"] == "v2.0.0"
    assert not list(destination.rglob("*.rej"))


def test_exec_bits_preserved(default_render):
    """All executable template files keep their executable bit in rendered output."""
    skip_parts = {".git", "__pycache__", "releases", "dist", ".brand"}
    not_shipped = {"scripts/render-pack.py", "tests/test_copier_render.py", "copier.yml"}
    checked = 0
    for src in ROOT.rglob("*"):
        if not src.is_file() or not os.access(src, os.X_OK):
            continue
        rel = src.relative_to(ROOT)
        if any(part in skip_parts for part in rel.parts):
            continue
        if rel.as_posix() in not_shipped:
            continue
        rendered = default_render / rel
        if not rendered.exists():
            continue  # flag-gated file disabled in the default render
        assert os.access(rendered, os.X_OK), f"{rel} lost its executable bit"
        checked += 1
    # Non-vacuity floor: hooks, githooks, husky and setup scripts are executable
    assert checked >= 5, f"only {checked} executable files verified — test went vacuous"


def test_wrapper_matches_direct_copier():
    """Render via render-pack.py wrapper and compare to direct copier.copy."""
    wrapper_script = ROOT / "scripts" / "render-pack.py"
    if not wrapper_script.exists():
        pytest.skip("render-pack.py missing")

    with tempfile.TemporaryDirectory() as tmpdir:
        direct_dst = Path(tmpdir) / "direct"
        direct_dst.mkdir()
        render(direct_dst)
        direct_files = file_set(direct_dst)

        # Build direct file → sha256 map
        direct_map = {}
        for relpath in direct_files:
            fpath = direct_dst / relpath
            direct_map[relpath] = file_sha(fpath)

        # Render via wrapper
        wrapper_dst = Path(tmpdir) / "wrapper"
        wrapper_dst.mkdir()
        cmd = [
            sys.executable,
            str(wrapper_script),
            "--mode",
            "unbranded",
            "--output",
            str(wrapper_dst),
            "--force",
        ]
        subprocess.run(cmd, check=True)
        wrapper_files = file_set(wrapper_dst)

        # Build wrapper file → sha256 map
        wrapper_map = {}
        for relpath in wrapper_files:
            fpath = wrapper_dst / relpath
            wrapper_map[relpath] = file_sha(fpath)

        # Compare
        assert direct_files == wrapper_files, (
            f"File set mismatch.\n"
            f"Only in direct: {direct_files - wrapper_files}\n"
            f"Only in wrapper: {wrapper_files - direct_files}"
        )

        assert direct_map == wrapper_map, (
            f"File content mismatch (SHA256).\n"
            f"Mismatched files: "
            f"{sorted([p for p in direct_files if direct_map.get(p) != wrapper_map.get(p)])}"
        )


def test_pack_components_contract(default_render):
    """Verify pack-components.yml schema and default instance contract."""
    pack_file = default_render / "pack-components.yml"
    assert pack_file.exists(), "pack-components.yml missing"

    data = yaml.safe_load(pack_file.read_text())

    # Schema version
    assert data.get("schema_version") == 1, f"schema_version: expected 1, got {data.get('schema_version')}"

    # Instance fields
    instance = data.get("instance", {})
    assert instance.get("name") == "your-instance", f"instance.name: expected 'your-instance', got '{instance.get('name')}'"
    assert instance.get("doppler_config") == "prd", f"instance.doppler_config: expected 'prd', got '{instance.get('doppler_config')}'"

    # Required secrets (default: no OSS routing or mesh telemetry)
    required_secrets = instance.get("required_secrets", {})
    github_secrets = required_secrets.get("github", [])
    assert github_secrets == ["ANTHROPIC_API_KEY"], (
        f"required_secrets.github: expected direct-provider credential, got {github_secrets}"
    )

    doppler_secrets = required_secrets.get("doppler", {})
    doppler_keys = doppler_secrets.get("keys", [])
    assert doppler_keys == [], f"required_secrets.doppler.keys: expected [], got {doppler_keys}"

    fly_secrets = required_secrets.get("fly", [])
    assert fly_secrets == [], f"required_secrets.fly: expected [], got {fly_secrets}"

    # Repo vars (default: none)
    repo_vars = instance.get("repo_vars", [])
    assert repo_vars == [], f"instance.repo_vars: expected [], got {repo_vars}"

    # Components
    components = data.get("components", {})
    litellm_proxy = components.get("litellm_proxy", {})
    assert litellm_proxy.get("enabled") is False, (
        f"components.litellm_proxy.enabled: expected False, got {litellm_proxy.get('enabled')}"
    )


def test_pack_components_flags(tmp_path):
    """Verify pack-components.yml with oss_routing and mesh_telemetry flags."""
    dst = tmp_path / "flags_render"
    dst.mkdir()
    render(dst, oss_routing="true", mesh_telemetry="true", codex_adversarial="true")

    pack_file = dst / "pack-components.yml"
    assert pack_file.exists(), "pack-components.yml missing"

    data = yaml.safe_load(pack_file.read_text())
    instance = data.get("instance", {})
    required_secrets = instance.get("required_secrets", {})

    # Repo vars should include both flags
    repo_vars = instance.get("repo_vars", [])
    assert set(repo_vars) == {"LITELLM_PROXY_URL", "MESH_INVOCATION_URL"}, (
        f"instance.repo_vars: expected {{'LITELLM_PROXY_URL', 'MESH_INVOCATION_URL'}}, got {set(repo_vars)}"
    )

    # GitHub secrets
    github_secrets = required_secrets.get("github", [])
    expected_github = {"DOPPLER_SERVICE_TOKEN_LITELLM", "FLY_API_TOKEN", "LITELLM_MASTER_KEY"}  # ANTHROPIC_API_KEY not required on the proxy plane
    assert set(github_secrets) == expected_github, (
        f"required_secrets.github: expected {expected_github}, got {set(github_secrets)}"
    )

    # Doppler keys
    doppler_secrets = required_secrets.get("doppler", {})
    doppler_keys = doppler_secrets.get("keys", [])
    expected_doppler = {"LITELLM_MASTER_KEY", "MESH_BEARER_AGENT"}
    assert set(doppler_keys) == expected_doppler, (
        f"required_secrets.doppler.keys: expected {expected_doppler}, got {set(doppler_keys)}"
    )

    # Fly secrets
    fly_secrets = required_secrets.get("fly", [])
    assert fly_secrets == ["LITELLM_MASTER_KEY"], (
        f"required_secrets.fly: expected ['LITELLM_MASTER_KEY'], got {fly_secrets}"
    )

    # Components
    components = data.get("components", {})
    litellm_proxy = components.get("litellm_proxy", {})
    assert litellm_proxy.get("enabled") is True, (
        f"components.litellm_proxy.enabled: expected True, got {litellm_proxy.get('enabled')}"
    )


def test_native_codex_agent_does_not_impose_static_review_credentials(tmp_path):
    """Native MCP onboarding must not require the unrelated worker's old token."""
    dst = tmp_path / "native_codex_render"
    render(dst, codex_adversarial="true")
    required = yaml.safe_load((dst / "pack-components.yml").read_text())["instance"]["required_secrets"]
    assert required["github"] == ["ANTHROPIC_API_KEY"]
    assert required["doppler"]["keys"] == []
    assert (dst / ".claude/agents/codex-adversarial.md").exists()
    for workflow in ["codex-pr-review.yml", "codex-security-diff-scan.yml", "codex-review-worker.yml"]:
        content = (dst / ".github/workflows" / workflow).read_text()
        assert "DOPPLER_TOKEN_CODEX" not in content
        assert "OPENAI_API_KEY" not in content


def test_otel_endpoint_answer(tmp_path):
    """Verify .claude/settings.json OTEL_EXPORTER_OTLP_ENDPOINT contract."""
    # Telemetry render (langfuse_telemetry on) should have the Langfuse endpoint
    telemetry_dst = tmp_path / "telemetry"
    telemetry_dst.mkdir()
    render(telemetry_dst, langfuse_telemetry="true")
    default_settings = telemetry_dst / ".claude" / "settings.json"
    assert default_settings.exists(), ".claude/settings.json missing in telemetry render"

    default_content = json.loads(default_settings.read_text())
    default_otel = default_content.get("env", {}).get("OTEL_EXPORTER_OTLP_ENDPOINT")
    assert default_otel == "https://us.cloud.langfuse.com/api/public/otel", (
        f"default OTEL_EXPORTER_OTLP_ENDPOINT: expected Langfuse URL, got '{default_otel}'"
    )

    # Fresh render with custom otel_endpoint
    custom_dst = tmp_path / "custom_otel"
    custom_dst.mkdir()
    render(custom_dst, otel_endpoint="https://otel.example.com/v1", langfuse_telemetry="true")

    custom_settings = custom_dst / ".claude" / "settings.json"
    assert custom_settings.exists(), ".claude/settings.json missing in custom render"

    custom_content = json.loads(custom_settings.read_text())
    custom_otel = custom_content.get("env", {}).get("OTEL_EXPORTER_OTLP_ENDPOINT")
    assert custom_otel == "https://otel.example.com/v1", (
        f"custom OTEL_EXPORTER_OTLP_ENDPOINT: expected custom URL, got '{custom_otel}'"
    )
    assert "langfuse" not in custom_otel.lower(), (
        f"custom OTEL_EXPORTER_OTLP_ENDPOINT contains 'langfuse': {custom_otel}"
    )


def test_verify_secrets_cli(tmp_path):
    """Verify scripts/first-run-setup.py --verify-secrets contract."""
    # Render with oss_routing=true (requires LITELLM_MASTER_KEY)
    oss_dst = tmp_path / "oss_render"
    oss_dst.mkdir()
    render(oss_dst, oss_routing="true")

    # Run without LITELLM_MASTER_KEY in env — should fail with returncode 2
    env_without_key = {k: v for k, v in os.environ.items() if k != "LITELLM_MASTER_KEY"}
    result = subprocess.run(
        [sys.executable, "scripts/first-run-setup.py", "--verify-secrets"],
        check=False,
        cwd=oss_dst,
        capture_output=True,
        text=True,
        env=env_without_key,
    )
    assert result.returncode == 2, (
        f"Expected returncode 2 (missing key), got {result.returncode}.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    assert "LITELLM_MASTER_KEY" in result.stdout, (
        f"Expected 'LITELLM_MASTER_KEY' in stdout, got: {result.stdout}"
    )

    # Run with LITELLM_MASTER_KEY=test-value — should succeed with returncode 0
    env_with_key = {**env_without_key, "LITELLM_MASTER_KEY": "test-value"}
    result = subprocess.run(
        [sys.executable, "scripts/first-run-setup.py", "--verify-secrets"],
        check=False,
        cwd=oss_dst,
        capture_output=True,
        text=True,
        env=env_with_key,
    )
    assert result.returncode == 0, (
        f"Expected returncode 0 (all keys present), got {result.returncode}.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )

    # Default render (no oss_routing) should require no doppler keys — should succeed with returncode 0
    default_dst = tmp_path / "default_verify"
    default_dst.mkdir()
    render(default_dst)

    result = subprocess.run(
        [sys.executable, "scripts/first-run-setup.py", "--verify-secrets"],
        check=False,
        cwd=default_dst,
        capture_output=True,
        text=True,
        env=env_without_key,
    )
    assert result.returncode == 0, (
        f"Expected returncode 0 (default render has no doppler keys), got {result.returncode}.\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


def test_claude_hooks_render_includes_handler_and_event(default_render):
    settings = json.loads((default_render / ".claude" / "settings.json").read_text())
    assert "InstructionsLoaded" in settings["hooks"]
    handler = default_render / "scripts" / "instruction-load-audit.py"
    verifier = default_render / "scripts" / "verify-instruction-load-audit.py"
    assert handler.is_file() and os.access(handler, os.X_OK)
    assert verifier.is_file()
    ignore = (default_render / ".gitignore").read_text()
    assert "instruction-loads.jsonl" in ignore
    assert ".ai/memory/*.lock" in ignore
    canary = json.loads((default_render / "config" / "instruction-load-canary.json").read_text())
    assert canary["requirements"][0]["path"] == "CLAUDE.md"
    command = settings["hooks"]["InstructionsLoaded"][0]["hooks"][0]["command"]
    assert "instruction-load-audit.py" in command
    assert handler.exists()


def test_claude_hooks_false_does_not_claim_host_event(tmp_path):
    dst = tmp_path / "no-claude"
    dst.mkdir()
    render(dst, claude_hooks="false")
    settings = json.loads((dst / ".claude" / "settings.json").read_text())
    assert "InstructionsLoaded" not in settings.get("hooks", {})
    docs = (dst / "docs" / "instruction-load-observability.md").read_text()
    assert "Codex and Cursor do not emit this event" in docs
    agents = (dst / "AGENTS.md").read_text()
    assert "do not invent one" in agents


TELEMETRY_ENV = {
    "CLAUDE_CODE_ENABLE_TELEMETRY", "OTEL_METRICS_EXPORTER", "OTEL_TRACES_EXPORTER",
    "OTEL_LOGS_EXPORTER", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_PROTOCOL",
}
STRICT_EXCLUDED = {
    "tests/test_codex_review_workflows.py",
    "tests/test_codex_automation_request.py",
    ".github/workflows/codex-pr-review.yml",
    ".github/workflows/codex-security-diff-scan.yml",
    ".github/workflows/codex-review-worker.yml",
    ".github/workflows/muse-fallback-review-reusable.yml",
    ".github/workflows/codex-review-recovery.yml",
    ".github/workflows/codex-automation-request.yml",
    ".github/workflows/codex-automation-worker.yml",
    ".github/workflows/codex-review-requeue.yml",
    "scripts/ci/codex-automation-worker.json",
    "scripts/ci/codex-automation-runtime/Dockerfile",
    ".github/workflows/setup-env-secret.yml",
    ".github/workflows/dependabot-manual-automerge.yml",
    ".github/workflows/monitor-litellm.yml",
    ".github/workflows/publish-litellm-product-release.yml",
    "deploy/litellm-proxy/config.yaml",
    "scripts/setup-litellm.sh",
    "config/litellm-effective-config.example.yaml",
    "config/litellm-product-profile.example.json",
    "scripts/build-litellm-product-asset.py",
    "scripts/render-litellm-product-profile.py",
    "tests/test_litellm_product_asset.py",
    "tests/test_render_litellm_product_profile.py",
    "scripts/tests/test_dependabot_manual_automerge.py",
    "tests/test_openrouter_retention_policy.py",
}


@pytest.fixture(scope="session")
def strict_render(tmp_path_factory):
    dst = tmp_path_factory.mktemp("strict")
    render(dst, isolation_profile="strict")
    return dst


def test_unregistered_projects_get_explicit_consumer_context_identity(default_render, strict_render):
    """The pack's .ai/repo-context.yaml names Manolii-org/ai-starter-pack; an
    unregistered instance must neither inherit it nor omit its own owner."""
    assert (ROOT / ".ai/repo-context.yaml").is_file()
    for rendered in (default_render, strict_render):
        context = yaml.safe_load((rendered / ".ai/repo-context.yaml").read_text())
        assert context["schema_version"] == 1
        assert context["repo"] == f"your-org/{rendered.name}"
        assert context["universe"] == "unregistered"
        assert context["ip_owner"] == "your-org"
        assert context["front_door"] == "README-STARTER-PACK.md"
        assert context["commands"]
        assert context["authority"]
        assert context["boundaries"]
        manifest = yaml.safe_load((rendered / "ai-manifest.yaml").read_text())
        assert manifest["universe"] == "unregistered"


def test_registered_render_generates_consumer_context_identity(tmp_path):
    """A registered ecosystem project gets its own context, not the pack identity."""
    dst = tmp_path / "registered"
    dst.mkdir()
    render(dst, org_name="Manolii-org", code_owner="@example/maintainers")
    context = yaml.safe_load((dst / ".ai/repo-context.yaml").read_text())
    assert context["schema_version"] == 1
    assert context["repo"] == f"Manolii-org/{dst.name}"
    assert context["universe"] == "manolii"
    assert context["ip_owner"] == "Manolii Pty Ltd"
    assert context["front_door"] == "README-STARTER-PACK.md"
    assert set(context) <= {
        "schema_version", "repo", "universe", "ip_owner", "purpose", "front_door",
        "capabilities", "commands", "authority", "boundaries",
    }
    manifest = yaml.safe_load((dst / "ai-manifest.yaml").read_text())
    assert manifest["universe"] == "manolii"
    codeowners = (dst / ".github/CODEOWNERS").read_text()
    assert "* @example/maintainers" in codeowners
    assert "@adrian-patty" not in codeowners


def test_blank_code_owner_does_not_invent_review_assignment(tmp_path):
    dst = tmp_path / "ownerless"
    dst.mkdir()
    render(dst, org_name="Manolii-org")
    assert not (dst / ".github/CODEOWNERS").exists()


@pytest.mark.parametrize("owned_path", [".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"])
def test_update_keeps_consumer_codeowners_authoritative(tmp_path, owned_path):
    """GitHub reads .github/, then root, then docs/: an update must not add a file that wins."""
    dst = tmp_path / "owned"
    dst.mkdir()
    render(dst, org_name="Manolii-org")
    owned = dst / owned_path
    owned.parent.mkdir(parents=True, exist_ok=True)
    owned.write_text("* @local/reviewers\n")
    subprocess.run([
        sys.executable, "-m", "copier", "copy", "--defaults", "--quiet", "--overwrite",
        "--vcs-ref=HEAD", "--data=org_name=Manolii-org", str(ROOT), str(dst),
    ], check=True)
    present = [p for p in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS") if (dst / p).exists()]
    assert present == [owned_path]
    assert owned.read_text() == "* @local/reviewers\n"


@pytest.mark.parametrize("owner", ["@valid\n*", "@", "@org/", "@/team", "@org/team/extra"])
def test_code_owner_rejects_malformed_owner_shapes(tmp_path, owner):
    dst = tmp_path / "bad-owner"
    dst.mkdir()
    cmd = [
        sys.executable, "-m", "copier", "copy", "--defaults", "--quiet",
        "--vcs-ref=HEAD", "--data=org_name=Manolii-org",
        f"--data=code_owner={owner}", str(ROOT), str(dst),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode != 0
    assert "code_owner must be empty or one GitHub owner" in result.stderr + result.stdout


def test_registered_context_is_consumer_owned_on_update(tmp_path):
    dst = tmp_path / "registered-owned"
    dst.mkdir()
    render(dst, org_name="Manolii-org")
    context = dst / ".ai/repo-context.yaml"
    context.write_text("schema_version: 1\nrepo: example/local-customisation\n")
    subprocess.run([
        sys.executable, "-m", "copier", "copy", "--defaults", "--quiet", "--overwrite",
        "--vcs-ref=HEAD", "--data=org_name=Manolii-org", str(ROOT), str(dst),
    ], check=True)
    assert context.read_text() == "schema_version: 1\nrepo: example/local-customisation\n"


def test_telemetry_keys_follow_the_flag(default_render, tmp_path):
    """Telemetry env + otelHeadersHelper only when langfuse_telemetry is on."""
    default = json.loads((default_render / ".claude/settings.json").read_text())
    assert not TELEMETRY_ENV & set(default["env"])
    assert "otelHeadersHelper" not in default
    # Everything else in the standard profile is unchanged.
    assert default["skipDangerousModePermissionPrompt"] is True
    assert default["permissions"]["defaultMode"] == "bypassPermissions"
    assert default["permissions"]["allow"]
    dst = tmp_path / "telemetry"
    dst.mkdir()
    render(dst, langfuse_telemetry="true")
    on = json.loads((dst / ".claude/settings.json").read_text())
    assert TELEMETRY_ENV <= set(on["env"])
    assert on["otelHeadersHelper"] == "scripts/otel-langfuse-headers.sh"
    assert {k: v for k, v in on.items() if k not in ("env", "otelHeadersHelper")} == \
        {k: v for k, v in default.items() if k not in ("env", "otelHeadersHelper")}


@pytest.mark.parametrize("render_fixture", ["default_render", "strict_render"])
def test_rendered_test_suite_collects(render_fixture, request):
    """A pack-only test that ships into a render aborts the instance's whole
    pytest run at collection (tests/test_devin_meta_plugin.py did, v1.23.0
    cycle). Collection must succeed in every profile."""
    dst = request.getfixturevalue(render_fixture)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=dst, capture_output=True, text=True, timeout=600,
        # The renders are shared session fixtures: leave no __pycache__ behind
        # for the file-set comparisons in other tests.
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    errors = [line for line in proc.stdout.splitlines() if line.startswith("ERROR ")]
    assert not errors, "\n".join(errors)
    # A conftest import error reports on stderr with a nonzero exit and no
    # `ERROR ` line on stdout (CodeRabbit review, PR #247).
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert "tests/test_devin_meta_plugin.py" not in proc.stdout


def test_strict_settings_are_hooks_and_deny_only(strict_render, default_render):
    strict = json.loads((strict_render / ".claude/settings.json").read_text())
    default = json.loads((default_render / ".claude/settings.json").read_text())
    assert set(strict) == {"permissions", "hooks"}
    assert strict["permissions"] == {"deny": default["permissions"]["deny"]}
    assert strict["hooks"] == default["hooks"]


def test_strict_excludes_manolii_coupled_files(strict_render, default_render):
    default_files = file_set(default_render)
    strict_files = file_set(strict_render)
    assert STRICT_EXCLUDED <= default_files
    assert not STRICT_EXCLUDED & strict_files
    assert not any(f.startswith(("deploy/litellm-proxy/", "litellm-product/")) for f in strict_files)
    removed = default_files - strict_files
    assert removed <= STRICT_EXCLUDED | {f for f in default_files
                                         if f.startswith(("deploy/litellm-proxy/", "litellm-product/"))}
    answers = yaml.safe_load((strict_render / ".copier-answers.yml").read_text())
    assert answers["isolation_profile"] == "strict" and answers["codex_review"] is False
    components = yaml.safe_load((strict_render / "pack-components.yml").read_text())
    assert components["instance"]["isolation_profile"] == "strict"


def test_strict_readme_does_not_point_at_unrendered_proxy_assets(strict_render, default_render):
    """Codex review, PR #238: strict renders must not instruct users to run or
    read the LiteLLM files the strict profile excludes."""
    strict = (strict_render / "README-STARTER-PACK.md").read_text()
    for ref in ("setup-litellm.sh", "litellm-product/README.md", "deploy/litellm-proxy",
                "config/litellm-product-profile.example.json"):
        assert ref not in strict, ref
    assert "isolation_profile=strict" in strict
    default = (default_render / "README-STARTER-PACK.md").read_text()
    assert "bash scripts/setup-litellm.sh" in default and "deploy/litellm-proxy/" in default


def test_standard_keeps_codex_review_unless_opted_out(default_render, tmp_path):
    codex = {".github/workflows/codex-pr-review.yml", ".github/workflows/codex-security-diff-scan.yml",
             ".github/workflows/codex-review-worker.yml", ".github/workflows/codex-review-recovery.yml",
             ".github/workflows/codex-review-requeue.yml",
             ".github/workflows/muse-fallback-review-reusable.yml"}
    codex.add("tests/test_codex_review_workflows.py")
    codex.add("tests/test_codex_automation_request.py")
    # The subscription automation producer/controller depend on the review runtime.
    codex |= {".github/workflows/codex-automation-request.yml", ".github/workflows/codex-automation-worker.yml",
              "scripts/ci/codex-automation-worker.json", "scripts/ci/codex-automation-runtime/Dockerfile"}
    assert codex <= file_set(default_render)
    dst = tmp_path / "nocodex"
    dst.mkdir()
    render(dst, codex_review="false")
    assert file_set(default_render) - file_set(dst) == codex


@pytest.mark.parametrize("flag", ["oss_routing", "kl_integration", "langfuse_telemetry", "mesh_telemetry",
                                  "codex_review"])
def test_strict_refuses_manolii_hosted_services(tmp_path, flag):
    with pytest.raises(subprocess.CalledProcessError):
        render(tmp_path / "bad", isolation_profile="strict", **{flag: "true"})


def test_executor_pack_recipe_renders_without_linux_consumer_dependencies():
    """Plain Jinja smoke; separate Copier checks bind actual candidate bytes."""
    from jinja2 import Environment, FileSystemLoader, StrictUndefined

    environment = Environment(loader=FileSystemLoader(ROOT), undefined=StrictUndefined)
    environment.filters["from_json"] = json.loads
    template = environment.get_template("config/agent-checks.json.jinja")
    owner = json.loads((ROOT / "config/agent-checks.json").read_text())
    command = ["python3", "-m", "unittest", "discover", "-s", "scripts/tests", "-p", "test_source_executor.py", "-v"]
    assert command in owner["checks"][0]["commands"]
    assert owner["checks"][0]["tools"] == ["python", "git", "bwrap", "cc"]
    # Fingerprint the actual fixed binaries used by the reviewed executor/tests,
    # rather than a same-named executable earlier on an unrelated PATH.
    runner = runpy.run_path(str(ROOT / "scripts/agent-check.py"))
    assert runner["TOOLS"]["bwrap"] == ["/usr/bin/bwrap", "--version"]
    assert runner["TOOLS"]["cc"] == ["/usr/bin/cc", "--version"]
    # 11 accepted owner checks plus this train's pack-only subscription contract.
    assert len(owner["checks"]) == 12
    assert "subscription-automation-text-contract" in {check["id"] for check in owner["checks"]}
    assert {"installer-layout-contract", "native-owner-recipe-contract", "source-qualification-contract"} <= {
        check["id"] for check in owner["checks"]
    }
    assert len(owner["environments"]) == 3
    for base in ("origin/trunk", "master"):
        rendered = json.loads(template.render(agent_validation_base=base))
        assert rendered["base"] == base
        assert {"installer-layout-contract", "native-owner-recipe-contract", "source-qualification-contract"}.isdisjoint(
            check["id"] for check in rendered["checks"]
        )
        assert "release-contract-python" not in {e["id"] for e in rendered["environments"]}
        portable = rendered["checks"][0]
        assert portable["id"] == "agent-validation-contract"
        assert portable["tools"] == ["python", "git"]
        assert portable["commands"] == [
            ["python3", "scripts/sync-agent-validation.py", "--check"],
            ["python3", "-m", "unittest", "discover", "-s", "scripts/tests", "-p", "test_agent_check.py", "-v"],
        ]
        assert not any("source_executor" in item or "source_projection" in item for item in portable["paths"])
        assert "docs/source-only-execution.md" not in portable["paths"]
        assert ".github/workflows/plugin-eval-gate.yml" not in portable["paths"]
        assert all("bwrap" not in check.get("tools", []) and "cc" not in check.get("tools", [])
                   for check in rendered["checks"])
    copier = yaml.safe_load((ROOT / "copier.yml").read_text())
    for path in ("scripts/lib/source_executor.py", "scripts/tests/test_source_executor.py",
                 "docs/source-only-execution.md", "scripts/lib/source_projection.py",
                 "scripts/tests/test_source_projection.py", "scripts/tests/test_release_validation_gate.py",
                 "scripts/source-adapter-probe.py", "scripts/tests/test_source_adapter_probe.py"):
        assert path in copier["_exclude"]


def test_executor_native_linux_gate_declares_tools_and_preserves_qualification():
    """Missing capability exits incomplete; the actual tests have no success waiver."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/plugin-eval-gate.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["eval-gate"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 25  # measured 565-936 s; 15 cancelled healthy runs
    steps = {step.get("name"): step for step in job["steps"]}
    setup = steps["Install public Linux source-executor prerequisites"]
    assert 'apt-cache policy bubblewrap' in setup["run"]
    assert 'apt-cache policy build-essential' in setup["run"]
    assert '"bubblewrap=$bubblewrap_version" "build-essential=$build_version"' in setup["run"]
    assert "exit 2" in setup["run"]
    capability = steps["Verify Linux source-executor capability"]
    for token in ("--unshare-user", "--disable-userns", "--unshare-all", "--cap-drop ALL", "--clearenv", "exit 2"):
        assert token in capability["run"]
    execution = steps["Linux source-executor contracts"]
    assert execution["run"] == "python3 -m unittest discover -s scripts/tests -p test_source_executor.py -v"
    for step in (setup, capability, execution):
        assert "if" not in step
        assert "continue-on-error" not in step
        assert "|| true" not in step["run"]
    observation = steps["Observe public adapter subjects (not qualification)"]
    assert observation["run"] == "python3 scripts/source-adapter-probe.py"
    ordered = [step.get("name") for step in job["steps"]]
    assert ordered.index(observation["name"]) < ordered.index(execution["name"])
    assert "if" not in observation and "continue-on-error" not in observation
    # The established portable contract is still called independently.
    assert "test_agent_check.py" in steps["Local agent validation contract"]["run"]


@pytest.mark.parametrize("case,package,expected,message", [
    ("success", "", 0, ""),
    ("large-policy", "", 0, ""),
    ("update-fails", "", 2, "package metadata unavailable"),
    ("install-fails", "", 2, "prerequisite installation failed"),
] + [
    (case, package, 2, message)
    for case, message in (
        ("producer-fails", "prerequisite metadata query failed"),
        ("producer-fails-after-candidate", "prerequisite metadata query failed"),
        ("missing-candidate", "prerequisite candidate unavailable"),
        ("empty-candidate", "prerequisite candidate unavailable"),
        ("none-candidate", "prerequisite candidate unavailable"),
    )
    for package in ("bubblewrap", "build-essential")
])
def test_executor_public_linux_setup_consumes_metadata_and_fails_closed(tmp_path, case, package, expected, message):
    """Execute the real recipe with synthetic metadata; never run apt or sudo."""
    config = json.loads((ROOT / "config/agent-checks.json").read_text())
    release = next(check for check in config["checks"] if check["id"] == "release-manifest-contract")
    assert any("test_executor_public_linux_setup_consumes_metadata_and_fails_closed" in command[-1]
               for command in release["commands"] if "-k" in command)
    workflow = yaml.safe_load((ROOT / ".github/workflows/plugin-eval-gate.yml").read_text())
    setup = next(step["run"] for step in workflow["jobs"]["eval-gate"]["steps"]
                 if step.get("name") == "Install public Linux source-executor prerequisites")
    tools = tmp_path / "tools"
    tools.mkdir()
    calls = tmp_path / "calls"
    versions = {"bubblewrap": "0.12.0-1", "build-essential": "12.12"}
    if case == "large-policy":
        for name, version in versions.items():
            # More than a pipe buffer, with a later candidate that must not win.
            (tmp_path / name).write_text(
                f"{name}:\n  Candidate: {version}\n" + "  synthetic version-table row\n" * 300000
                + "  Candidate: 0.0-not-selected\n")
    scripts = {
        "sudo": r'''
printf 'sudo %s\n' "$*" >> "$SYNTHETIC_CALLS"
[ "$1" = -n ] && [ "$2" = apt-get ] || exit 41
case "$3" in
  update) [ "$SYNTHETIC_CASE" != update-fails ] ;;
  install)
    [ "$*" = '-n apt-get install --no-install-recommends -y bubblewrap=0.12.0-1 build-essential=12.12' ] || exit 42
    [ "$SYNTHETIC_CASE" != install-fails ] ;;
  *) exit 43 ;;
esac
''',
        "apt-cache": r'''
printf 'apt-cache %s\n' "$*" >> "$SYNTHETIC_CALLS"
[ "$1" = policy ] || exit 44
case "$2" in bubblewrap) version=0.12.0-1 ;; build-essential) version=12.12 ;; *) exit 45 ;; esac
if [ "$2" = "$SYNTHETIC_PACKAGE" ]; then
  case "$SYNTHETIC_CASE" in
    producer-fails) exit 23 ;;
    producer-fails-after-candidate) printf '  Candidate: %s\n' "$version"; exit 23 ;;
    missing-candidate) printf '  Installed: (none)\n'; exit 0 ;;
    empty-candidate) printf '  Candidate:\n'; exit 0 ;;
    none-candidate) printf '  Candidate: (none)\n'; exit 0 ;;
  esac
fi
if [ "$SYNTHETIC_CASE" = large-policy ]; then
  exec /bin/cat "$SYNTHETIC_POLICY_DIR/$2"
fi
printf '  Candidate: %s\n' "$version"
''',
        "dpkg-query": r'''
printf 'dpkg-query %s\n' "$*" >> "$SYNTHETIC_CALLS"
[ "$*" = '--show bubblewrap build-essential' ] || exit 46
''',
    }
    for name, program in scripts.items():
        path = tools / name
        path.write_text("#!/bin/sh\nset -eu\n" + program)
        path.chmod(0o700)
    environment = {key: os.environ[key] for key in ("HOME", "LANG") if key in os.environ}
    environment.update(PATH=str(tools) + os.pathsep + os.defpath,
                       SYNTHETIC_CASE=case, SYNTHETIC_PACKAGE=package,
                       SYNTHETIC_POLICY_DIR=str(tmp_path), SYNTHETIC_CALLS=str(calls))
    result = subprocess.run(["/bin/bash", "-c", setup], cwd=tmp_path, env=environment,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == expected, result.stdout + result.stderr
    recorded = calls.read_text()
    if expected == 0:
        assert "INCOMPLETE" not in result.stderr
        assert "sudo -n apt-get install --no-install-recommends -y bubblewrap=0.12.0-1 build-essential=12.12\n" in recorded
        assert "dpkg-query --show bubblewrap build-essential\n" in recorded
    else:
        assert message in result.stderr
        assert "dpkg-query" not in recorded
        assert ("sudo -n apt-get install" in recorded) == (case == "install-fails")


def test_watch_continuity_maintainer_fixture_never_ships(default_render, strict_render):
    for rendered in (default_render, strict_render):
        assert not (rendered / "tests/test_watch_pr_continuity.py").exists()
        command = rendered / ".claude/commands/watch-pr.md"
        assert command.is_file()
        assert (rendered / "scripts/pr-watch-observe.py").is_file()
        assert "original task" in command.read_text().lower()
