from __future__ import annotations

import builtins
import json
import subprocess
import sys
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts import meeting_participant_runner as runner
from scripts.meeting_participant_runner import validate_payload, write_tone_wav

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "meeting_participant_runner.py"


def payload(**overrides):
    start = datetime.now(UTC).replace(microsecond=0)
    value = {
        "run_id": "matrix-test-0001",
        "platform": "teams",
        "join_url": "https://teams.microsoft.com/l/meetup-join/19%3Ameeting_alpha%40thread.v2/0",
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


def test_dependency_failure_output_is_bounded_and_omits_join_url(monkeypatch):
    real_import = builtins.__import__

    def blocked_import(name, *args, **kwargs):
        if name == "playwright.sync_api" or name.startswith("playwright"):
            raise ImportError("blocked for deterministic test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked_import)
    parsed = runner.validate_payload(payload(join_url="https://teams.microsoft.com/l/meetup-join/19%3Ameeting_private-token%40thread.v2/0"))
    result = runner.run_browser(parsed)
    output = runner.result_line(result)
    assert json.loads(output)["error_class"] == "playwright_unavailable"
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
    assert "Join from your browser" in source
    assert "waiting_room_visible" in source


def test_document_navigation_boundary_aborts_host_or_meeting_escape():
    value = payload(
        platform="zoom",
        join_url="https://example.zoom.us/wc/123456789/join",
    )
    calls = []

    class Request:
        def __init__(self, url, resource_type="document"):
            self.url = url
            self.resource_type = resource_type

    class Route:
        def __init__(self, url, resource_type="document"):
            self.request = Request(url, resource_type)

        def abort(self):
            calls.append("abort")

        def continue_(self):
            calls.append("continue")

    runner.enforce_document_boundary(Route("https://example.zoom.us/wc/123456789/join"), value)
    runner.enforce_document_boundary(Route("https://example.zoom.us/wc/987654321/join"), value)
    runner.enforce_document_boundary(Route("https://evil.example/"), value)
    runner.enforce_document_boundary(Route("https://evil.example/tracker.js", "script"), value)
    assert calls == ["continue", "abort", "abort", "continue"]


def test_teams_fragment_identity_bootstrap_request_is_allowed_then_page_identity_enforced():
    value = payload(
        join_url="https://teams.microsoft.com/v2/#/meetings/19:meeting_alpha@thread.v2/0",
    )
    calls = []

    class Request:
        def __init__(self, url):
            self.url = url
            self.resource_type = "document"

    class Route:
        def __init__(self, url):
            self.request = Request(url)

        def abort(self):
            calls.append("abort")

        def continue_(self):
            calls.append("continue")

    runner.enforce_document_boundary(Route("https://teams.microsoft.com/v2/"), value)
    runner.enforce_document_boundary(Route("https://teams.microsoft.com/v2/#/meetings/19:meeting_beta@thread.v2/0"), value)
    assert calls == ["continue", "abort"]

    class Page:
        url = "https://teams.microsoft.com/v2/#/meetings/19:meeting_beta@thread.v2/0"

    try:
        runner.require_approved_meeting_page(Page(), value)
    except RuntimeError as exc:
        assert str(exc) == "meeting_navigation_escape"
    else:
        raise AssertionError("wrong Teams meeting identity accepted before interaction")


def test_document_navigation_boundary_applies_only_to_the_main_frame():
    value = payload(
        platform="zoom",
        join_url="https://example.zoom.us/wc/123456789/join",
    )
    calls = []
    main_frame = type("Frame", (), {"parent_frame": None})()
    child_frame = type("Frame", (), {"parent_frame": main_frame})()
    page = type("Page", (), {"main_frame": main_frame})()

    class Request:
        def __init__(self, url, frame):
            self.url = url
            self.resource_type = "document"
            self.frame = frame

    class Route:
        def __init__(self, url, frame):
            self.request = Request(url, frame)

        def abort(self):
            calls.append("abort")

        def continue_(self):
            calls.append("continue")

    runner.enforce_document_boundary(Route("https://evil.example/embed", child_frame), value, page)
    runner.enforce_document_boundary(Route("https://evil.example/main", main_frame), value, page)
    assert calls == ["continue", "abort"]


def test_waiting_room_controls_are_not_positive_join_evidence():
    end = datetime.now(UTC).timestamp() + 5

    class Locator:
        def __init__(self, visible):
            self.first = self
            self.visible = visible

        def is_visible(self, timeout=0):
            return self.visible

    class Page:
        admitted = False

        def locator(self, selector):
            visible = "waiting room" in selector or "Leave" in selector
            if self.admitted and "Mute" in selector:
                visible = True
            if self.admitted and "waiting room" in selector:
                visible = False
            return Locator(visible)

    page = Page()
    assert runner.waiting_room_visible(page, end)
    assert runner.any_visible(page, runner.LEAVE_SELECTORS, 100, end)
    assert not runner.in_meeting_visible(page, "zoom", end)
    assert not (
        not runner.waiting_room_visible(page, end)
        and runner.in_meeting_visible(page, "zoom", end)
        and runner.any_visible(page, runner.LEAVE_SELECTORS, 100, end)
    )
    page.admitted = True
    assert (
        not runner.waiting_room_visible(page, end)
        and runner.in_meeting_visible(page, "zoom", end)
        and runner.any_visible(page, runner.LEAVE_SELECTORS, 100, end)
    )


def test_flite_speech_requires_bounded_speech_text():
    validate_payload(payload(audio_mode="flite-speech", speech="synthetic verification sentence"))
    for value in (None, "", "   ", "x" * 4097):
        overrides = {"audio_mode": "flite-speech"}
        if value is not None:
            overrides["speech"] = value
        try:
            validate_payload(payload(**overrides))
        except ValueError as exc:
            assert str(exc) == "invalid_speech"
        else:
            raise AssertionError("invalid flite speech accepted")


def test_tone_mode_rejects_misleading_speech_text():
    try:
        validate_payload(payload(speech="synthetic verification sentence"))
    except ValueError as exc:
        assert str(exc) == "unexpected_speech"
    else:
        raise AssertionError("tone mode accepted unused speech text")


def test_flite_writer_uses_timeout_and_no_shell(monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        Path(command[-1]).write_bytes(b"wav")

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    target = tmp_path / "speech.wav"
    runner.write_flite_speech_wav(target, "synthetic verification sentence", 5)
    command, kwargs = calls[0]
    assert command[0] == "ffmpeg"
    assert "apad" in command
    assert kwargs["check"] is False
    assert kwargs["timeout"] == 35
    assert kwargs["capture_output"] is True
    assert target.exists()


def test_flite_writer_fails_closed_when_dependency_fails(monkeypatch, tmp_path):
    class Result:
        returncode = 1

    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: Result())
    try:
        runner.write_flite_speech_wav(tmp_path / "speech.wav", "synthetic", 5)
    except RuntimeError as exc:
        assert str(exc) == "flite_speech_unavailable"
    else:
        raise AssertionError("flite failure was not fail-closed")


def test_expired_window_is_rejected_before_joining():
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
    try:
        validate_payload(payload(start_at=start.isoformat(), end_at=(start + timedelta(minutes=5)).isoformat()))
    except ValueError as exc:
        assert str(exc) == "invalid_input"
    else:
        raise AssertionError("expired meeting window accepted")


def test_far_future_start_is_rejected_before_browser_wait():
    start = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)
    try:
        validate_payload(payload(start_at=start.isoformat(), end_at=(start + timedelta(minutes=5)).isoformat()))
    except ValueError as exc:
        assert str(exc) == "start_too_far_future"
    else:
        raise AssertionError("far-future meeting accepted")


def test_early_page_close_is_attendance_failure_not_pass():
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=30)
    parsed = validate_payload(payload(start_at=start.isoformat(), end_at=(start + timedelta(seconds=35)).isoformat()))

    class ClosedPage:
        def is_closed(self):
            return True

    monkeypatch_join = runner.join_meeting
    runner.join_meeting = lambda page, value, end_timestamp: None
    try:
        try:
            runner.attend_meeting(ClosedPage(), parsed)
        except RuntimeError as exc:
            assert str(exc) == "attendance_incomplete"
        else:
            raise AssertionError("early page close reported success")
    finally:
        runner.join_meeting = monkeypatch_join


