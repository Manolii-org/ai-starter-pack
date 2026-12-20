"""GitHub Actions secrets contract: checker, schema and change-time guard.

Standard: docs/gha-secrets-contract.md. Every fixture is synthetic; no test talks
to GitHub or Doppler (the online mode runs against a loopback stub).
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


guard = _load("gha_secrets_guard", "gha_secrets_guard.py")
checker = _load("check_gha_secret_contract", "check_gha_secret_contract.py")

MANIFEST = """\
version: 1
repo: acme/widgets
contract_doc: docs/secrets.md
doppler:
  workplace: acme
  repo_sync: {project: widgets-gha, config: prd}
secrets:
  GH_TOKEN: {class: repo, source: "${master.prd.AUTOMERGE_TOKEN}", purpose: "auto-merge"}
  DOPPLER_TOKEN_CI: {class: door-key, source: manual, purpose: "bootstrap"}
  PROD_DB_URL: {class: environment, environments: [production, production-auto], source: "widgets/prd"}
  LEGACY_KEY: {class: manual, source: manual, purpose: "vendor needs a pasted key"}
"""

CLEAN_WORKFLOW = """\
name: ci
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo "${{ secrets.GITHUB_TOKEN }}" > /dev/null
        env:
          GH_TOKEN: ${{ secrets.GH_TOKEN }}
          DOPPLER_TOKEN: ${{ secrets['DOPPLER_TOKEN_CI'] }}
  deploy:
    runs-on: ubuntu-latest
    environment: production
    steps:
      - run: ./deploy.sh
        env:
          DB: ${{ secrets.PROD_DB_URL }}
          LEGACY: ${{ secrets.LEGACY_KEY }}
