"""Account consent, nomination, funding and cross-repository lock boundaries."""

import base64
import copy
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import zipfile

import pytest

if sys.platform != "linux":
    pytest.skip(
        "persistent review profiles require a Linux host", allow_module_level=True
    )

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
import codex_review_profiles as profiles  # noqa: E402
import codex_review_worker as worker  # noqa: E402
from codex_review_models import ESCALATION, effort  # noqa: E402

ACCOUNT = hashlib.sha256(b"personal-account").hexdigest()
OTHER = hashlib.sha256(b"other-personal-account").hexdigest()
MACHINE = hashlib.sha256(Path("/etc/machine-id").read_bytes().strip()).hexdigest()


@pytest.fixture
def policy(monkeypatch):
    data = {
        "schema": "codex-review-profiles/v1",
        "host_sha256": MACHINE,
        "runner_access": {
            "mode": "selected_trusted_workflows",
            "verification_sha256": "a" * 64,
            "verified_until": int(time.time()) + 3600,
            "workflows": [
                "example/project/.github/workflows/codex-review-worker.yml@refs/heads/main",
                "example/special/.github/workflows/codex-review-worker.yml@refs/heads/main",
            ],
        },
        "profiles": {
            "alice": {"owner": "alice", "account_sha256": ACCOUNT, "generation": 1},
            "bob": {"owner": "bob", "account_sha256": OTHER, "generation": 1},
        },
        "repositories": {"example/special": "bob"},
        "organisations": {"example": "alice"},
    }
    consents = {}
    for name, account in (("alice", ACCOUNT), ("bob", OTHER)):
        consents[name] = {
            "schema": "codex-review-consent/v1",
            "profile": name,
            "owner": name,
            "account_sha256": account,
            "generation": 1,
            "revoked": False,
            "expires_at": int(time.time()) + 3600,
            "repositories": ["example/project", "example/special"],
            "lanes": ["code", "security"],
            "purchased_credits_disabled": True,
            "automatic_purchases_disabled": True,
        }
    monkeypatch.setattr(
        profiles,
        "protected_json",
        lambda path: copy.deepcopy(
            data if path == profiles.REGISTRY else consents[path.stem]
        ),
    )
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        "example/project/.github/workflows/codex-review-worker.yml@refs/heads/main",
    )
    return data, consents


def test_repo_pin_overrides_org_and_case_is_canonical(policy, monkeypatch):
    assert profiles.select("Example/Project", "code")["profile"] == "alice"
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        "example/special/.github/workflows/codex-review-worker.yml@refs/heads/main",
    )
    assert profiles.select("example/special", "security")["profile"] == "bob"


def automation_grant(policy, monkeypatch):
    data, consents = policy
    workflow = "example/project/.github/workflows/codex-automation-worker.yml@refs/heads/main"
    data["runner_access"]["workflows"].append(workflow)
    grant = copy.deepcopy(consents["alice"])
    grant["schema"] = "codex-automation-consent/v1"
    grant["roles"] = sorted(profiles.AUTOMATION_ROLES)
    del grant["lanes"]
    original = profiles.protected_json

    def protected(path):
        if path.parent.name == "automation-consents":
            return copy.deepcopy(grant)
        return original(path)

    monkeypatch.setattr(profiles, "protected_json", protected)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", workflow)
    return grant


@pytest.mark.parametrize("role", sorted(profiles.AUTOMATION_ROLES))
def test_automation_requires_explicit_role_and_exact_trusted_controller(policy, monkeypatch, role):
    automation_grant(policy, monkeypatch)
    result = profiles.select_automation("Example/Project", role)
    assert result["account_sha256"] == ACCOUNT
    assert result["role"] == role
    assert result["controller_workflow"].endswith("codex-automation-worker.yml@refs/heads/main")
    with pytest.raises(profiles.ProfileError, match="assignment_changed"):
        profiles.select_automation("example/project", "judge" if role != "judge" else "critic", reserved=result)


