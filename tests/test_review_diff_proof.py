"""Reference-only credential lines in a diff are proved from Git, never guessed.

The strict text screen cannot tell a plain environment lookup from the
first line of an expression that ends in a literal, so it refuses both and the
whole review is withheld. These tests pin what the complete Git blobs may
prove, and that a literal stays refused in every shape.
"""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
REFUSED = "sensitive review material"
# Fixtures carry this mark before an operator so that this file's own diff
# passes the screen it tests. Every fixture file is written without it.
MARK = "@"


def load(name):
    spec = importlib.util.spec_from_file_location("diff_proof_" + name.replace("-", "_").replace("/", "_"),
                                                  ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


judge = load("run-judge.py")
policy = load("lib/agent_capabilities.py")
broad = load("run-broad-agents.py")
protected = load("lib/protected_review.py")


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "fixture@example.invalid")
    git(tmp_path, "config", "user.name", "Fixture")
    git(tmp_path, "config", "commit.gpgsign", "false")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    return tmp_path


def commit(root, files):
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.replace(MARK, "").encode())
    git(root, "add", "-A")
    git(root, "commit", "-q", "--allow-empty", "-m", "fixture")


def change(root, before, after, *options):
    commit(root, before)
    commit(root, after)
    return git(root, "diff", *options, "HEAD~1", "HEAD")


def admitted(diff):
    proved = judge._review_diff_text(diff)
    assert str(proved) == diff  # Proof never edits the reviewed text.
    judge._require_safe_packet(proved)
    return proved


def refused(diff):
    proved = judge._review_diff_text(diff)
    assert str(proved) == diff
    with pytest.raises(ValueError, match=REFUSED):
        judge._require_safe_packet(proved)


@pytest.mark.parametrize("statement", [
    'token @= os.environ.get("GH_TOKEN")',
    'token @= os.environ["GH_TOKEN"]',
    'self.password @= os.getenv("PASSWORD") or os.getenv("BACKUP_PASSWORD")',
    'token @= os.getenv("GH_TOKEN") or (\n        os.getenv("GITHUB_TOKEN")\n    )',
])
def test_python_reference_is_admitted_from_the_exact_blob(repo, statement):
    before = "import os\n\n\ndef read(self):\n    return None\n"
    after = f"import os\n\n\ndef read(self):\n    {statement}\n    return token\n"
    diff = change(repo, {"a.py": before}, {"a.py": after})
    with pytest.raises(ValueError, match=REFUSED):
        judge._require_safe_packet(diff)  # The same text without Git proof.
    assert len(admitted(diff).reference_spans) == 1
    # Removing the line, and keeping it as context, are proved the same way.
    admitted(change(repo, {"a.py": after}, {"a.py": before}))
    admitted(change(repo, {"a.py": after}, {"a.py": after + "\n\nVALUE = 1\n"}))


@pytest.mark.parametrize("statement", [
    'password @= "offline-fixture-value"',
    'password @= os.getenv("PASSWORD", "offline-fixture-value")',
    'password @= os.getenv("PASSWORD") or "offline-fixture-value"',
    'password @= os.getenv("PASSWORD") or (\n    "offline-fixture-value"\n)',
    'connect(\n    password@=os.getenv("PASSWORD")\n    or "offline-fixture-value"\n)',
    'password @= os.getenv("PASSWORD") + "offline-fixture-value"',
    'password @= load_from("offline-fixture-value")',
    'token @= os.getenv("TOKEN"); password @= offline_fixture_value',
    'token @= os.getenv("TOKEN")  # password @= offline_fixture_value',
    'doc = """\npassword @= os.getenv("PASSWORD")\n"""',
])
def test_python_literals_and_unproved_text_stay_refused(repo, statement):
    refused(change(repo, {"a.py": "import os\n"}, {"a.py": f"import os\n{statement}\n"}))


def test_context_line_needs_proof_in_both_versions(repo):
    """An old literal must not ride on an identifier only the new file proves."""
    first = 'import os\npassword @= os.getenv("PASSWORD") or (\n'
    literal = first + '    "offline-fixture-value"\n)\n'
    reference = first + '    os.getenv("BACKUP_PASSWORD")\n)\n'
    admitted(change(repo, {"a.py": reference}, {"a.py": reference + "VALUE = 1\n"}))
    diff = change(repo, {"a.py": literal}, {"a.py": reference})
    assert '\n password @= os.getenv("PASSWORD") or (\n'.replace(MARK, "") in diff
    refused(diff)
    refused(change(repo, {"a.py": reference}, {"a.py": literal}))


