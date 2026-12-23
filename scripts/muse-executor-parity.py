#!/usr/bin/env python3
"""Prove the Pack Muse executor and another Muse worker agree on recorded streams.

Runs the Pack executor (`scripts/muse-subscription.py`) and a second worker
implementation (master's `scripts/muse_code_subscription_worker.py`) over the
recorded event streams in `tests/fixtures/muse` and compares what each makes of
them: terminal state and final text, quota classification, usage frames, probe
served-model verification and, from the second worker's own provider registry,
the model and reasoning effort every task tier resolves to. A tier profile file
is exported from that registry and loaded through the Pack's loader, so the
comparison covers the real configuration path.

For a thin adapter, load the executor it actually invokes and check both its
tier choices and the adapter's profile resolution. The other worker runs in a
subprocess because it carries its own `lib` package. Use trusted checkouts only.
Usage (master CI or a local checkout of both repos):

    python3 scripts/muse-executor-parity.py --master-root /path/to/master

Exit 0: identical; 1: a mismatch; 3: no master checkout and --require-master was given. Without a master
checkout the check reports `skipped` and exits 0, so the Pack never depends on it.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

PACK_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = PACK_ROOT / "tests/fixtures/muse"
WORKER = Path("scripts/muse_code_subscription_worker.py")
TIERS = ("light", "standard", "heavy")


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def oversize_stream(directory: Path, limit: int) -> Path:
    path = directory / "oversize.jsonl"
    with path.open("wb") as output:
        delta = {"schema_version": 1, "record_type": "event", "payload_type": "run.output.delta",
                 "payload": {"kind": "run_output_delta", "text": "partial before the oversized record"}}
        output.write(json.dumps(delta).encode() + b"\n")
        output.write(b'{"payload_type": "x", "pad": "' + b"x" * (limit + 1) + b'"}\n')
    return path


def collect(impl: dict) -> dict:
    """Outcomes of one implementation; ``impl`` supplies its parser entry points."""
    streams = sorted(FIXTURES.glob("*.jsonl"))
    stderr = sorted(FIXTURES.glob("*.stderr.txt"))
    out = {"parser": {}, "usage": {}, "served_model": {}, "quota": {}, "limit": impl["limit"]}
    with tempfile.TemporaryDirectory() as tmp:
        for path in streams:
            out["parser"][path.name] = list(impl["parse"](path, Path(tmp)))
            out["usage"][path.name] = impl["usage"](path)
            out["served_model"][path.name] = impl["served"](path)
        out["oversize"] = list(impl["parse"](oversize_stream(Path(tmp), impl["limit"]), Path(tmp)))
    for path in stderr:
        out["quota"][path.name] = impl["quota"](path.read_text())
    return out


def executor_impl(pack, models: set[str] | None = None) -> dict:
    return {"module": pack, "limit": pack.MAX_EVENT_RECORD_BYTES,
            "parse": lambda path, tmp: pack.terminal_output(path, ""),
            "usage": pack.usage_from_events, "quota": pack.quota_exhausted,
            "served": lambda path: pack.probe_served_model(path, models or {pack.MODEL})}


def pack_impl(models: set[str] | None = None) -> dict:
    return executor_impl(load(PACK_ROOT / "scripts/muse-subscription.py", "pack_muse_executor"), models)


def resolve_profiles(executor, exported: dict) -> tuple[dict, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "profiles.json"
        path.write_text(json.dumps(exported))
        profiles = executor.load_tier_profiles(path)
    resolved = {tier: list(executor.select_profile(profiles, tier)) for tier in TIERS}
    return resolved, sorted(profiles["allowed_models"])


def legacy_outcomes(worker) -> dict:
    """Older master checkouts own their parser and build no profile file."""
    def parse(path: Path, tmp: Path):
        final = tmp / "final.md"
        terminal = worker._save_run_output(path, final, "")
        return terminal, final.read_text(encoding="utf-8")

    impl = {"limit": worker.MAX_EVENT_RECORD_BYTES, "parse": parse, "usage": worker.usage_from_events,
            "quota": worker.quota_exhausted, "served": worker._probe_served_model}
    out = collect(impl)
    from autonomy_managed_cli_providers import load_registry
    provider = load_registry()["providers"]["muse_code"]
    out["export"] = {"model": provider["model"], "profiles_by_tier": provider.get("profiles_by_tier", {}),
                     "allowed_models": list(worker.SUBSCRIPTION_MODELS)}
    return out


def master_outcomes(root: Path) -> dict:
    """Run inside the subprocess: import master's worker and collect its outcomes."""
    scripts = str((root / "scripts").resolve())
    pack_scripts = str(Path(__file__).resolve().parent)
    sys.path[:] = [scripts] + [p for p in sys.path if Path(p or ".").resolve() != Path(pack_scripts)]
    worker = load(root / WORKER, "master_muse_worker")

    if hasattr(worker, "EXECUTOR"):
        executor = load(worker.EXECUTOR, "vendored_muse_executor")
        out = collect(executor_impl(executor, set(worker.SUBSCRIPTION_MODELS)))
        out["export"] = worker.tier_profiles()
        out["vendored_tiers"], out["vendored_models"] = resolve_profiles(executor, out["export"])
        out["vendored_defaults"] = [executor.MODEL, executor.DEFAULT_EFFORT]
    else:
        out = legacy_outcomes(worker)
    out["tiers"] = {tier: list(worker.managed_model_profile(tier, None)) for tier in TIERS}
    out["defaults"] = [worker.STANDARD_MODEL, worker.DEFAULT_REASONING_EFFORT]
    out["allowed_models"] = sorted(worker.SUBSCRIPTION_MODELS)
    return out


