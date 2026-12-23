#!/usr/bin/env python3
"""Run a native Muse subscription task without shared tenant infrastructure."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, quote_plus

MODEL = "muse-spark-1.3"
MAX_EVENT_RECORD_BYTES = 16 << 20
MAX_USAGE_LINE_BYTES = 65_536
MAX_USAGE_STREAM_BYTES = 16 << 20
MAX_STDERR_SCAN_BYTES = 65_536
MAX_PROFILE_BYTES = 65_536
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_EFFORT = "high"
TIERS = ("light", "standard", "heavy")
STATUS_CONTRACTS = ("pack", "master")
MODEL_ID_RE = re.compile(r"^muse-[a-z0-9][a-z0-9.\-]{0,62}$")
CONTRIBUTOR_RE = re.compile(r"contributor", re.IGNORECASE)
QUOTA_RE = re.compile(r"(quota|rate[\s_-]*limit|usage[\s_-]*limit|plan[\s_-]*limit|out of credits)", re.IGNORECASE)
PROBE_MISMATCH = "served_model_missing_mismatched_or_ambiguous"
MASTER_AUTH_CHECK = "Muse Code subscription CLI verified (High/Everyday plan is account-side)"
FORBIDDEN = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "META_API_KEY", "MODEL_API_KEY")
RUNTIME_ENV = {
    "PATH", "LANG", "LC_ALL", "TERM", "TMPDIR", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "RUNNER_TRACKING_ID",
    # Keeps the pinned binary (scripts/ci/install-muse-cli.sh) from updating itself mid-run.
    "MUSE_NO_AUTO_UPDATE",
}


class ProcessStartupError(RuntimeError):
    """The provider process could not be started; retain a terminal receipt."""


class SetupBlocked(ValueError):
    """Credential, model or CLI authorization refused before any model turn.

    Still a ValueError, so the default contract is unchanged; the master status
    contract reports it as a ``blocked_auth`` receipt.
    """


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def safe_text(text: str, key: str) -> str:
    if key:
        values = {key, key.encode().hex(), key[::-1], quote(key, safe=""), quote_plus(key),
                  json.dumps(key)[1:-1]}
        for encoded in (base64.b64encode(key.encode()).decode(), base64.urlsafe_b64encode(key.encode()).decode()):
            values.update((encoded, encoded.rstrip("=")))
        for value in sorted(values, key=len, reverse=True):
            text = text.replace(value, "[REDACTED]")
    return text


def terminal_output(path: Path, key: str) -> tuple[str | None, str]:
    """Parse the v1 durable envelope; exit zero alone never proves completion."""
    terminal, text, partial = None, "", ""
    with path.open("rb") as stream:
        # Bound reader memory without silently skipping a large terminal.
        while line := stream.readline(MAX_EVENT_RECORD_BYTES + 1):
            if len(line) > MAX_EVENT_RECORD_BYTES:
                return "output_limit_exceeded", safe_text(partial, key)
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError, RecursionError):
                continue
            if not isinstance(event, dict):
                continue
            payload, kind = event.get("payload"), event.get("payload_type")
            if not isinstance(payload, dict) or not isinstance(kind, str):
                continue
            if kind == "run.output.delta" and isinstance(payload.get("text"), str):
                partial = (partial + payload["text"][-65536:])[-65536:]
            elif (event.get("record_type") == "event" and event.get("schema_version") == 1
                  and kind.startswith("run.terminal.") and payload.get("kind") == "run_terminal"):
                state = payload.get("terminal")
                terminal = state if (state in {"completed", "failed", "cancelled", "interrupted"}
                                     and kind == f"run.terminal.{state}") else "unknown"
                text = payload.get("text") if isinstance(payload.get("text"), str) else ""
    # Partial deltas are recovery evidence, never an eligible completed answer.
    if terminal == "completed" and not text.strip():
        terminal = "unknown"
    return terminal, safe_text(text or partial, key)


def protected_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(text)


def stop_process(process: subprocess.Popen) -> None:
    """Stop the inference process and its tool children on POSIX hosts."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=5)
    except ProcessLookupError:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass  # It exited between the graceful wait and forced kill.
        process.wait(timeout=5)


