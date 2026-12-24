"""Unit tests for validation, matching and the background automation engine."""

from __future__ import annotations

import ctypes
import json
import math
import os
import sys
from pathlib import Path

import cv2
import main
import numpy as np
import pytest
from PIL import Image

DESKTOP = main.ScreenRegion(0, 0, 640, 480)
DUAL_DESKTOP = main.ScreenRegion(-1920, 0, 3840, 1080)


def make_texture(width: int, height: int, seed: int = 1) -> np.ndarray:
    """Create a deterministic, detailed BGR image for template tests."""
    rng = np.random.default_rng(seed)
    image = rng.integers(15, 241, (height, width, 3), dtype=np.uint8)
    image = cv2.GaussianBlur(image, (3, 3), 0)
    cv2.rectangle(image, (5, 5), (max(6, width // 3), max(6, height // 3)), (20, 180, 240), 2)
    cv2.circle(image, (width * 2 // 3, height // 2), max(2, min(width, height) // 6), (250, 90, 40), -1)
    return image


def save_bgr_png(path: Path, image_bgr: np.ndarray) -> Path:
    rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
    Image.fromarray(rgb).save(path)
    return path


class RecordingClicker:
    def __init__(self, engine: main.AutomationEngine | None = None, *, failsafe: bool = False) -> None:
        self.calls: list[tuple[int, int, str, bool]] = []
        self.engine = engine
        self.failsafe = failsafe

    def click(self, x: int, y: int, click_type: str, smooth: bool) -> None:
        self.calls.append((x, y, click_type, smooth))
        if self.failsafe:
            raise main.pyautogui.FailSafeException()
        if self.engine is not None:
            self.engine.request_stop()


class FakeInputPlatform:
    """Fake OS layer: records SendInput moves/buttons and window/integrity information."""

    def __init__(
        self,
        *,
        own: int | None = main.INTEGRITY_MEDIUM_RID,
        target_integrity: int | None = main.INTEGRITY_MEDIUM_RID,
        target_hwnd: int = 4242,
        target_present: bool = True,
        foreground_hwnd: int | None = 4242,
        activate_ok: bool = True,
        activate_switches: bool = True,
        cursor: tuple[int, int] = (100, 100),
        stuck: bool = False,
    ) -> None:
        self.own = own
        self.target_integrity = target_integrity
        self.target_hwnd = target_hwnd
        self.target_present = target_present
        self.foreground_hwnd = foreground_hwnd
        self.activate_ok = activate_ok
        self.activate_switches = activate_switches
        self.cursor = (int(cursor[0]), int(cursor[1]))
        self.stuck = stuck
        self.moves: list[tuple[int, int]] = []
        self.buttons: list[tuple[str, bool]] = []
        self.activated: list[int] = []
        self.window_at_calls: list[tuple[int, int]] = []
        self.send_error: Exception | None = None
        self.move_error: Exception | None = None

    def _info(self, hwnd: int) -> main.ClickTargetInfo:
        return main.ClickTargetInfo(
            hwnd=hwnd,
            pid=4321,
            title="VexClick test target",
            class_name="TkTestWindow",
            integrity=self.target_integrity,
        )

    def own_integrity(self) -> int | None:
        return self.own

    def cursor_position(self) -> tuple[int, int]:
        return self.cursor

    def move_absolute(self, x: int, y: int) -> None:
        if self.move_error is not None:
            raise self.move_error
        self.moves.append((int(x), int(y)))
        if not self.stuck:
            self.cursor = (int(x), int(y))

    def window_at(self, x: int, y: int) -> main.ClickTargetInfo | None:
        self.window_at_calls.append((x, y))
        return self._info(self.target_hwnd) if self.target_present else None

    def foreground_window(self) -> main.ClickTargetInfo | None:
        if self.foreground_hwnd is None:
            return None
        return self._info(self.foreground_hwnd)

    def activate_window(self, hwnd: int, timeout: float = 0.45) -> bool:
        self.activated.append(hwnd)
        if not self.activate_ok:
            return False
        if self.activate_switches:
            self.foreground_hwnd = hwnd
        return True

    def send_button(self, button: str, down: bool) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.buttons.append((button, down))


def make_clicker(
    *,
    relative_nudge: bool = True,
    sleep_fn=None,
    platform: FakeInputPlatform | None = None,
    hold_seconds: float = main.BUTTON_HOLD_SECONDS,
    cursor: tuple[int, int] | None = None,
) -> tuple[main.PyAutoGUIClicker, FakeInputPlatform, list[float]]:
    if platform is None:
        platform = FakeInputPlatform(cursor=(100, 100) if cursor is None else cursor)
    recorded_sleeps: list[float] = []
    clicker = main.PyAutoGUIClicker(
        relative_nudge=relative_nudge,
        sleep_fn=sleep_fn if sleep_fn is not None else recorded_sleeps.append,
        platform=platform,
        hold_seconds=hold_seconds,
    )
    return clicker, platform, recorded_sleeps


GLIDE_SLEEPS = [main.CLICK_GLIDE_STEP_SECONDS] * main.CLICK_GLIDE_STEPS


def expected_moves(
    sx: int,
    sy: int,
    x: int,
    y: int,
    *,
    approach: bool = False,
    steps: int = main.CLICK_GLIDE_STEPS,
) -> list[tuple[int, int]]:
    """Exact SendInput move sequence for one click: glide + 1 px wobble + return."""
    moves: list[tuple[int, int]] = []
    if approach:
        approach_x = (
            x - main.CLICK_APPROACH_OFFSET_PIXELS
            if x >= main.CLICK_APPROACH_OFFSET_PIXELS
            else x + main.CLICK_APPROACH_OFFSET_PIXELS
        )
        moves += [
            (
                round(sx + (approach_x - sx) * step / main.CLICK_APPROACH_STEPS),
                round(sy + (y - sy) * step / main.CLICK_APPROACH_STEPS),
            )
            for step in range(1, main.CLICK_APPROACH_STEPS + 1)
        ]
        sx, sy = approach_x, y
    moves += [
        (round(sx + (x - sx) * step / steps), round(sy + (y - sy) * step / steps))
        for step in range(1, steps + 1)
    ]
    wobble_x = x - 1 if x > 0 else x + 1
    moves += [(wobble_x, y), (x, y)]
    return moves


CLICK_SLEEPS = [
    main.HOVER_WOBBLE_DELAY_SECONDS,
    main.HOVER_DELAY_SECONDS,
    main.BUTTON_HOLD_SECONDS,
]


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0.10", 0.10), (" 0.5 ", 0.5), ("0", 0.0), ("60", 60.0), (".25", 0.25)],
)
def test_parse_timing_value_accepts_valid_numbers(raw: str, expected: float) -> None:
    assert main.parse_timing_value(raw, "Delay", 0.0, 60.0) == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["", "abc", "nan", "inf", "-0.1", "60.01"])
def test_parse_timing_value_rejects_invalid_numbers(raw: str) -> None:
    with pytest.raises(main.SettingsError):
        main.parse_timing_value(raw, "Delay", 0.0, 60.0)


def test_parse_region_fields_accepts_negative_multimonitor_coordinates() -> None:
    region = main.parse_region_fields(
        {"left": "-1200", "top": "100", "width": "400", "height": "250"},
        DUAL_DESKTOP,
    )
    assert region == main.ScreenRegion(-1200, 100, 400, 250)


def test_sendinput_absolute_normalization_round_trips_over_virtual_desktop() -> None:
    assert main.normalize_absolute_point(-1920, 0, DUAL_DESKTOP) == (0, 0)
    assert main.normalize_absolute_point(1919, 1079, DUAL_DESKTOP) == (65535, 65535)
    for desktop in (DESKTOP, DUAL_DESKTOP, main.ScreenRegion(0, 0, 1920, 1080)):
        xs = (desktop.left, desktop.left + 1, desktop.left + desktop.width // 2, desktop.right - 1)
        ys = (desktop.top, desktop.top + 1, desktop.top + desktop.height // 2, desktop.bottom - 1)
        for x in xs:
            for y in ys:
                nx, ny = main.normalize_absolute_point(x, y, desktop)
                assert 0 <= nx <= 65535 and 0 <= ny <= 65535
                back_x = desktop.left + round(nx * (desktop.width - 1) / 65535)
                back_y = desktop.top + round(ny * (desktop.height - 1) / 65535)
                assert (back_x, back_y) == (x, y)
    with pytest.raises(ValueError):
        main.normalize_absolute_point(0, 0, main.ScreenRegion(0, 0, 1, 1))


@pytest.mark.parametrize(
    "fields",
    [
        {"left": "0", "top": "0", "width": "0", "height": "100"},
        {"left": "0", "top": "0", "width": "7", "height": "100"},
        {"left": "630", "top": "0", "width": "20", "height": "100"},
        {"left": "0", "top": "-1", "width": "100", "height": "100"},
        {"left": "x", "top": "0", "width": "100", "height": "100"},
    ],
)
def test_parse_region_fields_rejects_bad_regions(fields: dict[str, str]) -> None:
    with pytest.raises(main.SettingsError):
        main.parse_region_fields(fields, DESKTOP)


def test_settings_validation() -> None:
    good = main.AutomationSettings(
        confidence=0.8,
        click_type="right",
        scan_interval=0.1,
        click_cooldown=0.5,
        smooth_move=True,
        search_region=main.ScreenRegion(10, 20, 200, 100),
    )
    good.validate(DESKTOP)

    with pytest.raises(main.SettingsError):
        main.AutomationSettings(confidence=0.49).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(confidence=1.01).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(scan_interval=0.0).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(click_cooldown=-0.1).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(click_cooldown=math.inf).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(button_hold=0.0).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(button_hold=1.01).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(button_hold=math.inf).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(search_region=main.ScreenRegion(600, 0, 100, 100)).validate(DESKTOP)
    with pytest.raises(main.SettingsError):
        main.AutomationSettings(click_type="middle").validate(DESKTOP)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
def test_find_best_match_returns_absolute_center() -> None:
    frame = make_texture(320, 200, seed=7)
    template = main.LoadedTemplate(Path("button.png"), frame[50:90, 120:200].copy())
    region = main.ScreenRegion(100, 200, 320, 200)

    match = main.find_best_match(frame, [template], 0.8, region)

    assert match is not None
    assert match.name == "button.png"
    assert match.confidence > 0.99
    assert (match.left, match.top) == (220, 250)
    assert (match.center_x, match.center_y) == (260, 270)
    assert (match.width, match.height) == (80, 40)


def test_find_best_match_returns_none_when_target_is_absent() -> None:
    frame = make_texture(320, 200, seed=11)
    absent = main.LoadedTemplate(Path("missing.png"), make_texture(60, 40, seed=99))

    # This is the ordinary ImageNotFoundException path inside find_best_match.
    assert main.find_best_match(frame, [absent], 0.8, main.ScreenRegion(0, 0, 320, 200)) is None


def test_find_best_match_skips_target_larger_than_search_frame() -> None:
    frame = make_texture(120, 80, seed=21)
    oversized = main.LoadedTemplate(Path("huge.png"), make_texture(200, 100, seed=21))

    assert main.find_best_match(frame, [oversized], 0.8, main.ScreenRegion(0, 0, 120, 80)) is None


def test_find_best_match_prefers_the_strongest_candidate() -> None:
    frame = make_texture(420, 260, seed=42)
    exact_patch = frame[30:70, 20:100].copy()
    noisy_patch = frame[160:200, 290:370].copy()

    # Corrupt the on-screen version of the second candidate so it remains
    # detectable but scores lower than the exact match.
    rng = np.random.default_rng(123)
    noise = rng.normal(0, 34, noisy_patch.shape).astype(np.float32)
    frame[160:200, 290:370] = np.clip(noisy_patch.astype(np.float32) + noise, 0, 255).astype(
        np.uint8
    )
    weaker = main.LoadedTemplate(Path("weaker.png"), noisy_patch)
    stronger = main.LoadedTemplate(Path("stronger.png"), exact_patch)

    match = main.find_best_match(
        frame, [weaker, stronger], 0.6, main.ScreenRegion(0, 0, 420, 260)
    )

    assert match is not None
    assert match.name == "stronger.png"
    assert match.confidence > 0.99
    assert (match.left, match.top) == (20, 30)


def test_find_best_match_accepts_exact_match_at_threshold_one() -> None:
    frame = make_texture(240, 160, seed=55)
    template = main.LoadedTemplate(Path("exact.png"), frame[40:80, 60:130].copy())

    match = main.find_best_match(
        frame, [template], 1.0, main.ScreenRegion(0, 0, 240, 160)
    )

    assert match is not None
    assert match.confidence >= 0.999


def test_load_template_rejects_flat_or_tiny_images(tmp_path: Path) -> None:
    flat_path = tmp_path / "flat.png"
    Image.new("RGB", (40, 30), (20, 40, 60)).save(flat_path)
    with pytest.raises(main.TemplateLoadError):
        main.load_template(flat_path)

    tiny_path = tmp_path / "tiny.png"
    Image.fromarray(make_texture(5, 5)).save(tiny_path)
    with pytest.raises(main.TemplateLoadError):
        main.load_template(tiny_path)

    with pytest.raises(main.TemplateLoadError):
        main.load_template(tmp_path / "does-not-exist.png")


def test_thumbnail_is_bounded_and_keeps_aspect_ratio() -> None:
    thumb = main.make_thumbnail(Image.new("RGB", (800, 200), (4, 9, 20)), (86, 54))
    assert thumb.size == (86, 54)
    assert thumb.getpixel((0, 0)) == (7, 13, 21)  # untouched dark tile corner


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
def make_engine_fixture(tmp_path: Path) -> tuple[np.ndarray, Path, main.ScreenRegion]:
    frame = make_texture(200, 150, seed=101)
    target_path = save_bgr_png(tmp_path / "btn.png", frame[40:80, 60:120].copy())
    region = main.ScreenRegion(500, 300, 200, 150)
    return frame, target_path, region


def test_engine_clicks_center_emits_live_events_and_stops(tmp_path: Path) -> None:
    frame, target_path, region = make_engine_fixture(tmp_path)
    events: list[main.EngineEvent] = []
    captured: list[main.ScreenRegion] = []

    def capture(bounds: main.ScreenRegion) -> np.ndarray:
        captured.append(bounds)
        return frame

    clicker = RecordingClicker()
    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(
            confidence=0.8,
            click_type="double",
            scan_interval=0.02,
            click_cooldown=0.02,
            smooth_move=False,
            search_region=region,
        ),
        emit=events.append,
        capture_fn=capture,
        clicker=clicker,
    )
    clicker.engine = engine

    engine.run()

    assert clicker.calls == [(590, 360, "double", False)]
    assert captured == [region]
    statuses = [event.status for event in events if event.kind == "status"]
    assert statuses == ["Scanning...", "Target Found — Click Sent", "Idle"]
    assert events[-1].kind == "finished"
    assert events[-1].reason == "stopped"
    found_logs = [event.message for event in events if event.kind == "log" and event.level == "found"]
    assert len(found_logs) == 1
    assert "Target detected: btn.png at (590, 360)" in found_logs[0]
    assert "double click" in found_logs[0]
    assert "Click sent:" not in found_logs[0]
    assert "Engine stopped." in [event.message for event in events if event.kind == "log"]


def test_engine_handles_pyautogui_failsafe(tmp_path: Path) -> None:
    frame, target_path, region = make_engine_fixture(tmp_path)
    events: list[main.EngineEvent] = []
    clicker = RecordingClicker(failsafe=True)
    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(
            confidence=0.8, smooth_move=True, search_region=region
        ),
        emit=events.append,
        capture_fn=lambda _bounds: frame,
        clicker=clicker,
    )

    engine.run()  # must not raise

    assert len(clicker.calls) == 1
    finished = [event for event in events if event.kind == "finished"]
    assert len(finished) == 1
    assert finished[0].reason == "failsafe"
    statuses = [event.status for event in events if event.kind == "status"]
    assert statuses[-1] == "Emergency stop"
    warnings = [event.message for event in events if event.kind == "log" and event.level == "warn"]
    assert any("failsafe triggered" in message for message in warnings)
    assert any("Emergency stop complete" in message for message in warnings)


def test_engine_does_not_click_when_no_target_is_visible(tmp_path: Path) -> None:
    _target_frame, target_path, region = make_engine_fixture(tmp_path)
    unrelated_frame = make_texture(200, 150, seed=202)
    events: list[main.EngineEvent] = []
    clicker = RecordingClicker()
    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(scan_interval=0.02, search_region=region),
        emit=events.append,
        capture_fn=lambda _bounds: unrelated_frame,
        clicker=clicker,
    )

    def stop_after_first_scan(_seconds: float) -> bool:
        engine.request_stop()
        return True

    engine.stop_event.wait = stop_after_first_scan  # type: ignore[method-assign]
    engine.run()

    assert clicker.calls == []
    assert not [event for event in events if event.kind == "log" and event.level == "error"]
    assert events[-1].kind == "finished"
    assert events[-1].reason == "stopped"


def test_engine_reports_unusable_targets_without_clicking(tmp_path: Path) -> None:
    # A tiny PNG passes a naive extension check but is rejected by load_template.
    bad_path = tmp_path / "tiny.png"
    Image.fromarray(make_texture(5, 5)).save(bad_path)
    events: list[main.EngineEvent] = []
    clicker = RecordingClicker()
    engine = main.AutomationEngine(
        targets=[bad_path],
        settings=main.AutomationSettings(search_region=main.ScreenRegion(0, 0, 200, 150)),
        emit=events.append,
        capture_fn=lambda _bounds: make_texture(200, 150, seed=1),
        clicker=clicker,
    )

    engine.run()

    assert clicker.calls == []
    assert events[-1].kind == "finished"
    assert events[-1].reason == "error"
    assert [event.status for event in events if event.kind == "status"][-1] == "Error — see log"
    errors = [event.message for event in events if event.kind == "log" and event.level == "error"]
    assert any("No usable target images" in message for message in errors)


def test_engine_stops_after_repeated_screen_capture_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _target_frame, target_path, region = make_engine_fixture(tmp_path)
    events: list[main.EngineEvent] = []
    clicker = RecordingClicker()
    monkeypatch.setattr(main, "MAX_CONSECUTIVE_CAPTURE_ERRORS", 1)

    def broken_capture(_bounds: main.ScreenRegion) -> np.ndarray:
        raise RuntimeError("desktop unavailable")

    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(search_region=region),
        emit=events.append,
        capture_fn=broken_capture,
        clicker=clicker,
    )

    engine.run()  # must not raise

    assert clicker.calls == []
    assert events[-1].kind == "finished"
    assert events[-1].reason == "error"
    assert [event.status for event in events if event.kind == "status"][-1] == "Error — see log"
    errors = [event.message for event in events if event.kind == "log" and event.level == "error"]
    assert any("Screen capture failed: desktop unavailable" in message for message in errors)
    assert any("repeated screen capture failures" in message for message in errors)


def test_engine_reports_click_failure_and_does_not_keep_clicking(tmp_path: Path) -> None:
    frame, target_path, region = make_engine_fixture(tmp_path)
    events: list[main.EngineEvent] = []

    class BrokenClicker:
        def __init__(self) -> None:
            self.calls = 0

        def click(self, x: int, y: int, click_type: str, smooth: bool) -> None:
            self.calls += 1
            raise RuntimeError("mouse input was blocked")

    clicker = BrokenClicker()
    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(search_region=region),
        emit=events.append,
        capture_fn=lambda _bounds: frame,
        clicker=clicker,
    )

    engine.run()  # must not raise

    assert clicker.calls == 1
    assert events[-1].kind == "finished"
    assert events[-1].reason == "error"
    assert [event.status for event in events if event.kind == "status"][-1] == "Error — see log"
    errors = [event.message for event in events if event.kind == "log" and event.level == "error"]
    assert any(
        "Click failed at (590, 360): RuntimeError: mouse input was blocked" in message
        for message in errors
    )
    # Detection is logged before the attempt, but no click may be reported as sent.
    found_logs = [event.message for event in events if event.kind == "log" and event.level == "found"]
    assert any("Target detected" in message for message in found_logs)
    assert not any("Click sent:" in event.message for event in events if event.kind == "log")


