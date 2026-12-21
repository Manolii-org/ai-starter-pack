"""Opt-in tier profiles, probe mode and the master status contract of the Muse executor.

Everything here is additive: tests/test_muse_executor_golden.py proves a plain
invocation is unchanged. Tier profile ids below are placeholders; the executor
ships no tier map of its own, so no consumer's model changes unless it supplies
a profile file.
"""
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("muse_executor_golden_support", TESTS / "test_muse_executor_golden.py")
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
muse, FIXTURES, EXPECTED = support.muse, support.FIXTURES, support.EXPECTED

PROFILES = {
    "model": "muse-test-fallback-1.0",
    "profiles_by_tier": {
        "light": {"model": "muse-test-a-1.0", "reasoning_effort": "medium"},
        "standard": {"model": "muse-test-a-1.0", "reasoning_effort": "high"},
        "heavy": {"model": "muse-test-b-1.0", "reasoning_effort": "xhigh"},
    },
}


def profile_file(tmp_path, data=None, name="profiles.json"):
    path = tmp_path / name
    path.write_text(json.dumps(PROFILES if data is None else data))
    return path


def seen_argv(tmp_path):
    return json.loads((tmp_path / "seen.json").read_text())["argv"]


def flag(argv, name):
    return argv[argv.index(name) + 1]


def cli_args(tmp_path, *extra):
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Read the repository instructions and complete the approved task.")
    return ["--operation-id", "op-tier", "--prompt-file", str(prompt), "--output-dir", str(tmp_path / "artifacts"),
            "--workdir", str(repo), "--timeout-seconds", "5", *extra]


def main(tmp_path, monkeypatch, *extra, fixture="success.jsonl", **cli):
    monkeypatch.setattr(os, "environ", support.fake_cli(tmp_path, fixture, **cli))
    return muse.main(cli_args(tmp_path, *extra))


def receipt(tmp_path):
    return json.loads((tmp_path / "artifacts/receipt.json").read_text())


# --- tier profiles -----------------------------------------------------------

def test_profile_loader_resolves_tiers_and_falls_back_for_a_missing_tier(tmp_path):
    profiles = muse.load_tier_profiles(profile_file(tmp_path, {
        "model": "muse-test-fallback-1.0",
        "profiles_by_tier": {"heavy": {"model": "muse-test-b-1.0", "reasoning_effort": "xhigh"}}}))
    assert muse.select_profile(profiles, "heavy") == ("muse-test-b-1.0", "xhigh")
    assert muse.select_profile(profiles, "light") == ("muse-test-fallback-1.0", "high")
    assert profiles["allowed_models"] == {"muse-spark-1.3", "muse-test-fallback-1.0", "muse-test-b-1.0"}


def test_empty_profile_file_keeps_the_standard_model(tmp_path):
    profiles = muse.load_tier_profiles(profile_file(tmp_path, {}))
    assert muse.select_profile(profiles, "standard") == (muse.MODEL, muse.DEFAULT_EFFORT)


@pytest.mark.parametrize("data", [
    [],
    {"surprise": 1},
    {"profiles_by_tier": {"enormous": {"model": "muse-test-a-1.0", "reasoning_effort": "high"}}},
    {"profiles_by_tier": {"light": {"model": "muse-test-a-1.0"}}},
    {"profiles_by_tier": {"light": {"model": "muse-test-a-1.0", "reasoning_effort": "turbo"}}},
    {"profiles_by_tier": {"light": {"model": "muse-spark-contributor-1.0", "reasoning_effort": "high"}}},
    {"profiles_by_tier": {"light": {"model": "gpt-5", "reasoning_effort": "high"}}},
    {"allowed_models": "muse-test-a-1.0"},
    {"allowed_models": ["muse-Contributor-1"]},
    {"model": "muse-test/../x"},
])
def test_profile_loader_refuses_malformed_or_unauthorized_profiles(tmp_path, data):
    with pytest.raises(ValueError):
        muse.load_tier_profiles(profile_file(tmp_path, data))


def test_oversized_profile_file_is_refused(tmp_path):
    path = tmp_path / "big.json"
    path.write_text(" " * (muse.MAX_PROFILE_BYTES + 1))
    with pytest.raises(ValueError, match="too large"):
        muse.load_tier_profiles(path)