"""


def make_repo(tmp_path: Path, workflows: dict[str, str] | None = None, manifest: str = MANIFEST) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "gha-secrets.yaml").write_text(manifest, encoding="utf-8")
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name, body in (workflows or {"ci.yml": CLEAN_WORKFLOW}).items():
        (wf / name).write_text(body, encoding="utf-8")
    return tmp_path


def make_in(tmp_path: Path, name: str, workflows: dict[str, str] | None = None, manifest: str = MANIFEST) -> Path:
    sub = tmp_path / name
    sub.mkdir()
    return make_repo(sub, workflows, manifest)


def run_offline(root: Path):
    findings, _ = checker.offline_check(root)
    return findings


def errors(findings) -> list[str]:
    return [f.rule for f in findings if f.level == "error"]


def init_git(root: Path, origin: str = "https://github.com/acme/widgets.git") -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "remote", "add", "origin", origin], cwd=root, check=True)


# ── offline checker ─────────────────────────────────────────────────────────


def test_clean_fixture_passes(tmp_path):
    findings = run_offline(make_repo(tmp_path))
    assert errors(findings) == []
    assert [f for f in findings if f.level == "warning"] == []


def test_cli_exit_codes_and_path_line(tmp_path, capsys):
    root = make_repo(tmp_path)
    assert checker.main(["--repo-root", str(root)]) == 0
    bad = CLEAN_WORKFLOW + "      - run: x\n        env:\n          Z: ${{ secrets.NOT_DECLARED }}\n"
    root2 = make_in(tmp_path, "second")
    (root2 / ".github" / "workflows" / "ci.yml").write_text(bad, encoding="utf-8")
    assert checker.main(["--repo-root", str(root2)]) == 1
    out = capsys.readouterr().out
    assert ".github/workflows/ci.yml:21: error: [undeclared-secret]" in out


def test_undeclared_secret_is_a_violation_with_line(tmp_path):
    wf = CLEAN_WORKFLOW.replace("LEGACY: ${{ secrets.LEGACY_KEY }}", "LEGACY: ${{ secrets.SURPRISE }}")
    findings = run_offline(make_repo(tmp_path, {"ci.yml": wf}))
    hits = [f for f in findings if f.rule == "undeclared-secret"]
    assert len(hits) == 1 and "SURPRISE" in hits[0].message
    assert hits[0].path == ".github/workflows/ci.yml" and hits[0].line == 18


def test_environment_class_without_environment_is_a_violation(tmp_path):
    wf = CLEAN_WORKFLOW.replace("    environment: production\n", "")
    findings = run_offline(make_repo(tmp_path, {"ci.yml": wf}))
    assert "environment-secret-without-environment" in errors(findings)


def test_environment_class_in_wrong_environment_is_a_violation(tmp_path):
    wf = CLEAN_WORKFLOW.replace("environment: production", "environment: staging")
    assert "environment-secret-wrong-environment" in errors(run_offline(make_repo(tmp_path, {"ci.yml": wf})))


def test_environment_mapping_form_and_second_listed_environment(tmp_path):
    wf = CLEAN_WORKFLOW.replace(
        "environment: production", "environment:\n      name: production-auto\n      url: https://example.test")
    assert errors(run_offline(make_repo(tmp_path, {"ci.yml": wf}))) == []


def test_dynamic_environment_expression(tmp_path):
    ok = CLEAN_WORKFLOW.replace(
        "environment: production",
        "environment: ${{ github.ref == 'refs/heads/main' && 'production' || 'staging' }}")
    assert errors(run_offline(make_in(tmp_path, "a", {"ci.yml": ok}))) == []
    unknown = CLEAN_WORKFLOW.replace("environment: production", "environment: ${{ inputs.target }}")
    findings = run_offline(make_in(tmp_path, "b", {"ci.yml": unknown}))
    assert errors(findings) == []
    assert "environment-unverifiable" in [f.rule for f in findings if f.level == "warning"]
    wrong = CLEAN_WORKFLOW.replace("environment: production", "environment: ${{ 'staging' }}")
    root = make_in(tmp_path, "c", {"ci.yml": wrong})
    assert "environment-secret-wrong-environment" in errors(run_offline(root))


def test_repo_class_without_reference_is_a_violation(tmp_path):
    manifest = MANIFEST.replace('source: "${master.prd.AUTOMERGE_TOKEN}"', "source: plain-text")
    assert "repo-class-without-reference" in errors(run_offline(make_repo(tmp_path, manifest=manifest)))


def test_repo_class_literal_needs_a_note(tmp_path):
    manifest = MANIFEST.replace('source: "${master.prd.AUTOMERGE_TOKEN}", purpose: "auto-merge"',
                                "source: literal, note: 'vendor value is not secret'")
    assert errors(run_offline(make_repo(tmp_path, manifest=manifest))) == []
    manifest = MANIFEST.replace('source: "${master.prd.AUTOMERGE_TOKEN}", purpose: "auto-merge"', "source: literal")
    assert "repo-class-without-reference" in errors(run_offline(make_in(tmp_path, "x", manifest=manifest)))


@pytest.mark.parametrize("old,new,rule", [
    ("class: door-key", "class: mystery", "manifest-class"),
    ("class: manual, source: manual, purpose: \"vendor needs a pasted key\"", "class: manual, source: manual",
     "manifest-purpose"),
    ("environments: [production, production-auto], ", "", "manifest-environments"),
    ("version: 1", "version: 2", "manifest-shape"),
    ("repo: acme/widgets", "repo: not-a-repo", "manifest-shape"),
    ("repo_sync: {project: widgets-gha, config: prd}", "repo_sync: null", "manifest-shape"),
])
def test_manifest_rules(tmp_path, old, new, rule):
    assert old in MANIFEST
    assert rule in errors(run_offline(make_repo(tmp_path, manifest=MANIFEST.replace(old, new))))


def test_unknown_manifest_keys_rejected(tmp_path):
    manifest = MANIFEST.replace("secrets:\n", "extra: 1\nsecrets:\n")
    assert "manifest-shape" in errors(run_offline(make_repo(tmp_path, manifest=manifest)))


def test_missing_manifest(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    assert errors(run_offline(tmp_path)) == ["manifest-missing"]


def test_comments_and_literals_are_not_reads(tmp_path):
    wf = CLEAN_WORKFLOW + (
        "  docs:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      # uses secrets.COMMENTED_OUT here\n"
        "      - run: echo 'secrets.IN_SHELL_TEXT'\n"
        "      - if: ${{ github.event_name == 'secrets.IN_LITERAL' }}\n        run: echo ok\n")
    assert errors(run_offline(make_repo(tmp_path, {"ci.yml": wf}))) == []


def test_multiline_block_scalar_line_numbers(tmp_path):
    wf = textwrap.dedent("""\
        on: push
        jobs:
          a:
            runs-on: x
            steps:
              - run: |
                  echo one
                  echo ${{ secrets.BLOCK_UNDECLARED }}
        """)
    hit = next(f for f in run_offline(make_repo(tmp_path, {"ci.yml": wf})) if f.rule == "undeclared-secret")
    assert hit.line == 8


def test_reusable_workflow_passthrough_and_interface(tmp_path):
    caller = textwrap.dedent("""\
        on: push
        jobs:
          call:
            uses: ./.github/workflows/callee.yml
            secrets:
              TOKEN_IN: ${{ secrets.GH_TOKEN }}
              DB_IN: ${{ secrets.PROD_DB_URL }}
              BAD_IN: ${{ secrets.UNDECLARED_PASSED }}
        """)
    callee = textwrap.dedent("""\
        on:
          workflow_call:
            secrets:
              TOKEN_IN: {required: true}
              DB_IN: {required: true}
        jobs:
          use:
            runs-on: x
            steps:
              - run: echo ${{ secrets.TOKEN_IN }} ${{ secrets.DB_IN }}
        """)
    findings = run_offline(make_repo(tmp_path, {"caller.yml": caller, "callee.yml": callee}))
    rules = errors(findings)
    # Callee interface names are exempt there; the caller's own reads are checked.
    assert rules.count("undeclared-secret") == 1
    assert "UNDECLARED_PASSED" in next(f.message for f in findings if f.rule == "undeclared-secret")
    # An environment-class secret passed from a caller job (which cannot set an environment) is repo scope.
    assert "environment-secret-without-environment" in rules


def test_secrets_inherit_and_dynamic_reads_warn(tmp_path):
    wf = textwrap.dedent("""\
        on: push
        jobs:
          call:
            uses: ./.github/workflows/other.yml
            secrets: inherit
          dyn:
            runs-on: x
            steps:
              - run: echo ${{ secrets[matrix.name] }} ${{ toJSON(secrets) }}
        """)
    root = make_repo(tmp_path, {"ci.yml": wf})
    warnings = [f.rule for f in run_offline(root) if f.level == "warning"]
    assert "inherit-secrets" in warnings and warnings.count("dynamic-secret-reference") == 2
    assert checker.main(["--repo-root", str(root)]) == 0
    assert checker.main(["--repo-root", str(root), "--strict"]) == 1


def test_composite_action_reads_are_scanned(tmp_path):
    root = make_repo(tmp_path)
    action = root / ".github" / "actions" / "setup"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "name: x\nruns:\n  using: composite\n  steps:\n    - run: echo ${{ secrets.NOPE }}\n      shell: bash\n")
    hit = next(f for f in run_offline(root) if f.rule == "undeclared-secret")
    assert hit.path == ".github/actions/setup/action.yml" and hit.line == 5


def test_unreadable_workflow_yaml_is_a_violation(tmp_path):
    assert "workflow-yaml" in errors(run_offline(make_repo(tmp_path, {"bad.yml": "a: [unclosed\n"})))


# ── schema parity ───────────────────────────────────────────────────────────


def test_schema_agrees_with_checker_on_manifests():
    jsonschema = pytest.importorskip("jsonschema")
    import yaml

    schema = json.loads((ROOT / "schemas" / "gha-secrets.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    template = (ROOT / "templates" / "gha-secrets" / "gha-secrets.yaml").read_text()
    cases = [
        (MANIFEST, True),
        (template, True),
        (MANIFEST.replace("class: door-key", "class: mystery"), False),
        (MANIFEST.replace('source: "${master.prd.AUTOMERGE_TOKEN}"', "source: plain-text"), False),
        (MANIFEST.replace("environments: [production, production-auto], ", ""), False),
        (MANIFEST.replace('purpose: "vendor needs a pasted key"', 'purpose: ""'), False),
        (MANIFEST.replace("secrets:\n", "extra: 1\nsecrets:\n"), False),
        (MANIFEST.replace("version: 1", "version: 2"), False),
        (MANIFEST.replace("repo_sync: {project: widgets-gha, config: prd}", "repo_sync: null"), True),
    ]
    for text, schema_ok in cases:
        data = yaml.safe_load(text)
        assert validator.is_valid(data) is schema_ok, text
        if schema_ok:
            # repo_sync null with a repo-class secret is a cross-field rule only the checker can express.
            expected = not (data["doppler"]["repo_sync"] is None)
            assert (errors_for(data) == []) is expected
        else:
            assert errors_for(data) != []


def errors_for(data) -> list[str]:
    return [f.rule for f in checker.validate_manifest(data, "m.yaml", {}) if f.level == "error"]


def test_template_manifest_is_valid():
    import yaml

    data = yaml.safe_load((ROOT / "templates" / "gha-secrets" / "gha-secrets.yaml").read_text())
    assert errors_for(data) == []


# ── ack and override ────────────────────────────────────────────────────────


def test_ack_written_only_after_passing_run(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    init_git(root)
    monkeypatch.chdir(root)
    assert checker.main(["--ack", "acme/widgets"]) == 0
    body = json.loads((root / ".ai" / "sessions" / "gha-contract-ack.json").read_text())
    assert set(body) == {"repo", "manifest_sha256", "at"} and body["repo"] == "acme/widgets"
    assert body["manifest_sha256"] == guard.sha256_file(root / "config" / "gha-secrets.yaml")


def test_ack_refused_on_violation_and_wrong_repo(tmp_path, monkeypatch):
    root = make_repo(tmp_path, {"ci.yml": CLEAN_WORKFLOW.replace("secrets.GH_TOKEN", "secrets.NOPE")})
    init_git(root)
    monkeypatch.chdir(root)
    assert checker.main(["--ack", "acme/widgets"]) == 1
    assert not (root / ".ai" / "sessions" / "gha-contract-ack.json").exists()
    good = make_in(tmp_path, "g")
    init_git(good)
    monkeypatch.chdir(good)
    assert checker.main(["--ack", "other/repo"]) == 1


def test_override_requires_reason_and_is_logged(tmp_path, monkeypatch):
    init_git(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert checker.main(["--override", "acme/widgets", "--reason", "short"]) == 2
    assert checker.main(["--override", "acme/widgets", "--reason", "owner authorised the migration"]) == 0
    row = json.loads((tmp_path / ".ai" / "bypass-log.jsonl").read_text().splitlines()[-1])
    assert row["scope"] == guard.OVERRIDE_SCOPE and row["repo"] == "acme/widgets"


# ── online mode against a loopback stub ─────────────────────────────────────


class _Stub(BaseHTTPRequestHandler):
    names: ClassVar[dict[str, list[str]]] = {}
    computed: ClassVar[dict[str, str]] = {}
    integrations: ClassVar[list] = []
    seen_auth: ClassVar[list[str]] = []

    def log_message(self, *args):  # silence
        pass

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        _Stub.seen_auth.append(self.headers.get("Authorization", ""))
        key = f"{q.get('project')}/{q.get('config')}"
        if url.path == "/v3/configs/config/secrets/names" and key in self.names:
            body = {"names": self.names[key], "success": True}
        elif url.path == "/v3/configs/config/secrets" and key in self.names:
            body = {"secrets": {n: {"computed": self.computed.get(n, "x")} for n in self.names[key]}}
        elif url.path == "/v3/integrations":
            body = {"integrations": self.integrations, "success": True}
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def stub():
    _Stub.names = {
        "widgets-gha/prd": ["GH_TOKEN", "DOPPLER_PROJECT", "DOPPLER_CONFIG", "DOPPLER_ENVIRONMENT"],
        "master/prd": ["AUTOMERGE_TOKEN", "OTHER"],
    }
    _Stub.computed = {}
    _Stub.integrations = [{"type": "github", "slug": "i1", "syncs": [
        {"slug": "s1", "project": "widgets-gha", "config": "prd", "data": {"repo": "acme/widgets"}},
        {"slug": "s2", "project": "master", "config": "prd", "data": {"repo": "acme/other"}},
        {"slug": "s3", "project": "widgets-gha", "config": "prd",
         "data": {"repo": "acme/widgets", "environment": "production"}},
    ]}]
    _Stub.seen_auth = []
    server = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def online(manifest_text: str, url: str, resolve: bool = False):
    import yaml

    client = checker.DopplerClient("test-token", url)
    return checker.online_check(yaml.safe_load(manifest_text), client, resolve=resolve)


def test_online_clean(stub):
    findings = online(MANIFEST, stub, resolve=True)
    assert [f for f in findings if f.level == "error"] == []
    assert set(_Stub.seen_auth) == {"Bearer test-token"}


def test_online_extra_and_missing_broker_keys(stub):
    _Stub.names["widgets-gha/prd"] = ["PROD_DB_URL", "DOPPLER_PROJECT"]
    rules = [f.rule for f in online(MANIFEST, stub)]
    assert "broker-extra-key" in rules and "broker-missing-key" in rules


def test_online_reference_target_missing_and_unresolved(stub):
    _Stub.names["master/prd"] = ["OTHER"]
    assert "reference-missing" in [f.rule for f in online(MANIFEST, stub)]
    _Stub.names["master/prd"] = ["AUTOMERGE_TOKEN"]
    _Stub.computed = {"GH_TOKEN": ""}
    assert "reference-unresolved" in [f.rule for f in online(MANIFEST, stub, resolve=True)]


def test_online_sync_count_and_source(stub):
    # An environment-level sync and another repo's sync are not repo-level syncs for this repo.
    assert "repo-sync-count" not in [f.rule for f in online(MANIFEST, stub)]
    _Stub.integrations[0]["syncs"].append(
        {"slug": "s4", "project": "widgets-gha", "config": "prd", "data": {"repo": "acme/widgets"}})
    assert "repo-sync-count" in [f.rule for f in online(MANIFEST, stub)]
    _Stub.integrations[0]["syncs"] = [
        {"slug": "s1", "project": "widgets", "config": "prd", "data": {"repo": "acme/widgets"}}]
    assert "repo-sync-source" in [f.rule for f in online(MANIFEST, stub)]
    _Stub.integrations = []
    assert "repo-sync-missing" in [f.rule for f in online(MANIFEST, stub)]


def test_online_unattributable_sync_is_a_warning_not_a_guess(stub):
    _Stub.integrations = [{"type": "github", "syncs": [{"slug": "s1", "project": "widgets-gha", "config": "prd"}]}]
    findings = online(MANIFEST, stub)
    assert [f.rule for f in findings if f.level == "warning"] == ["repo-sync-unverifiable"]


def test_online_sync_present_when_none_declared(stub):
    manifest = MANIFEST.replace("repo_sync: {project: widgets-gha, config: prd}", "repo_sync: null")
    manifest = "\n".join(line for line in manifest.splitlines() if "GH_TOKEN" not in line) + "\n"
    assert "repo-sync-unexpected" in [f.rule for f in online(manifest, stub)]


def test_online_skips_without_token(tmp_path, monkeypatch, capsys):
    root = make_repo(tmp_path)
    monkeypatch.delenv("DOPPLER_TOKEN", raising=False)
    assert checker.main(["--repo-root", str(root), "--doppler"]) == 0
    assert "SKIP online checks: DOPPLER_TOKEN is not set" in capsys.readouterr().err
    assert checker.main(["--repo-root", str(root), "--doppler", "--require-online"]) == 1


def test_token_is_only_sent_to_doppler_or_loopback():
    with pytest.raises(ValueError):
        checker.DopplerClient("t", "https://evil.example")
    with pytest.raises(ValueError):
        checker.DopplerClient("t", "http://api.doppler.com")
    checker.DopplerClient("t")


def test_online_output_never_contains_values(stub, tmp_path, monkeypatch, capsys):
    _Stub.computed = {"GH_TOKEN": "supersecretvalue"}
    root = make_repo(tmp_path)
    monkeypatch.setenv("DOPPLER_TOKEN", "test-token")
    checker.main(["--repo-root", str(root), "--doppler", "--doppler-resolve", "--doppler-api-url", stub, "--json"])
    captured = capsys.readouterr()
    assert "supersecretvalue" not in captured.out + captured.err
    assert "test-token" not in captured.out + captured.err


# ── change-time guard ───────────────────────────────────────────────────────

BLOCKED_COMMANDS = [
    "gh secret set FOO --body x",
    "gh secret delete FOO",
    "gh secret remove FOO -R acme/widgets",
    "gh api -X PUT repos/acme/widgets/actions/secrets/FOO -f encrypted_value=x",
    "gh api --method=DELETE /repos/acme/widgets/environments/production/secrets/FOO",
    "gh api -XPUT orgs/acme/actions/secrets/FOO",
    "curl -X PUT https://api.github.com/repos/acme/widgets/actions/secrets/FOO -d @body.json",
    "curl -sS -X DELETE -H 'Authorization: Bearer x' https://api.doppler.com/v3/configs/config/syncs/sync",
    "curl -X POST https://api.doppler.com/v3/configs/config/syncs -d '{}'",
    "curl -X POST https://api.doppler.com/v3/configs/config/secrets -d '{}'",
    "curl --request DELETE 'https://api.doppler.com/v3/configs/config/secrets?project=a&config=b'",
    "doppler secrets set FOO=bar",
    "doppler secrets delete FOO -y",
    "FOO=1 sudo gh secret set X",
    "echo hi && gh secret set X",
    "bash -c 'gh secret set X'",
    "eval \"gh secret delete X\"",
]
ALLOWED_COMMANDS = [
    "git status",
    "gh secret list",
    "gh api repos/acme/widgets/actions/secrets",
    "gh api -X GET repos/acme/widgets/actions/secrets/FOO",
    "curl https://api.doppler.com/v3/configs/config/secrets/names?project=a&config=b",
    "curl -X POST https://api.doppler.com/v3/configs/config/secrets/note -d '{}'",
    "doppler secrets names",
    "gh variable set FOO --body x",
    "echo gh secret set is documented in the runbook",
    "gh pr create --title 'doc: gh secret set'",
]
BLOCKED_MCP = ["mcp__doppler__syncs_create", "mcp__doppler__syncs_delete", "mcp__doppler__secrets_update",
               "mcp__doppler__secrets_delete", "mcp__0a1b2c3d__syncs_update"]
ALLOWED_MCP = ["mcp__doppler__syncs_get", "mcp__doppler__secrets_list", "mcp__doppler__secrets_names",
               "mcp__doppler__secrets_update_note", "mcp__github__create_pull_request"]


@pytest.mark.parametrize("command", BLOCKED_COMMANDS)
def test_guard_recognises_writes(command):
    assert guard.classify_bash(command), command


@pytest.mark.parametrize("command", ALLOWED_COMMANDS)
def test_guard_ignores_reads_and_prose(command):
    assert guard.classify_bash(command) == [], command


def test_guard_classifies_mcp_tools():
    for name in BLOCKED_MCP:
        assert guard.classify_tool(name, {}), name
    for name in ALLOWED_MCP:
        assert guard.classify_tool(name, {}) == [], name


def test_guard_extracts_explicit_target_repo():
    assert guard.classify_bash("gh secret set X -R acme/other")[0].repo == "acme/other"
    assert guard.classify_bash("gh api -X PUT repos/acme/other/actions/secrets/X")[0].repo == "acme/other"
    assert guard.classify_bash("gh secret set X")[0].repo is None


def payload(root: Path, command: str | None = None, tool: str = "Bash") -> dict:
    data = {"tool_name": tool, "cwd": str(root), "tool_input": {}}
    if command is not None:
        data["tool_input"] = {"command": command}
    return data


@pytest.fixture
def adopted(tmp_path):
    root = make_repo(tmp_path)
    init_git(root)
    return root


def write_ack(root: Path, repo="acme/widgets", at=None, sha=None):
    path = root / guard.ACK_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "repo": repo,
        "manifest_sha256": sha or guard.sha256_file(root / guard.MANIFEST_REL),
        "at": (at or dt.datetime.now(dt.timezone.utc)).isoformat(),
    }))


def test_guard_blocks_without_ack_and_names_the_way_forward(adopted):
    decision = guard.evaluate(payload(adopted, "gh secret set FOO --body topsecretvalue"))
    assert decision["action"] == "block"
    reason = decision["reason"]
    assert "docs/gha-secrets-contract.md" in reason and "--ack acme/widgets" in reason
    assert "topsecretvalue" not in reason


def test_guard_blocks_doppler_mcp_without_ack(adopted):
    data = payload(adopted, tool="mcp__doppler__syncs_create")
    assert guard.evaluate(data)["action"] == "block"


def test_guard_allows_with_fresh_ack(adopted):
    write_ack(adopted)
    assert guard.evaluate(payload(adopted, "gh secret set FOO --body x")) is None
    assert guard.evaluate(payload(adopted, tool="mcp__doppler__secrets_update")) is None


def test_guard_rejects_stale_future_wrong_repo_and_edited_manifest_acks(adopted):
    now = dt.datetime.now(dt.timezone.utc)
    cmd = "gh secret set FOO --body x"
    write_ack(adopted, at=now - dt.timedelta(hours=9))
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"
    write_ack(adopted, at=now + dt.timedelta(hours=2))
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"
    write_ack(adopted, repo="acme/other")
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"
    write_ack(adopted)
    (adopted / "config" / "gha-secrets.yaml").write_text(MANIFEST + "# edited after the ack\n")
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"


def test_guard_explicit_other_repo_needs_its_own_ack(adopted):
    write_ack(adopted)
    cmd = "gh secret set FOO -R acme/other"
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"
    write_ack(adopted, repo="acme/other", sha="0" * 64)
    assert guard.evaluate(payload(adopted, cmd)) is None


def test_guard_override_is_honoured_and_audited(adopted):
    cmd = "gh secret set FOO --body x"
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"
    checker.write_override(adopted, "acme/widgets", "owner authorised the one-off rotation")
    assert guard.evaluate(payload(adopted, cmd)) is None
    rows = [json.loads(line) for line in (adopted / guard.BYPASS_LOG_REL).read_text().splitlines()]
    assert [r["scope"] for r in rows] == [guard.OVERRIDE_SCOPE, guard.BYPASS_USE_SCOPE]
    # An override for another repo does not cover this one.
    (adopted / guard.BYPASS_LOG_REL).write_text("")
    checker.write_override(adopted, "acme/other", "owner authorised the other repo")
    assert guard.evaluate(payload(adopted, cmd))["action"] == "block"


def test_guard_warn_mode_never_blocks(adopted):
    decision = guard.evaluate(payload(adopted, "gh secret set FOO"), env={"GHA_SECRETS_GUARD_MODE": "warn"})
    assert decision["action"] == "warn"


def test_guard_unadopted_repo_warns_unless_required(tmp_path):
    init_git(tmp_path)
    cmd = "gh secret set FOO"
    assert guard.evaluate(payload(tmp_path, cmd), env={})["action"] == "warn"
    assert guard.evaluate(payload(tmp_path, cmd), env={"GHA_SECRETS_GUARD_REQUIRE_MANIFEST": "1"})["action"] == "block"


def test_guard_ignores_unrelated_tools(adopted):
    assert guard.evaluate(payload(adopted, "ls -la")) is None
    assert guard.evaluate({"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(adopted)}) is None
    assert guard.evaluate({"tool_name": "Bash", "tool_input": None, "cwd": str(adopted)}) is None


def test_guard_runs_as_a_hook_process(adopted):
    def run(command):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "gha_secrets_guard.py")],
                              input=json.dumps(payload(adopted, command)), capture_output=True, text=True)
        assert proc.returncode == 0
        return proc.stdout.strip()

    out = json.loads(run("gh secret set FOO"))
    assert out["decision"] == "block" and "[GHA-CONTRACT]" in out["reason"]
    assert run("git status") == ""
    write_ack(adopted)
    assert run("gh secret set FOO") == ""