def differences(pack: dict, master: dict) -> list[str]:
    mismatches = []
    for section in ("parser", "usage", "served_model", "quota"):
        for name in sorted(set(pack[section]) | set(master[section])):
            if pack[section].get(name) != master[section].get(name):
                mismatches.append(f"{section}:{name}: pack={pack[section].get(name)!r} master={master[section].get(name)!r}")
    if pack["oversize"] != master["oversize"]:
        mismatches.append(f"oversize record: pack={pack['oversize']!r} master={master['oversize']!r}")
    if pack.get("limit") != master.get("limit"):
        mismatches.append(f"oversize limit: pack={pack.get('limit')!r} master={master.get('limit')!r}")
    return mismatches


def tier_outcomes(master: dict) -> tuple[dict, list[str]]:
    """Resolve every tier through the Pack loader from master's exported registry block."""
    pack = pack_impl()["module"]
    resolved, models = resolve_profiles(pack, master["export"])
    problems = [f"tier {tier}: pack={resolved[tier]} master={master['tiers'][tier]}"
                for tier in TIERS if resolved[tier] != master["tiers"][tier]]
    if [pack.MODEL, pack.DEFAULT_EFFORT] != master["defaults"]:
        problems.append(f"default model/effort: pack={[pack.MODEL, pack.DEFAULT_EFFORT]} master={master['defaults']}")
    if models != master["allowed_models"]:
        problems.append(f"allowed models: pack={models} master={master['allowed_models']}")
    if "vendored_tiers" in master:
        for tier in TIERS:
            if master["vendored_tiers"][tier] != master["tiers"][tier]:
                problems.append(f"vendored tier {tier} differs from adapter")
        if master["vendored_defaults"] != master["defaults"]:
            problems.append("vendored model/effort default differs from adapter")
        if master["vendored_models"] != master["allowed_models"]:
            problems.append("vendored model allow-list differs from adapter")
    return resolved, problems


def compare(root: Path) -> dict:
    done = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--emit-master", str(root)],
                          capture_output=True, text=True, check=False, timeout=300)
    if done.returncode:
        return {"status": "error", "error": done.stderr.strip()[-800:] or "master outcome collection failed"}
    master = json.loads(done.stdout)
    pack = collect(pack_impl(set(master["allowed_models"])))
    mismatches = differences(pack, master)
    resolved, problems = tier_outcomes(master)
    mismatches += problems
    compared = sum(len(pack[s]) for s in ("parser", "usage", "served_model", "quota"))
    return {"status": "mismatch" if mismatches else "identical", "mismatches": mismatches,
            "checked": {"fixture_outcomes": compared, "tiers": resolved, "default": master["defaults"]}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--master-root", type=Path, help="Checkout of the repository holding the other worker.")
    parser.add_argument("--require-master", action="store_true", help="Exit 3 instead of skipping when it is absent.")
    parser.add_argument("--emit-master", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.emit_master:
        print(json.dumps(master_outcomes(args.emit_master)))
        return 0
    if args.master_root is None or not (args.master_root / WORKER).is_file():
        print(json.dumps({"status": "skipped", "reason": "no master checkout with the Muse worker"}))
        return 3 if args.require_master else 0
    report = compare(args.master_root.resolve())
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "identical" else 1


if __name__ == "__main__":
    raise SystemExit(main())