def execute(command: list[str], workdir: Path, env: dict, stdout, stderr, timeout: int) -> tuple[int, str | None]:
    """Propagate cancellation to provider/tool processes and retain final evidence."""
    try:
        # The provider never reads this process's stdin: an inherited descriptor
        # could stall an unattended run or leak interactive input.
        process = subprocess.Popen(command, cwd=workdir, env=env, stdin=subprocess.DEVNULL, stdout=stdout,
                                   stderr=stderr, start_new_session=os.name == "posix")
    except OSError as exc:
        raise ProcessStartupError(type(exc).__name__) from exc
    interrupted = False
    handlers = {}

    def cancel(_signum, _frame):
        nonlocal interrupted
        if interrupted:
            return
        interrupted = True
        stop_process(process)

    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, cancel)
        try:
            result = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_process(process)
            return 124, "timed_out"
        if interrupted:
            return 143, "interrupted"
        return result, "interrupted" if result in (-signal.SIGTERM, -signal.SIGINT) else None
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)


def quota_exhausted(stderr: str) -> bool:
    """Whether provider diagnostics say the subscription window or plan is spent."""
    return bool(QUOTA_RE.search(stderr or ""))


def check_model(model: str, allowed) -> None:
    if CONTRIBUTOR_RE.search(model or ""):
        raise SetupBlocked("contributor model ids are not authorized")
    if model not in allowed:
        raise SetupBlocked(f"only {', '.join(sorted(allowed))} (Standard) are authorized")


def read_profile_json(path: Path):
    """Decode a size-capped profile file; every decode failure is a ValueError."""
    with path.open("rb") as stream:
        raw = stream.read(MAX_PROFILE_BYTES + 1)
    if len(raw) > MAX_PROFILE_BYTES:
        raise ValueError("tier profile file is too large")
    try:
        return json.loads(raw)
    except RecursionError as exc:  # The byte cap does not bound nesting depth.
        raise ValueError("tier profile file is nested too deeply") from exc


def load_tier_profiles(path: Path) -> dict:
    """Read caller-owned tier profiles; the executor ships none of its own.

    The file is a JSON object: ``profiles_by_tier`` maps light/standard/heavy to
    ``{"model", "reasoning_effort"}``; optional ``model`` is the fallback for a
    tier without a profile (default: the standard model); optional
    ``allowed_models`` widens the model allow-list beyond the models named in
    the file. Contributor and malformed model ids are always refused.
    """
    data = read_profile_json(path)
    if not isinstance(data, dict):
        raise ValueError("tier profile file must be a JSON object")
    unknown = set(data) - {"model", "profiles_by_tier", "allowed_models"}
    if unknown:
        raise ValueError(f"unknown tier profile keys: {', '.join(sorted(unknown))}")
    fallback = data.get("model", MODEL)
    tiers, candidates = {}, [MODEL, fallback]
    profiles = data.get("profiles_by_tier", {})
    if not isinstance(profiles, dict) or set(profiles) - set(TIERS):
        raise ValueError(f"profiles_by_tier must map only {', '.join(TIERS)}")
    for tier, profile in profiles.items():
        if not isinstance(profile, dict) or set(profile) != {"model", "reasoning_effort"}:
            raise ValueError(f"tier {tier} needs exactly model and reasoning_effort")
        if profile["reasoning_effort"] not in EFFORTS:
            raise ValueError(f"tier {tier} reasoning_effort must be one of {', '.join(EFFORTS)}")
        tiers[tier] = (profile["model"], profile["reasoning_effort"])
        candidates.append(profile["model"])
    extra = data.get("allowed_models", [])
    if not isinstance(extra, list):
        raise ValueError("allowed_models must be a list")
    candidates.extend(extra)
    # Check every id before hashing it: a list or object here must be a usage
    # error, not a TypeError traceback from set insertion.
    for model in candidates:
        if not isinstance(model, str) or not MODEL_ID_RE.fullmatch(model) or CONTRIBUTOR_RE.search(model):
            raise ValueError("tier profile model ids must be standard Muse model ids")
    return {"model": fallback, "tiers": tiers, "allowed_models": frozenset(candidates)}


def select_profile(profiles: dict, tier: str) -> tuple[str, str]:
    """Model and reasoning effort for a tier; a tier without a profile keeps the fallback."""
    return profiles["tiers"].get(tier, (profiles["model"], DEFAULT_EFFORT))