def test_deeply_nested_profile_file_is_a_usage_error(tmp_path, monkeypatch, capsys):
    path = tmp_path / "nested.json"
    # The decoder's depth limit varies by Python version (~1,500 on 3.9, ~20,000 on 3.13).
    path.write_text('{"allowed_models":' + "[" * 30000 + "0" + "]" * 30000 + "}")
    assert path.stat().st_size < muse.MAX_PROFILE_BYTES  # small, but too deep for the decoder
    with pytest.raises(ValueError, match="nested too deeply"):
        muse.load_tier_profiles(path)
    monkeypatch.setattr(os, "environ", support.fake_cli(tmp_path, "success.jsonl"))
    with pytest.raises(SystemExit) as exited:
        muse.main(cli_args(tmp_path, "--task-tier", "light", "--tier-profiles", str(path)))
    assert exited.value.code == 2 and "nested too deeply" in capsys.readouterr().err


@pytest.mark.parametrize(("tier", "model", "effort"), [
    ("light", "muse-test-a-1.0", "medium"), ("standard", "muse-test-a-1.0", "high"),
    ("heavy", "muse-test-b-1.0", "xhigh")])
def test_task_tier_selects_model_and_effort_for_the_provider_and_receipt(tmp_path, monkeypatch, tier, model, effort):
    assert main(tmp_path, monkeypatch, "--task-tier", tier, "--tier-profiles", str(profile_file(tmp_path))) == 0
    argv = seen_argv(tmp_path)
    assert (flag(argv, "--model"), flag(argv, "--reasoning-effort")) == (model, effort)
    saved = receipt(tmp_path)
    assert (saved["model"], saved["reasoning_effort"], saved["task_tier"]) == (model, effort, tier)


def test_completed_tier_result_is_reused_only_for_the_same_tier(tmp_path, monkeypatch):
    options = ("--tier-profiles", str(profile_file(tmp_path)))
    assert main(tmp_path, monkeypatch, "--task-tier", "light", *options) == 0
    with pytest.raises(ValueError, match="reconciliation"):
        muse.run(*_parsed(tmp_path, monkeypatch, "--task-tier", "heavy", *options))


def _parsed(tmp_path, monkeypatch, *extra):
    parser = muse.build_parser()
    args = parser.parse_args(cli_args(tmp_path, *extra))
    muse.resolve_selection(parser, args)
    return args, support.fake_cli(tmp_path, "success.jsonl")


@pytest.mark.parametrize("extra", [
    ["--task-tier", "light"],
    ["--task-tier", "light", "--reasoning-effort", "low"],
    ["--task-tier", "light", "--model", muse.MODEL],
    ["--tier-profiles", "missing.json"],
])
def test_inconsistent_tier_options_are_usage_errors_before_any_provider_work(tmp_path, monkeypatch, extra):
    if "--tier-profiles" not in extra and "--task-tier" in extra and "--reasoning-effort" in extra:
        extra += ["--tier-profiles", str(profile_file(tmp_path))]
    with pytest.raises(SystemExit) as stop:
        main(tmp_path, monkeypatch, *extra)
    assert stop.value.code == 2
    assert not (tmp_path / "seen.json").exists() and not (tmp_path / "artifacts").exists()


def test_explicit_model_must_be_in_the_allow_list_and_is_never_contributor(tmp_path, monkeypatch, capsys):
    assert main(tmp_path, monkeypatch, "--model", "muse-test-a-1.0") == 2
    assert "only muse-spark-1.3" in json.loads(capsys.readouterr().out)["error"]
    assert main(tmp_path, monkeypatch, "--model", "muse-spark-contributor-1.0") == 2
    assert "contributor" in json.loads(capsys.readouterr().out)["error"]
    assert not (tmp_path / "seen.json").exists()
    assert main(tmp_path, monkeypatch, "--model", "muse-test-a-1.0", "--tier-profiles", str(profile_file(tmp_path))) == 0
    assert flag(seen_argv(tmp_path), "--model") == "muse-test-a-1.0"


def test_tier_profiles_alone_do_not_change_the_default_model(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch, "--tier-profiles", str(profile_file(tmp_path))) == 0
    argv = seen_argv(tmp_path)
    assert (flag(argv, "--model"), flag(argv, "--reasoning-effort")) == (muse.MODEL, "high")
    assert "task_tier" not in receipt(tmp_path)


# --- provider stdin ----------------------------------------------------------

def test_provider_stdin_is_closed(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch) == 0
    assert json.loads((tmp_path / "seen.json").read_text())["stdin_devnull"] is True


# --- probe -------------------------------------------------------------------

def test_probe_runs_one_toolless_turn_and_verifies_the_served_model(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch, "--probe", fixture="probe_served.jsonl") == 0
    argv = seen_argv(tmp_path)
    assert flag(argv, "--max-model-steps") == "1" and flag(argv, "--preset") == "empty"
    assert "--trust-workspace" not in argv
    assert all(item in argv for item in ("--disable-shell", "--disable-write", "--no-session-log"))
    assert flag(argv, "--workspace") == str((tmp_path / "repo").resolve())
    saved = receipt(tmp_path)
    assert saved["served_model"] == muse.MODEL and saved["probe"] is True and saved["read_only"] is True