def test_failed_leave_is_not_reported_as_success(monkeypatch):
    parsed = validate_payload(payload())
    parsed["_start"] = datetime.now(UTC) - timedelta(seconds=1)
    parsed["_end"] = datetime.now(UTC) + timedelta(milliseconds=100)

    class OpenPage:
        def is_closed(self):
            return False

        def wait_for_timeout(self, milliseconds):
            return None

    monkeypatch.setattr(runner, "join_meeting", lambda page, value, end_timestamp: None)
    monkeypatch.setattr(runner, "in_meeting_visible", lambda page, platform, end_timestamp: True)
    monkeypatch.setattr(runner, "click_any", lambda page, selectors, timeout, end_timestamp=None, verify_page=None: False)
    try:
        runner.attend_meeting(OpenPage(), parsed)
    except RuntimeError as exc:
        assert str(exc) == "leave_incomplete"
    else:
        raise AssertionError("failed leave reported success")


def test_join_confirmation_after_end_is_expired(monkeypatch):
    value = payload()
    end = datetime.now(UTC).timestamp() + 10

    class Locator:
        first = None

        def __init__(self):
            self.first = self

        def is_visible(self, timeout=0):
            return True

        def click(self, timeout=0):
            return None

        def fill(self, value, timeout=0):
            return None

    class Mouse:
        def move(self, x, y):
            return None

    class Page:
        mouse = Mouse()

        def is_closed(self):
            return False

        def goto(self, *args, **kwargs):
            return None

        def locator(self, selector):
            return Locator()

        def wait_for_timeout(self, milliseconds):
            return None

    times = iter([end - 1, end + 1])
    monkeypatch.setattr(runner.time, "time", lambda: next(times))
    try:
        runner.join_meeting(Page(), value, end)
    except RuntimeError as exc:
        assert str(exc) == "meeting_window_expired"
    else:
        raise AssertionError("join confirmation at/after end reported success")


