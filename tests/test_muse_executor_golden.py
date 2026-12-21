"""Golden recorded-stream and no-tier compatibility tests for the Muse executor.

The event-stream fixtures under tests/fixtures/muse are built from the durable
v1 envelope the executor parses. ``expected.json`` pins what the Pack parser
must make of each one; ``scripts/muse-executor-parity.py`` proves the same
outcomes against another executor implementation (master's) when it is present.

``golden-no-tier.json`` pins the exact receipt keys and values, argv and exit
codes of an invocation that uses no tier, model or contract option, so additive
changes cannot move an existing consumer. Regenerate deliberately with
``UPDATE_GOLDEN=1`` and review the diff.
"""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/muse-subscription.py"
FIXTURES = ROOT / "tests/fixtures/muse"
GOLDEN = FIXTURES / "golden-no-tier.json"
spec = importlib.util.spec_from_file_location("muse_subscription_golden", SCRIPT)
muse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(muse)

EXPECTED = json.loads((FIXTURES / "expected.json").read_text())
HELP = "Safety (approval and the sandbox are ON by default):"


def fake_cli(tmp_path, fixture=None, *, stderr="", code=0, pause=0, version="muse 1.4.9"):
    binary = tmp_path / "bin"
    binary.mkdir(exist_ok=True)
    replay = (FIXTURES / fixture).read_bytes() if fixture else b""
    (tmp_path / "replay.jsonl").write_bytes(replay)
    cli = binary / "muse"
    cli.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys, time\n"
        f"if '--help' in sys.argv:\n print({HELP!r}); sys.exit(0)\n"
        f"if '--version' in sys.argv:\n print({version!r}); sys.exit(0)\n"
        "schema = open(sys.argv[sys.argv.index('--output-schema') + 1]).read() if '--output-schema' in sys.argv else None\n"
        f"json.dump({{'argv': sys.argv, 'schema': schema, 'stdin_devnull': os.path.samestat(os.fstat(0), os.stat(os.devnull))}}, open({str(tmp_path / 'seen.json')!r}, 'w'))\n"
        f"sys.stdout.buffer.write(open({str(tmp_path / 'replay.jsonl')!r}, 'rb').read()); sys.stdout.flush()\n"
        f"sys.stderr.write({stderr!r})\n"
        f"time.sleep({pause})\nsys.exit({code})\n")
    cli.chmod(0o700)
    return {"PATH": str(binary) + os.pathsep + os.environ["PATH"], "MUSE_CODE_SUBSCRIPTION_KEY": "fixture-subscription-key"}


def invocation(tmp_path, **overrides):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Read the repository instructions and complete the approved task.")
    values = {"operation_id": "op-golden", "prompt_file": prompt, "output_dir": tmp_path / "artifacts",
              "workdir": repo, "dry_run": False, "read_only": False, "max_model_steps": 8,
              "reasoning_effort": "high", "timeout_seconds": 5}
    values.update(overrides)
    return SimpleNamespace(**values)


def normalise_receipt(path, tmp_path):
    receipt = json.loads(path.read_text())
    for field in ("started_at", "completed_at"):
        if field in receipt:
            receipt[field] = "<timestamp>"
    return json.loads(json.dumps(receipt).replace(str(tmp_path / "repo"), "<workdir>"))


def normalise_argv(argv, tmp_path):
    out = []
    for item in argv:
        if item.endswith("/prompt.md") and item != str(tmp_path / "prompt.md"):
            item = "<snapshot>"
        elif item == str(tmp_path / "bin" / "muse"):
            item = "<muse>"
        out.append(item)
    return out


def scenario(tmp_path, name, fixture, *, stderr="", code=0, pause=0, **overrides):
    env = fake_cli(tmp_path, fixture, stderr=stderr, code=code, pause=pause)
    args = invocation(tmp_path, **overrides)
    result = {"return": muse.run(args, env)}
    receipt = args.output_dir / "receipt.json"
    if receipt.exists():
        result["receipt"] = normalise_receipt(receipt, tmp_path)
        result["receipt_keys"] = list(result["receipt"])
        result["final"] = (args.output_dir / "final.md").read_text()
    seen = tmp_path / "seen.json"
    if seen.exists():
        observed = json.loads(seen.read_text())
        result["argv"] = normalise_argv(observed["argv"], tmp_path)
    return result