def test_engine_default_clicker_receives_relative_nudge_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame, target_path, region = make_engine_fixture(tmp_path)
    events: list[main.EngineEvent] = []
    captured: dict[str, object] = {}

    class FakeClicker:
        def __init__(
            self,
            *,
            relative_nudge: bool = True,
            hold_seconds: float = main.BUTTON_HOLD_SECONDS,
            log=None,
        ) -> None:
            captured["nudge"] = relative_nudge
            captured["hold"] = hold_seconds
            captured["log"] = log

        def click(self, x: int, y: int, click_type: str, smooth: bool) -> None:
            captured["click"] = (x, y, click_type, smooth)
            engine.request_stop()

    monkeypatch.setattr(main, "PyAutoGUIClicker", FakeClicker)
    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(
            scan_interval=0.02,
            click_cooldown=0.02,
            smooth_move=False,
            relative_nudge=False,
            button_hold=0.25,
            search_region=region,
        ),
        emit=events.append,
        capture_fn=lambda _bounds: frame,
    )
    engine.run()

    assert captured["nudge"] is False
    assert captured["hold"] == 0.25
    assert callable(captured["log"])
    assert captured["click"] == (590, 360, "left", False)
    messages = [event.message for event in events if event.kind == "log"]
    assert any(
        "Click input: 15-step SendInput glide → cursor check → target window "
        "foreground → SendInput button down → 250 ms hold → button up." in message
        for message in messages
    )
    assert any("VexClick process integrity:" in message for message in messages)