def test_close_during_final_wait_is_attendance_incomplete(monkeypatch):
    parsed = validate_payload(payload())
    now = [parsed["_end"].timestamp() - 2]

    class ClosingPage:
        def __init__(self):
            self.closed = False
            self.callbacks = []

        def on(self, event, callback):
            self.callbacks.append(callback)

        def is_closed(self):
            return self.closed

        def locator(self, selector):
            raise AssertionError("no matching control")

        def wait_for_timeout(self, milliseconds):
            for callback in self.callbacks:
                callback(self)
            self.closed = True
            now[0] = parsed["_end"].timestamp() + 1

    monkeypatch.setattr(runner.time, "time", lambda: now[0])
    monkeypatch.setattr(runner, "join_meeting", lambda page, value, end_timestamp: None)
    monkeypatch.setattr(runner, "click_any", lambda page, selectors, timeout, end_timestamp=None, verify_page=None: False)
    try:
        runner.attend_meeting(ClosingPage(), parsed)
    except RuntimeError as exc:
        assert str(exc) == "attendance_incomplete"
    else:
        raise AssertionError("pre-end close during final wait reported success")


def test_browser_action_timeouts_are_bounded_by_meeting_window(monkeypatch):
    end = datetime.now(UTC).timestamp() + 0.2
    monkeypatch.setattr(runner.time, "time", lambda: end - 0.2)
    clicks = []

    class Locator:
        first = None

        def __init__(self):
            self.first = self

        def is_visible(self, timeout=0):
            return True

        def click(self, timeout=0):
            clicks.append(timeout)

    class Page:
        def locator(self, selector):
            return Locator()

    assert runner.click_any(Page(), ["button"], 5000, end) is True
    assert clicks and clicks[0] <= 200


def test_no_browser_action_is_dispatched_after_meeting_window(monkeypatch):
    end = datetime.now(UTC).timestamp() - 0.1
    monkeypatch.setattr(runner.time, "time", lambda: end + 0.1)

    class Page:
        def locator(self, selector):
            raise AssertionError("browser action dispatched after meeting end")

    try:
        runner.click_any(Page(), ["button"], 100, end)
    except RuntimeError as exc:
        assert str(exc) == "meeting_window_expired"
    else:
        raise AssertionError("browser action dispatched after meeting end")