def iter_events(path: Path):
    """Yield JSON event objects; an oversized record yields one marker and stops."""
    try:
        with path.open("rb") as stream:
            while line := stream.readline(MAX_EVENT_RECORD_BYTES + 1):
                if len(line) > MAX_EVENT_RECORD_BYTES:
                    yield {"_runner_output_limit": True}
                    return
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    continue
                if isinstance(event, dict):
                    yield event
    except OSError:
        return


EVIDENCE_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _usage_model(usage: dict, command: str) -> str | None:
    """The one model a ``run.usage`` frame reports for exactly one completed call."""
    if usage.get("command_id") != command:
        return None
    if any(type(usage.get(key)) is not int or usage[key] != 1 for key in ("calls", "completed_calls")):
        return None
    models = usage.get("models")
    if not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict):
        return None
    model = models[0].get("model")
    if type(models[0].get("calls")) is not int or models[0]["calls"] != 1 or not isinstance(model, str):
        return None
    return model


def _stream(payload: dict):
    """The ``(id, kind)`` of a payload's ``run_stream``, or None unless both are strings."""
    stream = payload.get("run_stream")
    if not isinstance(stream, dict):
        return None
    ident, kind = stream.get("id"), stream.get("kind")
    return (ident, kind) if isinstance(ident, str) and ident and isinstance(kind, str) else None


def _configured_model(configured: dict, terminal: dict, command: str) -> str | None:
    """The model a ``run.model.configured`` event names under the terminal's command and stream."""
    if configured.get("command_id") != command or not isinstance(configured.get("kind"), str):
        return None
    ours = _stream(configured)
    if ours is None or ours != _stream(terminal):
        return None
    model = configured.get("model_id")
    return model if isinstance(model, str) and MODEL_ID_RE.fullmatch(model) else None


def _probe_events(path: Path):
    """The probe's usage, configured and terminal payloads, or None if any is ambiguous."""
    usage = terminal = configured = None
    for event in iter_events(path):
        kind = event.get("payload_type")
        if event.get("_runner_output_limit") is True:
            return None
        if isinstance(kind, str) and kind.startswith("tool."):
            return None
        if event.get("schema_version") != 1:
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or not isinstance(kind, str):
            continue
        if kind == "run.usage" and event.get("record_type") == "status":
            if usage is not None or payload.get("kind") != "run_usage":
                return None
            usage = payload
        elif kind == "run.model.configured" and event.get("record_type") == "event":
            if configured is not None:
                return None
            configured = payload
        elif kind.startswith("run.terminal.") and event.get("record_type") == "event":
            if terminal is not None or kind != "run.terminal.completed" or payload.get("kind") != "run_terminal":
                return None
            terminal = payload
    return usage, configured, terminal


def served_model_evidence(path: Path, allowed=None) -> dict | None:
    """Verify a single-turn probe's model against its completed terminal.

    Prefers the CLI's ``run.usage`` frame: exactly one completed call by one
    model under the terminal's command. CLIs that no longer emit it report one
    ``run.model.configured`` event instead; that is accepted under the same
    command and labelled ``configured``, because it names the model the run was
    configured with rather than counting served calls. Returns
    ``{"model", "evidence"[, "source"]}``, or None when evidence is missing,
    duplicated, mismatched or ambiguous, when any tool ran, or when the model is
    outside ``allowed``.
    """
    events = _probe_events(path)
    if events is None:
        return None
    usage, configured, terminal = events
    if terminal is None or terminal.get("terminal") != "completed":
        return None
    command = terminal.get("command_id")
    if not isinstance(command, str) or not command:
        return None
    named = _configured_model(configured, terminal, command) if configured is not None else None
    if configured is not None and named is None:
        return None
    if usage is not None:
        model, evidence = _usage_model(usage, command), "usage"
        if named is not None and named != model:
            return None
    else:
        model, evidence = named, "configured"
    if model is None or (allowed is not None and model not in allowed):
        return None
    result = {"model": model, "evidence": evidence}
    source = configured.get("source") if configured is not None else None
    if isinstance(source, str) and EVIDENCE_LABEL_RE.fullmatch(source):
        result["source"] = source
    return result