# ---------------------------------------------------------------------------
# Clicker: SendInput glide -> cursor check -> focus -> SendInput down / hold / up
# ---------------------------------------------------------------------------
def test_clicker_glides_in_fifteen_small_steps_then_wobbles_and_clicks() -> None:
    clicker, platform, sleeps = make_clicker(relative_nudge=True)

    clicker.click(300, 200, "left", True)

    assert platform.moves == expected_moves(100, 100, 300, 200)
    assert platform.cursor == (300, 200)
    assert platform.buttons == [("left", True), ("left", False)]
    assert main.CLICK_GLIDE_STEPS == 15
    assert main.CLICK_GLIDE_STEP_SECONDS == 0.015
    assert sleeps == GLIDE_SLEEPS + CLICK_SLEEPS


def test_glide_steps_are_gradual_and_land_exactly_on_the_target() -> None:
    clicker, platform, _sleeps = make_clicker()

    clicker.click(300, 200, "left", True)

    moves = platform.moves[: main.CLICK_GLIDE_STEPS]
    assert len(moves) == 15
    xs = [100] + [mx for mx, _my in moves]
    ys = [100] + [my for _mx, my in moves]
    assert moves[-1] == (300, 200)
    # 200 px / 15 steps = 13.33 px, 100 px / 15 steps ~ 6.7 px at most per step.
    assert all(0 < xs[i + 1] - xs[i] <= 14 for i in range(15))
    assert all(0 < ys[i + 1] - ys[i] <= 7 for i in range(15))
    # Then the 1 px wobble and return to the exact target.
    assert platform.moves[15:] == [(299, 200), (300, 200)]