@pytest.mark.parametrize("role", sorted(profiles.AUTOMATION_ROLES))
def test_legacy_review_consent_cannot_authorize_automation(policy, monkeypatch, role):
    workflow = "example/project/.github/workflows/codex-automation-worker.yml@refs/heads/main"
    policy[0]["runner_access"]["workflows"].append(workflow)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", workflow)
    with pytest.raises(profiles.ProfileError, match="consent_unavailable"):
        profiles.select_automation("example/project", role)


@pytest.mark.parametrize("change", ["missing_role", "revoked", "credits", "wrong_schema", "scope", "wrong_workflow"])
def test_automation_grant_never_broadens_other_controls(policy, monkeypatch, change):
    grant = automation_grant(policy, monkeypatch)
    if change == "missing_role":
        grant["roles"].remove("assessment")
    elif change == "revoked":
        grant["revoked"] = True
    elif change == "credits":
        grant["automatic_purchases_disabled"] = False
    elif change == "wrong_schema":
        grant["schema"] = "codex-review-consent/v1"
    elif change == "scope":
        grant["repositories"] = ["other/project"]
    else:
        monkeypatch.setenv("GITHUB_WORKFLOW_REF", "example/project/.github/workflows/codex-review-worker.yml@refs/heads/main")
    with pytest.raises(profiles.ProfileError):
        profiles.select_automation("example/project", "assessment")


def test_review_and_automation_share_the_same_actual_os_account_lock(policy, monkeypatch, tmp_path):
    automation_grant(policy, monkeypatch)
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", "example/project/.github/workflows/codex-review-worker.yml@refs/heads/main")
    review = profiles.select("example/project", "code")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode()).decode().rstrip("=")
    synthetic = {"tokens": {"access_token": "fixture." + payload + ".signature"}}
    monkeypatch.setattr(profiles, "private_home", lambda account: tmp_path)
    monkeypatch.setattr(profiles, "read_auth", lambda *a: copy.deepcopy(synthetic))
    monkeypatch.setattr(profiles, "account_probe", lambda *a: ({"account": {"type": "chatgpt"}}, limits()))
    with profiles.session(review, "example/project", "code", wait_seconds=0):
        monkeypatch.setenv("GITHUB_WORKFLOW_REF", "example/project/.github/workflows/codex-automation-worker.yml@refs/heads/main")
        automation = profiles.select_automation("example/project", "assessment")
        with pytest.raises(profiles.ProfileError, match="session_busy"):
            with profiles.automation_session(automation, "example/project", "assessment", wait_seconds=0):
                pytest.fail("automation started a competing refresh/session stream")
    with profiles.automation_session(automation, "example/project", "assessment", wait_seconds=0) as (auth, snapshot):
        assert auth == synthetic and snapshot["windows"]["primary"]["used_percent"] == 10
    assert (tmp_path / "review.lock").exists()


def test_unassigned_org_cannot_borrow_another_account(policy):
    with pytest.raises(profiles.ProfileError, match="host_access_unverified"):
        profiles.select("other/project", "code")


@pytest.mark.parametrize(
    "key,value",
    [
        ("revoked", True),
        ("expires_at", 0),
        ("generation", 2),
        ("owner", "bob"),
        ("account_sha256", OTHER),
        ("repositories", ["other/project"]),
        ("lanes", ["code"]),
        ("purchased_credits_disabled", False),
        ("automatic_purchases_disabled", False),
    ],
)
def test_owner_grant_cannot_be_inferred_or_widened(policy, key, value):
    policy[1]["alice"][key] = value
    with pytest.raises(profiles.ProfileError, match="consent_unavailable"):
        profiles.select("example/project", "security")


def test_queued_selection_does_not_silently_switch_accounts(policy):
    bound = profiles.select("example/project", "code")
    policy[0]["repositories"]["example/project"] = "bob"
    with pytest.raises(profiles.ProfileError, match="assignment_changed"):
        profiles.select("example/project", "code", reserved=bound)
    assert profiles.select("example/project", "code")["profile"] == "bob"