def test_probe_passes_a_native_output_schema(tmp_path, monkeypatch):
    schema = tmp_path / "schema.json"
    schema.write_text("{}")
    assert main(tmp_path, monkeypatch, "--probe", "--output-schema", str(schema), fixture="probe_served.jsonl") == 0
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["schema"] == "{}" and flag(seen["argv"], "--output-schema") != str(schema.resolve())


@pytest.mark.parametrize("fixture", ["probe_served_wrong_calls.jsonl", "partial_output.jsonl", "usage_frames.jsonl"])
def test_probe_without_one_verified_served_model_fails(tmp_path, monkeypatch, fixture):
    code = main(tmp_path, monkeypatch, "--probe", fixture=fixture)
    saved = receipt(tmp_path)
    assert code == 2 and saved["status"] == "failed" and "served_model" not in saved
    if fixture != "partial_output.jsonl":  # a completed turn whose served model cannot be verified
        assert saved["output_parse_error"] == muse.PROBE_MISMATCH


def test_probe_with_another_served_model_than_requested_fails(tmp_path, monkeypatch):
    path = tmp_path / "other.jsonl"
    path.write_text((FIXTURES / "probe_served.jsonl").read_text().replace("muse-spark-1.3", "muse-test-a-1.0"))
    monkeypatch.setattr(os, "environ", support.fake_cli(tmp_path, None))
    (tmp_path / "replay.jsonl").write_bytes(path.read_bytes())
    assert muse.main(cli_args(tmp_path, "--probe", "--tier-profiles", str(profile_file(tmp_path)))) == 2
    assert receipt(tmp_path)["output_parse_error"] == muse.PROBE_MISMATCH


def configured_stream(*, model=None, command="cmd-1", stream="run-1", stream_kind="run", source="request",
                      usage=None, extra=()):
    """A probe stream shaped like current Muse CLIs: run.model.configured, no run.usage.

    ``stream=None`` leaves ``run_stream`` out of the configured event."""
    model = model or muse.MODEL
    configured = {"kind": "run_model_configured", "command_id": command, "model_id": model,
                  "provider_id": "muse", "profile_id": "default", "source": source, "display_label": "Muse"}
    if stream is not None:
        configured["run_stream"] = {"id": stream, "kind": stream_kind}
    rows = [{"schema_version": 1, "record_type": "event", "payload_type": "run.model.configured",
             "payload": configured},
            *extra]
    if usage is not None:
        rows.append({"schema_version": 1, "record_type": "status", "payload_type": "run.usage",
                     "payload": {"kind": "run_usage", "command_id": "cmd-1", "calls": 1, "completed_calls": 1,
                                 "models": [{"model": usage, "calls": 1}]}})
    rows.append({"schema_version": 1, "record_type": "event", "payload_type": "run.terminal.completed",
                 "payload": {"kind": "run_terminal", "command_id": "cmd-1", "terminal": "completed", "text": "42",
                             "run_stream": {"id": "run-1", "kind": "run"}}})
    return "".join(json.dumps(row) + "\n" for row in rows)


def probe_stream(tmp_path, monkeypatch, text):
    monkeypatch.setattr(os, "environ", support.fake_cli(tmp_path, None))
    (tmp_path / "replay.jsonl").write_text(text)
    return muse.main(cli_args(tmp_path, "--probe"))


def evidence(tmp_path, text):
    path = tmp_path / "stream.jsonl"
    path.write_text(text)
    return muse.served_model_evidence(path, {muse.MODEL, "muse-test-a-1.0"})


def test_probe_accepts_the_configured_model_when_the_cli_emits_no_usage(tmp_path, monkeypatch):
    assert probe_stream(tmp_path, monkeypatch, configured_stream()) == 0
    saved = receipt(tmp_path)
    assert saved["status"] == "completed" and saved["served_model"] == muse.MODEL
    assert saved["served_model_evidence"] == "configured" and saved["served_model_source"] == "request"


def test_probe_fails_when_the_configured_model_is_not_the_requested_one(tmp_path, monkeypatch):
    assert probe_stream(tmp_path, monkeypatch, configured_stream(model="muse-test-a-1.0")) == 2
    saved = receipt(tmp_path)
    assert saved["output_parse_error"] == muse.PROBE_MISMATCH and "served_model" not in saved


def test_usage_stays_the_preferred_evidence(tmp_path):
    assert muse.served_model_evidence(FIXTURES / "probe_served.jsonl", {muse.MODEL}) == {
        "model": muse.MODEL, "evidence": "usage"}
    assert evidence(tmp_path, configured_stream(usage=muse.MODEL))["evidence"] == "usage"