def test_clicker_glides_out_and_back_when_the_pointer_rests_on_the_target() -> None:
    platform = FakeInputPlatform(cursor=(300, 200))
    clicker, platform, sleeps = make_clicker(platform=platform)

    clicker.click(300, 200, "left", True)

    assert platform.moves == expected_moves(300, 200, 300, 200, approach=True)
    assert platform.cursor == (300, 200)
    assert platform.buttons == [("left", True), ("left", False)]
    assert sleeps == [0.015] * (main.CLICK_APPROACH_STEPS + 15) + CLICK_SLEEPS
    assert main.CLICK_APPROACH_OFFSET_PIXELS == 8
    assert main.CLICK_APPROACH_STEPS == 5


def test_second_click_at_the_same_target_still_glides_into_it() -> None:
    clicker, platform, _sleeps = make_clicker()

    clicker.click(300, 200, "left", True)
    assert platform.cursor == (300, 200)
    platform.moves.clear()
    platform.buttons.clear()

    clicker.click(300, 200, "left", True)

    assert platform.moves == expected_moves(300, 200, 300, 200, approach=True)
    assert platform.buttons == [("left", True), ("left", False)]


def test_repeat_click_approach_point_mirrors_at_the_left_screen_edge() -> None:
    platform = FakeInputPlatform(cursor=(3, 50))
    clicker, platform, _sleeps = make_clicker(platform=platform)

    clicker.click(3, 50, "left", False)

    # 5 steps from (3,50) to the +8 px mirrored approach point (11,50), then 15 steps back.
    assert platform.moves == expected_moves(3, 50, 3, 50, approach=True)
    assert platform.moves[4] == (11, 50)
    assert platform.moves[-1] == (3, 50)