def test_duplicate_sessions_do_not_create_extra_quota(policy):
    policy[0]["profiles"]["bob"]["account_sha256"] = ACCOUNT
    with pytest.raises(profiles.ProfileError, match="duplicate_account"):
        profiles.select("example/project", "code")


def test_host_relocation_requires_reprovisioning(policy):
    policy[0]["host_sha256"] = "0" * 64
    with pytest.raises(profiles.ProfileError, match="registry_invalid"):
        profiles.select("example/project", "code")


def test_profile_switch_does_not_invalidate_review_policy(monkeypatch, policy):
    before = worker.policy_hash()
    policy[0]["repositories"]["example/project"] = "bob"
    assert worker.policy_hash() == before
    # All account selection is out of the repository-editable worker descriptor.
    with pytest.raises(worker.Incomplete, match="blocked_credentials"):
        worker.configured_profile(
            {"enabled": True, "credential_mode": "personal_profiles"},
            {"repository": "example/project", "lane": "code"},
            {"private": False},
        )


def test_completed_artifact_keeps_actual_owner_after_switch_or_revocation(
    policy, monkeypatch
):
    target = {
        "repository": "example/project",
        "pull_request": 1,
        "lane": "code",
        "base_sha": "b" * 40,
        "head_sha": "a" * 40,
    }
    monkeypatch.setenv("CODEX_REQUEST_RUN_ID", "3")
    monkeypatch.setenv("GITHUB_RUN_ID", "30")
    monkeypatch.setenv("GITHUB_WORKFLOW_SHA", "c" * 40)
    bound = profiles.select(target["repository"], target["lane"])
    output = "codex\nSynthetic completed review"
    record = worker.receipt_for(
        target,
        "completed",
        "verdict_produced",
        "sha256:" + "d" * 64,
        output=output,
        successful_turns=1,
        funding=bound,
        capacity={"observed_at": int(time.time())},
        provider_invocation_started=True,
    )
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as archive:
        archive.writestr("receipt.json", json.dumps(record))
        archive.writestr("review.txt", output)
    policy[1]["alice"]["revoked"] = True
    policy[0]["repositories"]["example/project"] = "bob"
    proof = worker.read_receipt(
        blob.getvalue(), target, worker.policy_hash(), run_id=30, workflow_sha="c" * 40
    )
    assert proof["funding_profile"] == bound
    assert proof["funding_profile"]["owner"] == "alice"
    assert proof["state"] == "completed"


def limits():
    return {
        "ordinaryUsageAllowed": True,
        "rateLimits": {
            "credits": {"hasCredits": False, "unlimited": False},
            "primary": {"usedPercent": 10, "resetsAt": int(time.time()) + 3600},
            "secondary": {"usedPercent": 20, "resetsAt": int(time.time()) + 604800},
        },
    }


def test_verified_included_capacity_is_required(policy):
    bound = profiles.select("example/project", "code")
    snapshot = profiles.capacity({"account": {"type": "chatgpt"}}, limits(), bound)
    assert snapshot["windows"]["primary"]["used_percent"] == 10


@pytest.mark.parametrize(
    "change,reason",
    [
        ("credits", "funding_unverified"),
        ("unlimited", "funding_unverified"),
        ("unknown_credits", "funding_unverified"),
        ("near_limit", "capacity_exhausted"),
        ("nan", "capacity_exhausted"),
        ("reset", "capacity_exhausted"),
        ("missing", "capacity_unknown"),
        ("permission", "capacity_unknown"),
        ("api_key", "account_unverified"),
    ],
)
def test_quota_and_funding_fail_closed(policy, change, reason):
    data = limits()
    account = {"account": {"type": "chatgpt"}}
    if change == "credits":
        data["rateLimits"]["credits"]["hasCredits"] = True
    if change == "unlimited":
        data["rateLimits"]["credits"]["unlimited"] = True
    if change == "unknown_credits":
        del data["rateLimits"]["credits"]
    if change == "near_limit":
        data["rateLimits"]["primary"]["usedPercent"] = 95
    if change == "nan":
        data["rateLimits"]["primary"]["usedPercent"] = float("nan")
    if change == "reset":
        data["rateLimits"]["secondary"]["resetsAt"] = 0
    if change == "missing":
        del data["rateLimits"]["primary"]
    if change == "permission":
        data["ordinaryUsageAllowed"] = False
    if change == "api_key":
        account["account"]["type"] = "apiKey"
    with pytest.raises(profiles.ProfileError, match=reason):
        profiles.capacity(account, data, profiles.select("example/project", "code"))


