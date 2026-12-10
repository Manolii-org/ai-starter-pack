#!/usr/bin/env python3
"""Controlled synthetic meeting participant runner.

Reads one bounded JSON instruction on stdin and writes exactly one bounded JSON
result on stdout. The runner uses a fresh Chromium context, fake media devices,
and no persistent profile. It intentionally contains no vendor credentials;
any browser sign-in state must be brokered through the caller's scoped runtime
environment outside this process contract. The synthetic-tone mode evidences
join-UI attendance with local fake-media injection, not vendor-observed audio or
transcript content. The optional flite-speech mode uses a provisioned
ffmpeg/flite binary to synthesise approved fixture text; absence of that
dependency fails closed.
"""
from __future__ import annotations

import json
import math
import re
import struct
import subprocess
import sys
import tempfile
import time
import wave
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

MAX_INPUT_BYTES = 65536
MAX_OUTPUT_BYTES = 8192
PLATFORMS = {"teams", "meet", "zoom"}
AUDIO_MODES = {"synthetic-tone", "flite-speech"}
REQUIRED_KEYS = {
    "run_id",
    "platform",
    "join_url",
    "start_at",
    "end_at",
    "synthetic_only",
    "audio_mode",
}
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._:-]{1,127}$")

JOIN_SELECTORS = {
    "teams": [
        "input[data-tid='prejoin-display-name-input']",
        "input[placeholder*='name' i]",
    ],
    "meet": [
        "input[aria-label*='name' i]",
        "input[placeholder*='name' i]",
    ],
    "zoom": [
        "input#inputname",
        "input[placeholder*='name' i]",
    ],
}
JOIN_BUTTONS = {
    "teams": [
        "button[data-tid='prejoin-join-button']",
        "button:has-text('Join now')",
        "button:has-text('Join meeting')",
    ],
    "meet": [
        "button:has-text('Ask to join')",
        "button:has-text('Join now')",
    ],
    "zoom": [
        "button:has-text('Join')",
        "button:has-text('Join Audio by Computer')",
        "button:has-text('Join with Computer Audio')",
    ],
}
ADMIT_SELECTORS = [
    "button:has-text('Admit')",
    "button:has-text('Admit participant')",
    "button:has-text('Admit everyone')",
]
LEAVE_SELECTORS = [
    "button[data-tid='call-hangup']",
    "button:has-text('Leave meeting')",
    "button:has-text('Leave call')",
    "button:has-text('Leave')",
    "button:has-text('End meeting')",
    "button[aria-label*='Leave' i]",
]
AUDIO_SETUP_BUTTONS = [
    "button:has-text('Join Audio by Computer')",
    "button:has-text('Join with Computer Audio')",
    "button:has-text('Use computer audio')",
]
TEAMS_CONTINUE_BROWSER_SELECTORS = [
    "button:has-text('Continue on this browser')",
    "a:has-text('Continue on this browser')",
]
ZOOM_BROWSER_JOIN_SELECTORS = [
    "a:has-text('Join from your browser')",
    "button:has-text('Join from your browser')",
]
WAITING_ROOM_SELECTORS = [
    "text=/waiting room/i",
    "text=/waiting for the host/i",
    "text=/host will let you in/i",
    "text=/please wait/i",
    "text=/let you in soon/i",
]
IN_MEETING_SELECTORS = {
    "teams": [
        "button[data-tid='microphone-button']",
        "button[aria-label*='Mute' i]",
        "button[aria-label*='Unmute' i]",
    ],
    "meet": [
        "[role='button'][aria-label*='microphone' i]",
        "[role='button'][aria-label*='camera' i]",
    ],
    "zoom": [
        "button[aria-label*='Mute' i]",
        "button[aria-label*='Unmute' i]",
        "button[aria-label*='Start Video' i]",
        "button[aria-label*='Stop Video' i]",
        "button[aria-label*='Participants' i]",
    ],
}


class RunnerInputError(ValueError):
    pass