def test_clicker_simple_left_click_works_with_no_exception() -> None:
    clicker, platform, sleeps = make_clicker(relative_nudge=False)

    result = clicker.click(300, 200, "left", False)

    assert result is None
    # The 15-step glide is always used, even with Smooth/Relative nudge off.
    assert platform.moves == expected_moves(100, 100, 300, 200)
    assert platform.buttons == [("left", True), ("left", False)]
    assert sleeps == GLIDE_SLEEPS + CLICK_SLEEPS
    assert main.HOVER_WOBBLE_DELAY_SECONDS == 0.02
    assert main.HOVER_DELAY_SECONDS == 0.05
    assert main.BUTTON_HOLD_SECONDS == 0.10


def test_clicker_right_click_uses_same_sequence_with_right_button() -> None:
    clicker, platform, sleeps = make_clicker(relative_nudge=False)

    clicker.click(12, 34, "right", True)

    assert platform.moves == expected_moves(100, 100, 12, 34)
    assert platform.buttons == [("right", True), ("right", False)]
    assert sleeps == GLIDE_SLEEPS + CLICK_SLEEPS


def test_clicker_double_click_repeats_cycle_with_80ms_gap() -> None:
    clicker, platform, sleeps = make_clicker(relative_nudge=False)

    clicker.click(300, 200, "double", True)

    assert platform.moves == expected_moves(100, 100, 300, 200)
    assert platform.buttons == [
        ("left", True), ("left", False), ("left", True), ("left", False),
    ]
    assert sleeps == GLIDE_SLEEPS + [0.02, 0.05, 0.10, 0.08, 0.10]