def test_a_plan_without_a_secondary_window_is_not_exhausted(policy):
    data = limits()
    data["rateLimits"]["secondary"] = None
    snapshot = profiles.capacity({"account": {"type": "chatgpt"}}, data, profiles.select("example/project", "code"))
    assert set(snapshot["windows"]) == {"primary"}


def credit_balance(**raw):
    data = limits()
    data["rateLimits"]["credits"] = {"hasCredits": True, "unlimited": False, "balance": "12.5"}
    data["rateLimits"].update({"spendControlReached": False, "rateLimitReachedType": None}, **raw)
    return data


def test_a_credit_balance_runs_on_included_usage_only_with_owner_consent(policy):
    account = {"account": {"type": "chatgpt"}}
    bound = profiles.select("example/project", "code")
    with pytest.raises(profiles.ProfileError, match="funding_unverified"):
        profiles.capacity(account, credit_balance(), bound)
    snapshot = profiles.capacity(account, credit_balance(), {**bound, "credit_balance_allowed": True})
    assert snapshot["windows"]["primary"]["used_percent"] == 10


@pytest.mark.parametrize("raw", [
    {"spendControlReached": True},
    {"rateLimitReachedType": "workspace_owner_credits_depleted"},
    {"rateLimitReachedType": "primary"},
])
def test_a_credit_balance_never_carries_a_run_past_included_usage(policy, raw):
    bound = {**profiles.select("example/project", "code"), "credit_balance_allowed": True}
    with pytest.raises(profiles.ProfileError, match="capacity_exhausted"):
        profiles.capacity({"account": {"type": "chatgpt"}}, credit_balance(**raw), bound)


@pytest.mark.parametrize("value", [0, 1, 0.0, 1.0, "false", None])
def test_a_non_boolean_credit_state_is_never_admitted(policy, value):
    data = limits()
    data["rateLimits"]["credits"]["hasCredits"] = value
    bound = {**profiles.select("example/project", "code"), "credit_balance_allowed": True}
    with pytest.raises(profiles.ProfileError, match="funding_unverified"):
        profiles.capacity({"account": {"type": "chatgpt"}}, data, bound)


def test_a_credit_balance_still_stops_below_the_window_ceiling(policy):
    bound = {**profiles.select("example/project", "code"), "credit_balance_allowed": True}
    data = credit_balance()
    data["rateLimits"]["primary"]["usedPercent"] = 95
    with pytest.raises(profiles.ProfileError, match="capacity_exhausted"):
        profiles.capacity({"account": {"type": "chatgpt"}}, data, bound)