@pytest.mark.parametrize("text", [
    configured_stream(command="cmd-2"),
    configured_stream(stream="run-2"),
    configured_stream(stream=None),
    configured_stream(stream_kind="tool"),
    configured_stream(model="not-a-muse-model"),
    configured_stream(model="muse-other-9.9"),
    configured_stream(usage="muse-test-a-1.0"),
    configured_stream(extra=[{"schema_version": 1, "record_type": "event", "payload_type": "run.model.configured",
                              "payload": {"kind": "run_model_configured", "command_id": "cmd-1",
                                          "model_id": muse.MODEL}}]),
    configured_stream(extra=[{"schema_version": 1, "record_type": "event", "payload_type": "tool.call.started",
                              "payload": {"kind": "tool"}}]),
], ids=["other-command", "other-stream", "no-stream", "other-stream-kind", "malformed-id", "not-allowed", "usage-disagrees", "duplicate", "tool-ran"])
def test_configured_evidence_fails_closed(tmp_path, text):
    assert evidence(tmp_path, text) is None


@pytest.mark.parametrize("model", ["muse bad\nid", "../muse-x-1.0"])
def test_a_malformed_configured_id_fails_even_when_allowed(tmp_path, model):
    path = tmp_path / "stream.jsonl"
    path.write_text(configured_stream(model=model))
    assert muse.served_model_evidence(path, {model, muse.MODEL}) is None


def test_the_terminal_must_carry_the_same_stream(tmp_path):
    text = configured_stream().replace('"text": "42", "run_stream": {"id": "run-1", "kind": "run"}', '"text": "42"')
    assert '"text": "42"}' in text
    assert evidence(tmp_path, text) is None


def test_an_unsafe_source_label_is_left_out(tmp_path):
    found = evidence(tmp_path, configured_stream(source="a b\nc"))
    assert found == {"model": muse.MODEL, "evidence": "configured"}


def test_probe_requires_an_explicit_workdir(tmp_path):
    with pytest.raises(SystemExit):
        muse.main(["--operation-id", "op", "--prompt-file", str(tmp_path / "p"), "--output-dir", str(tmp_path / "o"),
                   "--probe"])


def test_output_schema_requires_a_probe(tmp_path, monkeypatch):
    schema = tmp_path / "schema.json"
    schema.write_text("{}")
    with pytest.raises(SystemExit):
        main(tmp_path, monkeypatch, "--output-schema", str(schema))


@pytest.mark.parametrize("model", [7, None, ["muse-test-a-1.0"], {"m": 1}])
def test_profile_loader_refuses_non_string_models(tmp_path, model):
    data = {"profiles_by_tier": {"light": {"model": model, "reasoning_effort": "high"}}}
    with pytest.raises(ValueError):
        muse.load_tier_profiles(profile_file(tmp_path, data))
    with pytest.raises(ValueError):
        muse.load_tier_profiles(profile_file(tmp_path, {"allowed_models": [model]}, name="allowed.json"))


def test_identical_request_reuses_the_completed_result(tmp_path, monkeypatch):
    options = ("--task-tier", "light", "--tier-profiles", str(profile_file(tmp_path)))
    assert main(tmp_path, monkeypatch, *options) == 0
    first = receipt(tmp_path)
    assert muse.run(*_parsed(tmp_path, monkeypatch, *options)) == 0
    assert receipt(tmp_path) == first


@pytest.mark.parametrize(("first", "second"), [
    ((), ("--status-contract", "master")),
    (("--status-contract", "master"), ()),
])
def test_completed_result_is_not_reused_across_status_contracts(tmp_path, monkeypatch, first, second):
    assert main(tmp_path, monkeypatch, *first) == 0
    with pytest.raises(ValueError, match="reconciliation"):
        muse.run(*_parsed(tmp_path, monkeypatch, *second))


def test_completed_probe_is_not_reused_for_another_schema_or_a_plain_run(tmp_path, monkeypatch):
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps({"type": "object"}))
    assert main(tmp_path, monkeypatch, "--probe", "--output-schema", str(schema), fixture="probe_served.jsonl") == 0
    assert receipt(tmp_path)["output_schema_sha256"]
    schema.write_text(json.dumps({"type": "object", "required": ["x"]}))
    with pytest.raises(ValueError, match="reconciliation"):
        muse.run(*_parsed(tmp_path, monkeypatch, "--probe", "--output-schema", str(schema)))
    with pytest.raises(ValueError, match="reconciliation"):
        muse.run(*_parsed(tmp_path, monkeypatch))


