#!/usr/bin/env python3
"""PreToolUse hook — model routing enforcement + PR repo targeting guard.

Three invariants:
  1. OSS-eligible agents MUST pass model= explicitly (otherwise tier overrides are bypassed).
  2. Anthropic-locked agents MUST NOT use OSS tier aliases (data sensitivity enforcement).
  3. mcp__github__create_pull_request MUST target the repo whose remote matches the session cwd.

Exit codes:
  0  always (non-zero exit causes Claude Code to treat hook as crashed; use decision:block instead)

Block output:
  {"decision": "block", "reason": "..."} → Claude Code aborts the tool call and shows reason
"""
import json
import os
import re
import sys
from pathlib import Path

# ── Single stdin read ────────────────────────────────────────────────────────
try:
    data = json.loads(sys.stdin.read())
except Exception:
    sys.exit(0)

if not isinstance(data, dict):
    sys.exit(0)

tool_name = data.get("tool_name", "")


def _path_guard() -> None:
    """Enforce the portable path guards declared in ``.ai/guards.json``."""
    if tool_name not in ("Edit", "Write", "NotebookEdit", "Bash"):
        return
    try:
        from guard_check import check_bash, check_edit
    except Exception as exc:
        print(f"[path-guard] unavailable: {exc}", file=sys.stderr)
        return

    repo_root = Path(data.get("cwd") or ".")
    try:
        import subprocess

        resolved = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
            cwd=repo_root,
        )
        if resolved.returncode == 0 and resolved.stdout.strip():
            repo_root = Path(resolved.stdout.strip())
    except Exception as exc:
        print(f"[path-guard] repo-root probe failed: {exc}", file=sys.stderr)

    tool_input = data.get("tool_input") or {}
    try:
        if tool_name == "Bash":
            decision = check_bash(tool_input.get("command", ""), repo_root)
        else:
            target = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
            if not target:
                return
            edit_new = (
                tool_input["new_string"]
                if "new_string" in tool_input
                else tool_input.get("content")
            )
            decision = check_edit(
                target,
                repo_root,
                tool_input.get("old_string"),
                edit_new,
                replace_all=bool(tool_input.get("replace_all", False)),
            )
    except Exception as exc:
        print(json.dumps({
            "decision": "block",
            "reason": (
                f"[GUARD:engine-error] Path guards could not be evaluated: {exc}. "
                "Repair the guard engine before retrying the write."
            ),
        }))
        sys.exit(0)

    if decision.get("action") == "block":
        guard_id = decision.get("guard_id")
        print(json.dumps({
            "decision": "block",
            "reason": (
                f"[GUARD:{guard_id}] {decision.get('reason')} "
                "If the operator's existing explicit task authorization covers this guard's configured scope, "
                f"record guard ID {guard_id} in session_unfreezes and the bypass audit log, "
                "then retry. For a narrower authorized operation, use a dedicated worktree/session "
                "with independent guard state and no concurrent writers. Run the hook/session itself "
                "from that worktree's Git root; changing only a command target or payload cwd is insufficient. "
                "Never open a shared guard-wide exemption. Audit the exact path/operation, "
                "temporarily add only the needed ID for that attempt, then immediately restore "
                "only membership added for this attempt, including after failure. Preserve "
                "pre-existing and unrelated entries; no repeated approval is required. Otherwise obtain specific "
                "operator authorization. "
                f"/unfreeze {guard_id} --reason \"...\" is an optional interface "
                "(session-scoped; auto-clears at the next SessionStart)."
            ),
        }))
        sys.exit(0)

    if decision.get("action") == "allow_unfreeze":
        try:
            import datetime
            import subprocess

            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=2,
                cwd=repo_root,
            ).stdout.strip()
            bypass_log = repo_root / ".ai" / "bypass-log.jsonl"
            bypass_log.parent.mkdir(parents=True, exist_ok=True)
            with bypass_log.open("a", encoding="utf-8") as handle:
                for guard_id in decision.get("guard_ids", [decision.get("guard_id")]):
                    entry = {
                        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        "scope": "pretool/guard-unfreeze",
                        "head": head,
                        "user": "agent",
                        "reason": f"unfreeze:{guard_id}:active",
                    }
                    handle.write(json.dumps(entry) + "\n")
        except Exception as exc:
            print(json.dumps({
                "decision": "block",
                "reason": (
                    "[GUARD:audit-write] The path was session-unfrozen, but its "
                    f"required bypass audit row could not be written: {exc}. "
                    "Restore .ai/bypass-log.jsonl writability before retrying."
                ),
            }))
            sys.exit(0)