def test_real_cross_process_lock_survives_profile_aliases_and_releases(
    tmp_path, monkeypatch, policy
):
    state = tmp_path / "state"
    home = state / "accounts" / ACCOUNT
    for path in (state, state / "accounts", home):
        path.mkdir(mode=0o700)
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode())
        .decode()
        .rstrip("=")
    )
    auth = {
        "auth_mode": "chatgpt",
        "tokens": {
            "account_id": "personal-account",
            "access_token": "public." + payload + ".fixture",
            "id_token": "fixture",
            "refresh_token": "fixture",
        },
    }
    (home / "auth.json").write_text(json.dumps(auth))
    (home / "auth.json").chmod(0o600)
    monkeypatch.setattr(profiles, "STATE", state)
    monkeypatch.setattr(
        profiles,
        "account_probe",
        lambda _: ({"account": {"type": "chatgpt"}}, limits()),
    )
    bound = profiles.select("example/project", "code")
    command = [
        sys.executable,
        "-c",
        "import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)",
        str(home / "review.lock"),
    ]
    with profiles.session(bound, "example/project", "code"):
        assert subprocess.run(command, capture_output=True).returncode != 0
        with pytest.raises(profiles.ProfileError, match="session_busy"):
            with profiles.session(bound, "example/project", "security", wait_seconds=0):
                pytest.fail("second lane must not acquire the shared account")
    assert subprocess.run(command, capture_output=True).returncode == 0
    with profiles.session(bound, "example/project", "code") as (result, _):
        assert result == auth
    auth["tokens"]["account_id"] = "wrong-account"
    (home / "auth.json").write_text(json.dumps(auth))
    with pytest.raises(profiles.ProfileError, match="account_mismatch"):
        with profiles.session(bound, "example/project", "code"):
            pytest.fail("wrong owner")


def test_models_preserve_production_routing():
    assert effort("security", ["docs/style.md"]) == "xhigh"
    assert effort("code", ["src/components/Button.tsx"]) == "medium"
    assert effort("code", ["auth/token.py"]) == "xhigh"
    assert effort("code", ["migrations/old.sql"]) == "xhigh"
    source = ROOT / "config/model-routing.source.yaml"
    if source.exists():
        import yaml

        data = yaml.safe_load(source.read_text())

        # The production routing source keeps advisor policy under agent_routing.
        def find(value):
            if isinstance(value, dict):
                if "advisor_policy" in value:
                    return value["advisor_policy"]["deterministic_triggers"][
                        "file_patterns"
                    ]
                for child in value.values():
                    result = find(child)
                    if result is not None:
                        return result

        assert tuple(find(data)) == ESCALATION


@pytest.mark.parametrize(
    "account,limit",
    [
        (None, None),
        ([], {}),
        ({}, []),
        ({"account": []}, {"rateLimits": []}),
        ({"account": {"type": "chatgpt"}}, {"rateLimits": True}),
    ],
)
def test_malformed_rpc_has_fixed_incomplete_category(policy, account, limit):
    with pytest.raises(profiles.ProfileError):
        profiles.capacity(account, limit, profiles.select("example/project", "code"))


def test_snapshot_account_must_match_reserved_owner(policy):
    data = limits()
    data["accountId"] = "wrong-account"
    with pytest.raises(profiles.ProfileError, match="account_mismatch"):
        profiles.capacity(
            {"account": {"type": "chatgpt"}},
            data,
            profiles.select("example/project", "code"),
        )


def test_probe_owns_and_reaps_native_child(tmp_path, monkeypatch):
    from types import SimpleNamespace

    # The protected system Python is a real native ELF. Its script simulates
    # only the RPC protocol, with no network, credentials or model turn.
    monkeypatch.setattr(profiles, "CODEX", "/usr/bin/python3")
    monkeypatch.setattr(
        profiles.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"codex-cli 0.170.0\n"),
    )
    (tmp_path / "app-server").write_text("""import json,os,sys,time
from pathlib import Path
Path("child.pid").write_text(str(os.getpid()))
for line in sys.stdin:
    request=json.loads(line)
    if "id" in request:
        result={"account":{"type":"chatgpt"}} if request["id"]==2 else {}
        print(json.dumps({"id":request["id"],"result":result}),flush=True)
time.sleep(30)
""")
    account, _ = profiles.account_probe(tmp_path)
    assert account["account"]["type"] == "chatgpt"
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "child.pid").read_text()), 0)


def test_protected_script_launcher_is_refused_before_auth(tmp_path, monkeypatch):
    path = Path("/usr/bin/which")
    if not path.exists() or path.read_bytes()[:2] != b"#!":
        pytest.skip("requires a protected system script for the negative control")
    monkeypatch.setattr(profiles, "CODEX", str(path))
    with pytest.raises(profiles.ProfileError, match="cli_native_required"):
        profiles.account_probe(tmp_path)