def test_proof_covers_only_its_own_file(repo):
    good = 'import os\ntoken @= os.environ.get("GH_TOKEN")\n'
    diff = change(repo, {"a.py": "import os\n", "b.py": "\n", "c.md": "\n"},
                  {"a.py": good, "b.py": 'password @= "offline-fixture-value"\n', "c.md": "\n"})
    refused(diff)
    refused(change(repo, {"c.md": "\n"}, {"c.md": 'token @= os.environ.get("GH_TOKEN")\n'}))


def test_token_shapes_are_never_exempt(repo):
    shaped = "ghp_" + "a" * 36  # Shape-only fixture, not an actual credential.
    refused(change(repo, {"a.py": "import os\n"}, {"a.py": f'import os\ntoken @= os.environ.get("{shaped}")\n'}))
    refused(change(repo, {"a.sh": "true\n"}, {"a.sh": f'GH_TOKEN@="$GH_TOKEN" run {shaped}\n'}))


def test_new_deleted_and_renamed_files(repo):
    good = 'import os\ntoken @= os.environ.get("GH_TOKEN")\n' + "VALUE = 1\n" * 20
    admitted(change(repo, {"z.txt": "\n"}, {"a.py": good}))
    admitted(change(repo, {}, {"a.py": None}))
    renamed = change(repo, {"a.py": good}, {"a.py": None, "b.py": good + 'password @= os.environ["PASSWORD"]\n'})
    assert "rename from a.py" in renamed
    admitted(renamed)


def test_altered_or_unreadable_source_is_never_trusted(repo):
    diff = change(repo, {"a.py": "import os\n"}, {"a.py": 'import os\ntoken @= os.environ.get("GH_TOKEN")\n'})
    refused(diff.replace(" import os", " import sys"))  # Text that is not the named blob.
    refused(diff.replace("index ", "index 0123456.."))  # Unknown index shape.
    oids = next(line for line in diff.splitlines() if line.startswith("index ")).split()[1]
    refused(diff.replace(oids, "1234567..7654321"))  # Blobs this repository does not have.

    def unavailable(oid):
        raise OSError("offline")

    plain = judge._diff_source_text(diff, unavailable)
    assert str(plain) == diff and not plain.reference_spans


def test_malformed_hunks_stop_proof_but_keep_complete_earlier_files(repo):
    good = 'import os\ntoken @= os.environ.get("GH_TOKEN")\n'
    diff = change(repo, {"a.py": "import os\n", "b.py": "import os\n"}, {"a.py": good, "b.py": good})
    admitted(diff)
    # A cut in the second file leaves only that file unproved.
    cut = diff[:diff.rindex("+token")] + '+token @= os.environ.get("GH_TOKEN")'.replace(MARK, "")
    cut = cut.replace("@@ -1 +1,2 @@", "@@ -1 +1,9 @@").replace("@@ -1 +1,9 @@", "@@ -1 +1,2 @@", 1)
    assert len(judge._review_diff_text(cut).reference_spans) == 1
    refused(cut)
    for text in ("", "\n", "not a diff", "diff --git a/a.py b/a.py", "diff --git a/a.py b/a.py\n@@ nonsense @@\n"):
        assert judge._review_diff_text(text) == text


def test_hunk_text_cannot_impersonate_a_header(repo):
    """Removed/added lines that look like headers stay inside their counted hunk."""
    before = "x\n-- a/fake.py\n"
    after = 'x\n++ b/fake.py\npassword @= "offline-fixture-value"\n'
    diff = change(repo, {"notes.md": before}, {"notes.md": after})
    assert "\n--- a/fake.py\n" in diff and "\n+++ b/fake.py\n" in diff
    entry, end = judge._diff_file(diff.split("\n"), 0, len(diff.split("\n")) - 1)
    assert entry["old"] == entry["new"] == "notes.md" and end == len(diff.split("\n")) - 1
    refused(diff)