def test_clicker_reads_position_each_click_and_always_reaches_the_target() -> None:
    clicker, platform, _sleeps = make_clicker()

    clicker.click(300, 200, "left", True)
    platform.moves.clear()
    platform.buttons.clear()
    platform.cursor = (40, 30)  # as if the pointer had moved between clicks
    clicker.click(120, 90, "left", True)

    assert platform.moves == expected_moves(40, 30, 120, 90)
    assert platform.buttons == [("left", True), ("left", False)]


def test_clicker_moves_use_sendinput_move_absolute_not_setcursorpos_pyautogui() -> None:
    source = Path(main.__file__).read_text(encoding="utf-8")
    clicker_source = source.split("class PyAutoGUIClicker")[1].split(
        "class AutomationEngine"
    )[0]
    assert "self._platform.move_absolute(" in clicker_source
    assert "self._platform.cursor_position()" in clicker_source
    assert "self._platform.send_button(button, True)" in clicker_source
    assert "self._platform.send_button(button, False)" in clicker_source
    assert "api.moveTo" not in clicker_source
    assert "api.moveRel" not in clicker_source
    assert "api.mouseDown" not in clicker_source
    assert "api.mouseUp" not in clicker_source
    # The backend must use SendInput MOVE|ABSOLUTE over the virtual desktop.
    assert "MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK" in source
    assert "SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))" in source
    # The INPUT union must use pointer-sized dwExtraInfo on 64-bit Windows.
    if sys.platform == "win32":
        assert ctypes.sizeof(main._INPUT) == (
            40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        )


def test_old_removed_sendinput_clicker_classes_stay_removed() -> None:
    for removed_name in (
        "WindowsMouseBackend",
        "WindowsLowLevelClicker",
        "SendInputError",
        "CursorVerificationError",
        "WIN32_INPUT",
    ):
        assert not hasattr(main, removed_name)


def test_windows_input_platform_classifies_integrity_levels() -> None:
    assert main.integrity_level_name(main.INTEGRITY_LOW_RID).startswith("Low")
    assert main.integrity_level_name(main.INTEGRITY_MEDIUM_RID).startswith("Medium")
    assert main.integrity_level_name(main.INTEGRITY_HIGH_RID).startswith("High")
    assert main.integrity_level_name(0x4000).startswith("System")
    assert main.integrity_level_name(None) == "unknown"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows integrity API")
def test_current_process_integrity_level_is_detected() -> None:
    level = main.get_current_integrity_level()
    assert level is not None and level >= main.INTEGRITY_LOW_RID


def test_clicker_refuses_click_when_target_has_higher_integrity() -> None:
    platform = FakeInputPlatform(
        own=main.INTEGRITY_LOW_RID, target_integrity=main.INTEGRITY_MEDIUM_RID
    )
    clicker, platform, sleeps = make_clicker(platform=platform)

    with pytest.raises(main.InputBlockedError) as caught:
        clicker.click(300, 200, "left", True)

    message = str(caught.value)
    assert "UIPI" in message
    assert "Low" in message and "Medium" in message
    assert platform.window_at_calls == [(300, 200)]
    assert platform.moves == []
    assert platform.buttons == []
    assert sleeps == []


def test_clicker_allows_a_low_integrity_target_for_a_low_integrity_process() -> None:
    platform = FakeInputPlatform(
        own=main.INTEGRITY_LOW_RID, target_integrity=main.INTEGRITY_LOW_RID
    )
    clicker, platform, _sleeps = make_clicker(platform=platform)

    clicker.click(300, 200, "left", True)

    assert platform.buttons == [("left", True), ("left", False)]


def test_clicker_refuses_click_when_target_integrity_cannot_be_read() -> None:
    # OpenProcessToken fails with access denied for higher-integrity targets;
    # an unreadable level must be treated like "higher", never as "same".
    platform = FakeInputPlatform(own=main.INTEGRITY_LOW_RID, target_integrity=None)
    clicker, platform, sleeps = make_clicker(platform=platform)

    if sys.platform != "win32":
        pytest.skip("UIPI handling is Windows-specific")
    with pytest.raises(main.InputBlockedError, match="UIPI"):
        clicker.click(300, 200, "left", True)

    assert platform.buttons == []
    assert platform.moves == []
    assert sleeps == []