def parse_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise RunnerInputError("bad_time")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RunnerInputError("bad_time") from exc
    if parsed.tzinfo is None:
        raise RunnerInputError("naive_time")
    return parsed.astimezone(UTC)


def valid_host(platform: str, url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
            return False
        parts.port
    except ValueError:
        return False
    if platform == "teams":
        return host in {"teams.microsoft.com", "teams.live.com"}
    if platform == "meet":
        return host == "meet.google.com"
    return host == "zoom.us" or host.endswith(".zoom.us")


def zoom_meeting_identity(url: str) -> str | None:
    path = urlsplit(url).path
    for pattern in (r"/[js]/(\d+)/?", r"/wc/(\d+)/(join|start)/?", r"/wc/join/(\d+)/?"):
        match = re.fullmatch(pattern, path)
        if match:
            return match.group(1)
    return None


def teams_meeting_identity(url: str) -> str | None:
    parts = urlsplit(url)
    subject = unquote(parts.path + "#" + parts.fragment)
    matches = set(re.findall(r"meeting_[A-Za-z0-9_-]+@thread\.[A-Za-z0-9]+", subject))
    if len(matches) == 1:
        return matches.pop()
    numeric = set(re.findall(r"(?:^|#)/meet/(\d+)(?:[/?#]|$)", subject))
    return f"meet:{numeric.pop()}" if len(numeric) == 1 else None


def meeting_identity(platform: str, url: str) -> str | None:
    if platform == "zoom":
        return zoom_meeting_identity(url)
    if platform == "meet":
        match = re.fullmatch(r"/([a-z0-9-]+)/?", urlsplit(url).path)
        return match.group(1) if match else None
    if platform == "teams":
        return teams_meeting_identity(url)
    return None


def require_approved_meeting_page(page: Any, payload: dict[str, Any]) -> None:
    expected_url = payload.get("start_url") or payload["join_url"]
    current = getattr(page, "url", "")
    current_url = current if isinstance(current, str) and current else expected_url
    platform = payload["platform"]
    if not valid_host(platform, current_url):
        raise MeetingNavigationEscape("meeting_navigation_escape")
    expected_identity = meeting_identity(platform, expected_url)
    if expected_identity is not None and meeting_identity(platform, current_url) != expected_identity:
        raise MeetingNavigationEscape("meeting_navigation_escape")


def require_approved_document_url(payload: dict[str, Any], url: str) -> None:
    platform = payload["platform"]
    if not valid_host(platform, url):
        raise MeetingNavigationEscape("meeting_navigation_escape")
    expected_url = payload.get("start_url") or payload["join_url"]
    expected_identity = meeting_identity(platform, expected_url)
    if expected_identity is not None and meeting_identity(platform, url) == expected_identity:
        return
    if expected_identity is None:
        return
    # Bootstrap document request: hash-routed meetings whose identity lives in
    # the URL fragment lose the fragment when Playwright routes the request, so
    # the routed URL no longer matches the expected thread identity. Accept the
    # request when the routed URL's origin (scheme, host, path) matches the
    # expected URL; full identity validation still runs in
    # require_approved_meeting_page once the page has loaded.
    try:
        expected_parts = urlsplit(expected_url)
        routed_parts = urlsplit(url)
    except ValueError:
        raise MeetingNavigationEscape("meeting_navigation_escape") from None
    if (
        (routed_parts.scheme or "").lower() == (expected_parts.scheme or "").lower()
        and (routed_parts.hostname or "").lower() == (expected_parts.hostname or "").lower()
        and routed_parts.path == expected_parts.path
        and routed_parts.query == expected_parts.query
        and not routed_parts.fragment
    ):
        return
    raise MeetingNavigationEscape("meeting_navigation_escape")


def enforce_document_boundary(route: Any, payload: dict[str, Any], page: Any | None = None) -> None:
    request = route.request
    frame = getattr(request, "frame", None)
    is_main_document = page is None or getattr(frame, "parent_frame", None) is None
    if getattr(request, "resource_type", None) == "document" and is_main_document:
        try:
            require_approved_document_url(payload, request.url)
        except MeetingNavigationEscape:
            route.abort()
            return
    route.continue_()


def validate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict) or not REQUIRED_KEYS <= set(payload):
        raise RunnerInputError("bad_payload")
    if len(payload) > len(REQUIRED_KEYS) + 2:
        raise RunnerInputError("bad_payload_shape")
    unknown = set(payload) - REQUIRED_KEYS - {"start_url", "speech"}
    if unknown:
        raise RunnerInputError("unexpected_input")
    run_id = payload["run_id"]
    platform = payload["platform"]
    join_url = payload["join_url"]
    start_url = payload.get("start_url")
    start = parse_time(payload["start_at"])
    end = parse_time(payload["end_at"])
    if (
        not isinstance(run_id, str)
        or not ID_PATTERN.fullmatch(run_id)
        or platform not in PLATFORMS
        or payload["synthetic_only"] is not True
        or payload["audio_mode"] not in AUDIO_MODES
        or not isinstance(join_url, str)
        or len(join_url) > 4096
        or not join_url.startswith("https://")
        or not valid_host(platform, join_url)
        or end <= start
        or end.timestamp() <= time.time()
        or end.timestamp() - start.timestamp() > 6 * 60 * 60
    ):
        raise RunnerInputError("invalid_input")
    speech = payload.get("speech")
    if payload["audio_mode"] == "flite-speech":
        if not isinstance(speech, str) or not speech.strip() or len(speech) > 4096:
            raise RunnerInputError("invalid_speech")
    elif speech is not None:
        raise RunnerInputError("unexpected_speech")
    if start.timestamp() - 30 - time.time() > 15 * 60:
        raise RunnerInputError("start_too_far_future")
    if start_url is not None and (
        platform != "zoom"
        or not isinstance(start_url, str)
        or len(start_url) > 4096
        or not start_url.startswith("https://")
        or not valid_host(platform, start_url)
    ):
        raise RunnerInputError("invalid_start_url")
    if meeting_identity(platform, join_url) is None:
        raise RunnerInputError("invalid_input")
    if start_url is not None:
        join_identity = zoom_meeting_identity(join_url)
        start_identity = zoom_meeting_identity(start_url)
        if join_identity is None or start_identity != join_identity:
            raise RunnerInputError("invalid_start_url")
    return {**payload, "_start": start, "_end": end}