@pytest.mark.parametrize("line", [
    'GH_TOKEN@="$LOOP_READ_TOKEN" gh api user',
    'GH_TOKEN@="${GH_CI_READ_TOKEN@:-${GH_TOKEN:-}}" run',
    'export GH_TOKEN@="${GH_CI_READ_TOKEN}"',
    '  GH_TOKEN@="${GH_CI_READ_TOKEN:-}"; run',
    'X="${GH_TOKEN@:-${GITHUB_TOKEN@:-$BACKUP_TOKEN}}"',
])
@pytest.mark.parametrize("name", ["scripts/run.sh", ".github/workflows/run.yml"])
def test_complete_shell_reference_words_are_admitted(repo, line, name):
    diff = change(repo, {name: "true\n"}, {name: f"true\n{line}\n"})
    with pytest.raises(ValueError, match=REFUSED):
        judge._require_safe_packet(diff)
    admitted(diff)


@pytest.mark.parametrize("line", [
    "GH_TOKEN@='fixture-read-value'",
    'GH_TOKEN@="fixture-read-value"',
    'GH_TOKEN@="${GH_CI_READ_TOKEN@:-fixture-read-value}"',
    'GH_TOKEN@="${GH_CI_READ_TOKEN@:-${GH_TOKEN@:-fixture-read-value}}"',
    'GH_TOKEN@="$LOOP_READ_TOKEN"fixture-read-value',
    'GH_TOKEN@="$LOOP_READ_TOKEN"\\\nfixture-read-value',
    'GH_TOKEN@="$LOOP_READ_TOKEN-fixture-read-value"',
    'GH_TOKEN@="$LOOP_READ_TOKEN" PASSWORD@=fixture-read-value',
    'GH_TOKEN@=$LOOP_READ_TOKEN',
    'GH_TOKEN@="$loop_read_token"',
    'GH_TOKEN@="$(print-read-token)"',
    # Non-ASCII whitespace must not count as the closing-word delimiter that
    # Bash would use; otherwise the suffix on the same "word" joins the value
    # at expansion.
    'GH_TOKEN@="$LOOP_READ_TOKEN"\u00a0fixture-read-value',
    'GH_TOKEN@="$LOOP_READ_TOKEN"\x0bfixture-read-value',
    # A name that does not spell a credential's name could be a value itself.
    'PASSWORD@="$FIXTURE_VALUE_123456"',
    'PASSWORD@="${FIXTURE_VALUE_123456}"',
    'PASSWORD@="${BACKUP_PASSWORD@:-$FIXTURE_VALUE_123456}"',
    'PASSWORD@="$TOKEN_A1B2C3D4E5"',
    'PASSWORD@="$A1B2C3D4E5_TOKEN"',
    'PASSWORD@="$FIXTUREVALUEKEY"',
    'PASSWORD@="$ABCDEFGHIJKLMNOPQ_KEY"',
])
def test_shell_literals_and_other_values_stay_refused(repo, line):
    refused(change(repo, {"run.sh": "true\n"}, {"run.sh": f"true\n{line}\n"}))


@pytest.mark.parametrize("opener", ["<<'EOF'", '<<"EOF"', "<<\\EOF", "<<EOF"])
@pytest.mark.parametrize("name,pad", [("run.sh", ""), (".github/workflows/run.yml", "          ")])
def test_value_in_a_here_document_stays_refused(repo, opener, name, pad):
    """A quoted here-document writes "$NAME" as text, so it may be a value."""
    body = [f"cat > output.env {opener}", 'PASSWORD@="$FIXTURE_VALUE_123456"', "EOF"]
    refused(change(repo, {name: "true\n"}, {name: "true\n" + "".join(f"{pad}{line}\n" for line in body)}))


def test_shell_rule_does_not_apply_to_other_file_types(repo):
    for name in ("notes.md", "settings.py", "run"):
        refused(change(repo, {name: "\n"}, {name: 'GH_TOKEN@="$LOOP_READ_TOKEN"\n'}))