SCENARIOS = {
    "completed": ("success.jsonl", {}),
    "failed_terminal": ("auth_failure.jsonl", {}),
    "nonzero_exit_quota_stderr": ("quota_exhausted.jsonl", {"stderr": "usage limit reached", "code": 1}),
    "partial_only": ("partial_output.jsonl", {}),
    "read_only": ("success.jsonl", {"read_only": True}),
    "dry_run": ("success.jsonl", {"dry_run": True}),
    "timed_out": ("partial_output.jsonl", {"pause": 60, "timeout_seconds": 1}),
}


def run_scenarios(base):
    results = {}
    for name, (fixture, options) in SCENARIOS.items():
        work = base / name
        work.mkdir()
        options = dict(options)
        cli = {k: options.pop(k) for k in ("stderr", "code", "pause") if k in options}
        results[name] = scenario(work, name, fixture, **cli, **options)
    return results


def test_parser_outcomes_match_recorded_expectations():
    for name, expected in EXPECTED["parser"].items():
        terminal, final = muse.terminal_output(FIXTURES / name, "")
        assert (terminal, final) == (expected["terminal"], expected["final"]), name


def test_every_fixture_has_an_expectation():
    on_disk = {p.name for p in FIXTURES.glob("*.jsonl") if p.name != "golden-no-tier.json"}
    assert on_disk == set(EXPECTED["parser"])


def test_no_tier_invocation_is_unchanged(tmp_path):
    results = run_scenarios(tmp_path)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(results, indent=2, sort_keys=False) + "\n")
    assert results == json.loads(GOLDEN.read_text())
    # Key order is part of the receipt contract consumers diff against.
    assert {k: v["receipt_keys"] for k, v in results.items() if "receipt_keys" in v} == {
        k: v["receipt_keys"] for k, v in json.loads(GOLDEN.read_text()).items() if "receipt_keys" in v}


def test_blocked_setup_output_is_unchanged(tmp_path, monkeypatch, capsys):
    env = fake_cli(tmp_path, "success.jsonl")
    env.pop("MUSE_CODE_SUBSCRIPTION_KEY")
    monkeypatch.setattr(os, "environ", env)
    prompt, repo = tmp_path / "prompt.md", tmp_path / "repo"
    prompt.write_text("task")
    repo.mkdir()
    code = muse.main(["--operation-id", "op", "--prompt-file", str(prompt),
                      "--output-dir", str(tmp_path / "out"), "--workdir", str(repo)])
    assert code == 2
    assert json.loads(capsys.readouterr().out) == {
        "status": "blocked", "error": "Tenant-owned MUSE_CODE_SUBSCRIPTION_KEY is not provisioned"}
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX CLI invocation")
def test_cli_default_arguments_match_the_pre_tier_contract(tmp_path):
    env = {**fake_cli(tmp_path, "success.jsonl"), "HOME": str(tmp_path)}
    prompt, repo = tmp_path / "prompt.md", tmp_path / "repo"
    prompt.write_text("task")
    repo.mkdir()
    done = subprocess.run([sys.executable, str(SCRIPT), "--operation-id", "op", "--prompt-file", str(prompt),
                           "--output-dir", str(tmp_path / "out"), "--workdir", str(repo)],
                          env=env, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
    argv = json.loads((tmp_path / "seen.json").read_text())["argv"]
    assert argv[argv.index("--model") + 1] == "muse-spark-1.3"
    assert argv[argv.index("--reasoning-effort") + 1] == "high"
    assert argv[argv.index("--max-model-steps") + 1] == "80"
    assert json.loads((tmp_path / "out/receipt.json").read_text())["timeout_seconds"] == 1200