def write_flite_speech_wav(path: Path, speech: str, seconds: int) -> None:
    """Synthesise bounded approved fixture text with ffmpeg's flite filter."""
    seconds = max(5, min(seconds, 180))
    with tempfile.TemporaryDirectory(prefix="meeting-speech-") as temporary:
        work = Path(temporary)
        (work / "phrase.txt").write_text(" ".join(speech.split()), encoding="utf-8")
        result = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "flite=textfile=phrase.txt:voice=slt",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-af",
                "apad",
                "-t",
                str(seconds),
                "-f",
                "wav",
                str(path),
            ],
            cwd=work,
            check=False,
            capture_output=True,
            timeout=35,
        )
    if result.returncode != 0 or not path.exists():
        raise RuntimeError("flite_speech_unavailable")


def write_tone_wav(path: Path, seconds: int = 45) -> None:
    """Write deterministic non-speech synthetic audio for browser fake capture."""
    rate = 16000
    seconds = max(5, min(seconds, 180))
    frames = bytearray()
    for index in range(rate * seconds):
        # Alternating low-frequency tones are detectable as microphone activity
        # without reproducing a human voice or any real participant content.
        frequency = 440 if (index // (rate // 2)) % 2 == 0 else 660
        envelope = 0.45 if index % rate < rate * 0.82 else 0.0
        sample = int(32767 * envelope * math.sin(2 * math.pi * frequency * index / rate))
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(bytes(frames))


class MeetingWindowExpired(RuntimeError):
    pass


class MeetingNavigationEscape(RuntimeError):
    pass


def meeting_window_timeout(timeout_ms: int, end_timestamp: float) -> int:
    remaining_ms = int((end_timestamp - time.time()) * 1000)
    if remaining_ms <= 0:
        raise MeetingWindowExpired("meeting_window_expired")
    return max(1, min(timeout_ms, remaining_ms))


def click_any(
    page: Any,
    selectors: list[str],
    timeout_ms: int = 1500,
    end_timestamp: float | None = None,
    verify_page: Callable[[], None] | None = None,
) -> bool:
    for selector in selectors:
        effective_timeout = (
            meeting_window_timeout(timeout_ms, end_timestamp)
            if end_timestamp is not None else timeout_ms
        )
        try:
            if verify_page is not None:
                verify_page()
            locator = page.locator(selector).first
            if locator.is_visible(timeout=effective_timeout):
                if end_timestamp is not None:
                    effective_timeout = meeting_window_timeout(timeout_ms, end_timestamp)
                if verify_page is not None:
                    verify_page()
                locator.click(timeout=effective_timeout)
                return True
        except MeetingWindowExpired:
            raise
        except MeetingNavigationEscape:
            raise
        except Exception:
            continue
    return False


def fill_any(
    page: Any,
    selectors: list[str],
    value: str,
    timeout_ms: int = 1500,
    end_timestamp: float | None = None,
    verify_page: Callable[[], None] | None = None,
) -> bool:
    for selector in selectors:
        effective_timeout = (
            meeting_window_timeout(timeout_ms, end_timestamp)
            if end_timestamp is not None else timeout_ms
        )
        try:
            if verify_page is not None:
                verify_page()
            locator = page.locator(selector).first
            if locator.is_visible(timeout=effective_timeout):
                if end_timestamp is not None:
                    effective_timeout = meeting_window_timeout(timeout_ms, end_timestamp)
                if verify_page is not None:
                    verify_page()
                locator.fill(value, timeout=effective_timeout)
                return True
        except MeetingWindowExpired:
            raise
        except MeetingNavigationEscape:
            raise
        except Exception:
            continue
    return False


def page_closed(page: Any) -> bool:
    try:
        return bool(page.is_closed())
    except Exception:
        return True


def any_visible(page: Any, selectors: list[str], timeout_ms: int, end_timestamp: float) -> bool:
    for selector in selectors:
        try:
            if page.locator(selector).first.is_visible(
                timeout=meeting_window_timeout(timeout_ms, end_timestamp)
            ):
                return True
        except MeetingWindowExpired:
            raise
        except Exception:
            continue
    return False


def waiting_room_visible(page: Any, end_timestamp: float) -> bool:
    return any_visible(page, WAITING_ROOM_SELECTORS, 100, end_timestamp)


def in_meeting_visible(page: Any, platform: str, end_timestamp: float) -> bool:
    return any_visible(page, IN_MEETING_SELECTORS[platform], 100, end_timestamp)


def join_meeting(page: Any, payload: dict[str, Any], end_timestamp: float) -> None:
    platform = payload["platform"]
    url = payload.get("start_url") or payload["join_url"]
    navigation_timeout = meeting_window_timeout(60000, end_timestamp)
    try:
        if hasattr(page, "route"):
            page.route("**/*", lambda route: enforce_document_boundary(route, payload, page))
        page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=navigation_timeout,
        )
    except Exception as exc:
        # Playwright's TimeoutError does not inherit builtin TimeoutError.
        # A timeout consumed by the meeting-window cap means the join cannot
        # complete inside the authorised window even if the clock is a few
        # milliseconds short of the end when the exception is observed.
        if time.time() >= end_timestamp or (
            type(exc).__name__ == "TimeoutError" and navigation_timeout < 60000
        ):
            raise MeetingWindowExpired("meeting_window_expired") from exc
        raise
    if time.time() >= end_timestamp:
        raise RuntimeError("meeting_window_expired")
    require_approved_meeting_page(page, payload)

    def verify_page() -> None:
        require_approved_meeting_page(page, payload)

    if platform == "teams":
        click_any(page, TEAMS_CONTINUE_BROWSER_SELECTORS, 1500, end_timestamp, verify_page=verify_page)
    if platform == "zoom":
        click_any(page, ZOOM_BROWSER_JOIN_SELECTORS, 1500, end_timestamp, verify_page=verify_page)
    deadline = time.monotonic() + 180
    display_name = "Synthetic Test Participant"
    while (
        time.monotonic() < deadline
        and time.time() < end_timestamp
        and not page_closed(page)
    ):
        require_approved_meeting_page(page, payload)
        if platform == "teams":
            click_any(page, TEAMS_CONTINUE_BROWSER_SELECTORS, 250, end_timestamp, verify_page=verify_page)
        if platform == "zoom":
            click_any(page, ZOOM_BROWSER_JOIN_SELECTORS, 250, end_timestamp, verify_page=verify_page)
        click_any(page, AUDIO_SETUP_BUTTONS, 250, end_timestamp, verify_page=verify_page)
        fill_any(page, JOIN_SELECTORS[platform], display_name, end_timestamp=end_timestamp, verify_page=verify_page)
        if click_any(page, JOIN_BUTTONS[platform], 500, end_timestamp, verify_page=verify_page):
            confirm_deadline = time.monotonic() + (90 if platform == "zoom" else 45)
            while (
                time.monotonic() < confirm_deadline
                and time.time() < end_timestamp
                and not page_closed(page)
            ):
                require_approved_meeting_page(page, payload)
                try:
                    page.mouse.move(640, 720)
                except Exception:
                    pass
                click_any(page, AUDIO_SETUP_BUTTONS, 300, end_timestamp, verify_page=verify_page)
                if (
                    not waiting_room_visible(page, end_timestamp)
                    and in_meeting_visible(page, platform, end_timestamp)
                    and any_visible(page, LEAVE_SELECTORS, 100, end_timestamp)
                ):
                    if time.time() >= end_timestamp:
                        raise RuntimeError("meeting_window_expired")
                    require_approved_meeting_page(page, payload)
                    return
                page.wait_for_timeout(meeting_window_timeout(1000, end_timestamp))
            if time.time() >= end_timestamp:
                raise RuntimeError("meeting_window_expired")
            raise TimeoutError("join_confirmation_timeout")
        page.wait_for_timeout(meeting_window_timeout(1000, end_timestamp))
    if time.time() >= end_timestamp:
        raise RuntimeError("meeting_window_expired")
    raise TimeoutError("join_timeout")