def test_shell_recognizer_is_linear_on_long_input():
    import time
    started = time.perf_counter()
    for probe in ("A" * 200_000 + '="', 'T="' + "${A_KEY:-" * 40_000, 'GH_TOKEN="$' + "A" * 200_000,
                  'GH_TOKEN="$' + "AB_" * 70_000, 'X_TOKEN="$' + "ABCDEFGH_" * 20_000):
        assert judge._SHELL_REFERENCE_ASSIGNMENT.search(probe) is None
    assert time.perf_counter() - started < 2.0


def test_windows_line_endings_stay_unproved(repo):
    refused(change(repo, {"a.py": "import os\r\n"}, {"a.py": 'import os\r\ntoken @= os.environ.get("GH_TOKEN")\r\n'}))


def test_message_proof_reaches_the_wire_check_and_only_there(repo):
    diff = change(repo, {"a.py": "import os\n"}, {"a.py": 'import os\ntoken @= os.environ.get("GH_TOKEN")\n'})
    message = policy.review_message("before\n", diff, "\nafter")
    assert str(message) == "before\n" + diff + "\nafter"
    request = {"system": "Review", "messages": [{"role": "user", "content": message}]}
    payload = json.dumps(request).encode()
    assert policy.admit_review_wire(payload, proved_value=request) == payload
    with pytest.raises(policy.ReviewInputError):
        policy.admit_review_wire(payload)  # Parsed JSON can never carry proof.
    unsafe = policy.review_message('password @= "offline-fixture-value"\n'.replace(MARK, ""), diff, "")
    request = {"messages": [{"role": "user", "content": unsafe}]}
    with pytest.raises(policy.ReviewInputError):
        policy.admit_review_wire(json.dumps(request).encode(), proved_value=request)


def scanned_message(repo, monkeypatch, line):
    """The security reviewer's request content for a diff that adds ``line``."""
    diff = change(repo, {"a.py": "import os\n", "scan.py": "VALUE = 1\n"}, {"a.py": f"import os\n{line}\n"})
    (repo / ".ai").mkdir()
    (repo / ".ai/sast-findings.json").write_text('[{"file": "scan.py", "line": 1, "message": "SCAN_ROW"}]')
    monkeypatch.chdir(repo)
    # In Actions the head comes from the real event, which this fixture is not part of.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("PR_HEAD_SHA", git(repo, "rev-parse", "HEAD").strip())
    return diff, broad._governed_security_message(diff, ["a.py", "b.py"])


def test_scan_evidence_keeps_the_diff_proof_and_the_message_layout(repo, monkeypatch):
    diff, message = scanned_message(repo, monkeypatch, 'token @= os.environ.get("GH_TOKEN")')
    request = {"messages": [{"role": "user", "content": message}]}
    payload = json.dumps(request).encode()
    assert policy.admit_review_wire(payload, proved_value=request) == payload
    start, end = "\n<review_source_context>\n", "\n</review_source_context>\n</untrusted_diff>"
    opened, evidence = message.split(start)
    # Everything before the evidence is the ordinary message without its closing tag.
    assert opened + "\n</untrusted_diff>" == broad.build_user_message(diff, ["a.py", "b.py"])
    assert opened.endswith("  - a.py\n  - b.py\n</changed_paths>")
    assert "SCAN_ROW" in json.loads(evidence.removesuffix(end))["sast_utf8"]


def test_scan_evidence_never_admits_a_literal(repo, monkeypatch):
    _, message = scanned_message(repo, monkeypatch, 'password @= "offline-fixture-value"')
    request = {"messages": [{"role": "user", "content": message}]}
    with pytest.raises(policy.ReviewInputError):
        policy.admit_review_wire(json.dumps(request).encode(), proved_value=request)


def test_protected_review_sends_a_proved_diff_and_refuses_a_literal(repo, monkeypatch):
    class Answer(io.BytesIO):
        headers = {"x-litellm-model-id": "offline", "x-litellm-call-id": "offline"}
        status = 200

    sent = []
    opener = type("Opener", (), {"open": lambda _self, request, timeout: sent.append(request.data) or Answer(b"{}")})
    monkeypatch.setattr(protected.urllib.request, "build_opener", lambda *_: opener())

    def post(line):
        diff = change(repo, {"a.py": "import os\n"}, {"a.py": f"import os\n{line}\n"})
        message = policy.review_message("<untrusted_diff>\n", diff, "\n</untrusted_diff>")
        request = {"messages": [{"role": "user", "content": message}]}
        protected._request("https://proxy.example", "offline", "/v1/messages", request)
        return json.dumps(request).encode()

    assert sent == [post('token @= os.environ.get("GH_TOKEN")')]
    with pytest.raises(ValueError):
        post('password @= "offline-fixture-value"')
    assert len(sent) == 1