# A plugin session can lack a single project, for example a workspace that
# contains several repositories. The global guards still run in that case.
# Project guard bypass audits require an established repository root.
if sys.argv[1:] != ["--without-project"]:
    _path_guard()

# ── PR repo targeting guard ───────────────────────────────────────────────────
if tool_name == "mcp__github__create_pull_request":
    def _pr_guard() -> None:
        import subprocess
        import re
        inp = data.get("tool_input") or {}
        pr_owner = (inp.get("owner") or "").lower()
        pr_repo = (inp.get("repo") or "").lower()
        if not pr_owner or not pr_repo:
            return
        cwd = data.get("cwd")
        if not cwd:
            return  # cwd absent from payload — fail open rather than risk false-positive block
        try:
            out = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                capture_output=True, text=True, timeout=5, cwd=cwd,
            ).stdout.strip()
            m = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?$", out)
            if not m:
                return
            if m.group(1).lower() == pr_owner and m.group(2).lower() == pr_repo:
                return
            print(json.dumps({
                "decision": "block",
                "reason": (
                    f"[PR-GUARD] session cwd remote is '{m.group(1)}/{m.group(2)}' but PR targets "
                    f"'{pr_owner}/{pr_repo}'. cd into a local clone of the target repo first — "
                    f"all edits, commits, pushes, and PR creation must happen from there. "
                    f"Ensure you have cloned the target repo locally before creating PRs."
                ),
            }))
        except Exception:
            pass  # fail open
    _pr_guard()
    sys.exit(0)

def _token_leak_guard(cmd: str):
    """Block shell commands that would print a secret-named variable's value into
    logs or the transcript (the #1 token-leak incident class). Covers echo/printf
    expansion, printenv/declare introspection, and env|grep dumps. Returns a block
    reason, or None if clean. See docs/token-leak-hygiene.md."""
    import re
    if not cmd:
        return None
    # A "secret-named" variable contains one of these keyword components.
    tvar = r"[A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|APIKEY|CREDENTIALS?|PRIVATE_KEY|_KEY|_PAT)[A-Za-z0-9_]*"
    note = (" Use a presence check that never prints the value, e.g. "
            "'[ -n \"${VAR:-}\" ] && echo set'. See docs/token-leak-hygiene.md.")
    # echo/printf expanding a secret-named var ($VAR, ${VAR}, ${VAR:-x}, ${VAR:+x}).
    if re.search(r"(?i)\b(?:echo|printf)\b[^\n|;&]*\$\{?\s*" + tvar, cmd):
        return ("[TOKEN-LEAK] Command echoes/printfs a secret-named variable — this can "
                "leak its value into logs and the transcript." + note)
    # printenv / declare -p of a secret-named var.
    if re.search(r"(?i)\b(?:printenv|declare\s+-p)\b\s+\$?\{?\s*" + tvar, cmd):
        return ("[TOKEN-LEAK] Command introspects a secret-named variable "
                "(printenv/declare -p) — this prints its value." + note)
    # env | grep / printenv | grep — dumps env values through grep.
    if re.search(r"(?i)\b(?:env|printenv)\b[^\n|]*\|\s*grep\b", cmd):
        return ("[TOKEN-LEAK] Piping env/printenv through grep prints matching variable "
                "values." + note)
    return None


if tool_name == "Bash":
    _cmd = str((data.get("tool_input") or {}).get("command", ""))
    _tl = _token_leak_guard(_cmd)
    if _tl:
        print(json.dumps({"decision": "block", "reason": _tl}))
    sys.exit(0)

if tool_name != "Agent":
    sys.exit(0)

tool_input = data.get("tool_input") or {}
model = tool_input.get("model")  # None when caller omitted model=
subagent_type = str(tool_input.get("subagent_type", "general-purpose"))

# ── Scope-budget + broad-dispatch guards ─────────────────────────────────────
# Two containment guards on sub-agent dispatch. Both emit {"decision":"block"}
# with actionable remediation. Tune the agent sets below for your project, or
# relax either to a stderr warning if it is too aggressive for your workflow.
prompt_text = str(tool_input.get("prompt", ""))
run_in_background = bool(tool_input.get("run_in_background", False))

# Write/mutation-capable agents. A dispatch to one of these MUST declare a
# SCOPE_BUDGET block (allowed_paths) so the sub-agent cannot drift off-scope.
WRITE_CAPABLE_AGENTS = {
    "generate", "orchestrator", "infra", "ci-fixer", "test-hardener",
    "prompt-hardener", "memory-keeper", "secrets-handler",
    "main-thread-executor", "general-purpose",
}
# Read-only search/analysis agents subject to the broad-dispatch breadth guard.
BROAD_DISPATCH_AGENTS = {"Explore", "explore-summarised"}