def attend_meeting(page: Any, payload: dict[str, Any]) -> dict[str, Any]:
    start = payload["_start"]
    end = payload["_end"]
    join_not_before = start.timestamp() - 30
    wait_seconds = join_not_before - time.time()
    if wait_seconds > 15 * 60:
        raise RunnerInputError("start_too_far_future")
    if wait_seconds > 0:
        time.sleep(wait_seconds)
    if time.time() >= end.timestamp():
        raise RuntimeError("meeting_window_expired")
    closed_at: list[float] = []
    try:
        page.on("close", lambda _page: closed_at.append(time.time()))
    except Exception:
        pass
    join_meeting(page, payload, end.timestamp())

    def verify_page() -> None:
        require_approved_meeting_page(page, payload)

    joined_at = time.time()
    admissions = 0
    while time.time() < end.timestamp():
        if page_closed(page):
            raise RuntimeError("attendance_incomplete")
        require_approved_meeting_page(page, payload)
        try:
            clicked = click_any(page, ADMIT_SELECTORS, 300, end.timestamp(), verify_page=verify_page)
        except MeetingWindowExpired:
            # Admission-time expiry is scheduled attendance completion; fall
            # through to the leave and closure checks below instead of making
            # main() report a failed run.
            break
        if clicked:
            admissions += 1
        if time.time() >= end.timestamp():
            break
        remaining_ms = int((end.timestamp() - time.time()) * 1000)
        if remaining_ms <= 0:
            break
        page.wait_for_timeout(min(5000, remaining_ms))
    require_approved_meeting_page(page, payload)
    if not page_closed(page):
        try:
            page.mouse.move(640, 720)
        except Exception:
            pass
        # The scheduled end drives joining and admission. Once attendance has
        # been accepted, the final visibility check confirms the in-meeting
        # UI shape on its own bounded observation budget so an exhausted
        # meeting deadline cannot silence the `is_visible` loop via
        # `meeting_window_timeout` and skip the leave attempt.
        visibility_budget_end = time.time() + 1.0
        if not in_meeting_visible(page, payload["platform"], visibility_budget_end):
            raise RuntimeError("attendance_incomplete")
    left = click_any(page, LEAVE_SELECTORS, 1000, verify_page=verify_page)
    if not left:
        if not page_closed(page):
            raise RuntimeError("leave_incomplete")
        # Browser closure is acceptable only when the close event itself is
        # known to have happened at or after the scheduled end. A close seen
        # after the fact cannot prove that it did not happen during the final
        # bounded attendance wait.
        if not closed_at or closed_at[0] < end.timestamp():
            raise RuntimeError("attendance_incomplete")
    require_approved_meeting_page(page, payload)
    return {
        "status": "pass",
        "run_id": payload["run_id"],
        "platform": payload["platform"],
        "synthetic_only": True,
        "joined_seconds": max(0, int(time.time() - joined_at)),
        "admission_actions": admissions,
        "joined_after_start_seconds": max(0, int(joined_at - start.timestamp())),
        "joined_before_start_seconds": max(0, int(start.timestamp() - joined_at)),
    }