def _native_auth_writer_stopped(status):
    # A Linux task can disappear after procfs opens status but before read().
    # Only disappearance is proof of exit; permission and other I/O errors fail.
    try:
        return "State:\tZ" in status.read_text()
    except OSError as error:
        if error.errno not in {errno.ENOENT, errno.ESRCH}:
            raise
        return True


def test_parent_death_stops_the_native_auth_writer(tmp_path):
    (tmp_path / "app-server").write_text("""import os,time
from pathlib import Path
Path("child.pid").write_text(str(os.getpid()))
time.sleep(30)
""")
    code = """import sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
import codex_review_profiles as p
p.CODEX="/usr/bin/python3"
p.subprocess.run=lambda *a,**k:SimpleNamespace(returncode=0,stdout=b"codex-cli 0.170.0\\n")
p.account_probe(Path(sys.argv[2]))
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(ROOT / "scripts/ci"), str(tmp_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as controller:
        try:
            deadline = time.monotonic() + 5
            while not (tmp_path / "child.pid").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (tmp_path / "child.pid").exists()
            child = int((tmp_path / "child.pid").read_text())
            controller.kill()
            controller.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                status = Path(f"/proc/{child}/status")
                if _native_auth_writer_stopped(status):
                    break
                time.sleep(0.02)
            else:
                pytest.fail("native refresh writer outlived its killed controller")
        finally:
            if controller.poll() is None:
                controller.kill()
                controller.wait(timeout=5)



def _status_read_fixture(monkeypatch, status, *, text="", error=None, exists=True):
    observed = {"opened": 0, "closed": 0}
    original_open, original_exists = Path.open, Path.exists

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            observed["closed"] += 1

        def read(self):
            if error is not None:
                raise error
            return text

    def opened(path, *args, **kwargs):
        if path == status:
            observed["opened"] += 1
            return Stream()
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    monkeypatch.setattr(Path, "exists", lambda path: exists if path == status else original_exists(path))
    return observed


@pytest.mark.parametrize("number", [errno.ENOENT, errno.ESRCH])
def test_native_auth_writer_observation_handles_disappearance_after_open(tmp_path, monkeypatch, number):
    status = tmp_path / "synthetic-status"
    observed = _status_read_fixture(monkeypatch, status, error=OSError(number, "synthetic vanished process"))
    assert _native_auth_writer_stopped(status) is True
    assert observed == {"opened": 1, "closed": 1}


@pytest.mark.parametrize("number", [errno.EACCES, errno.EPERM, errno.EIO, errno.EBADF,
                                    errno.ENOTDIR, errno.EINVAL])
def test_native_auth_writer_observation_propagates_other_io_failures(tmp_path, monkeypatch, number):
    status = tmp_path / "synthetic-status"
    error = OSError(number, "synthetic non-disappearance failure")
    observed = _status_read_fixture(monkeypatch, status, error=error)
    with pytest.raises(OSError) as raised:
        _native_auth_writer_stopped(status)
    assert raised.value is error
    assert observed == {"opened": 1, "closed": 1}


@pytest.mark.parametrize("state,stopped", [("State:\tS (sleeping)\n", False),
                                           ("State:\tR (running)\n", False),
                                           ("State:\tD (disk sleep)\n", False),
                                           ("State:\tT (stopped)\n", False),
                                           ("", False), ("State:\tZ (zombie)\n", True)])
def test_native_auth_writer_observation_preserves_live_and_zombie_assertions(tmp_path, monkeypatch, state, stopped):
    status = tmp_path / "synthetic-status"
    observed = _status_read_fixture(monkeypatch, status, text=state)
    assert _native_auth_writer_stopped(status) is stopped
    assert observed == {"opened": 1, "closed": 1}


def test_native_auth_writer_observation_does_not_mask_read_failure_with_exists(tmp_path, monkeypatch):
    status = tmp_path / "synthetic-status"
    error = PermissionError(errno.EACCES, "synthetic denied read")
    observed = _status_read_fixture(monkeypatch, status, error=error, exists=False)
    with pytest.raises(PermissionError) as raised:
        _native_auth_writer_stopped(status)
    assert raised.value is error
    assert observed == {"opened": 1, "closed": 1}


def test_unavailable_spend_control_state_does_not_block_included_usage(policy):
    # Codex 0.170 documents spendControlReached null as "unavailable", not reached.
    # ordinaryUsageAllowed=true and the window ceiling still gate the run.
    bound = {**profiles.select("example/project", "code"), "credit_balance_allowed": True}
    account = {"account": {"type": "chatgpt"}}
    snapshot = profiles.capacity(account, credit_balance(spendControlReached=None), bound)
    assert snapshot["windows"]["primary"]["used_percent"] == 10
    omitted = credit_balance()
    del omitted["rateLimits"]["spendControlReached"]
    assert profiles.capacity(account, omitted, bound)["windows"]["primary"]["used_percent"] == 10
    without_consent = {**bound, "credit_balance_allowed": False}
    with pytest.raises(profiles.ProfileError, match="funding_unverified"):
        profiles.capacity(account, credit_balance(spendControlReached=None), without_consent)
    denied = credit_balance(spendControlReached=None)
    denied["ordinaryUsageAllowed"] = None
    with pytest.raises(profiles.ProfileError, match="capacity_unknown"):
        profiles.capacity(account, denied, bound)


@pytest.mark.parametrize("value", [0, 1, "false", "true"])
def test_a_non_boolean_spend_control_state_is_never_admitted(policy, value):
    bound = {**profiles.select("example/project", "code"), "credit_balance_allowed": True}
    with pytest.raises(profiles.ProfileError, match="funding_unverified"):
        profiles.capacity({"account": {"type": "chatgpt"}}, credit_balance(spendControlReached=value), bound)


@pytest.mark.parametrize("raw,window,expected", [
    ({"spendControlReached": True}, None, {"condition": "spend_control_reached"}),
    ({"rateLimitReachedType": "rate_limit_reached"}, None,
     {"condition": "rate_limit_reached", "type": "rate_limit_reached"}),
    ({"rateLimitReachedType": "secret-ish free text"}, None,
     {"condition": "rate_limit_reached", "type": "unrecognised"}),
    ({}, {"usedPercent": 96.25}, {"condition": "window_high", "window": "primary", "used_percent": 96.2}),
    ({}, {"usedPercent": float("nan")}, {"condition": "window_usage_unreadable", "window": "primary"}),
    ({}, {"resetsAt": None}, {"condition": "window_reset_invalid", "window": "primary", "used_percent": 10.0}),
])
def test_a_capacity_refusal_names_its_condition_without_changing_the_category(policy, raw, window, expected):
    bound = {**profiles.select("example/project", "code"), "credit_balance_allowed": True}
    data = credit_balance(**raw)
    if window:
        data["rateLimits"]["primary"].update(window)
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.capacity({"account": {"type": "chatgpt"}}, data, bound)
    assert str(caught.value) == "profile_capacity_exhausted"
    detail = dict(caught.value.detail)
    if expected["condition"] in {"window_high", "window_usage_unreadable"}:
        assert isinstance(detail.pop("resets_at"), int)
    assert detail == expected


@pytest.mark.parametrize("used", [80, 92, 94.9])
def test_windows_below_the_95_percent_ceiling_are_admitted(policy, used):
    """Owner decision (master#8040): 80-94.9% no longer holds core work."""
    bound = profiles.select("example/project", "code")
    data = limits()
    data["rateLimits"]["primary"]["usedPercent"] = used
    snapshot = profiles.capacity({"account": {"type": "chatgpt"}}, data, bound)
    assert snapshot["windows"]["primary"]["used_percent"] == used