def test_source_too_deep_to_parse_stays_refused(repo, monkeypatch):
    diff = change(repo, {"a.py": "import os\n"}, {"a.py": 'import os\ntoken @= os.environ.get("GH_TOKEN")\n'})
    admitted(diff)

    def exhausted(*_args, **_kwargs):
        raise MemoryError("parser stack overflow")

    monkeypatch.setattr(judge.ast, "parse", exhausted)
    refused(diff)


def test_message_is_plain_text_when_the_guard_cannot_load(monkeypatch):
    monkeypatch.setattr(policy, "_REVIEW_PACKET_GUARD", None)
    monkeypatch.setattr(policy, "REVIEW_ROUTING_ROOT", Path("/nonexistent"))
    message = policy.review_message("a", "b", "c")
    assert type(message) is str and message == "abc"


def scan_packet(repo, monkeypatch, rows, diff, budget=None):
    """The security reviewer's scan evidence for ``rows`` on the current commit."""
    (repo / ".ai").mkdir(exist_ok=True)
    (repo / ".ai/sast-findings.json").write_text(json.dumps(rows))
    monkeypatch.chdir(repo)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("PR_HEAD_SHA", git(repo, "rev-parse", "HEAD").strip())
    if budget is not None:
        guard = broad._deep_screen_helpers()
        guard._EVIDENCE_CHAR_BUDGET = budget
        monkeypatch.setattr(broad, "_deep_screen_helpers", lambda: guard)
    message = broad._governed_security_message(diff, [])
    return json.loads(message.split("<review_source_context>\n", 1)[1].split("\n</review_source_context>", 1)[0])


def scan_row(name, line, text="ROW"):
    return {"file": name, "line": line, "rule": "fixture", "message": text}


LONG = "".join(f"VALUE_{number} = {number}\n" for number in range(1, 61))
EDITED = LONG.replace("VALUE_30 = 30\n", "VALUE_30 = compute()\n")


def test_large_scan_is_limited_to_lines_the_diff_shows(repo, monkeypatch):
    """A whole-repository scan must not stop the review of a small change."""
    diff = change(repo, {"a.py": LONG, "with space.py": LONG, "other.py": LONG},
                  {"a.py": EDITED, "with space.py": EDITED})
    kept = [scan_row("./a.py", 30, "CHANGED"), scan_row("a.py", 27, "CONTEXT"), scan_row("with space.py", 30, "SPACE")]
    rows = [scan_row("a.py", 5, "SAME_FILE"), *kept, *[scan_row("other.py", 30, "ELSEWHERE")] * 400]
    packet = scan_packet(repo, monkeypatch, rows, diff)
    assert json.loads(packet["sast_utf8"]) == kept
    assert (packet["sast_results_total"], packet["sast_results_outside_diff"]) == (404, 401)
    assert "counted, not supplied or reviewed" in packet["scope"]
    raw = (repo / ".ai/sast-findings.json").read_bytes()
    assert packet["sast_complete_sha256"] == hashlib.sha256(raw).hexdigest()
    assert packet["sast_sha256"] == hashlib.sha256(packet["sast_utf8"].encode()).hexdigest()
    windows = packet["source_evidence"]["locations"].values()
    assert {(row["file"], row["line"], row["status"]) for row in windows} == {
        ("a.py", 30, "available"), ("a.py", 27, "available"), ("with space.py", 30, "available")}


def test_scan_that_fits_is_still_sent_complete(repo, monkeypatch):
    diff = change(repo, {"a.py": LONG, "other.py": LONG}, {"a.py": EDITED})
    rows = [scan_row("a.py", 30), scan_row("other.py", 30, "ELSEWHERE")]
    packet = scan_packet(repo, monkeypatch, rows, diff)
    assert json.loads(packet["sast_utf8"]) == rows and "sast_results_outside_diff" not in packet


