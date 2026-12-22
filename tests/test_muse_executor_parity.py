"""The cross-executor parity check: skips without a master checkout, detects drift with a stand-in."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/muse-executor-parity.py"
WORKER = Path("scripts/muse_code_subscription_worker.py")


def parity(*args):
    done = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False, timeout=300)
    return done.returncode, done.stdout, done.stderr


def master_checkout():
    for candidate in (os.environ.get("MUSE_PARITY_MASTER_ROOT"), "/home/user/master"):
        if candidate and (Path(candidate) / WORKER).is_file():
            return Path(candidate)
    return None


@pytest.mark.skipif(master_checkout() is None, reason="no master checkout with the Muse worker")
def test_pack_and_master_executors_agree_on_every_recorded_stream_and_tier():
    code, out, err = parity("--master-root", str(master_checkout()))
    assert code == 0, out + err
    report = json.loads(out)
    assert report["status"] == "identical" and report["mismatches"] == []
    assert report["checked"]["fixture_outcomes"] >= 30
    assert report["checked"]["default"] == ["muse-spark-1.3", "high"]


def test_missing_master_is_skipped_unless_required(tmp_path):
    assert parity("--master-root", str(tmp_path))[0] == 0
    code, out, _ = parity("--master-root", str(tmp_path), "--require-master")
    assert code == 3 and json.loads(out)["status"] == "skipped"


def stand_in(tmp_path, *, resolved_heavy=None, terminal_override=""):
    """A minimal second worker built on the Pack executor, optionally made to drift."""
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "autonomy_managed_cli_providers.py").write_text(textwrap.dedent("""
        def load_registry():
            return {"providers": {"muse_code": {"model": "muse-spark-1.3", "profiles_by_tier": {
                "light": {"model": "muse-test-a-1.0", "reasoning_effort": "medium"},
                "standard": {"model": "muse-test-a-1.0", "reasoning_effort": "high"},
                "heavy": {"model": "muse-test-b-1.0", "reasoning_effort": "high"}}}}}
        """))
    (scripts / "muse_code_subscription_worker.py").write_text(textwrap.dedent(f"""
        import importlib.util
        spec = importlib.util.spec_from_file_location("pack", {str(ROOT / "scripts/muse-subscription.py")!r})
        pack = importlib.util.module_from_spec(spec); spec.loader.exec_module(pack)
        MAX_EVENT_RECORD_BYTES = pack.MAX_EVENT_RECORD_BYTES
        STANDARD_MODEL, DEFAULT_REASONING_EFFORT = "muse-spark-1.3", "high"
        SUBSCRIPTION_MODELS = ("muse-spark-1.3", "muse-test-a-1.0", "muse-test-b-1.0")
        usage_from_events, quota_exhausted = pack.usage_from_events, pack.quota_exhausted
        def _probe_served_model(path):
            return pack.probe_served_model(path, set(SUBSCRIPTION_MODELS))
        def _save_run_output(events, final, key):
            terminal, text = pack.terminal_output(events, key)
            {terminal_override}
            final.write_text(text, encoding="utf-8")
            return terminal
        def managed_model_profile(tier, packet):
            profile = __import__("autonomy_managed_cli_providers").load_registry()["providers"]["muse_code"]["profiles_by_tier"][tier]
            if tier == "heavy" and {resolved_heavy!r}:
                return {resolved_heavy!r}
            return profile["model"], profile["reasoning_effort"]
        """))
    return tmp_path


def test_faithful_stand_in_is_identical(tmp_path):
    code, out, err = parity("--master-root", str(stand_in(tmp_path)))
    assert code == 0, out + err
    assert json.loads(out)["status"] == "identical"


def test_a_tier_that_resolves_to_a_different_model_is_a_mismatch(tmp_path):
    code, out, _ = parity("--master-root", str(stand_in(tmp_path, resolved_heavy=("muse-test-a-1.0", "high"))))
    assert code == 1
    assert any(item.startswith("tier heavy") for item in json.loads(out)["mismatches"])


def test_a_parser_that_reads_a_stream_differently_is_a_mismatch(tmp_path):
    root = stand_in(tmp_path, terminal_override='terminal = "completed" if terminal == "unknown" else terminal')
    code, out, _ = parity("--master-root", str(root))
    assert code == 1
    assert any("terminal_mismatch.jsonl" in item for item in json.loads(out)["mismatches"])


def adapter_root(tmp_path, *, drift=""):
    """A thin adapter imports no parser helpers and uses its vendored executor."""
    root = stand_in(tmp_path)
    worker = root / WORKER
    executor = worker.parent / "vendor/muse/bin/muse-subscription.py"
    executor.parent.mkdir(parents=True)
    executor.write_text((ROOT / "scripts/muse-subscription.py").read_text() + "\n" + drift)
    worker.write_text(textwrap.dedent("""
        from pathlib import Path
        from autonomy_managed_cli_providers import load_registry

        EXECUTOR = Path(__file__).resolve().parent / 'vendor/muse/bin/muse-subscription.py'
        STANDARD_MODEL, DEFAULT_REASONING_EFFORT = "muse-spark-1.3", "high"
        SUBSCRIPTION_MODELS = (STANDARD_MODEL, "muse-test-a-1.0", "muse-test-b-1.0")

        def tier_profiles():
            return {**load_registry()["providers"]["muse_code"], "allowed_models": list(SUBSCRIPTION_MODELS)}

        def managed_model_profile(tier, packet):
            row = tier_profiles()["profiles_by_tier"][tier]
            return row["model"], row["reasoning_effort"]
    """))
    return root


def test_thin_adapter_uses_the_pinned_executor_and_real_profile_export(tmp_path):
    code, out, err = parity("--master-root", str(adapter_root(tmp_path)), "--require-master")
    assert code == 0, out + err
    assert json.loads(out)["checked"]["tiers"]["heavy"] == ["muse-test-b-1.0", "high"]


def test_vendored_parser_drift_is_a_mismatch(tmp_path):
    root = adapter_root(tmp_path, drift="def quota_exhausted(stderr): return False")
    code, out, _ = parity("--master-root", str(root))
    assert code == 1
    assert any(item.startswith("quota:") for item in json.loads(out)["mismatches"])


def test_vendored_tier_selection_drift_is_a_mismatch(tmp_path):
    root = adapter_root(tmp_path, drift="def select_profile(profiles, tier): return MODEL, DEFAULT_EFFORT")
    code, out, _ = parity("--master-root", str(root))
    assert code == 1
    assert any("heavy" in item for item in json.loads(out)["mismatches"])


def test_different_record_limits_fail_even_if_both_oversized_streams_are_rejected(tmp_path):
    root = adapter_root(tmp_path, drift="MAX_EVENT_RECORD_BYTES += 1")
    code, out, _ = parity("--master-root", str(root))
    assert code == 1
    assert any(item.startswith("oversize limit:") for item in json.loads(out)["mismatches"])