_BREADTH_SIGNALS = (
    "all files", "every file", "entire repo", "whole repo", "whole codebase",
    "across the codebase", "all subdirectories", "all directories",
    "everything in the repo", "scan the repo", "all of the files",
)


def _has_scope_budget(text: str) -> bool:
    import re
    return bool(re.search(r"(?im)^\s*SCOPE_BUDGET\s*:", text)) or "allowed_paths:" in text


def _agent_guard():
    # 1. Scope-budget: write-capable dispatch must declare allowed_paths.
    if subagent_type in WRITE_CAPABLE_AGENTS and not _has_scope_budget(prompt_text):
        return (
            f"[SCOPE-BUDGET] Dispatch to write-capable agent {subagent_type!r} is missing a "
            "SCOPE_BUDGET block. Add one so the sub-agent cannot drift off-scope, e.g.:\n"
            "  SCOPE_BUDGET:\n"
            "  allowed_paths: path/or/glob, second/path\n"
            "If new blocking work falls outside that list, the sub-agent must stop and ask."
        )
    # 2. Broad-dispatch: a single read-only Explore-class agent told to sweep the
    #    whole repo reliably times out. Decompose, scope it, or background it.
    low = prompt_text.lower()
    if (subagent_type in BROAD_DISPATCH_AGENTS
            and any(sig in low for sig in _BREADTH_SIGNALS)
            and not run_in_background):
        return (
            f"[BROAD-DISPATCH] Single {subagent_type!r} agent with whole-repo breadth signals "
            "reliably times out on large repos. Either (1) scope it to specific paths/globs, "
            "(2) decompose via subagent_type=\"orchestrator\", or (3) re-dispatch with "
            "run_in_background=True if you intend a single long-running sweep."
        )
    return None


_guard_reason = _agent_guard()
if _guard_reason:
    print(json.dumps({"decision": "block", "reason": _guard_reason}))
    sys.exit(0)


# ── Model sets ───────────────────────────────────────────────────────────────
# OSS tier aliases resolved by LiteLLM proxy.
# "haiku" is proxy-intercepted → GPT-OSS 120B on Fireworks ($0.80/$3.20/M).
OSS_TIER_ALIASES = {
    "haiku",
    "tier-0-oss-heavy",
    "tier-1-fast",
    "tier-2-agentic",
    "tier-2-agentic-pro",
    "tier-3-tool",
    "tier-3-tool-us",
    "tier-4-extract",
    "tier-5-latency",
}
ANTHROPIC_MODELS = {
    "sonnet",
    "opus",
    "fable",
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-haiku-5-5",
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-haiku-4-5-20251001",
}
VALID_MODELS = OSS_TIER_ALIASES | ANTHROPIC_MODELS

# ── Load routing policy to derive sensitivity clearance and recommendations ───
SENSITIVITY_ORDER = {
    "public": 0,
    "internal": 1,
    "restricted_us_oss_ok": 2,
    "restricted": 3,
}


def _load_routing_config() -> dict | None:
    try:
        _proj = os.environ.get("CLAUDE_PROJECT_DIR")
        _plug = os.environ.get("CLAUDE_PLUGIN_ROOT")
        # consumer override (.claude/) wins, then the bundled plugin default
        # (data/ at the plugin root), then the in-tree fallback. Without the
        # plugin tier, pure-plugin installs find no config and routing fails open.
        _candidates = []
        if _proj:
            _candidates.append(Path(_proj) / ".claude" / "model-routing.json")
        if _plug:
            _candidates.append(Path(_plug) / "data" / "model-routing.json")
        _candidates.append(Path(__file__).parent.parent / ".claude" / "model-routing.json")
        config_path = next((c for c in _candidates if c.exists()), _candidates[-1])
        with open(config_path) as f:
            return json.load(f)
    except Exception:
        return None


def _normalise_sensitivity(value: str) -> str:
    return value.strip().strip('"\'')