def test_navigation_timeout_at_window_cap_is_meeting_expired(monkeypatch):
    end = datetime.now(UTC).timestamp() + 0.2
    now = [end - 0.2]
    monkeypatch.setattr(runner.time, "time", lambda: now[0])

    class TimeoutError(Exception):
        pass

    class Page:
        def goto(self, *args, **kwargs):
            raise TimeoutError("vendor navigation timeout")

    try:
        runner.join_meeting(Page(), payload(), end)
    except RuntimeError as exc:
        assert str(exc) == "meeting_window_expired"
    else:
        raise AssertionError("navigation timeout at meeting end was not classified as expiry")


def test_admission_expiry_proceeds_to_scheduled_leave(monkeypatch):
    parsed = validate_payload(payload())
    now = [parsed["_end"].timestamp() - 0.001]
    monkeypatch.setattr(runner.time, "time", lambda: now[0])
    monkeypatch.setattr(runner, "join_meeting", lambda page, value, end_timestamp: None)
    monkeypatch.setattr(runner, "in_meeting_visible", lambda page, platform, end_timestamp: True)

    class OpenPage:
        def is_closed(self):
            return False

        def wait_for_timeout(self, milliseconds):
            return None

    def fake_click(page, selectors, timeout, end_timestamp=None, verify_page=None):
        if selectors is runner.ADMIT_SELECTORS:
            raise runner.MeetingWindowExpired("meeting_window_expired")
        if selectors is runner.LEAVE_SELECTORS:
            return True
        return False

    monkeypatch.setattr(runner, "click_any", fake_click)
    result = runner.attend_meeting(OpenPage(), parsed)
    assert result["status"] == "pass"


def test_successful_attendance_uses_post_window_observation_budget(monkeypatch):
    parsed = validate_payload(payload())
    end = parsed["_end"].timestamp()
    now = [end - 0.001]
    monkeypatch.setattr(runner.time, "time", lambda: now[0])
    monkeypatch.setattr(runner, "join_meeting", lambda page, value, end_timestamp: None)
    leave_clicks = []

    class Locator:
        first = None

        def __init__(self):
            self.first = self

        def is_visible(self, timeout=0):
            return True

    class OpenPage:
        url = parsed["join_url"]

        def is_closed(self):
            return False

        def wait_for_timeout(self, milliseconds):
            return None

        def locator(self, selector):
            return Locator()

        class Mouse:
            def move(self, x, y):
                return None

        mouse = Mouse()

    def fake_click(page, selectors, timeout, end_timestamp=None, verify_page=None):
        if selectors is runner.ADMIT_SELECTORS:
            now[0] = end + 0.001
            raise runner.MeetingWindowExpired("meeting_window_expired")
        if selectors is runner.LEAVE_SELECTORS:
            leave_clicks.append(timeout)
            return True
        return False

    monkeypatch.setattr(runner, "click_any", fake_click)
    result = runner.attend_meeting(OpenPage(), parsed)
    assert result["status"] == "pass"
    assert leave_clicks == [1000]


def test_navigation_failure_inside_window_is_not_rewritten(monkeypatch):
    end = datetime.now(UTC).timestamp() + 30
    now = [end - 30]
    monkeypatch.setattr(runner.time, "time", lambda: now[0])

    class Page:
        def goto(self, *args, **kwargs):
            raise RuntimeError("dns failure")

    try:
        runner.join_meeting(Page(), payload(), end)
    except RuntimeError as exc:
        assert str(exc) == "dns failure"
    else:
        raise AssertionError("ordinary navigation failure was hidden")


def test_attendance_wait_is_not_dispatched_after_window_end(monkeypatch):
    parsed = validate_payload(payload())
    end = parsed["_end"].timestamp()
    now = [end - 0.001]
    waits = []
    monkeypatch.setattr(runner.time, "time", lambda: now[0])
    monkeypatch.setattr(runner, "join_meeting", lambda page, value, end_timestamp: None)
    monkeypatch.setattr(runner, "in_meeting_visible", lambda page, platform, end_timestamp: True)

    class OpenPage:
        def is_closed(self):
            return False

        def wait_for_timeout(self, milliseconds):
            waits.append(milliseconds)

    def fake_click(page, selectors, timeout, end_timestamp=None, verify_page=None):
        if selectors is runner.ADMIT_SELECTORS:
            now[0] = end + 0.001
            return False
        if selectors is runner.LEAVE_SELECTORS:
            return True
        return False

    monkeypatch.setattr(runner, "click_any", fake_click)
    result = runner.attend_meeting(OpenPage(), parsed)
    assert result["status"] == "pass"
    assert waits == []