def test_completed_probe_is_not_reused_for_a_read_only_run(tmp_path, monkeypatch):
    # A probe implies --read-only, so here `probe` is the only identity field that differs.
    assert main(tmp_path, monkeypatch, "--probe", fixture="probe_served.jsonl") == 0
    with pytest.raises(ValueError, match="reconciliation"):
        muse.run(*_parsed(tmp_path, monkeypatch, "--read-only"))


def test_completed_plain_run_is_not_reused_for_a_probe(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch) == 0
    with pytest.raises(ValueError, match="reconciliation"):
        muse.run(*_parsed(tmp_path, monkeypatch, "--probe"))


# --- master status contract --------------------------------------------------

def test_default_contract_never_reports_blocked_quota(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch, fixture="quota_exhausted.jsonl", stderr="usage limit reached", code=1) == 2
    assert receipt(tmp_path)["status"] == "failed"


def test_quota_exhaustion_is_blocked_quota_with_the_provider_exit_code(tmp_path, monkeypatch):
    code = main(tmp_path, monkeypatch, "--status-contract", "master", fixture="quota_exhausted.jsonl",
                stderr=(FIXTURES / "quota_exhausted.stderr.txt").read_text(), code=3)
    saved = receipt(tmp_path)
    assert (code, saved["status"], saved["exit_code"]) == (3, "blocked_quota", 3)
    assert saved["error"] == "subscription quota exhausted"


def test_quota_text_with_a_zero_provider_exit_is_not_blocked_quota(tmp_path, monkeypatch):
    code = main(tmp_path, monkeypatch, "--status-contract", "master", fixture="partial_output.jsonl",
                stderr=(FIXTURES / "quota_exhausted.stderr.txt").read_text(), code=0)
    saved = receipt(tmp_path)
    assert (code, saved["status"], saved["exit_code"]) == (2, "failed", 2)


def test_other_provider_failures_stay_failed_under_the_master_contract(tmp_path, monkeypatch):
    code = main(tmp_path, monkeypatch, "--status-contract", "master", fixture="auth_failure.jsonl",
                stderr=(FIXTURES / "auth_failure.stderr.txt").read_text(), code=1)
    saved = receipt(tmp_path)
    assert (code, saved["status"], saved["exit_code"]) == (1, "failed", 1)
    assert saved["error"].startswith("Muse Code did not complete")


def test_exit_zero_without_a_completed_terminal_is_exit_two(tmp_path, monkeypatch):
    code = main(tmp_path, monkeypatch, "--status-contract", "master", fixture="partial_output.jsonl")
    saved = receipt(tmp_path)
    assert (code, saved["status"], saved["exit_code"]) == (2, "failed", 2)


def test_completed_run_carries_the_master_receipt_fields(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch, "--status-contract", "master") == 0
    saved = receipt(tmp_path)
    assert saved["status"] == "completed" and saved["exit_code"] == 0
    assert saved["auth_check"] == muse.MASTER_AUTH_CHECK and saved["subscription_plan"] is None
    assert saved["runtime_provider"] == "muse_code" and saved["billing_mode"] == "subscription"
    assert saved["allow_usage_priced_api"] is False


def test_timeout_is_failed_124_with_the_original_reason_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", support.fake_cli(tmp_path, "partial_output.jsonl", pause=60))
    args = cli_args(tmp_path, "--status-contract", "master")
    args[args.index("--timeout-seconds") + 1] = "1"
    assert muse.main(args) == 124
    saved = receipt(tmp_path)
    assert (saved["status"], saved["exit_code"], saved["stop_reason"]) == ("failed", 124, "timed_out")
    assert (tmp_path / "artifacts/final.md").read_text().startswith("Reading AGENTS.md")


def test_startup_failure_is_failed_127(tmp_path, monkeypatch):
    env = support.fake_cli(tmp_path, "success.jsonl")
    cli = Path(env["PATH"].split(os.pathsep)[0]) / "muse"
    statement = f"print({support.HELP!r}); sys.exit(0)"
    cli.write_text(cli.read_text().replace(statement, statement.replace("; sys.exit(0)", "; os.unlink(sys.argv[0]); sys.exit(0)")))
    monkeypatch.setattr(os, "environ", env)
    assert muse.main(cli_args(tmp_path, "--status-contract", "master")) == 127
    saved = receipt(tmp_path)
    assert (saved["status"], saved["stop_reason"], saved["startup_error"]) == ("failed", "startup_failed", "FileNotFoundError")


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal exit codes")
def test_provider_killed_by_a_signal_is_a_positive_failure_code(tmp_path, monkeypatch):
    env = support.fake_cli(tmp_path, "partial_output.jsonl")
    cli = Path(env["PATH"].split(os.pathsep)[0]) / "muse"
    cli.write_text(cli.read_text().replace("time.sleep(0)\n", "time.sleep(0)\nimport signal\nos.kill(os.getpid(), signal.SIGTERM)\n"))
    monkeypatch.setattr(os, "environ", env)
    code = muse.main(cli_args(tmp_path, "--status-contract", "master"))
    saved = receipt(tmp_path)
    assert code == 2 and saved["status"] == "failed" and saved["stop_reason"] == "interrupted"
    # The receipt records the exit code the process returns, and keeps the signal.
    assert (saved["exit_code"], saved["provider_signal"]) == (2, 15)