def probe_served_model(path: Path, allowed=None) -> str | None:
    """The verified model of a single-turn probe, or None (see served_model_evidence)."""
    found = served_model_evidence(path, allowed)
    return found["model"] if found else None


def validated_subscription_usage(value: object) -> dict | None:
    """Retain only the installed subscription usage schema, never arbitrary data."""
    if not isinstance(value, dict):
        return None
    tier = value.get("tier")
    if not isinstance(tier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", tier):
        return None

    def integer(obj: dict, key: str, minimum: int = 0) -> bool:
        return type(obj.get(key)) is int and obj[key] >= minimum

    window, weekly = value.get("window"), value.get("weekly")
    if not integer(value, "observedAtMs") or not isinstance(window, dict) or not isinstance(weekly, dict):
        return None
    if not all(integer(block, key) for block in (window, weekly) for key in ("usedPercent", "resetsAtMs")):
        return None
    if not integer(window, "windowDurationMins", 1):
        return None
    return {"tier": tier, "observedAtMs": value["observedAtMs"],
            "window": {field: window[field] for field in ("usedPercent", "resetsAtMs", "windowDurationMins")},
            "weekly": {field: weekly[field] for field in ("usedPercent", "resetsAtMs")}}


def usage_from_events(path: Path) -> dict | None:
    """Newest well-formed subscription usage frame, or None when none is exposed.

    Absence is unavailable telemetry, never a zero-usage observation.
    """
    latest = None
    try:
        with path.open("rb") as stream:
            for line in bounded_records(stream):
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    continue
                if not isinstance(event, dict) or event.get("method") != "usage/changed":
                    continue
                usage = validated_subscription_usage(event.get("params"))
                if usage is not None and (latest is None or usage["observedAtMs"] >= latest["observedAtMs"]):
                    latest = usage
    except OSError:
        return None
    return latest


def bounded_records(stream):
    """Yield whole event lines within the usage stream budget; never a fragment.

    An oversized line is skipped to its end, and a line the budget cuts before
    its newline ends the scan unless the stream ends there too.
    """
    remaining = MAX_USAGE_STREAM_BYTES
    while remaining > 0:
        line = stream.readline(min(MAX_USAGE_LINE_BYTES + 1, remaining))
        if not line:
            return
        remaining -= len(line)
        if remaining == 0 and not line.endswith(b"\n") and stream.read(1) != b"":
            return
        if len(line) <= MAX_USAGE_LINE_BYTES:
            yield line
        else:
            remaining = skip_line_rest(stream, line, remaining)


def skip_line_rest(stream, line: bytes, remaining: int) -> int:
    """Consume the rest of an oversized line within the budget; return what is left."""
    while line and not line.endswith(b"\n") and remaining > 0:
        line = stream.readline(min(MAX_USAGE_LINE_BYTES + 1, remaining))
        remaining -= len(line)
    return remaining


def read_tail(path: Path, limit: int = MAX_STDERR_SCAN_BYTES) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - limit))
            return stream.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def build_command(executable: str, model: str, args, prompt_snapshot: Path, workdir: Path,
                  schema_snapshot: Path | None = None) -> list[str]:
    probe = getattr(args, "probe", False)
    command = [executable, "exec", "--json", "--model", model, "--provider", "meta",
               "--reasoning-effort", args.reasoning_effort, "--contributor-mode", "off",
               "--disable-approval"]
    if not probe:
        command.append("--trust-workspace")
    command += ["--no-foreign-personal-context", "--disable-web-tools", "--disable-reminders",
                "--disable-request-user-input", "-c", 'run.subagent_delegation_mode="off"',
                "--max-model-steps", "1" if probe else str(args.max_model_steps),
                "--prompt-file", str(prompt_snapshot)]
    if probe:
        command += ["--preset", "empty", "--disable-shell", "--disable-write", "--no-session-log"]
        if schema_snapshot is not None:
            command += ["--output-schema", str(schema_snapshot)]
        elif getattr(args, "output_schema", None):
            command += ["--output-schema", str(args.output_schema.resolve())]
        command += ["--workspace", str(workdir)]
    elif args.read_only:
        command.extend(["--disable-write", "--disable-shell"])
    elif getattr(args, "no_shell", False):
        # Bounded editing (e.g. a repair leg): workspace writes stay inside the
        # CLI's default sandbox, but no shell tool can run repository code.
        command.append("--disable-shell")
    return command


