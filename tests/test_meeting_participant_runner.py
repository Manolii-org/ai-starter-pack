from __future__ import annotations

import json
import subprocess
import sys
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.meeting_participant_runner import validate_payload, write_tone_wav

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "meeting_participant_runner.py"


def payload(**overrides):
    start = datetime.now(UTC).replace(microsecond=0)
    value = {
        "run_id": "matrix-test-0001",
        "platform": "teams",
        "join_url": "https://teams.microsoft.com/l/meetup-join/synthetic",
        "start_at": start.isoformat(),
        "end_at": (start + timedelta(minutes=5)).isoformat(),
        "synthetic_only": True,
        "audio_mode": "synthetic-tone",
    }
    value.update(overrides)
    return value


def run_cli(value):
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(value),
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_valid_teams_payload_is_normalised():
    parsed = validate_payload(payload())
    assert parsed["platform"] == "teams"
    assert parsed["_end"] > parsed["_start"]


def test_rejects_wrong_vendor_host():
    try:
        validate_payload(payload(join_url="https://meet.google.com/not-teams"))
    except ValueError as exc:
        assert str(exc) == "invalid_input"
    else:
        raise AssertionError("wrong vendor host accepted")


def test_rejects_embedded_url_credentials():
    try:
        validate_payload(payload(join_url="https://user:pass@teams.microsoft.com/l/meetup-join/synthetic"))
    except ValueError as exc:
        assert str(exc) == "invalid_input"
    else:
        raise AssertionError("embedded URL credentials accepted")


def test_rejects_start_url_outside_zoom():
    try:
        validate_payload(payload(start_url="https://teams.microsoft.com/l/meetup-join/start"))
    except ValueError as exc:
        assert str(exc) == "invalid_start_url"
    else:
        raise AssertionError("non-Zoom start_url accepted")


def test_zoom_and_meet_hosts_are_platform_specific():
    validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/j/123456789",
    ))
    validate_payload(payload(
        platform="meet",
        join_url="https://meet.google.com/abc-defg-hij",
    ))
    for platform, url in (
        ("zoom", "https://meet.google.com/abc-defg-hij"),
        ("meet", "https://example.zoom.us/j/123456789"),
    ):
        try:
            validate_payload(payload(platform=platform, join_url=url))
        except ValueError as exc:
            assert str(exc) == "invalid_input"
        else:
            raise AssertionError("cross-platform URL accepted")


def test_cli_failure_output_is_bounded_and_omits_join_url():
    result = run_cli(payload(join_url="https://teams.microsoft.com/l/meetup-join/private-token"))
    # Depending on whether Playwright is installed this may fail dependency or
    # runner execution, but invalidation is not required for this assertion.
    assert result.returncode in {0, 2}
    output = result.stdout.strip()
    assert len(output.encode()) <= 8192
    assert "private-token" not in output
    assert "join_url" not in output


def test_cli_rejects_invalid_input_without_secret_echo():
    result = run_cli(payload(platform="zoom", join_url="https://example.zoom.us/j/private-token", synthetic_only=False))
    assert result.returncode == 2
    assert json.loads(result.stdout)["error_class"] == "invalid_input"
    assert "private-token" not in result.stdout


def test_tone_wav_is_valid_synthetic_audio(tmp_path):
    target = tmp_path / "tone.wav"
    write_tone_wav(target, 5)
    with wave.open(str(target), "rb") as audio:
        assert audio.getnchannels() == 1
        assert audio.getframerate() == 16000
        assert audio.getnframes() == 16000 * 5


def test_non_string_time_is_input_error_not_runner_crash():
    bad = payload()
    bad["start_at"] = 123
    try:
        validate_payload(bad)
    except ValueError as exc:
        assert str(exc) == "bad_time"
    else:
        raise AssertionError("non-string time accepted")


def test_join_confirmation_selectors_include_platform_hangup_controls():
    source = (REPO / "scripts/meeting_participant_runner.py").read_text()
    assert "button[data-tid='call-hangup']" in source
    assert "Leave call" in source
    assert "join_confirmation_timeout" in source
