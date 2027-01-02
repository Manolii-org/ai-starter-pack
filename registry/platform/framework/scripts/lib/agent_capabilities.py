#!/usr/bin/env python3
"""Resolve a session capability manifest to the env-var NAMES it may hold.

Contract: docs/contracts/credential-capabilities.md. Names only — this
CLI never sees, fetches or prints a credential value. Shared review endpoint
helpers read only the configured router credential and never print it. Fail-closed: an
unknown capability, a malformed manifest or a broken table exits 2.

Usage:
  python3 scripts/lib/agent_capabilities.py --manifest M [--table T]
      [--names-only | --report]
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
import subprocess
import sys

VALID_SOURCES = {"env", "doppler", "broker", "mcp"}
VALID_RETRIEVAL = {"eager", "deferred"}
VALID_PRIVILEGE = {"standard", "managed", "privileged"}
VALID_MODES = {"capabilities", "legacy"}
# Read-only PR Assessment reviewers. None of these names is a credential
# capability, and none grants a write or deploy secret.
READ_ONLY_DIRECT_REVIEWERS = frozenset({
    "docs-fact-check",
    "scope-adherence",
    "security-boundary-test",
    "security-deep-dive",
    "shell-security",
})

class RouteAdmissionError(ValueError):
    """The requested transport has no admitted consumer policy (no secrets)."""


AUTOMATION_CONTEXT = Path("/input/codex-automation.json")


def _guest_metadata(environ):
    """Controller coordinates/roster in a guest, not a manufactured hosted job.

    Host admission and actual execution proof remain outside the guest. Load
    only the accepted pure metadata helper's source, never a package/cache.
    """
    if environ.get("CODEX_AUTOMATION_MODE") != "required" or environ.get("GITHUB_ACTIONS") == "true":
        raise ValueError("subscription_guest_context_unavailable")
    if any("DOPPLER" in k or k == "GH_PAT" or k.endswith(
            ("_TOKEN", "_API_KEY", "_MASTER_KEY", "_PRIVATE_KEY", "_SECRET_KEY", "_PASSWORD")) for k in environ):
        raise ValueError("subscription_guest_context_unavailable")
    try:
        info = AUTOMATION_CONTEXT.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o222:
            raise ValueError("context not immutable")
    except (OSError, ValueError):
        raise ValueError("subscription_guest_context_unavailable") from None
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "ci/codex_automation_context.py"
    spec = importlib.util.spec_from_file_location("_subscription_guest_metadata", path)
    if spec is None or spec.loader is None:
        raise ValueError("subscription_guest_context_unavailable")
    try:
        module = importlib.util.module_from_spec(spec)
        exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected -- fixed trusted path in this tree, loaded from verified bytes without a bytecode cache
        return module.read_context(AUTOMATION_CONTEXT, environ)
    except (OSError, ImportError, SyntaxError):
        raise ValueError("subscription_guest_context_unavailable") from None


def review_mode(environ=None):
    """The configured review lane; provider-direct credits are never a default.

    A legacy restrictive engagement flag is not authority to change egress.
    Such consumers must retain their explicit admitted lane until their owner
    supplies a compatible policy. Ordinary framework reviews use the router.
    """
    env = os.environ if environ is None else environ
    mode = env.get("SECURITY_REVIEW_MODE", "governed")
    if mode not in {"governed", "direct", "estate-ci-v1"}:
        raise RouteAdmissionError("unsupported security review mode")
    if mode != "direct" and env.get("CLIENT_AI_POLICY"):
        raise RouteAdmissionError(
            "client review policy has no compatible declared route; "
            "the framework will not infer egress permission or require a vendor key"
        )
    return mode


def governed_review_endpoint(environ=None):
    """Resolve an explicit HTTPS router without reading any direct credential.

    The Messages wire is compatibility, not a provider selection. A missing
    router or credential remains missing coverage; no provider is a fallback.
    """
    env = os.environ if environ is None else environ
    base = (env.get("LITELLM_PROXY_URL") or env.get("ANTHROPIC_BASE_URL") or "").strip().rstrip("/")
    try:
        parsed = urlsplit(base)
        host = (parsed.hostname or "").lower().rstrip(".")
        parsed.port
    except ValueError:
        return "", "", True
    if (parsed.scheme != "https" or not host or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or host in {"api.anthropic.com", "api.openai.com", "generativelanguage.googleapis.com"}
            or host.endswith((".anthropic.com", ".openai.com", ".openai.azure.com"))):
        return "", "", True
    key = ""
    for name in ("LLM_API_KEY", "LITELLM_MASTER_KEY", "ANTHROPIC_API_KEY"):
        value = (env.get(name) or "").strip()
        if value.lower() == "bearer":
            continue
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        if value and not value.lower().startswith(("sk-ant-", "sk-proj-", "sk-svcacct-")):
            key = value
            break
    if base.endswith("/v1/messages"):
        url = base
    elif base.endswith("/v1"):
        url = base + "/messages"
    else:
        url = base + "/v1/messages"
    return key, url, True


def assessment_context(environ=None):
    """Local artifact provenance under an existing trusted Actions launcher.

    This is not provider execution acknowledgement or standalone authentication.
    The workflow restores producers from base, clears candidate files, and binds
    artifact transfer to this run. Candidate/model fields cannot choose the roster.
    Local legacy callers remain compatible; hosted missing context fails closed.
    """
    env = os.environ if environ is None else environ
    if env.get("CODEX_AUTOMATION_MODE"):
        value = _guest_metadata(env)
        return {"version": 1, "repository": value["repository"], "head": value["head_sha"],
                "base": value["base_sha"], "run": str(value["controller_run_id"]),
                "attempt": str(value["controller_run_attempt"])}
    if env.get("GITHUB_ACTIONS") != "true":
        return None
    try:
        event = _load_json(env.get("GITHUB_EVENT_PATH", ""), "launch event")
        repository = event["repository"]["full_name"]
        head = event["pull_request"]["head"]["sha"]
        base = event["pull_request"]["base"]["sha"]
        run, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
        if (repository != env.get("GITHUB_REPOSITORY")
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
                or not all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{40}", x) for x in (head, base))
                or not all(isinstance(x, str) and re.fullmatch(r"[1-9][0-9]*", x) for x in (run, attempt))):
            raise ValueError("invalid context")
        return {"version": 1, "repository": repository, "head": head, "base": base,
                "run": run, "attempt": attempt}
    except (OSError, UnicodeError, TypeError, ValueError, KeyError, AttributeError):
        raise ValueError("assessment launcher context unavailable") from None


def bind_review_candidate(data):
    """Stamp runner-owned provenance after parsing; never trust model metadata."""
    context = assessment_context()
    if context is not None:
        data = {**data, "_assessment": context}
    return data


def selected_review_roles(environ=None):
    """Read both phase selections from trusted workflow control, not artifacts."""
    env = os.environ if environ is None else environ
    if env.get("CODEX_AUTOMATION_MODE"):
        return set(_guest_metadata(env)["selected_roles"])
    if env.get("GITHUB_ACTIONS") != "true":
        return None
    if any(key not in env for key in ("REVIEW_SKILLS", "REVIEW_AGENTS")):
        raise ValueError("assessment selected-role roster unavailable")
    result = set()
    for key in ("REVIEW_SKILLS", "REVIEW_AGENTS"):
        raw = env[key]
        if raw == "":
            continue
        roles = raw.split(",")
        if any(not re.fullmatch(r"[a-z][a-z0-9-]*", role) for role in roles):
            raise ValueError("assessment selected-role roster invalid")
        if result.intersection(roles) or len(set(roles)) != len(roles):
            raise ValueError("assessment selected-role roster ambiguous")
        result.update(roles)
    return result


def subscription_security_roles(environ=None):
    """Required security roles the controller admitted for this change in a guest."""
    metadata = _guest_metadata(os.environ if environ is None else environ)
    return set(metadata.get("subscription_security_roles", []))


def admitted_reviewers(manifest):
    """Roles a manifest admits on the direct-review route.

    The manifest must grant no credentials. ``resolve_manifest`` is the
    capability check: a non-empty resolution is a write or secret grant and
    is rejected. The returned set is exactly ``direct_review`` after every
    name is checked against the read-only reviewer allowlist.
    """
    if not isinstance(manifest, dict):
        raise TypeError("manifest must be a JSON object")
    if resolve_manifest(manifest):
        raise ValueError("direct-review policy grants credentials")
    if manifest.get("capabilities"):
        raise ValueError("direct-review policy must not select capabilities")
    roles = manifest.get("direct_review")
    if not isinstance(roles, list) or any(type(item) is not str or not item for item in roles):
        raise TypeError("direct_review must be a list of role names")
    if len(roles) != len(set(roles)):
        raise ValueError("direct_review contains duplicates")
    unknown = [item for item in roles if item not in READ_ONLY_DIRECT_REVIEWERS]
    if unknown:
        raise ValueError(
            "direct_review admits a role outside the read-only set: " + ", ".join(unknown))
    return set(roles)


def _readonly_estate_admission(manifest, repository, role):
    """True when this manifest admits ``role`` and nothing else."""
    if (type(manifest.get("version")) is not int or manifest.get("version") != 1
            or manifest.get("mode") != "capabilities"
            or manifest.get("consumer_scope") != "estate"
            or not isinstance(manifest.get("consumer_repository"), str)
            or manifest["consumer_repository"].lower() != repository.lower()
            or not isinstance(role, str)):
        return False
    try:
        roles = admitted_reviewers(manifest)
    except (TypeError, ValueError):
        return False
    return role in roles


def readonly_proxy_fallback(role, repo_root=None, environ=None):
    """True when ``role`` is admitted by the estate read-only policy.

    An admitted reviewer stays on the already-configured CI proxy, including
    when a direct key is present. Callers check this before reading that key.
    An external ``llm-anthropic`` grant does not qualify: that lane stays on
    Anthropic.
    """
    if role not in READ_ONLY_DIRECT_REVIEWERS:
        return False
    env = os.environ if environ is None else environ
    repository = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return False
    root = Path.cwd() if repo_root is None else Path(repo_root)
    revision = "HEAD"
    if env.get("GITHUB_ACTIONS") == "true":
        try:
            event = _load_json(env.get("GITHUB_EVENT_PATH", ""), "launch event")
            if event["repository"]["full_name"].lower() != repository.lower():
                return False
            revision = (event["pull_request"]["base"]["sha"] if "pull_request" in event
                        else env.get("GITHUB_SHA", ""))
            if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
                return False
        except (OSError, UnicodeError, TypeError, ValueError, KeyError, AttributeError):
            return False
    try:
        manifests = _policy_manifests(root, revision)
    except RouteAdmissionError:
        return False
    return bool(manifests) and all(
        _readonly_estate_admission(manifest, repository, role) for manifest in manifests)


def require_direct_llm_admission(repo_root=None, environ=None, role=None):
    """Admit the external-consumer lane before looking up any credential.

    `first_party` is a reviewer requirement, never spending authority. Estate
    and unknown consumers cannot use direct credits. An external launch must
    explicitly select llm-anthropic in the existing capability manifest and
    bind its external ownership declaration to the launcher's repository.
    Policy comes from the PR base (CI) or checked-in HEAD (local), never a PR
    working tree. This is local admission under a trusted launcher, not proof
    of account entitlement or a security boundary against a hostile shell.
    No manifest is created and no credential is read by this function.
    """
    env = os.environ if environ is None else environ
    repository = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise RouteAdmissionError("direct review denied: missing consumer repository evidence")
    root = Path.cwd() if repo_root is None else Path(repo_root)
    revision = "HEAD"
    if env.get("GITHUB_ACTIONS") == "true":
        try:
            event = _load_json(env.get("GITHUB_EVENT_PATH", ""), "launch event")
            if event["repository"]["full_name"].lower() != repository.lower():
                raise ValueError("repository mismatch")
            revision = (event["pull_request"]["base"]["sha"] if "pull_request" in event
                        else env.get("GITHUB_SHA", ""))
            if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", revision):
                raise ValueError("missing immutable policy revision")
        except (OSError, UnicodeError, TypeError, ValueError, KeyError, AttributeError):
            raise RouteAdmissionError("direct review denied: invalid launcher policy provenance") from None
    for manifest in _policy_manifests(root, revision):
        repo_name = manifest.get("consumer_repository")
        legacy = (
            type(manifest.get("version")) is int and manifest["version"] == 1
            and manifest.get("mode") == "capabilities"
            and "llm-anthropic" in manifest.get("capabilities", [])
            and manifest.get("consumer_scope") == "external"
            and isinstance(repo_name, str)
            and repo_name.lower() == repository.lower()
        )
        # Estate read-only reviewers are not admitted here. This function
        # authorizes direct Anthropic credits for the external lane only.
        # A missing role does not blanket-admit that lane.
        if not legacy:
            raise RouteAdmissionError("direct review denied: invalid or conflicting consumer policy evidence")


def _git_bytes(root, *args):
    try:
        result = subprocess.run(
            ["git", "--no-pager", "--no-replace-objects",
             "-C", str(root), "-c", "core.fsmonitor=false", *args],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
            # Never pass provider credentials or allow implicit object fetch.
            # GIT_NO_LAZY_FETCH is the portable form of --no-lazy-fetch (git
            # 2.43 rejects the flag). An empty protocol list blocks transport.
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
                 "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
        )
    except (OSError, subprocess.SubprocessError):
        raise RouteAdmissionError("direct review denied: policy source unavailable") from None
    if result.returncode:
        raise RouteAdmissionError("direct review denied: policy source unavailable")
    return result.stdout


def _policy_manifests(root, revision):
    """Committed policy blobs at ``revision``. Never a working tree."""
    paths = {".ai/capabilities.json", "config/agent-capabilities.json"}
    # Prove absence with a successful immutable-tree enumeration. A failed
    # blob read must never mean "absent" after another policy was admitted.
    entries = _git_bytes(root, "ls-tree", "-rz", revision, "--", *sorted(paths))
    if not entries:
        raise RouteAdmissionError("direct review denied: missing committed capability policy evidence")
    manifests = []
    for entry in entries.rstrip(b"\0").split(b"\0"):
        try:
            metadata, path = entry.decode("ascii").split("\t", 1)
            mode, kind, oid = metadata.split()
            if (path not in paths or mode not in {"100644", "100755"} or kind != "blob"
                    or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid)):
                raise ValueError("invalid policy tree entry")
            manifest = json.loads(_git_bytes(root, "cat-file", "blob", oid).decode("utf-8"))
            resolve_manifest(manifest)
        except (UnicodeError, TypeError, ValueError, AttributeError):
            raise RouteAdmissionError(
                "direct review denied: invalid or conflicting consumer policy evidence") from None
        manifests.append(manifest)
    return manifests

CANONICAL_TABLE = {
    # capability: (secret_names, source, retrieval, privilege)
    "git-read": ([], "env", "eager", "standard"),
    "github-actions-read": (["GH_TOKEN"], "doppler", "deferred", "managed"),
    "github-actions-dispatch": ([], "broker", "deferred", "privileged"),
    "doppler-read": (["DOPPLER_TOKEN_PRD"], "doppler", "eager", "managed"),
    "mcp-knowledge": (["MCP_API_KEY"], "doppler", "eager", "managed"),
    "llm-proxy": (["LLM_API_KEY"], "doppler", "eager", "managed"),
    "llm-anthropic": (["ANTHROPIC_API_KEY"], "doppler", "eager", "managed"),
    "deploy-vercel": (["VERCEL_TOKEN"], "doppler", "deferred", "managed"),
    "deploy-fly": (["FLY_API_TOKEN"], "doppler", "deferred", "managed"),
    "db-admin-supabase": (["SUPABASE_ACCESS_TOKEN"], "doppler", "deferred", "managed"),
    "agent-telemetry": (
        ["MCP_FINANCIAL_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"],
        "doppler", "deferred", "managed"),
    "external-browser": (["BROWSERBASE_API_KEY"], "doppler", "deferred", "managed"),
    "billing-read": (["GH_BILLING_TOKEN"], "doppler", "deferred", "managed"),
}


def _fail(msg):
    print(f"capability-resolve error: {msg}", file=sys.stderr)
    return 2


def _load_json(path, label):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise ValueError(f"{label} unreadable: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} malformed JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError(f"{label} must be a JSON object")
    return data


def _load_table(extra_path=None):
    table = {k: {"secret_names": list(v[0]), "source": v[1],
                 "retrieval": v[2], "privilege": v[3]}
             for k, v in CANONICAL_TABLE.items()}
    if extra_path:
        ext = _load_json(extra_path, "capability table")
        caps = ext.get("capabilities", ext)
        if not isinstance(caps, dict):
            raise TypeError("capability table: 'capabilities' must be an object")
        for name, spec in caps.items():
            if name in CANONICAL_TABLE:
                raise ValueError(
                    f"capability table: '{name}' redefines a canonical capability — "
                    "extensions must not narrow pack capabilities")
            if not isinstance(spec, dict) or "source" not in spec:
                raise ValueError(f"capability table: '{name}' missing required 'source'")
            source = spec["source"]
            if source not in VALID_SOURCES:
                raise ValueError(
                    f"capability table: '{name}' invalid source '{source}' "
                    f"(want one of {sorted(VALID_SOURCES)})")
            retrieval = spec.get("retrieval", "deferred")
            if retrieval not in VALID_RETRIEVAL:
                raise ValueError(
                    f"capability table: '{name}' invalid retrieval '{retrieval}'")
            privilege = spec.get("privilege", "managed")
            if privilege not in VALID_PRIVILEGE:
                raise ValueError(
                    f"capability table: '{name}' invalid privilege '{privilege}'")
            names = spec.get("secret_names", [])
            if (not isinstance(names, list)
                    or not all(isinstance(n, str) and n for n in names)):
                raise TypeError(
                    f"capability table: '{name}'.secret_names must be an array "
                    "of nonempty strings")
            if source == "broker" and names:
                raise ValueError(
                    f"capability table: '{name}' declares secret_names on a "
                    "broker source — broker capabilities dispatch, they never inject")
            table[name] = {
                "secret_names": list(names),
                "source": source,
                "retrieval": retrieval,
                "privilege": privilege,
            }
    return table


def resolve(manifest_path, table_path=None):
    """Return {env_name: {'retrieval':..., 'source':..., 'capability':...}}.
    Raises (TypeError, ValueError) on any contract violation."""
    manifest = _load_json(manifest_path, "manifest")
    return resolve_manifest(manifest, table_path)


def resolve_manifest(manifest, table_path=None):
    """Validate an already-loaded manifest with the same name-only resolver."""
    if not isinstance(manifest, dict):
        raise TypeError("manifest must be a JSON object")
    table = _load_table(table_path)
    overrides = manifest.get("retrieval_overrides", {})
    if not isinstance(overrides, dict):
        raise TypeError("manifest.retrieval_overrides must be an object")
    for name, value in overrides.items():
        if value not in VALID_RETRIEVAL:
            raise ValueError(
                f"manifest.retrieval_overrides['{name}'] must be 'eager' or "
                f"'deferred', got '{value}'")

    mode = manifest.get("mode", "capabilities")
    if mode not in VALID_MODES:
        raise ValueError(
            f"manifest.mode must be 'capabilities' or 'legacy', got '{mode}'")
    if mode == "legacy":
        wanted = sorted(table)  # union — documented migration path only
    else:
        wanted = manifest.get("capabilities")
        if not isinstance(wanted, list) or not all(isinstance(c, str) for c in wanted):
            raise TypeError("manifest.capabilities must be a list of strings")
        if "llm-proxy" in wanted and "llm-anthropic" in wanted:
            raise ValueError(
                "manifest selects both 'llm-proxy' and 'llm-anthropic' — the "
                "LLM lanes are mutually exclusive per consumer")

    out = {}
    for cap in wanted:
        spec = table.get(cap)
        if spec is None:
            raise ValueError(f"unknown capability '{cap}' — fail closed, no fallback")
        if spec["source"] == "broker":
            continue  # dispatch-only: injects nothing even if names were declared
        for name in spec["secret_names"]:
            mapping = {
                "source": spec["source"],
                "retrieval": overrides.get(name, spec["retrieval"]),
                "privilege": spec["privilege"],
                "capability": cap,
            }
            prior = out.get(name)
            if prior is not None:
                differing = {k for k in ("source", "retrieval", "privilege")
                             if prior[k] != mapping[k]}
                if differing:
                    raise ValueError(
                        f"conflicting mappings for '{name}' from capabilities "
                        f"'{prior['capability']}' and '{cap}' "
                        f"({', '.join(sorted(differing))} differ) — "
                        "manifest order must not decide")
                continue
            out[name] = mapping
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--table")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--names-only", action="store_true")
    group.add_argument("--report", action="store_true")
    args = ap.parse_args()

    try:
        resolved = resolve(args.manifest, args.table)
    except (TypeError, ValueError) as exc:
        return _fail(str(exc))

    if args.report:
        print(f"{'env name':<32} {'retrieval':<10} {'source':<9} {'privilege':<10} capability")
        for name in sorted(resolved):
            r = resolved[name]
            print(f"{name:<32} {r['retrieval']:<10} {r['source']:<9} {r['privilege']:<10} {r['capability']}")
        print(f"\n{len(resolved)} env names resolved ({sum(1 for r in resolved.values() if r['retrieval'] == 'eager')} eager)")
    else:
        for name in sorted(resolved):
            print(name)
    return 0




REVIEW_ROUTING_ROOT = Path(__file__).resolve().parents[2]

def _declared_route_reason(model, sensitivity, config=None):
    order = {'public': 0, 'internal': 1, 'restricted_us_oss_ok': 2}
    if sensitivity == 'restricted':
        return 'restricted_no_ai'
    if not isinstance(sensitivity, str) or sensitivity not in order:
        return 'invalid_sensitivity'
    if not isinstance(model, str) or not model:
        return 'route_clearance_unavailable'
    if config is None:
        try:
            candidates = [Path.cwd() / '.claude/model-routing.json',
                          REVIEW_ROUTING_ROOT / '.claude/model-routing.json',
                          REVIEW_ROUTING_ROOT / 'data/model-routing.json']
            path = next((p for p in candidates if p.is_file()), None)
            config = json.loads(path.read_text()) if path else {}
        except (OSError, ValueError, TypeError):
            return 'route_clearance_unavailable'
    if not isinstance(config, dict):
        return 'route_clearance_unavailable'

    def ceiling(meta):
        if not isinstance(meta, dict):
            return None
        if 'data_sensitivity_max' in meta:
            value = meta['data_sensitivity_max']
            return value if isinstance(value, str) and value in order else None
        if 'data_clearance' not in meta:
            return 'internal'
        levels = meta['data_clearance']
        if (not isinstance(levels, list) or not levels
                or any(not isinstance(v, str) or v not in order for v in levels)):
            return None
        return max(levels, key=order.get)

    def resolve():
        # This is resolution precedence, not a least-clearance rule across
        # unrelated transport namespaces: the proxy explicitly intercepts aliases.
        for section in ('proxy_intercepted_models', 'tier_aliases'):
            mapping = config.get(section, {})
            if not isinstance(mapping, dict):
                return None
            if model in mapping:
                return ceiling(mapping[model])
        tiers = config.get('tier_definitions', {})
        if not isinstance(tiers, dict):
            return None
        if model in tiers:
            return ceiling(tiers[model])
        matches = [ceiling(meta) for meta in tiers.values() if isinstance(meta, dict)
                   and model in (meta.get('model'), meta.get('litellm_alias'))]
        platforms = config.get('platforms', {})
        if not isinstance(platforms, dict):
            return None
        for platform in platforms.values():
            if not isinstance(platform, dict):
                continue
            aliases = platform.get('available_models', [])
            resolution = platform.get('alias_resolution', {})
            if (not isinstance(aliases, list) or not isinstance(resolution, dict)
                    or any(not isinstance(v, str) or not v for v in aliases)):
                continue
            names = set(aliases)
            valid = True
            for alias in aliases:
                target = resolution.get(alias)
                if target is not None:
                    if not isinstance(target, str) or not target:
                        valid = False
                        break
                    names.add(target)
            if valid and model in names:
                matches.append(ceiling(platform))
        return min(matches, key=lambda v: order.get(v, -1)) if matches else 'internal'

    maximum = resolve()
    if maximum is None:
        return 'route_clearance_unavailable'
    return None if order[maximum] >= order[sensitivity] else 'route_clearance_insufficient'


def route_reason(model, sensitivity, config=None):
    """Use immutable consumer-base routing policy under an Actions launcher.

    Reusable hydration owns runtime/prompts but must not trust PR-edited route
    ceilings or replace the consumer's committed policy with pack defaults.
    """
    if config is None and os.environ.get("GITHUB_ACTIONS") == "true":
        try:
            context = assessment_context()
            root = Path.cwd()
            path = ".claude/model-routing.json"
            entries = _git_bytes(root, "ls-tree", "-z", context["base"], "--", path)
            if not entries:
                config = {}  # Successful absence retains only internal/public.
            else:
                rows = entries.rstrip(b"\0").split(b"\0")
                if len(rows) != 1:
                    raise ValueError("ambiguous route policy")
                metadata, name = rows[0].decode("ascii").split("\t", 1)
                mode, kind, oid = metadata.split()
                if (name != path or mode not in {"100644", "100755"} or kind != "blob"
                        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)):
                    raise ValueError("invalid route policy source")
                config = json.loads(_git_bytes(root, "cat-file", "blob", oid).decode("utf-8"))
                if not isinstance(config, dict):
                    raise ValueError("invalid route policy")
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return "route_clearance_unavailable"
    return _declared_route_reason(model, sensitivity, config)


class ReviewInputError(ValueError):
    """A complete serialized review input cannot be safely exported."""


_REVIEW_PACKET_GUARD = None
_REVIEW_SOURCE_TYPE = None
_REVIEW_TEXT_JOIN = None
_REVIEW_DIFF_PROOF = None


def _load_review_guard():
    """Load the judge's own screen and source proofs once from this tree."""
    global _REVIEW_PACKET_GUARD, _REVIEW_SOURCE_TYPE, _REVIEW_TEXT_JOIN, _REVIEW_DIFF_PROOF
    if _REVIEW_PACKET_GUARD is not None:
        return
    path = REVIEW_ROUTING_ROOT / "scripts/run-judge.py"
    spec = importlib.util.spec_from_file_location("_review_wire_guard", path)
    if spec is None or spec.loader is None:
        raise ValueError("guard unavailable")
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected -- fixed trusted path in this tree, loaded from verified bytes without a bytecode cache
    _REVIEW_SOURCE_TYPE = module._VerifiedSourceText
    _REVIEW_TEXT_JOIN = module._join_review_text
    _REVIEW_DIFF_PROOF = module._review_diff_text
    # Broad roles run concurrently. Publish the readiness sentinel
    # only after every immutable companion reference is available.
    _REVIEW_PACKET_GUARD = module._require_safe_packet