def master_error(receipt: dict, stopped: str | None, quota: bool) -> str:
    if quota:
        return "subscription quota exhausted"
    if stopped in ("timed_out", "startup_failed"):
        return f"Muse Code execution failed safely: {receipt.get('startup_error', 'TimeoutExpired')}"
    return "Muse Code did not complete a verified terminal event; inspect protected runner artifacts"


def master_contract_fields(receipt: dict, *, stopped: str | None, trace: Path, errors: Path) -> int:
    """Map a finished receipt onto the master worker's status and exit-code contract.

    Pack statuses ``timed_out``/``interrupted``/``startup_failed`` become
    ``failed`` (the original is kept as ``stop_reason``); a nonzero provider
    exit whose diagnostics say the plan or window is spent becomes
    ``blocked_quota``. Returns the process exit code. See the compatibility
    table in docs/muse-subscription.md.
    """
    provider_code = receipt["exit_code"]
    if stopped:
        receipt["stop_reason"] = stopped
        receipt["status"] = "failed"
    # Only the provider's own positive exit can mean blocked_quota. A timeout, a
    # failed start or a cancellation keeps its stop reason, a signal death
    # (negative status) stays failed, and so does the normalized fallback code (2)
    # for a zero exit without a terminal.
    quota = (stopped is None and provider_code is not None and provider_code > 0
             and quota_exhausted(read_tail(errors)))
    if quota:
        receipt["status"] = "blocked_quota"
    if receipt["status"] != "completed":
        receipt["error"] = master_error(receipt, stopped, quota)
    usage = usage_from_events(trace)
    if usage is not None:
        receipt.update(provider_usage=usage, subscription_plan=usage["tier"], subscription_usage_available=True)
    code = master_exit_code(receipt["status"], stopped, provider_code)
    if provider_code is not None and provider_code < 0:
        receipt["provider_signal"] = -provider_code
    # The receipt records the exit code the process actually returns.
    receipt["exit_code"] = code
    return code


def master_exit_code(status: str, stopped: str | None, provider_code: int | None) -> int:
    """Process exit code under the master contract; a signal death (negative) exits 2."""
    if status == "completed":
        return 0
    if stopped in ("timed_out", "startup_failed"):
        return {"timed_out": 124, "startup_failed": 127}[stopped]
    return provider_code if provider_code and provider_code > 0 else 2


def reusable_result(output: Path, identity: dict) -> dict | None:
    """The matching completed receipt of an earlier identical operation, if any.

    Raises when an existing operation directory cannot be safely reused: paid
    inference is never repeated over unreconciled evidence.
    """
    receipt_path, final_path = output / "receipt.json", output / "final.md"
    if receipt_path.is_file() and final_path.is_file():
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(receipt, dict):
            raise ValueError("Existing receipt is invalid; reconciliation required")
        final = final_path.read_text(encoding="utf-8")
        optional_match = all(receipt.get(k) == identity.get(k) for k in OPTIONAL_IDENTITY_KEYS)
        if (optional_match and all(receipt.get(k) == v for k, v in identity.items())
                and receipt.get("status") == "completed"
                and final.strip() and receipt.get("final_sha256") == digest(final)):
            return receipt
    raise ValueError("Existing operation needs reconciliation; paid inference was not repeated")


# Optional reuse-identity controls. Absent means the default, so a request and
# a stored receipt must agree on each of them (both absent, or equal).
OPTIONAL_IDENTITY_KEYS = ("task_tier", "probe", "output_schema_sha256", "status_contract", "no_shell")


def operation_identity(args, prompt: str, workdir: Path, model: str, schema_text: str | None = None) -> dict:
    identity = {"operation_id": args.operation_id, "prompt_sha256": digest(prompt),
                "workdir": str(workdir), "read_only": args.read_only, "model": model,
                "reasoning_effort": args.reasoning_effort, "max_model_steps": args.max_model_steps,
                "timeout_seconds": args.timeout_seconds}
    # Optional controls enter the reuse identity only when used, so a plain
    # invocation keeps the exact receipt it always had.
    schema = getattr(args, "output_schema", None)
    if schema_text is None and schema:
        schema_text = schema.read_text(encoding="utf-8")
    contract = getattr(args, "status_contract", "pack")
    for name, value in (("task_tier", getattr(args, "task_tier", None)), ("probe", getattr(args, "probe", False)),
                        ("output_schema_sha256", digest(schema_text) if schema_text is not None else None),
                        ("status_contract", contract if contract != "pack" else None),
                        ("no_shell", getattr(args, "no_shell", False))):
        if value:
            identity[name] = value
    return identity