def test_zoom_start_url_must_identify_the_same_meeting():
    validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/j/123456789",
        start_url="https://example.zoom.us/s/123456789",
    ))
    validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/wc/123456789/join",
        start_url="https://example.zoom.us/s/123456789",
    ))
    validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/j/123456789",
        start_url="https://example.zoom.us/wc/123456789/join",
    ))
    validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/wc/join/123456789",
        start_url="https://example.zoom.us/wc/123456789/start",
    ))
    validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/wc/123456789/start",
        start_url="https://example.zoom.us/j/123456789",
    ))
    for start_url in (
        "https://example.zoom.us/s/987654321",
        "https://example.zoom.us/wc/join/987654321",
        "https://example.zoom.us/wc/987654321/start",
        "https://example.zoom.us/my/personal-room",
    ):
        try:
            validate_payload(payload(
                platform="zoom",
                join_url="https://example.zoom.us/j/123456789",
                start_url=start_url,
            ))
        except ValueError as exc:
            assert str(exc) == "invalid_start_url"
        else:
            raise AssertionError("mismatched Zoom start_url accepted")


def test_numeric_teams_meeting_identity_is_verifiable():
    validate_payload(payload(
        join_url="https://teams.microsoft.com/meet/1234567890123?p=synthetic",
    ))

    class Page:
        url = "https://teams.microsoft.com/v2/#/meet/1234567890123"

    parsed = runner.validate_payload(payload(
        join_url="https://teams.microsoft.com/meet/1234567890123?p=synthetic",
    ))
    runner.require_approved_meeting_page(Page(), parsed)

    Page.url = "https://teams.microsoft.com/v2/#/meet/9876543210987"
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except runner.MeetingNavigationEscape:
        pass
    else:
        raise AssertionError("different numeric Teams meeting accepted")


def test_teams_browser_prompt_is_dismissed_before_prejoin(monkeypatch):
    end = datetime.now(UTC).timestamp() + 30
    calls = []

    continuation_results = iter([False, True])

    def fake_click(page, selectors, timeout, end_timestamp=None, verify_page=None):
        if selectors is runner.TEAMS_CONTINUE_BROWSER_SELECTORS:
            result = next(continuation_results, False)
            calls.append((selectors, timeout, result))
            return result
        return False

    class Page:
        def goto(self, *args, **kwargs):
            return None

        def is_closed(self):
            return False

        def wait_for_timeout(self, milliseconds):
            return None

    monotonic_calls = [0]

    def fake_monotonic():
        monotonic_calls[0] += 1
        return 0 if monotonic_calls[0] < 3 else 181

    monkeypatch.setattr(runner, "click_any", fake_click)
    monkeypatch.setattr(runner, "fill_any", lambda *args, **kwargs: False)
    monkeypatch.setattr(runner.time, "monotonic", fake_monotonic)
    try:
        runner.join_meeting(Page(), payload(), end)
    except TimeoutError as exc:
        assert str(exc) == "join_timeout"
    else:
        raise AssertionError("join unexpectedly succeeded")
    assert len(calls) >= 2
    assert calls[0] == (runner.TEAMS_CONTINUE_BROWSER_SELECTORS, 1500, False)
    assert calls[1] == (runner.TEAMS_CONTINUE_BROWSER_SELECTORS, 250, True)


def test_navigation_escape_is_rejected_before_success():
    class Page:
        url = "https://attacker.example/l/meetup-join/synthetic"

    parsed = runner.validate_payload(payload())
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except RuntimeError as exc:
        assert str(exc) == "meeting_navigation_escape"
    else:
        raise AssertionError("cross-origin navigation accepted")


def test_zoom_navigation_must_keep_the_same_meeting_identity():
    class Page:
        url = "https://example.zoom.us/j/987654321"

    parsed = runner.validate_payload(payload(
        platform="zoom",
        join_url="https://example.zoom.us/j/123456789",
    ))
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except RuntimeError as exc:
        assert str(exc) == "meeting_navigation_escape"
    else:
        raise AssertionError("different Zoom meeting accepted")