def test_usage_frames_populate_provider_usage_only_under_the_master_contract(tmp_path, monkeypatch):
    assert main(tmp_path, monkeypatch, "--status-contract", "master", fixture="usage_frames.jsonl") == 0
    saved = receipt(tmp_path)
    assert saved["provider_usage"] == EXPECTED["usage"]["usage_frames.jsonl"]
    assert saved["subscription_plan"] == "everyday" and saved["subscription_usage_available"] is True
    other = tmp_path / "default"
    other.mkdir()
    assert main(other, monkeypatch, fixture="usage_frames.jsonl") == 0
    plain = json.loads((other / "artifacts/receipt.json").read_text())
    assert "provider_usage" not in plain and plain["subscription_usage_available"] is False


@pytest.mark.parametrize("break_it", ["forbidden", "key", "cli"])
def test_refused_setup_is_a_blocked_auth_receipt(tmp_path, monkeypatch, capsys, break_it):
    env = support.fake_cli(tmp_path, "success.jsonl")
    if break_it == "forbidden":
        env["META_API_KEY"] = "payg"
    elif break_it == "key":
        env.pop("MUSE_CODE_SUBSCRIPTION_KEY")
    else:
        env["PATH"] = str(tmp_path / "empty")
    monkeypatch.setattr(os, "environ", env)
    assert muse.main(cli_args(tmp_path, "--status-contract", "master")) == 2
    saved = receipt(tmp_path)
    assert saved["status"] == "blocked_auth" and saved["auth_check"]
    assert saved["runtime_provider"] == "muse_code" and saved["allow_usage_priced_api"] is False
    assert stat.S_IMODE((tmp_path / "artifacts/receipt.json").stat().st_mode) == 0o600
    assert json.loads(capsys.readouterr().out)["status"] == "blocked_auth"
    assert not (tmp_path / "seen.json").exists()


def test_blocked_auth_dry_run_writes_nothing_and_never_replaces_a_receipt(tmp_path, monkeypatch, capsys):
    env = support.fake_cli(tmp_path, "success.jsonl")
    env.pop("MUSE_CODE_SUBSCRIPTION_KEY")
    monkeypatch.setattr(os, "environ", env)
    assert muse.main(cli_args(tmp_path, "--status-contract", "master", "--dry-run")) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked_auth"
    assert not (tmp_path / "artifacts").exists()
    (tmp_path / "artifacts").mkdir()
    (tmp_path / "artifacts/receipt.json").write_text('{"status": "running"}')
    assert muse.main(cli_args(tmp_path, "--status-contract", "master")) == 2  # needs reconciliation
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert (tmp_path / "artifacts/receipt.json").read_text() == '{"status": "running"}'


def test_default_contract_still_reports_blocked_without_a_receipt(tmp_path, monkeypatch, capsys):
    env = support.fake_cli(tmp_path, "success.jsonl")
    env.pop("MUSE_CODE_SUBSCRIPTION_KEY")
    monkeypatch.setattr(os, "environ", env)
    assert muse.main(cli_args(tmp_path)) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize("signal_number", [9, 15])
def test_signal_death_is_never_blocked_quota_whatever_stderr_says(tmp_path, signal_number):
    errors, trace = tmp_path / "stderr.txt", tmp_path / "trace.jsonl"
    errors.write_text((FIXTURES / "quota_exhausted.stderr.txt").read_text())
    trace.write_text("")
    saved = {"status": "failed", "exit_code": -signal_number}
    code = muse.master_contract_fields(saved, stopped=None, trace=trace, errors=errors)
    assert (code, saved["status"], saved["exit_code"], saved["provider_signal"]) == (2, "failed", 2, signal_number)
    assert saved["error"] != "subscription quota exhausted"