def _load_agent_sensitivity(agent_name: str) -> str:
    if not agent_name:
        return "internal"
    # Plugin agents arrive namespaced as "<plugin>:<agent>"; agent files are not.
    agent_name = agent_name.split(":")[-1]
    try:
        # Resolve the agent definition across layouts: consumer-local override
        # (.claude/agents/) wins, then the bundled plugin copy (agents/ at the
        # plugin root — no .claude/ prefix), then the in-tree fallback. Without
        # this, plugin installs silently return the "internal" default and the
        # OSS data-sensitivity guard is bypassed for restricted agents.
        _plug = os.environ.get("CLAUDE_PLUGIN_ROOT")
        _proj = os.environ.get("CLAUDE_PROJECT_DIR")
        _candidates = []
        if _proj:
            _candidates.append(Path(_proj) / ".claude" / "agents" / f"{agent_name}.md")
        if _plug:
            _candidates.append(Path(_plug) / "agents" / f"{agent_name}.md")
        _candidates.append(Path(__file__).parent.parent / ".claude" / "agents" / f"{agent_name}.md")
        agent_path = next((c for c in _candidates if c.exists()), _candidates[-1])
        text = agent_path.read_text()
    except Exception:
        return "internal"
    match = re.search(r"^data_sensitivity:\s*([^#\n]+)", text, re.MULTILINE)
    return _normalise_sensitivity(match.group(1)) if match else "internal"


def _model_sensitivity_max(model_name: str | None, cfg: dict) -> str | None:
    if not model_name or model_name in ("", "default"):
        return None
    for section in ("proxy_intercepted_models", "tier_aliases"):
        mapping = cfg.get(section, {})
        if not isinstance(mapping, dict):
            return "unknown"
        if model_name in mapping:
            meta = mapping[model_name]
            return _declared_sensitivity_max(meta) if isinstance(meta, dict) else "unknown"
    tiers = cfg.get("tier_definitions", {})
    if not isinstance(tiers, dict):
        return "unknown"
    if model_name in tiers:
        return _declared_sensitivity_max(tiers[model_name]) if isinstance(tiers[model_name], dict) else "unknown"
    matched = [_declared_sensitivity_max(tier) for tier in tiers.values()
               if isinstance(tier, dict) and model_name in (tier.get("model"), tier.get("litellm_alias"))]
    # Raw backend names may also name native platform models. Until an explicit
    # route/alias is selected, they cannot borrow a higher namespace's clearance.
    platform_matches = matched
    platforms = cfg.get("platforms", {})
    if not isinstance(platforms, dict):
        return "unknown"
    for platform in platforms.values():
        if not isinstance(platform, dict):
            continue
        registered = _registered_platform_models(platform)
        if model_name in registered:
            platform_matches.append(_declared_sensitivity_max(platform))
    if platform_matches:
        return min(platform_matches, key=lambda level: SENSITIVITY_ORDER.get(level, 0))
    return None


def _registered_platform_models(platform: dict) -> set[str]:
    aliases = platform.get("available_models", [])
    resolution = platform.get("alias_resolution", {})
    if (not isinstance(aliases, list) or not isinstance(resolution, dict)
            or any(not isinstance(alias, str) or not alias for alias in aliases)):
        return set()
    registered = set(aliases)
    for alias in aliases:
        target = resolution.get(alias)
        if target is not None:
            if not isinstance(target, str) or not target:
                return set()
            registered.add(target)
    return registered


def _declared_sensitivity_max(meta: dict) -> str:
    """Only owner-declared route metadata grants clearance, never vendor identity."""
    # restricted is no-AI, so it cannot be a runnable route's clearance ceiling.
    permitted = {"public", "internal", "restricted_us_oss_ok"}
    if "data_sensitivity_max" in meta:
        value = meta["data_sensitivity_max"]
        return value if isinstance(value, str) and value in permitted else "unknown"
    if "data_clearance" not in meta:
        return "internal"
    levels = meta["data_clearance"]
    if (not isinstance(levels, list) or not levels
            or any(not isinstance(level, str) or level not in permitted for level in levels)):
        return "unknown"
    return max(levels, key=SENSITIVITY_ORDER.get)


def _has_clearance(model_name: str | None, required: str, cfg: dict) -> bool:
    required_rank = SENSITIVITY_ORDER.get(required, SENSITIVITY_ORDER["internal"])
    max_sensitivity = _model_sensitivity_max(model_name, cfg)
    if max_sensitivity is None:
        return required_rank <= SENSITIVITY_ORDER["internal"]
    return SENSITIVITY_ORDER.get(max_sensitivity, 0) >= required_rank


routing_config = _load_routing_config()
routing_config_loaded = routing_config is not None
routing_config = routing_config or {}
agent_routing = routing_config.get("agent_routing", {})
# Plugin agents are namespaced "<plugin>:<agent>"; routing + sensitivity keys are bare.
_agent_key = subagent_type.split(":")[-1] if subagent_type else subagent_type
recommended = agent_routing.get(_agent_key, agent_routing.get("default", "tier-1-fast"))
agent_sensitivity = _load_agent_sensitivity(_agent_key)
agent_sensitivity_rank = SENSITIVITY_ORDER.get(agent_sensitivity, SENSITIVITY_ORDER["internal"])
model_omitted = model is None or model == "" or model == "default"