def review_message(before, diff, after):
    """Assemble ``before + diff + after``, keeping proofs found for the diff.

    The text is always exactly that concatenation. Proof is extra evidence for
    ``admit_review_wire``: when none can be made, the same plain text is
    screened exactly as strictly as before.
    """
    try:
        _load_review_guard()
        return _REVIEW_TEXT_JOIN(before, _REVIEW_DIFF_PROOF(diff), after)
    except (OSError, ValueError, TypeError, ImportError, AttributeError, SyntaxError, RuntimeError,
            subprocess.SubprocessError):
        return before + diff + after


def admit_review_wire(payload, *, proved_value=None):
    """Screen actual JSON request values using the existing canonical catalog.

    A caller may preserve existing local AST identifier spans through known
    serialization. Freeze those values, bind their exact JSON bytes, and screen
    the frozen snapshot. JSON/model fields can never supply proof objects.
    Unproved text stays strict; catalog matches are never exempt.
    """
    if not isinstance(payload, bytes) or len(payload) > 32_000_000:
        raise ReviewInputError("input_limit")
    try:
        def unique(pairs):
            result = {}
            for key, child in pairs:
                if key in result:
                    raise ValueError("duplicate review wire key")
                result[key] = child
            return result
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=unique)
        _load_review_guard()
        if proved_value is not None:
            def freeze(item):
                if isinstance(item, str):
                    spans = getattr(item, "reference_spans", None)
                    if spans is None:
                        return str(item)
                    if not isinstance(spans, frozenset):
                        raise ValueError("unsupported source proof")
                    return _REVIEW_TEXT_JOIN(_REVIEW_SOURCE_TYPE(str(item), spans))
                if type(item) is dict:
                    return {freeze(key): freeze(child) for key, child in item.items()}
                if type(item) in (list, tuple):
                    return [freeze(child) for child in item]
                if item is None or type(item) in (bool, int, float):
                    return item
                raise ValueError("unsupported review value")
            value = freeze(proved_value)
            # Exact encoding rejects duplicate keys, substitutions and mutated
            # caller objects. The guard sees an isolated, immutable-string copy.
            if payload != json.dumps(value).encode("utf-8"):
                raise ValueError("review wire/proof mismatch")
        _REVIEW_PACKET_GUARD(value)
    except (OSError, ValueError, TypeError, UnicodeError, ImportError, AttributeError, RecursionError, RuntimeError):
        raise ReviewInputError("unsafe_review_input") from None
    return payload


if __name__ == "__main__":
    sys.exit(main())