@pytest.mark.skipif(os.name != "posix", reason="shebang interpreter lookup")
@pytest.mark.parametrize("contract", ["master", "pack"])
def test_cli_that_cannot_be_launched_is_a_setup_refusal(tmp_path, monkeypatch, capsys, contract):
    env = support.fake_cli(tmp_path, "success.jsonl")
    broken = tmp_path / "broken-bin"
    broken.mkdir()
    cli = broken / "muse"
    cli.write_text("#!/nonexistent/interpreter\n")  # `which` finds it; exec cannot start it
    cli.chmod(0o755)
    env["PATH"] = str(broken)
    monkeypatch.setattr(os, "environ", env)
    extra = ("--status-contract", "master") if contract == "master" else ()
    assert muse.main(cli_args(tmp_path, *extra)) == 2
    printed = json.loads(capsys.readouterr().out)
    # The master report carries the reason as auth_check; the default one as error.
    assert "could not be started" in printed["auth_check" if contract == "master" else "error"]
    if contract == "master":
        assert printed["status"] == receipt(tmp_path)["status"] == "blocked_auth"
    else:  # the default response is unchanged: blocked, no receipt
        assert printed["status"] == "blocked" and not (tmp_path / "artifacts").exists()
    assert not (tmp_path / "seen.json").exists()


def test_refusal_that_cannot_finish_its_receipt_releases_its_claim(tmp_path, monkeypatch):
    real_open = os.open

    def refuse_receipt(path, *args, **kwargs):
        if Path(path).name == "receipt.json":
            raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(muse.os, "open", refuse_receipt)
    output = tmp_path / "attempt"
    assert muse.save_refusal(output, {"status": "blocked_auth"}) == "refusal receipt not saved: Permission denied"
    # The directory this refusal created is gone, so a corrected retry starts cleanly.
    assert not output.exists()


# --- fixtures ----------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(EXPECTED["quota"]))
def test_quota_classification_matches_recorded_diagnostics(name):
    assert muse.quota_exhausted((FIXTURES / name).read_text()) is EXPECTED["quota"][name]


@pytest.mark.parametrize("name", sorted(EXPECTED["usage"]))
def test_usage_frames_match_recorded_expectations(name):
    assert muse.usage_from_events(FIXTURES / name) == EXPECTED["usage"][name]


@pytest.mark.parametrize("name", sorted(EXPECTED["served_model"]))
def test_served_model_matches_recorded_expectations(name):
    assert muse.probe_served_model(FIXTURES / name, {muse.MODEL}) == EXPECTED["served_model"][name]


def test_served_model_outside_the_allow_list_is_ignored():
    assert muse.probe_served_model(FIXTURES / "probe_served.jsonl", {"muse-test-a-1.0"}) is None


def _usage_frame(observed, used, pad=0):
    params = {"observedAtMs": observed, "tier": "everyday",
              "window": {"usedPercent": used, "resetsAtMs": 5000, "windowDurationMins": 300},
              "weekly": {"usedPercent": used, "resetsAtMs": 90000}}
    frame = {"method": "usage/changed", "params": params}
    if pad:
        frame["padding"] = "x" * pad
    return json.dumps(frame)


def test_oversized_usage_line_is_not_parsed_as_a_record(tmp_path):
    path = tmp_path / "usage.jsonl"
    oversized = _usage_frame(9000, 99, pad=muse.MAX_USAGE_LINE_BYTES * 2)
    assert json.loads(oversized)["method"] == "usage/changed"  # valid, only too large
    path.write_text("\n".join([_usage_frame(1000, 10), oversized, _usage_frame(2000, 20)]) + "\n")
    usage = muse.usage_from_events(path)
    # The newer oversized frame is skipped whole, and scanning resumes after it.
    assert usage["observedAtMs"] == 2000 and usage["window"]["usedPercent"] == 20


@pytest.mark.parametrize("flag", ["--version", "--help"])
def test_preflight_timeout_is_a_blocked_auth_receipt_under_the_master_contract(tmp_path, monkeypatch, capsys, flag):
    monkeypatch.setattr(os, "environ", support.fake_cli(tmp_path, "success.jsonl"))
    real_run = muse.subprocess.run

    def stalled(argv, *args, **kwargs):
        if flag in argv:
            raise muse.subprocess.TimeoutExpired(argv, kwargs.get("timeout", 15))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(muse.subprocess, "run", stalled)
    assert muse.main(cli_args(tmp_path, "--status-contract", "master")) == 2
    saved = receipt(tmp_path)
    assert saved["status"] == "blocked_auth" and "15 seconds" in saved["auth_check"]
    assert json.loads(capsys.readouterr().out)["status"] == "blocked_auth"
    assert not (tmp_path / "seen.json").exists()


def test_provider_receives_the_schema_snapshot_bound_to_the_receipt(tmp_path, monkeypatch):
    schema = tmp_path / "schema.json"
    original = json.dumps({"type": "object"})
    schema.write_text(original)
    real_preflight = muse.preflight_cli

    def change_schema_during_preflight(*args, **kwargs):
        real_preflight(*args, **kwargs)
        schema.write_text(json.dumps({"type": "array"}))

    monkeypatch.setattr(muse, "preflight_cli", change_schema_during_preflight)
    assert main(tmp_path, monkeypatch, "--probe", "--output-schema", str(schema), fixture="probe_served.jsonl") == 0
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["schema"] == original
    assert flag(seen["argv"], "--output-schema") != str(schema.resolve())
    assert receipt(tmp_path)["output_schema_sha256"] == muse.digest(original)