def test_navigation_escape_is_not_swallowed_by_selector_fallbacks():
    class Page:
        def locator(self, selector):
            raise AssertionError("navigation escape was swallowed before selector probing")

    def reject():
        raise runner.MeetingNavigationEscape("meeting_navigation_escape")

    try:
        runner.click_any(Page(), ["button"], verify_page=reject)
    except runner.MeetingNavigationEscape:
        pass
    else:
        raise AssertionError("navigation escape was swallowed by selector fallback")


def test_teams_navigation_must_keep_the_same_thread_identity():
    class Page:
        url = "https://teams.microsoft.com/v2/#/meetings/19:meeting_beta@thread.v2/0"

    parsed = runner.validate_payload(payload(
        join_url="https://teams.microsoft.com/l/meetup-join/19%3Ameeting_alpha%40thread.v2/0",
    ))
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except runner.MeetingNavigationEscape:
        pass
    else:
        raise AssertionError("different Teams meeting accepted")

    Page.url = "https://teams.microsoft.com/v2/#/meetings/19:meeting_alpha@thread.v2/0"
    runner.require_approved_meeting_page(Page(), parsed)


def test_meet_navigation_must_keep_the_same_meeting_code():
    class Page:
        url = "https://meet.google.com/zzz-yyyy-xxx"

    parsed = runner.validate_payload(payload(
        platform="meet",
        join_url="https://meet.google.com/abc-defg-hij",
    ))
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except runner.MeetingNavigationEscape:
        pass
    else:
        raise AssertionError("different Meet meeting accepted")

    Page.url = "https://meet.google.com/abc-defg-hij"
    runner.require_approved_meeting_page(Page(), parsed)


def test_unverifiable_meeting_identity_is_rejected():
    for platform, url in (
        ("teams", "https://teams.microsoft.com/l/meetup-join/opaque"),
        ("teams", "https://teams.microsoft.com/l/meetup-join/opaque?x=19%3Ameeting_alpha%40thread.v2"),
        ("teams", "https://teams.microsoft.com/l/meetup-join/19%3Ameeting_alpha%40thread.v2/19%3Ameeting_beta%40thread.v2"),
        ("meet", "https://meet.google.com/"),
        ("zoom", "https://example.zoom.us/my/personal-room"),
    ):
        try:
            validate_payload(payload(platform=platform, join_url=url))
        except ValueError as exc:
            assert str(exc) == "invalid_input"
        else:
            raise AssertionError(f"unverifiable {platform} meeting accepted")


def test_teams_query_text_does_not_count_as_current_meeting_identity():
    class Page:
        url = "https://teams.microsoft.com/v2/?x=meeting_alpha@thread.v2"

    parsed = runner.validate_payload(payload())
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except runner.MeetingNavigationEscape:
        pass
    else:
        raise AssertionError("query-only Teams identity accepted")


def test_downgrade_navigation_is_rejected():
    class Page:
        url = "http://teams.microsoft.com/l/meetup-join/19%3Ameeting_alpha%40thread.v2/0"

    parsed = runner.validate_payload(payload())
    try:
        runner.require_approved_meeting_page(Page(), parsed)
    except runner.MeetingNavigationEscape:
        pass
    else:
        raise AssertionError("HTTP downgrade accepted")


def test_teams_bootstrap_preserves_the_approved_query_and_rejects_query_drift():
    value = validate_payload(payload(
        join_url="https://teams.microsoft.com/v2/?meetingjoin=true#/l/meetup-join/19:meeting_alpha@thread.v2/0",
    ))
    calls = []

    class Request:
        def __init__(self, url):
            self.url = url
            self.resource_type = "document"

    class Route:
        def __init__(self, url):
            self.request = Request(url)

        def abort(self):
            calls.append("abort")

        def continue_(self):
            calls.append("continue")

    runner.enforce_document_boundary(Route("https://teams.microsoft.com/v2/?meetingjoin=true"), value)
    runner.enforce_document_boundary(Route("https://teams.microsoft.com/v2/?meetingjoin=false"), value)
    assert calls == ["continue", "abort"]