if agent_sensitivity == "restricted":
    print(json.dumps({"decision": "block", "reason":
        "[OSS-GUARD] data_sensitivity=restricted is governance no-AI; no model dispatch is permitted."}))
    sys.exit(0)

model_registered = model in VALID_MODELS or _model_sensitivity_max(model, routing_config) is not None

if agent_sensitivity_rank > SENSITIVITY_ORDER["internal"] and not routing_config_loaded:
    print(json.dumps({
        "decision": "block",
        "reason": (
            f"[OSS-GUARD] Agent dispatch blocked: {subagent_type!r} declares "
            f"data_sensitivity={agent_sensitivity!r}, but .claude/model-routing.json "
            "could not be loaded. Protected-agent routing requires data_sensitivity_max metadata."
        ),
    }))
    sys.exit(0)

if model and not model_registered and agent_sensitivity_rank > SENSITIVITY_ORDER["internal"]:
    print(json.dumps({
        "decision": "block",
        "reason": (
            f"[OSS-GUARD] Agent dispatch blocked: {subagent_type!r} declares "
            f"data_sensitivity={agent_sensitivity!r}, but model={model!r} is not registered "
            "in the hook's valid model set. Add routing metadata before using it for protected data."
        ),
    }))
    sys.exit(0)

if (
    model_omitted
    and agent_sensitivity_rank > SENSITIVITY_ORDER["internal"]
    and not _has_clearance(recommended, agent_sensitivity, routing_config)
):
    print(json.dumps({
        "decision": "block",
        "reason": (
            f"[OSS-GUARD] Agent dispatch blocked: {subagent_type!r} declares "
            f"data_sensitivity={agent_sensitivity!r}, but its configured/default route "
            f"{recommended!r} lacks sufficient clearance. Add an agent_routing entry "
            "with data_sensitivity_max coverage before dispatching this protected agent."
        ),
    }))
    sys.exit(0)

# Protected agents may use approved OSS routes, but only when the alias advertises
# enough data_sensitivity_max clearance. This preserves the 2026-05 policy update
# (OSS approved for most work) without letting secret-bearing flows fall to haiku.
if model and model_registered and not _has_clearance(model, agent_sensitivity, routing_config):
    print(json.dumps({
        "decision": "block",
        "reason": (
            f"[OSS-GUARD] Agent dispatch blocked: {subagent_type!r} declares "
            f"data_sensitivity={agent_sensitivity!r}, but model={model!r} only allows "
            f"data_sensitivity_max={_model_sensitivity_max(model, routing_config)!r}. "
            f"Use model=\"{recommended}\" or another route with sufficient clearance."
        ),
    }))
    sys.exit(0)

# ── OSS-eligible agents: model= must be explicit ─────────────────────────────
if model and model_registered:
    sys.exit(0)

OSS_DISPATCH_NOTE = (
    "OSS routing only activates with explicit model=. "
    "The CLAUDE_CODE_SUBAGENT_MODEL default bypasses per-agent tier config."
)

if model_omitted:
    # Claude Code's Agent tool accepts short aliases; LiteLLM-internal tier names
    # need a Claude Code alias that the proxy intercepts.
    cc_model = "haiku" if recommended in OSS_TIER_ALIASES else recommended
    proxy_note = (
        f"(Proxy routes haiku → {recommended} tier internally.) "
        if cc_model == "haiku" else ""
    )
    reason = (
        f"[OSS-GUARD] Agent dispatch blocked: model= is required. "
        f"Add model=\"{cc_model}\" for {subagent_type!r}. "
        f"Example: Agent(subagent_type=\"{subagent_type}\", model=\"{cc_model}\", ...). "
        f"{proxy_note}{OSS_DISPATCH_NOTE}"
    )
elif model not in VALID_MODELS:
    # Unknown model — warn but allow for internal/public agents only.
    print(
        f"[OSS-GUARD WARN] Agent {subagent_type!r} uses unrecognised model={model!r}. "
        f"Expected one of: {sorted(VALID_MODELS)}",
        file=sys.stderr,
    )
    sys.exit(0)
else:
    sys.exit(0)

# ── Emit block decision ───────────────────────────────────────────────────────
print(json.dumps({"decision": "block", "reason": reason}))
sys.exit(0)