def test_this_module_is_executable_as_a_script_with_help():
    import subprocess
    done = subprocess.run([sys.executable, str(support.SCRIPT), "--help"], capture_output=True, text=True, check=False,
        timeout=60)
    assert done.returncode == 0 and "--task-tier" in done.stdout and "--status-contract" in done.stdout


# --- review round 4 regressions ------------------------------------------------

def test_usage_record_cut_by_the_stream_budget_is_not_parsed(tmp_path, monkeypatch):
    first = _usage_frame(1000, 10) + "\n"
    cut = _usage_frame(9000, 99)
    path = tmp_path / "usage.jsonl"
    # The budget ends just after the newer frame's closing brace plus whitespace, so
    # the prefix alone would decode as a valid usage frame.
    path.write_text(first + cut + "  trailing-bytes-the-budget-never-reaches\n")
    monkeypatch.setattr(muse, "MAX_USAGE_STREAM_BYTES", len(first) + len(cut) + 2)
    usage = muse.usage_from_events(path)
    assert usage["observedAtMs"] == 1000


def test_complete_final_record_without_a_newline_is_still_read(tmp_path, monkeypatch):
    last = _usage_frame(2000, 20)
    path = tmp_path / "usage.jsonl"
    path.write_text(_usage_frame(1000, 10) + "\n" + last)
    monkeypatch.setattr(muse, "MAX_USAGE_STREAM_BYTES", path.stat().st_size)
    assert muse.usage_from_events(path)["observedAtMs"] == 2000


@pytest.mark.parametrize("receipt_text", [None, '{"status": "completed"}'])
def test_refusal_never_writes_into_a_directory_another_invocation_claimed(tmp_path, receipt_text):
    # run() refuses an existing directory before setup checks, so this guards the
    # window where another invocation claims the directory after that check.
    output = tmp_path / "artifacts"
    output.mkdir()
    if receipt_text is not None:
        (output / "receipt.json").write_text(receipt_text)
    problem = muse.save_refusal(output, {"status": "blocked_auth"})
    assert problem == "operation directory already exists; refusal receipt not saved"
    if receipt_text is None:
        assert not (output / "receipt.json").exists()
    else:
        assert (output / "receipt.json").read_text() == receipt_text


def test_blocked_auth_reports_an_unsaved_receipt(tmp_path, monkeypatch, capsys):
    env = support.fake_cli(tmp_path, "success.jsonl")
    env.pop("MUSE_CODE_SUBSCRIPTION_KEY")
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(muse, "save_refusal", lambda output, receipt: "refusal receipt not saved: Read-only file system")
    assert muse.main(cli_args(tmp_path, "--status-contract", "master")) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "blocked_auth" and report["receipt_saved"] is False
    assert report["receipt_error"] == "refusal receipt not saved: Read-only file system"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="POSIX permissions; root ignores them")
def test_blocked_auth_reports_a_receipt_it_cannot_save(tmp_path, monkeypatch, capsys):
    env = support.fake_cli(tmp_path, "success.jsonl")
    env.pop("MUSE_CODE_SUBSCRIPTION_KEY")
    monkeypatch.setattr(os, "environ", env)
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        args = cli_args(tmp_path, "--status-contract", "master")
        args[args.index("--output-dir") + 1] = str(locked / "artifacts")
        assert muse.main(args) == 2
    finally:
        locked.chmod(0o700)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "blocked_auth" and report["receipt_saved"] is False
    assert report["receipt_error"].startswith("refusal receipt not saved")


def test_save_refusal_reports_an_unwritable_location_without_raising(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(Path, "mkdir", refuse)
    problem = muse.save_refusal(tmp_path / "artifacts", {"status": "blocked_auth"})
    assert problem == "refusal receipt not saved: Permission denied"


def test_cancellation_is_never_reported_as_blocked_quota(tmp_path):
    trace, errors = tmp_path / "events.jsonl", tmp_path / "stderr.txt"
    trace.write_text("")
    errors.write_text((FIXTURES / "quota_exhausted.stderr.txt").read_text())
    saved = {"status": "interrupted", "exit_code": 143}
    code = muse.master_contract_fields(saved, stopped="interrupted", trace=trace, errors=errors)
    assert (code, saved["status"], saved["stop_reason"], saved["exit_code"]) == (143, "failed", "interrupted", 143)