def result_line(result: dict[str, Any]) -> str:
    # The output contract deliberately omits join/start URLs, DOM text, browser
    # screenshots, credentials and speech content.
    raw = json.dumps(result, sort_keys=True, separators=(",", ":"))
    if len(raw.encode()) > MAX_OUTPUT_BYTES:
        raw = json.dumps({"status": "fail", "error_class": "output_too_large"}, sort_keys=True)
    return raw


def run_browser(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"status": "fail", "error_class": "playwright_unavailable"}

    with tempfile.TemporaryDirectory(prefix="meeting-runner-") as temporary:
        audio = Path(temporary) / "synthetic-input.wav"
        duration = min(180, max(5, int(payload["_end"].timestamp() - time.time()) + 30))
        if payload["audio_mode"] == "flite-speech":
            write_flite_speech_wav(audio, payload["speech"], duration)
        else:
            write_tone_wav(audio, duration)
        args = [
            "--use-fake-device-for-media-stream",
            "--use-fake-ui-for-media-stream",
            f"--use-file-for-fake-audio-capture={audio}",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-session-crashed-bubble",
            "--no-first-run",
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=args)
            try:
                context = browser.new_context(
                    permissions=["microphone", "camera"],
                    viewport={"width": 1280, "height": 800},
                    ignore_https_errors=False,
                )
                page = context.new_page()
                return attend_meeting(page, payload)
            finally:
                browser.close()


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise RunnerInputError("input_too_large")
        payload = validate_payload(json.loads(raw.decode("utf-8")))
        result = run_browser(payload)
    except RunnerInputError as exc:
        result = {"status": "fail", "error_class": str(exc) or "invalid_input"}
    except TimeoutError:
        result = {"status": "fail", "error_class": "join_timeout"}
    except RuntimeError as exc:
        result = {"status": "fail", "error_class": str(exc) or "runner_failed"}
    except Exception:
        result = {"status": "fail", "error_class": "runner_failed"}
    print(result_line(result))
    return 0 if result.get("status") == "pass" else 2


if __name__ == "__main__":
    sys.exit(main())
