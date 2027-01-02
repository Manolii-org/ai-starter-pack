import copy
import glob
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "scripts/tests/fixtures/component-map"
SPEC = importlib.util.spec_from_file_location("component_map", ROOT / "scripts/ci/component_map.py")
component_map = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(component_map)


def copy_fixture(tmp_path, name):
    destination = tmp_path / name
    shutil.copytree(FIXTURES / name, destination)
    return destination


def load_fixture(root):
    return component_map.load_component_map(root / "component-map.json", root=root)


def test_shipped_schema_is_valid_and_accepts_synthetic_project_shapes():
    schema = json.loads((ROOT / "schemas/component-map.v1.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for fixture in sorted(FIXTURES.glob("*/component-map.json")):
        assert list(validator.iter_errors(json.loads(fixture.read_text()))) == []
    example = json.loads((ROOT / "config/component-map.example.json").read_text())
    assert list(validator.iter_errors(example)) == []
    assert component_map.validate_component_map(example, verify_pins=False)["components"]["app"]
    invalid = json.loads((FIXTURES / "simple-app/component-map.json").read_text())
    invalid["components"]["app"]["paths"] = ["../outside.py"]
    assert list(validator.iter_errors(invalid))


@pytest.mark.parametrize("name", ["simple-app", "workspace", "api-worker", "mobile-client", "validation-only"])
def test_fixture_shapes_validate_and_compile(tmp_path, name):
    root = copy_fixture(tmp_path, name)
    value = load_fixture(root)
    compiled = component_map.compile_integration_config(value)
    assert compiled["schema_version"] == 1
    assert compiled["surfaces"]
    assert "config/component-map.json" in compiled["global_invalidators"]
    assert "config/integration-admission.json" in compiled["global_invalidators"]


@pytest.mark.parametrize("name", ["simple-app", "workspace", "api-worker", "mobile-client", "validation-only"])
def test_project_shape_install_upgrade_repeat_and_downgrade(tmp_path, name):
    root = copy_fixture(tmp_path, name)
    config = root / "config"
    config.mkdir()
    map_path = config / "component-map.json"
    generated_path = config / "integration-admission.json"
    original_map = (root / "component-map.json").read_bytes()
    map_path.write_bytes(original_map)

    def compile_map():
        assert component_map.main([
            "compile", "--root", str(root), "--map", str(map_path),
            "--output", str(generated_path)
        ]) == 0

    def validate_map():
        assert component_map.main([
            "validate", "--root", str(root), "--map", str(map_path),
            "--generated", str(generated_path), "--check-generated"
        ]) == 0

    compile_map()
    validate_map()
    original_generated = generated_path.read_bytes()

    upgraded = json.loads(map_path.read_text())
    component = upgraded["components"][min(upgraded["components"])]
    component.setdefault("inputs", []).append("uv.lock")
    map_path.write_text(json.dumps(upgraded, indent=2, sort_keys=True) + "\n")
    compile_map()
    validate_map()
    upgraded_generated = generated_path.read_bytes()
    assert upgraded_generated != original_generated

    compile_map()
    assert generated_path.read_bytes() == upgraded_generated

    map_path.write_bytes(original_map)
    compile_map()
    validate_map()
    assert generated_path.read_bytes() == original_generated


def test_simple_app_default_shape_impact_and_release_evidence(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    report = component_map.build_impact(value, ["src/app.py"])
    assert report["blocked"] is False
    assert report["affected_components"] == ["app"]
    assert report["components"]["app"]["reasons"] == ["direct_path_match"]
    assert report["release_candidates"][0]["selection"] == "initial"
    assert report["release_candidates"][0]["deployment_targets"][0]["required_evidence"] == [
        "deploy-receipt", "smoke-pass"
    ]
    assert "Release evidence required for: app" in report["agent_context"]


def test_declared_input_selects_owning_simple_app(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    compiled = component_map.compile_integration_config(value)
    assert "pyproject.toml" in compiled["surfaces"]["app"]["paths"]

    report = component_map.build_impact(value, ["pyproject.toml"])
    assert report["unknown_files"] == []
    assert report["affected_components"] == ["app"]
    assert report["components"]["app"]["matched_files"] == ["pyproject.toml"]
    assert report["components"]["app"]["reasons"] == ["direct_path_match"]


def test_workspace_schema_change_expands_reverse_consumers_and_contracts(tmp_path):
    root = copy_fixture(tmp_path, "workspace")
    value = load_fixture(root)
    report = component_map.build_impact(value, ["packages/schema/index.ts"])
    assert report["affected_components"] == ["schema", "jobs", "web"]
    assert "contract:workspace-schema" in report["components"]["web"]["reasons"]
    assert "contract:workspace-schema" in report["components"]["jobs"]["reasons"]
    assert [item["component"] for item in report["release_candidates"]] == ["web"]
    assert report["release_candidates"][0]["selection"] == "dependent_evidence"
    compiled = component_map.compile_integration_config(value)
    assert compiled["surfaces"]["schema"]["invalidates"] == ["jobs", "web"]
    assert compiled["surfaces"]["web"]["depends_on"] == ["schema"]


def test_impact_closure_matches_existing_integration_admission_engine(tmp_path):
    root = copy_fixture(tmp_path, "workspace")
    value = load_fixture(root)
    compiled = component_map.compile_integration_config(value)
    integration = component_map._integration_module()
    for changed in (
        ["packages/schema/index.ts"],
        ["apps/web/src/page.tsx"],
        ["pnpm-lock.yaml"],
        ["apps/jobs/worker.ts", "unowned/file.txt"],
    ):
        expected, _ = integration.affected_surfaces(compiled, changed)
        report = component_map.build_impact(value, changed)
        assert set(report["affected_components"]) == expected


def test_compiled_and_handwritten_v1_configs_remain_readable(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    compiled = component_map.compile_integration_config(value)
    integration = component_map._integration_module()
    compiled_path = tmp_path / "compiled.json"
    compiled_path.write_text(component_map.formatted(compiled))
    assert integration.load_config(compiled_path)["surfaces"]["app"]["commands"] == [
        "python3 -m pytest"
    ]

    handwritten = {
        "schema_version": 1,
        "required_context": "Integration Admission",
        "surfaces": {
            "legacy": {
                "paths": ["legacy/**"],
                "commands": ["legacy-test"],
            }
        },
    }
    handwritten_path = tmp_path / "handwritten.json"
    handwritten_path.write_text(json.dumps(handwritten))
    loaded = integration.load_config(handwritten_path)
    assert integration.affected_surfaces(loaded, ["legacy/service.py"])[0] == {"legacy"}


def test_reusable_workflow_validates_map_without_changing_handwritten_adoption():
    workflow = (ROOT / ".github/workflows/integration-admission-reusable.yml").read_text()
    assert "component_map_path:" in workflow
    assert "scripts/ci/integration_admission.py" in workflow
    assert "scripts/ci/component_map.py" in workflow
    assert "--check-generated" in workflow
    assert "Emit report-only component impact evidence" in workflow
    assert "$/.github/actions/component-impact" in workflow
    assert "component_map_script: .integration-admission-pack/scripts/ci/component_map.py" in workflow
    assert "component-impact.json" in workflow
    assert "component-impact.md" in workflow
    assert "hand-written admission config remains supported" in workflow
    assert "de-adoption cannot be validated automatically" in workflow
    assert "SHADOW" in workflow

    action = (ROOT / ".github/actions/component-impact/action.yml").read_text()
    assert "GITHUB_STEP_SUMMARY" in action
    assert "python3 \"$COMPONENT_MAP_SCRIPT\" impact" in action
    action_script = yaml.safe_load(action)["runs"]["steps"][0]["run"]
    syntax = subprocess.run(["bash", "-n"], input=action_script, text=True, capture_output=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    parsed = yaml.safe_load(workflow)
    plan_steps = parsed["jobs"]["plan"]["steps"]
    names = [step.get("name", "") for step in plan_steps]
    validate_index = names.index("Validate candidate component map and generated config")
    impact_index = names.index("Emit report-only component impact evidence")
    planner_index = names.index("Plan admission")
    artifact_index = names.index("Upload component impact evidence")
    assert validate_index < impact_index < planner_index < artifact_index
    assert plan_steps[impact_index]["uses"] == "$/.github/actions/component-impact"
    assert plan_steps[impact_index]["with"]["component_map_script"] == ".integration-admission-pack/scripts/ci/component_map.py"
    assert plan_steps[impact_index]["if"] == "${{ steps.component-map.outputs.valid == 'true' }}"
    assert plan_steps[artifact_index]["if"] == plan_steps[impact_index]["if"]


def test_component_impact_action_script_executes_against_pinned_runtime(tmp_path):
    """Execute the composite step locally against the pinned trusted runtime."""
    project = copy_fixture(tmp_path, "simple-app")
    config = project / "config"
    config.mkdir()
    shutil.move(str(project / "component-map.json"), config / "component-map.json")
    scratch = project / ".integration-admission"
    scratch.mkdir()
    (scratch / "changed.json").write_text(json.dumps(["src/app.py"]))
    summary = project / "step-summary.md"
    summary.touch()
    metadata = yaml.safe_load((ROOT / ".github/actions/component-impact/action.yml").read_text())
    assert metadata["inputs"]["component_map_script"] == {
        "description": "Repository-relative trusted component-map runtime path.",
        "required": True,
    }
    step = metadata["runs"]["steps"][0]
    action_script = step["run"]
    env = {
        **os.environ,
        "COMPONENT_MAP_SCRIPT": str(ROOT / ".github/actions/component-impact/../../../scripts/ci/component_map.py"),
        "COMPONENT_MAP_PATH": "config/component-map.json",
        "CONFIG_PATH": "config/integration-admission.json",
        "CHANGED_FILES_JSON": ".integration-admission/changed.json",
        "OUTPUT_JSON": ".integration-admission/component-impact.json",
        "OUTPUT_MARKDOWN": ".integration-admission/component-impact.md",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", action_script],
        cwd=project, env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((scratch / "component-impact.json").read_text())
    assert report["affected_components"] == ["app"]
    assert report["components"]["app"]["reasons"] == ["direct_path_match"]
    markdown = (scratch / "component-impact.md").read_text()
    assert "direct_path_match" in markdown
    rendered = summary.read_text()
    assert "### Component impact" in rendered
    assert markdown in rendered


def test_component_impact_action_rejects_input_error_instead_of_stale_outputs(tmp_path):
    project = copy_fixture(tmp_path, "simple-app")
    config = project / "config"
    config.mkdir()
    shutil.move(str(project / "component-map.json"), config / "component-map.json")
    scratch = project / ".integration-admission"
    scratch.mkdir()
    (scratch / "changed.json").write_text(json.dumps([f"changed/{index}.py" for index in range(4097)]))
    (scratch / "component-impact.json").write_text('{"stale":true}\n')
    (scratch / "component-impact.md").write_text("stale\n")
    summary = project / "step-summary.md"
    summary.touch()
    metadata = yaml.safe_load((ROOT / ".github/actions/component-impact/action.yml").read_text())
    action_script = metadata["runs"]["steps"][0]["run"]
    env = {
        **os.environ,
        "COMPONENT_MAP_SCRIPT": str(ROOT / ".github/actions/component-impact/../../../scripts/ci/component_map.py"),
        "COMPONENT_MAP_PATH": "config/component-map.json",
        "CONFIG_PATH": "config/integration-admission.json",
        "CHANGED_FILES_JSON": ".integration-admission/changed.json",
        "OUTPUT_JSON": ".integration-admission/component-impact.json",
        "OUTPUT_MARKDOWN": ".integration-admission/component-impact.md",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", action_script],
        cwd=project, env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode != 0
    assert "did not produce fresh report outputs" in result.stdout + result.stderr
    assert not (scratch / "component-impact.json").exists()
    assert not (scratch / "component-impact.md").exists()


def test_api_worker_explicit_invalidation_and_pinned_external_contract(tmp_path):
    root = copy_fixture(tmp_path, "api-worker")
    value = load_fixture(root)
    compiled = component_map.compile_integration_config(value)
    assert compiled["surfaces"]["api"]["inputs"] == [
        "contracts/upstream-api.json", "services/api/pyproject.toml"
    ]
    assert compiled["surfaces"]["api"]["invalidates"] == ["worker"]
    report = component_map.build_impact(value, ["services/api/routes.py"])
    assert report["affected_components"] == ["api", "worker"]
    contract_report = component_map.build_impact(value, ["contracts/upstream-api.json"])
    assert contract_report["unknown_files"] == []
    assert contract_report["affected_components"] == ["api", "worker"]
    assert contract_report["components"]["api"]["reasons"] == ["direct_path_match"]
    assert "invalidated_by:api" in report["components"]["worker"]["reasons"]
    explanation = component_map.explain_report(report)
    assert "contract-test, smoke" in explanation
    assert "`api`" in explanation


def test_pinned_external_contract_digest_is_verified(tmp_path):
    root = copy_fixture(tmp_path, "api-worker")
    snapshot = root / "contracts/upstream-api.json"
    snapshot.write_text('{"changed":true}\n')
    with pytest.raises(component_map.ComponentMapError, match="digest mismatch"):
        load_fixture(root)
    snapshot.unlink()
    with pytest.raises(component_map.ComponentMapError, match="unreadable"):
        load_fixture(root)


def test_pinned_external_contract_rejects_symlink_indirection(tmp_path):
    root = copy_fixture(tmp_path, "api-worker")
    snapshot = root / "contracts/upstream-api.json"
    target = root / "contracts/real-upstream-api.json"
    target.write_bytes(snapshot.read_bytes())
    snapshot.unlink()
    snapshot.symlink_to("real-upstream-api.json")
    with pytest.raises(component_map.ComponentMapError, match="regular in-repository file"):
        load_fixture(root)


def test_map_json_rejects_links_and_bounds_actual_read(tmp_path, monkeypatch):
    root = copy_fixture(tmp_path, "simple-app")
    map_path = root / "component-map.json"
    target = root / "real-component-map.json"
    target.write_bytes(map_path.read_bytes())
    map_path.unlink()
    map_path.symlink_to(target.name)
    with pytest.raises(component_map.ComponentMapError, match="regular file"):
        load_fixture(root)

    map_path.unlink()
    map_path.write_text("{}")
    monkeypatch.setattr(component_map, "MAX_JSON_INPUT_BYTES", 1)
    with pytest.raises(component_map.ComponentMapError, match="exceeds 1 bytes"):
        load_fixture(root)


@pytest.mark.parametrize(("field", "value"), [
    ("working_directory", "C:/outside"),
    ("inputs", ["C:/outside"]),
])
def test_drive_qualified_paths_are_rejected_by_schema_and_validator(tmp_path, field, value):
    root = copy_fixture(tmp_path, "simple-app")
    bad = copy.deepcopy(load_fixture(root))
    bad["components"]["app"][field] = value
    schema = json.loads((ROOT / "schemas/component-map.v1.schema.json").read_text())
    assert list(Draft202012Validator(schema).iter_errors(bad))
    with pytest.raises(component_map.ComponentMapError, match="portable forward-slash relative paths"):
        component_map.validate_component_map(bad, root=root, verify_pins=False)


def test_literal_external_snapshot_glob_metacharacters_still_select_consumer(tmp_path):
    root = copy_fixture(tmp_path, "api-worker")
    original = root / "contracts/upstream-api.json"
    renamed = root / "contracts/upstream-api[v1].json"
    renamed.write_bytes(original.read_bytes())
    original.unlink()
    map_path = root / "component-map.json"
    declaration = json.loads(map_path.read_text())
    declaration["external_contracts"]["upstream-api"]["snapshot"] = "contracts/upstream-api[v1].json"
    map_path.write_text(json.dumps(declaration, indent=2, sort_keys=True) + "\n")

    value = load_fixture(root)
    compiled = component_map.compile_integration_config(value)
    escaped = glob.escape("contracts/upstream-api[v1].json")
    assert escaped in compiled["surfaces"]["api"]["inputs"]
    assert "contracts/upstream-api[v1].json" not in compiled["surfaces"]["api"]["inputs"]

    report = component_map.build_impact(value, ["contracts/upstream-api[v1].json"])
    assert report["unknown_files"] == []
    assert report["affected_components"] == ["api", "worker"]


def test_validation_bounds_untrusted_declaration_size(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    value["external_contracts"] = {
        f"contract-{index}": {"producer": "example/producer", "snapshot": "contract.json", "sha256": "0" * 64}
        for index in range(component_map.MAX_EXTERNAL_CONTRACTS + 1)
    }
    with pytest.raises(component_map.ComponentMapError, match="external_contracts exceeds"):
        component_map.validate_component_map(value, root=root, verify_pins=False)


def test_unknown_paths_block_or_select_all_by_owner_policy(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    report = component_map.build_impact(value, ["notes/readme.md"])
    assert report["blocked"] is True
    assert report["unknown_files"] == ["notes/readme.md"]

    validation_root = copy_fixture(tmp_path, "validation-only")
    validation_value = load_fixture(validation_root)
    validation_report = component_map.build_impact(validation_value, ["notes/readme.md"])
    assert validation_report["blocked"] is False
    assert validation_report["unknown_files"] == []
    assert validation_report["components"]["mobile"]["reasons"] == ["unknown_path_selects_all"]


def test_alias_resolution_and_duplicate_active_alias_rejection(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    report = component_map.build_impact(value, [], ["simpleweb"])
    assert report["affected_components"] == ["app"]
    assert report["components"]["app"]["reasons"] == ["explicit_selection"]

    rename_and_delete = component_map.build_impact(value, ["src/old-name.py", "src/new-name.py", "src/deleted.py"])
    assert rename_and_delete["blocked"] is False
    assert rename_and_delete["components"]["app"]["matched_files"] == [
        "src/deleted.py", "src/new-name.py", "src/old-name.py"
    ]

    changed = copy.deepcopy(value)
    changed["components"]["other"] = copy.deepcopy(changed["components"]["app"])
    changed["components"]["other"]["aliases"] = ["simpleweb"]
    with pytest.raises(component_map.ComponentMapError, match="duplicated"):
        component_map.validate_component_map(changed, root=root)


@pytest.mark.parametrize(
    ("field", "pattern"),
    [
        ("paths", "../outside.py"),
        ("paths", "/absolute.py"),
        ("inputs", "src\\\\input.py"),
        ("inputs", "src//input.py"),
    ],
)
def test_non_portable_path_patterns_fail_closed(tmp_path, field, pattern):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    value["components"]["app"][field] = [pattern]
    with pytest.raises(component_map.ComponentMapError, match="portable|canonical"):
        component_map.validate_component_map(value, root=root)


def test_impact_input_bounds_fail_closed(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    with pytest.raises(component_map.ComponentMapError, match="changed files exceed"):
        component_map.build_impact(value, [f"src/{index}.py" for index in range(component_map.MAX_CHANGED_FILES + 1)])
    with pytest.raises(component_map.ComponentMapError, match="stay inside"):
        component_map.build_impact(value, ["../outside.py"])


def test_dependency_cycle_unknown_reference_and_retired_contract_fail_closed(tmp_path):
    root = copy_fixture(tmp_path, "workspace")
    value = load_fixture(root)

    cyclic = copy.deepcopy(value)
    cyclic["components"]["schema"]["depends_on"] = ["web"]
    with pytest.raises(component_map.ComponentMapError, match="cycle"):
        component_map.validate_component_map(cyclic, root=root)

    missing = copy.deepcopy(value)
    missing["components"]["web"]["depends_on"] = ["missing"]
    with pytest.raises(component_map.ComponentMapError, match="unknown or retired"):
        component_map.validate_component_map(missing, root=root)

    retired = copy.deepcopy(value)
    retired["components"]["schema"]["lifecycle"] = "retired"
    retired["components"]["schema"]["deployment_targets"] = []
    with pytest.raises(component_map.ComponentMapError, match="unknown or retired|unknown contracts"):
        component_map.validate_component_map(retired, root=root)


def test_compile_is_byte_deterministic_across_worktrees(tmp_path):
    first = copy_fixture(tmp_path / "one", "api-worker")
    second = copy_fixture(tmp_path / "two", "api-worker")
    first_value = load_fixture(first)
    second_value = load_fixture(second)
    assert component_map.formatted(component_map.compile_integration_config(first_value)) == component_map.formatted(
        component_map.compile_integration_config(second_value)
    )
    first_report = component_map.build_impact(first_value, ["services/api/routes.py"])
    second_report = component_map.build_impact(second_value, ["services/api/routes.py"])
    assert component_map.formatted(first_report) == component_map.formatted(second_report)


def test_cli_compile_derives_generated_identity_from_output(tmp_path, monkeypatch):
    root = copy_fixture(tmp_path, "simple-app")
    monkeypatch.chdir(tmp_path)
    assert component_map.main([
        "compile", "--root", str(root), "--map", "component-map.json",
        "--output", "custom/generated.json"
    ]) == 0
    compiled = json.loads((root / "custom/generated.json").read_text())
    assert "custom/generated.json" in compiled["global_invalidators"]
    assert "config/integration-admission.json" not in compiled["global_invalidators"]


def test_stale_generated_copy_is_rejected(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)
    generated = root / "integration-admission.json"
    assert component_map.main([
        "compile", "--root", str(root), "--map", str(root / "component-map.json"),
        "--output", str(generated)
    ]) == 0
    assert json.loads(generated.read_text()) == component_map.compile_integration_config(
        value, map_path="component-map.json", generated_path="integration-admission.json"
    )
    assert component_map.main([
        "validate", "--root", str(root), "--map", str(root / "component-map.json"),
        "--generated", str(generated), "--check-generated"
    ]) == 0
    generated.write_text(generated.read_text().replace('"python3 -m pytest"', '"python3 -m pytest -q"'))
    assert component_map.main([
        "validate", "--root", str(root), "--map", str(root / "component-map.json"),
        "--generated", str(generated), "--check-generated"
    ]) == 2


def test_replay_matches_and_detects_stale_report(tmp_path, capsys):
    root = copy_fixture(tmp_path, "api-worker")
    value = load_fixture(root)
    report = component_map.build_impact(
        value, ["services/api/routes.py"], map_path="component-map.json"
    )
    report_path = root / "impact.json"
    report_path.write_text(component_map.formatted(report))
    assert component_map.main([
        "replay", "--root", str(root), "--map", str(root / "component-map.json"),
        "--report", str(report_path)
    ]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["replay"] == "matched"

    stale = copy.deepcopy(report)
    stale["validation_plan"][0]["commands"] = ["python3 -m pytest services/api -q"]
    report_path.write_text(component_map.formatted(stale))
    assert component_map.main([
        "replay", "--root", str(root), "--map", str(root / "component-map.json"),
        "--report", str(report_path)
    ]) == 2
    output = json.loads(capsys.readouterr().out)
    assert output["replay"] == "mismatch"
    assert "validation_plan" in output["differing_keys"]

    malformed = copy.deepcopy(report)
    malformed["input"]["selected_components"] = [1]
    report_path.write_text(component_map.formatted(malformed))
    assert component_map.main([
        "replay", "--root", str(root), "--map", str(root / "component-map.json"),
        "--report", str(report_path)
    ]) == 2
    assert "selected components" in capsys.readouterr().err


def test_cli_impact_writes_machine_report_and_explanation(tmp_path, monkeypatch):
    root = copy_fixture(tmp_path, "workspace")
    report_path = root / "impact.json"
    summary_path = root / "impact.md"
    monkeypatch.chdir(tmp_path)
    assert component_map.main([
        "impact", "--root", str(root), "--map", "component-map.json",
        "--changed-file", "packages/schema/index.ts", "--output", "impact.json",
        "--summary", "impact.md"
    ]) == 0
    report = json.loads(report_path.read_text())
    assert report["affected_components"] == ["schema", "jobs", "web"]
    assert "## Release candidates and evidence" in summary_path.read_text()
    rendered = component_map.main(["explain", "--report", str(report_path), "--output", str(root / "rendered.md")])
    assert rendered == 0
    assert (root / "rendered.md").read_text() == component_map.explain_report(report)


def test_init_writes_valid_single_component_map_and_refuses_overwrite(tmp_path):
    output = tmp_path / "config/component-map.json"
    args = [
        "init", "--output", str(output), "--organisation", "example-org",
        "--repository", "example/new-app", "--owner", "platform-team",
        "--path", "src/**", "--check", "python3 -m pytest"
    ]
    assert component_map.main(args) == 0
    value = json.loads(output.read_text())
    assert value["components"]["app"]["source"]["path"] == "."
    assert component_map.main(args) == 2


def test_source_repository_alias_collisions_and_external_shadowing_fail_closed(tmp_path):
    root = copy_fixture(tmp_path, "simple-app")
    value = load_fixture(root)

    bad_source = copy.deepcopy(value)
    bad_source["components"]["app"]["source"]["repository"] = "example/other"
    with pytest.raises(component_map.ComponentMapError, match="external contract"):
        component_map.validate_component_map(bad_source, root=root)

    collision = copy.deepcopy(value)
    collision["components"]["app"]["aliases"] = ["app"]
    with pytest.raises(component_map.ComponentMapError, match="collides"):
        component_map.validate_component_map(collision, root=root)

    null_targets = copy.deepcopy(value)
    null_targets["components"]["app"]["deployment_targets"] = None
    with pytest.raises(component_map.ComponentMapError, match="must not be null"):
        component_map.validate_component_map(null_targets, root=root)

    shadowed = copy.deepcopy(value)
    shadowed["external_contracts"] = {"upstream": {
        "producer": "example/upstream", "snapshot": "contracts/upstream.json",
        "sha256": hashlib.sha256(b"x").hexdigest(),
    }}
    shadowed["components"]["app"]["exports_contracts"] = ["upstream"]
    (root / "contracts").mkdir()
    (root / "contracts/upstream.json").write_text("x")
    with pytest.raises(component_map.ComponentMapError, match="both internal and external"):
        component_map.validate_component_map(shadowed, root=root)