def run_preflight(command: list[str], clean: dict, label: str) -> subprocess.CompletedProcess:
    """Run one preflight probe; a probe that cannot start or answer is a setup refusal."""
    try:
        return subprocess.run(command, env=clean, capture_output=True, text=True, timeout=15, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SetupBlocked(f"Muse CLI {label} did not answer within 15 seconds") from exc
    except OSError as exc:
        # e.g. an executable script whose interpreter is missing: `which` finds it,
        # but it cannot be launched.
        raise SetupBlocked(f"Muse CLI {label} could not be started: {exc.strerror or type(exc).__name__}") from exc


def preflight_cli(executable: str, clean: dict, receipt: dict) -> None:
    """Attest version and sandbox default before any credential is injected."""
    version = run_preflight([executable, "--version"], clean, "--version")
    version_text = (version.stdout + version.stderr).strip()
    match = re.search(r"\bmuse(?:\s+code)?\s+(\d+)\.(\d+)\.(\d+)\b", version_text, re.IGNORECASE)
    if version.returncode or not match or tuple(map(int, match.groups())) < (1, 4, 9):
        raise SetupBlocked("Muse CLI 1.4.9 or newer is required before credential injection")
    help_result = run_preflight([executable, "exec", "--help"], clean, "exec --help")
    help_text = help_result.stdout + help_result.stderr
    if help_result.returncode or "sandbox are ON by default" not in help_text:
        raise SetupBlocked("Installed CLI does not attest the expected sandbox default")
    receipt["cli_version"] = version_text[:160]
    receipt["sandbox_default_verified"] = True
    receipt["exec_help_sha256"] = digest(help_text)


def run(args, env: dict[str, str]) -> int:
    workdir, output = args.workdir.resolve(), args.output_dir.resolve()
    prompt = args.prompt_file.read_text(encoding="utf-8")
    if not prompt.strip():
        raise ValueError("Prompt must not be empty")
    model = getattr(args, "model", None) or MODEL
    allowed = getattr(args, "allowed_models", None) or {MODEL}
    contract = getattr(args, "status_contract", "pack")
    # Read the output schema once: the digest bound to the receipt and the
    # schema the provider receives are the same bytes.
    schema = getattr(args, "output_schema", None)
    schema_text = schema.read_text(encoding="utf-8") if schema else None
    identity = operation_identity(args, prompt, workdir, model, schema_text)
    if output.is_relative_to(workdir):
        raise ValueError("Protected receipts must be outside the workspace (for example RUNNER_TEMP)")
    if output.exists() and not args.dry_run:
        print(json.dumps({**reusable_result(output, identity), "reused_completed_result": True}))
        return 0
    if not workdir.is_dir():
        raise ValueError("Workdir must be an existing directory")
    if any(env.get(name) for name in FORBIDDEN):
        raise SetupBlocked("Remove ambient usage-priced provider credentials before subscription execution")
    check_model(model, allowed)
    key = (env.get("MUSE_CODE_SUBSCRIPTION_KEY") or "").strip()
    if not key:
        raise SetupBlocked("Tenant-owned MUSE_CODE_SUBSCRIPTION_KEY is not provisioned")
    executable = shutil.which("muse", path=env.get("PATH"))
    if not executable:
        raise SetupBlocked("Install the official Muse CLI before running this task")
    executable = os.path.abspath(executable)  # Discovery uses the caller's PATH, execution uses workdir.
    clean = {k: v for k, v in env.items() if k in RUNTIME_ENV}
    receipt = {"version": 1, **identity, "runtime_provider": "muse_code", "transport": "native_cli",
               "billing_mode": "subscription", "allow_usage_priced_api": False, "model": model,
               "started_at": datetime.now(UTC).isoformat(), "subscription_usage_available": False,
               "billing_evidence": "declared_credential_contract", "account_plan_verified": False}
    if contract == "master":
        receipt.update(auth_check=MASTER_AUTH_CHECK, subscription_plan=None)
    with tempfile.TemporaryDirectory(prefix="muse-home-") as home:
        clean["HOME"] = home
        preflight_cli(executable, clean, receipt)
        if args.dry_run:
            print(json.dumps({**receipt, "status": "dry_run"}))
            return 0
        output.mkdir(parents=True, mode=0o700)
        output.chmod(0o700)
        receipt["status"] = "running"
        protected_write(output / "receipt.json", json.dumps(receipt, indent=2) + "\n")
        # Execute exactly the instructions bound to the receipt, even if the
        # caller's source file changes after it was read and hashed.
        prompt_snapshot = Path(home) / "prompt.md"
        protected_write(prompt_snapshot, prompt)
        schema_snapshot = None
        if schema_text is not None:
            schema_snapshot = Path(home) / "output-schema.json"
            protected_write(schema_snapshot, schema_text)
        # Parent secrets and personal configuration never enter the provider
        # process. Only the explicitly named CLI subscription key is injected.
        clean["META_API_KEY"] = key
        command = build_command(executable, model, args, prompt_snapshot, workdir, schema_snapshot)
        trace, errors = output / "events.jsonl", output / "stderr.txt"
        with (
            os.fdopen(os.open(trace, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stdout,
            os.fdopen(os.open(errors, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stderr,
        ):
            try:
                exit_code, stopped = execute(command, workdir, clean, stdout, stderr, args.timeout_seconds)
            except ProcessStartupError as exc:
                exit_code, stopped = 127, "startup_failed"
                receipt["startup_error"] = str(exc)
        terminal, final = terminal_output(trace, key)
        if terminal == "output_limit_exceeded":
            receipt["output_parse_error"] = "event_record_exceeds_16_mib"
            terminal = None
        protected_write(output / "final.md", final)
        # Raw events/stderr are private diagnostics and must never be uploaded
        # wholesale. Workflow artifacts contain only the receipt and final.
        receipt.update(exit_code=exit_code, provider_terminal=terminal,
                       final_message_available=bool(final.strip()), final_sha256=digest(final),
                       completed_at=datetime.now(UTC).isoformat())
        completed = exit_code == 0 and terminal == "completed" and bool(final.strip())
        if completed and getattr(args, "probe", False):
            found = served_model_evidence(trace, allowed)
            if found and found["model"] == model:
                receipt["served_model"] = model
                receipt["served_model_evidence"] = found["evidence"]
                if "source" in found:
                    receipt["served_model_source"] = found["source"]
            else:
                receipt["output_parse_error"] = PROBE_MISMATCH
                completed = False
        receipt["status"] = stopped or ("completed" if completed else "failed")
        if contract == "master":
            code = master_contract_fields(receipt, stopped=stopped, trace=trace, errors=errors)
        else:
            code = 0 if receipt["status"] == "completed" else 2
        protected_write(output / "receipt.json", json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))
    return code


def blocked_auth(args, reason: str) -> int:
    """Master-contract report for a refused setup: a ``blocked_auth`` receipt.

    A dry run only prints it. A real run saves it only in an operation
    directory it creates itself, claimed exclusively as a run claims its own, so
    it never writes beside or over another invocation's receipt. When it is not
    saved, the printed report says so with ``receipt_saved: false``.
    """
    receipt = {"version": 1, "operation_id": args.operation_id, "runtime_provider": "muse_code",
               "transport": "native_cli", "billing_mode": "subscription", "allow_usage_priced_api": False,
               "started_at": datetime.now(UTC).isoformat(), "status": "blocked_auth", "auth_check": reason,
               "model": getattr(args, "model", None) or MODEL, "reasoning_effort": args.reasoning_effort,
               "subscription_plan": None, "subscription_usage_available": False}
    report = receipt
    if not args.dry_run:
        problem = save_refusal(args.output_dir.resolve(), receipt)
        if problem:
            report = {**receipt, "receipt_saved": False, "receipt_error": problem}
    print(json.dumps(report))
    return 2


def save_refusal(output: Path, receipt: dict) -> str | None:
    """Save a refusal receipt in a newly claimed directory; return why it was not saved."""
    try:
        output.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        return "operation directory already exists; refusal receipt not saved"
    except OSError as exc:
        return f"refusal receipt not saved: {exc.strerror or type(exc).__name__}"
    receipt_path = output / "receipt.json"
    try:
        output.chmod(0o700)
        fd = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt, indent=2) + "\n")
    except OSError as exc:
        release_refusal_claim(output, receipt_path)
        return f"refusal receipt not saved: {exc.strerror or type(exc).__name__}"
    return None


def release_refusal_claim(output: Path, receipt_path: Path) -> None:
    """Undo a refusal's own partial claim so a corrected retry can start cleanly.

    Only this invocation created the directory, and no provider turn ran, so
    removing it discards nothing another run wrote. Best effort: a removal that
    fails leaves an incomplete directory, which the next run reports for
    reconciliation rather than reusing.
    """
    for remove in (receipt_path.unlink, output.rmdir):
        try:
            remove()
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, default=None, help="Defaults to the current directory.")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--model", help=f"Standard model id; default {MODEL} (others need --tier-profiles).")
    source.add_argument("--task-tier", choices=TIERS,
                        help="Select model and reasoning effort from --tier-profiles (opt-in; default off).")
    parser.add_argument("--tier-profiles", type=Path,
                        help="Caller-owned JSON tier profiles and model allow-list; see docs/muse-subscription.md.")
    parser.add_argument("--reasoning-effort", choices=EFFORTS, default=None, help=f"Default {DEFAULT_EFFORT}.")
    parser.add_argument("--max-model-steps", type=int, default=80)
    parser.add_argument("--timeout-seconds", type=int, default=1200)
    parser.add_argument("--read-only", action="store_true", help="Disable shell and write tools for a provider canary.")
    parser.add_argument("--no-shell", action="store_true",
                        help="Keep workspace write tools but disable the shell tool (bounded editing).")
    parser.add_argument("--probe", action="store_true",
                        help="Single-turn read-only probe with no tools; verifies the served model. Needs --workdir.")
    parser.add_argument("--output-schema", type=Path, help="Native JSON schema for a --probe.")
    parser.add_argument("--status-contract", choices=STATUS_CONTRACTS, default="pack",
                        help="pack (default) or master: report blocked_auth/blocked_quota and master exit codes.")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def resolve_selection(parser: argparse.ArgumentParser, args) -> None:
    """Fill model, effort and allow-list from the flags; fail with a usage error."""
    if args.max_model_steps < 1 or args.timeout_seconds < 1 or not args.operation_id.strip():
        parser.error("Operation ID and positive step/time limits are required")
    if args.probe and args.workdir is None:
        parser.error("--probe requires an explicit isolated --workdir")
    if args.no_shell and (args.read_only or args.probe):
        parser.error("--no-shell is for editing runs; --read-only and --probe already disable shell")
    if args.output_schema is not None and (not args.probe or not args.output_schema.is_file()):
        parser.error("--output-schema requires --probe and an existing schema file")
    args.allowed_models = {MODEL}
    profiles = None
    if args.tier_profiles is not None:
        try:
            profiles = load_tier_profiles(args.tier_profiles)
        except (OSError, ValueError) as exc:
            parser.error(f"tier profiles unresolved: {exc}")
        args.allowed_models = set(profiles["allowed_models"])
    if args.task_tier:
        if profiles is None:
            parser.error("--task-tier requires --tier-profiles")
        if args.reasoning_effort is not None:
            parser.error("--task-tier selects both model and reasoning effort")
        args.model, args.reasoning_effort = select_profile(profiles, args.task_tier)
    else:
        args.model = args.model if args.model is not None else MODEL
        args.reasoning_effort = args.reasoning_effort or DEFAULT_EFFORT
    if args.probe:
        args.read_only = True
    args.workdir = args.workdir if args.workdir is not None else Path.cwd()


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    resolve_selection(parser, args)
    try:
        return run(args, dict(os.environ))
    except SetupBlocked as exc:
        if args.status_contract == "master":
            return blocked_auth(args, str(exc))
        print(json.dumps({"status": "blocked", "error": str(exc)}))
        return 2
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