def test_changed_line_past_the_source_budget_is_marked_not_dropped(repo, monkeypatch):
    diff = change(repo, {"a.py": LONG}, {"a.py": EDITED})
    rows = [scan_row("a.py", 30), scan_row("a.py", 31), scan_row("a.py", 5, "SAME_FILE")]
    packet = scan_packet(repo, monkeypatch, rows, diff, budget=900)
    assert json.loads(packet["sast_utf8"]) == rows[:2]
    windows = packet["source_evidence"]["locations"].values()
    assert [row["status"] for row in windows] == ["available", "evidence_budget"]


def scan_shape(packet):
    """Which results were supplied, and which of them came with source."""
    windows = packet["source_evidence"]["locations"].values()
    return ([row["message"] for row in json.loads(packet["sast_utf8"])],
            [row["line"] for row in windows if row["status"] == "available"])


def test_scan_evidence_shrinks_to_the_proxy_review_window(repo, monkeypatch):
    """Past the window the proxy refuses every finding, so evidence gives way in order."""
    diff = change(repo, {"a.py": LONG, "other.py": LONG}, {"a.py": EDITED})
    rows = [scan_row("a.py", 30, "CHANGED"), scan_row("a.py", None, "FILE"), scan_row("other.py", 30, "ELSEWHERE")]
    monkeypatch.setattr(broad, "_PROXY_REVIEW_RESERVE_BYTES", 0)
    shapes, window = [], 10 ** 6
    for _ in range(3):
        monkeypatch.setattr(broad, "_PROXY_REVIEW_WINDOW_BYTES", window)
        shapes.append(scan_shape(scan_packet(repo, monkeypatch, rows, diff)))
        # One byte less than this request needs, so the next one must be smaller.
        window = len(json.dumps([broad._governed_security_message(diff, [])], ensure_ascii=False).encode()) - 1
    assert shapes == [
        (["CHANGED", "FILE", "ELSEWHERE"], [30, None, 30]),
        (["CHANGED", "FILE"], [30, None]),
        (["CHANGED", "FILE"], [None]),  # The diff already shows line 30.
    ]


def test_reviewer_instructions_and_reply_count_toward_the_window(repo, monkeypatch):
    diff = change(repo, {"a.py": LONG, "other.py": LONG}, {"a.py": EDITED})
    rows = [scan_row("a.py", 30, "CHANGED"), scan_row("other.py", 30, "ELSEWHERE")]
    scan_packet(repo, monkeypatch, rows, diff)
    size = len(json.dumps([broad._governed_security_message(diff, [])], ensure_ascii=False).encode())
    agent = broad.AgentConfig(name="security-deep-dive", model="sonnet", data_sensitivity="internal",
                              system_prompt="", instructions="x" * 500)
    monkeypatch.setattr(broad, "_PROXY_REVIEW_WINDOW_BYTES", size + broad._PROXY_REVIEW_RESERVE_BYTES)
    assert "ELSEWHERE" in broad._governed_security_message(diff, [])
    assert "ELSEWHERE" not in broad._governed_security_message(diff, [], agent)
    monkeypatch.setattr(broad, "_PROXY_REVIEW_RESERVE_BYTES", broad._PROXY_REVIEW_RESERVE_BYTES + 1)
    assert "ELSEWHERE" not in broad._governed_security_message(diff, [])


@pytest.mark.parametrize("case", ["file_level_past_budget", "unreadable_source", "cut_off_diff", "quoted_path"])
def test_limited_scan_refuses_missing_evidence(repo, monkeypatch, case):
    name = "caf\u00e9.py" if case == "quoted_path" else "a.py"
    secret = 'password @= "offline-fixture-value"\n' if case == "unreadable_source" else ""
    diff = change(repo, {name: LONG + secret}, {name: EDITED + secret})
    rows = [scan_row(name, None if case == "file_level_past_budget" else 30)]
    if case == "cut_off_diff":
        diff = diff[:diff.index("+VALUE_30")]
    with pytest.raises(ValueError, match="SAST|unsupported review diff"):
        scan_packet(repo, monkeypatch, rows * 200, diff, budget=600)