def test_clicker_activates_an_inactive_target_window_before_clicking() -> None:
    logs: list[str] = []
    platform = FakeInputPlatform(target_hwnd=4242, foreground_hwnd=9999)
    clicker = main.PyAutoGUIClicker(
        sleep_fn=lambda _seconds: None,
        platform=platform,
        log=logs.append,
    )

    clicker.click(300, 200, "left", True)

    assert platform.activated == [4242]
    assert platform.foreground_hwnd == 4242
    assert platform.buttons == [("left", True), ("left", False)]
    assert any("Focused target window" in message for message in logs)


def test_clicker_does_not_click_when_the_target_window_cannot_be_focused() -> None:
    platform = FakeInputPlatform(
        target_hwnd=4242, foreground_hwnd=9999, activate_ok=False
    )
    clicker, platform, sleeps = make_clicker(platform=platform)

    with pytest.raises(main.TargetFocusError, match="could not be made the foreground"):
        clicker.click(300, 200, "left", True)

    assert platform.activated == [4242]
    assert platform.moves == []
    assert platform.buttons == []
    assert sleeps == []


def test_clicker_detects_blocked_cursor_movement_and_sends_no_buttons() -> None:
    platform = FakeInputPlatform(stuck=True)
    clicker, platform, sleeps = make_clicker(platform=platform)

    with pytest.raises(main.CursorMoveError, match="No mouse button was pressed"):
        clicker.click(300, 200, "left", True)

    assert platform.moves == expected_moves(100, 100, 300, 200)[:15]  # glide only
    assert platform.buttons == []
    assert sleeps == GLIDE_SLEEPS  # stopped right after the glide, before the wobble


def test_clicker_uses_the_configured_button_hold() -> None:
    clicker, platform, sleeps = make_clicker(hold_seconds=0.25)

    clicker.click(300, 200, "left", False)

    assert platform.buttons == [("left", True), ("left", False)]
    assert sleeps == GLIDE_SLEEPS + [0.02, 0.05, 0.25]


def test_clicker_rejects_invalid_button_hold() -> None:
    for bad in (0.0, 0.001, 2.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="Button hold"):
            main.PyAutoGUIClicker(hold_seconds=bad, platform=FakeInputPlatform())


def test_sendinput_down_failure_propagates_and_no_up_is_sent() -> None:
    platform = FakeInputPlatform()
    platform.send_error = RuntimeError("simulated click blocked")
    clicker, platform, sleeps = make_clicker(platform=platform)

    with pytest.raises(RuntimeError, match="simulated click blocked"):
        clicker.click(300, 200, "left", False)

    assert platform.moves == expected_moves(100, 100, 300, 200)
    assert platform.buttons == []  # the failing send_button appended nothing
    assert sleeps == GLIDE_SLEEPS + [0.02, 0.05]


def test_engine_logs_real_clicker_exception_in_activity_log(tmp_path: Path) -> None:
    frame, target_path, region = make_engine_fixture(tmp_path)
    events: list[main.EngineEvent] = []
    platform = FakeInputPlatform()
    platform.send_error = RuntimeError("simulated click blocked")
    clicker = main.PyAutoGUIClicker(
        relative_nudge=False,
        sleep_fn=lambda _seconds: None,
        platform=platform,
    )
    engine = main.AutomationEngine(
        targets=[target_path],
        settings=main.AutomationSettings(
            scan_interval=0.02,
            click_cooldown=0.02,
            smooth_move=False,
            relative_nudge=False,
            search_region=region,
        ),
        emit=events.append,
        capture_fn=lambda _bounds: frame,
        clicker=clicker,
    )

    engine.run()

    errors = [
        event.message
        for event in events
        if event.kind == "log" and event.level == "error"
    ]
    assert any(
        "Click failed at (590, 360): RuntimeError: simulated click blocked." in message
        for message in errors
    ), errors
    assert any(event.kind == "log" and event.level == "found" for event in events)
    assert not any(
        "Click sent:" in event.message for event in events if event.kind == "log"
    )
    assert events[-1].kind == "finished"
    assert events[-1].reason == "error"
    assert [event.status for event in events if event.kind == "status"][-1] == "Error — see log"


def test_clicker_releases_button_when_hold_sleep_is_interrupted() -> None:
    platform = FakeInputPlatform()
    recorded_sleeps: list[float] = []

    def interrupted_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        if seconds == main.BUTTON_HOLD_SECONDS:
            raise RuntimeError("simulated interruption during hold")

    clicker = main.PyAutoGUIClicker(
        relative_nudge=False,
        sleep_fn=interrupted_sleep,
        platform=platform,
    )

    assert main.BUTTON_HOLD_SECONDS == 0.10
    with pytest.raises(RuntimeError, match="simulated interruption"):
        clicker.click(300, 200, "left", False)

    assert recorded_sleeps == GLIDE_SLEEPS + [0.02, 0.05, 0.10]
    assert platform.moves == expected_moves(100, 100, 300, 200)
    assert platform.buttons == [("left", True), ("left", False)]


def test_clicker_logs_distinct_move_down_up_stages_without_claiming_registration() -> None:
    logs: list[str] = []
    platform = FakeInputPlatform()
    clicker = main.PyAutoGUIClicker(
        sleep_fn=lambda _seconds: None,
        platform=platform,
        log=logs.append,
    )

    clicker.click(300, 200, "left", False)

    assert any(
        message.startswith("Mouse moved: cursor verified at (300, 200)")
        for message in logs
    )
    assert "Mouse button down: left (SendInput)." in logs
    assert "Mouse button up: left (SendInput)." in logs
    click_sent = [message for message in logs if message.startswith("Click sent:")]
    assert len(click_sent) == 1
    assert "is not verified" in click_sent[0]
    down_index = logs.index("Mouse button down: left (SendInput).")
    up_index = logs.index("Mouse button up: left (SendInput).")
    assert down_index < up_index


def test_clicker_rejects_unknown_click_type_without_input() -> None:
    clicker, platform, sleeps = make_clicker()

    with pytest.raises(ValueError, match="Unsupported click type"):
        clicker.click(300, 200, "middle", False)

    assert platform.moves == []
    assert platform.buttons == []
    assert platform.window_at_calls == []
    assert sleeps == []


def test_pyautogui_failsafe_remains_enabled() -> None:
    assert main.pyautogui.FAILSAFE is True


def test_app_icon_builder_returns_rgba_square() -> None:
    icon = main.build_app_icon(64)
    assert icon.size == (64, 64)
    assert icon.mode == "RGBA"
    assert icon.getpixel((32, 32))[3] > 0


def test_frozen_runtime_uses_localappdata_for_data_and_meipass_for_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_appdata = tmp_path / "LocalAppData"
    bundle_dir = tmp_path / "extracted-bundle"
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_dir), raising=False)

    app_dir, resources_dir = main._runtime_directories()

    assert app_dir == local_appdata / "VexClick"
    assert resources_dir == bundle_dir.resolve()


def test_source_targets_directory_is_beside_main_script() -> None:
    expected = Path(os.path.join(os.path.dirname(os.path.abspath(main.__file__)), "targets"))

    assert main.TARGETS_DIR == expected
    assert main.APP_DIR == Path(main.__file__).resolve().parent
    assert main.CRASH_LOG_PATH == main.APP_DIR / "crash.log"


def test_self_test_mode_writes_successful_report(tmp_path: Path) -> None:
    report_path = tmp_path / "nested" / "selftest-report.json"

    exit_code = main._run_self_test(report_path)

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert exit_code == 0, report
    assert report["ok"] is True
    assert report["app_name"] == "VexClick"
    assert report["app_version"] == main.APP_VERSION
    assert report["checks"]["template_match"]["ok"] is True
    assert report["checks"]["engine"]["ok"] is True
    assert report["checks"]["engine"]["click"] == [180, 115, "left", False]
    assert report["checks"]["clicker_contract"]["ok"] is True
    assert report["checks"]["clicker_contract"]["moves"] == [
        list(move) for move in expected_moves(100, 100, 180, 115)
    ]
    assert report["checks"]["clicker_contract"]["button_events"] == [
        ["down", "left"], ["up", "left"], ["down", "left"], ["up", "left"],
    ]
    assert report["checks"]["clicker_contract"]["sleeps"] == (
        GLIDE_SLEEPS + [0.02, 0.05, 0.10, 0.08, 0.10]
    )
    assert report["checks"]["repeat_click_approach"]["ok"] is True
    assert report["checks"]["repeat_click_approach"]["moves"] == [
        list(move) for move in expected_moves(
            180, 115, 180, 115, approach=True
        )
    ]
    assert report["checks"]["repeat_click_approach"]["button_events"] == [
        ["down", "left"], ["up", "left"],
    ]
    assert report["checks"]["repeat_click_approach"]["sleeps"] == (
        [0.015] * (main.CLICK_APPROACH_STEPS + main.CLICK_GLIDE_STEPS)
        + [0.02, 0.05, 0.10]
    )
    assert "send_input_clicker" not in report["checks"]
    assert "pyautogui_fallback" not in report["checks"]
    assert "cursor_verification_fallback" not in report["checks"]
    assert report["checks"]["uipi_gate"]["ok"] is True
    assert "UIPI" in report["checks"]["uipi_gate"]["message"]
    backend = report["checks"]["input_backend"]
    assert "SendInput" in backend["kind"]
    assert backend["process_integrity_rid"] is not None
    if sys.platform == "win32":
        assert backend["input_struct_size"] == (
            40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        )
    targets_check = report["checks"]["targets_directory"]
    assert targets_check["ok"] is True
    assert targets_check["preferred"] == str(main.TARGETS_DIR)
    assert Path(targets_check["path"]).is_dir()
    assert targets_check["error"] == ""
    assert report["checks"]["icon_bundled"] is True
    assert report["checks"]["pyautogui_failsafe"] is True


def test_targets_directory_falls_back_when_primary_is_not_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "primary-is-a-file"
    blocker.write_text("x", encoding="utf-8")
    home = tmp_path / "home"
    temp = tmp_path / "temp"
    home.mkdir()
    temp.mkdir()
    monkeypatch.setattr(main, "TARGETS_DIR", blocker / "targets")
    monkeypatch.setattr(main.Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(main.tempfile, "gettempdir", lambda: str(temp))

    directory, warnings = main._prepare_writable_targets_directory()

    expected = temp / "VexClick" / "targets"
    assert directory == expected
    assert expected.is_dir()
    assert any("Could not use targets folder" in warning for warning in warnings)
    assert any("Using fallback targets folder" in warning for warning in warnings)
