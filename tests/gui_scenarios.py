"""Child-process scenarios for test_gui.py.  Not collected by pytest."""

from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path

from PIL import Image, ImageDraw

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import main


def make_target(path: Path) -> Path:
    image = Image.new("RGB", (220, 90), (13, 32, 48))
    draw = ImageDraw.Draw(image)
    for index, color in enumerate(("#2DD4BF", "#FBBF24", "#F87171", "#60A5FA", "#F8FAFC")):
        x = 14 + index * 34
        draw.ellipse((x, 22, x + 26, 48), fill=color)
        draw.line((x + 5, 68, x + 32, 58 + index * 4), fill=color, width=4)
    draw.rectangle((5, 5, 214, 84), outline="#5EEAD4", width=3)
    image.save(path)
    return path


def new_app() -> main.VexClickApp:
    app = main.VexClickApp()
    # Keep test windows away from the user's visible desktop. All widget and
    # engine behaviour is identical; screen capture still reads the real desktop.
    app.geometry("1180x860+-4000+40")
    app.update()
    return app


def wait_until(app: main.VexClickApp, predicate, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.update()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"condition not met within {timeout}s")


def scenario_defaults(_tmp: Path) -> None:
    app = new_app()
    try:
        assert app._phase == "idle"
        assert app.status_label.cget("text") == "Idle"
        assert abs(app.confidence_slider.get() - 0.80) < 1e-6
        assert app.click_type_var.get() == "Left Click"
        assert app.scan_interval_var.get() == "0.10"
        assert app.click_cooldown_var.get() == "0.50"
        assert app.button_hold_var.get() == "0.10"
        assert bool(app.smooth_var.get()) is True
        assert bool(app.relative_nudge_var.get()) is True
        assert app._nudge_state_label.cget("text") == "On"
        assert app.search_mode_var.get() == "Full desktop"
        assert len(app._hotkey_handles) == 3
        assert app.start_button.cget("state") == "normal"
        assert app.stop_button.cget("state") == "disabled"
        log = app.log_box.get("1.0", "end-1c")
        assert "Ready." in log
        assert "Hotkeys active" in log
        # The focused-window fallbacks are installed alongside the global hooks.
        assert app.bind("<F6>") and app.bind("<F7>") and app.bind("<Escape>")
    finally:
        app._on_close()


def scenario_region_fields(_tmp: Path) -> None:
    app = new_app()
    try:
        entries = app.region_entries
        assert all(entry.cget("state") == "disabled" for entry in entries.values())
        assert app.pick_region_button.cget("state") == "disabled"
        app.search_mode_seg.set("Custom region")
        app._on_search_mode_changed("Custom region")
        app.update_idletasks()
        assert all(entry.cget("state") == "normal" for entry in entries.values())
        assert app.pick_region_button.cget("state") == "normal"
        app.search_mode_seg.set("Full desktop")
        app._on_search_mode_changed("Full desktop")
        app.update_idletasks()
        assert all(entry.cget("state") == "disabled" for entry in entries.values())
        assert app.pick_region_button.cget("state") == "disabled"
    finally:
        app._on_close()


def scenario_targets(tmp: Path) -> None:
    app = new_app()
    try:
        first = make_target(tmp / "alpha.png")
        second = make_target(tmp / "beta.png")
        assert app._add_target_paths([first, second, first]) == 2
        assert len(app._targets) == 2
        assert app.target_count_label.cget("text") == "2 added"
        assert "2 targets loaded" in app.control_summary_label.cget("text")

        app._remove_target(first)
        assert [target.name for target in app._targets] == ["beta.png"]
        assert app.target_count_label.cget("text") == "1 added"
        assert "1 target loaded" in app.control_summary_label.cget("text")

        app._clear_targets()
        assert app._targets == []
        assert app.target_count_label.cget("text") == "0 added"
        assert "no targets loaded" in app.control_summary_label.cget("text")
    finally:
        app._on_close()


def scenario_no_targets(_tmp: Path) -> None:
    app = new_app()
    try:
        app._start_clicking()
        app.update_idletasks()
        assert app._phase == "idle"
        assert app._worker is None
        assert app._current_status == "Setup required"
        assert "Cannot start" in app.log_box.get("1.0", "end-1c")
    finally:
        app._on_close()


def scenario_invalid_timing(tmp: Path) -> None:
    app = new_app()
    try:
        app._add_target_paths([make_target(tmp / "alpha.png")])
        app.scan_interval_var.set("not-a-number")
        app._start_clicking()
        app.update_idletasks()

        assert app._phase == "idle"
        assert app._worker is None
        assert app._current_status == "Setup required"
        assert "scan 0.02–60 s" in app.timing_error_label.cget("text")
        assert app.scan_entry.cget("border_color") == main.COLORS["red"]
        assert "Settings need attention" in app.log_box.get("1.0", "end-1c")

        app.scan_interval_var.set("0.10")
        app._on_entry_edited()
        assert app.scan_entry.cget("border_color") == main.COLORS["border"]
        assert app.timing_error_label.cget("text") == ""
    finally:
        app._on_close()


def scenario_bad_region(_tmp: Path) -> None:
    app = new_app()
    try:
        app.search_mode_seg.set("Custom region")
        app._on_search_mode_changed("Custom region")
        app.region_vars["left"].set("99999")
        settings = app._collect_settings()
        assert settings is None
        assert "Region must stay inside" in app.region_error_label.cget("text")
        assert all(
            entry.cget("border_color") == main.COLORS["red"]
            for entry in app.region_entries.values()
        )
    finally:
        app._on_close()


def scenario_settings_snapshot(_tmp: Path) -> None:
    app = new_app()
    try:
        desktop = main.get_virtual_screen()
        app.search_mode_seg.set("Custom region")
        app._on_search_mode_changed("Custom region")
        app.region_vars["left"].set(str(desktop.left))
        app.region_vars["top"].set(str(desktop.top))
        app.region_vars["width"].set("320")
        app.region_vars["height"].set("200")
        app.click_type_seg.set("Right Click")
        app.smooth_switch.deselect()
        app.relative_nudge_switch.deselect()
        app.scan_interval_var.set("0.25")
        app.click_cooldown_var.set("1.5")
        app.button_hold_var.set("0.20")
        app.confidence_slider.set(0.91)
        app._on_confidence_changed(app.confidence_slider.get())

        settings = app._collect_settings()
        assert settings == main.AutomationSettings(
            confidence=0.91,
            click_type="right",
            scan_interval=0.25,
            click_cooldown=1.5,
            button_hold=0.20,
            smooth_move=False,
            relative_nudge=False,
            search_region=main.ScreenRegion(desktop.left, desktop.top, 320, 200),
        )
    finally:
        app._on_close()


def scenario_hotkey_queue(tmp: Path) -> None:
    app = new_app()
    try:
        app._add_target_paths([make_target(tmp / "alpha.png")])
        app._events.put(("hotkey", "start"))  # what a global keyboard callback enqueues
        wait_until(app, lambda: app._phase == "running", 2.0)
        assert app._worker is not None and app._worker.is_alive()
        assert app.start_button.cget("state") == "disabled"
        assert app.stop_button.cget("state") == "normal"
        assert app.search_mode_seg.cget("state") == "disabled"
        assert app.relative_nudge_switch.cget("state") == "disabled"
        assert app.add_button.cget("state") == "disabled"
        assert app.clear_targets_button.cget("state") == "disabled"

        app._events.put(("hotkey", "stop"))
        wait_until(app, lambda: app._phase == "idle", 3.0)
        app.update()

        assert app._worker is None
        assert app.start_button.cget("state") == "normal"
        assert app.stop_button.cget("state") == "disabled"
        assert app.search_mode_seg.cget("state") == "normal"
        assert app.relative_nudge_switch.cget("state") == "normal"
        assert app.add_button.cget("state") == "normal"
        log = app.log_box.get("1.0", "end-1c")
        assert "Engine started" in log
        assert "Engine stopped." in log
    finally:
        app._on_close()


def scenario_focused_keys(tmp: Path) -> None:
    app = new_app()
    try:
        app._add_target_paths([make_target(tmp / "alpha.png")])
        app.update()

        app.event_generate("<F6>")
        wait_until(app, lambda: app._phase == "running", 2.0)
        app.event_generate("<F7>")
        wait_until(app, lambda: app._phase == "idle", 3.0)
        log = app.log_box.get("1.0", "end-1c")
        assert "Stop requested" in log
        assert "Engine stopped." in log

        app.event_generate("<F6>")
        wait_until(app, lambda: app._phase == "running", 2.0)
        app.event_generate("<Escape>")
        wait_until(app, lambda: app._phase == "idle", 3.0)
        log = app.log_box.get("1.0", "end-1c")
        assert "Emergency stop received" in log
    finally:
        app._on_close()


def scenario_targets_directory(tmp: Path) -> None:
    app = new_app()
    original_targets = main.TARGETS_DIR
    original_save_dialog = main.filedialog.asksaveasfilename
    try:
        writable_targets = tmp / "writable" / "targets"
        main.TARGETS_DIR = writable_targets
        captured: dict[str, object] = {}

        def fake_save_dialog(**kwargs):
            captured.update(kwargs)
            return str(writable_targets / "snippet_test.png")

        main.filedialog.asksaveasfilename = fake_save_dialog
        source = make_target(tmp / "source_for_snippet.png")
        with Image.open(source) as image:
            crop = image.copy()

        app._save_snippet(crop)
        app.update_idletasks()

        saved = writable_targets / "snippet_test.png"
        assert writable_targets.is_dir()
        assert captured.get("initialdir") == str(writable_targets)
        assert saved.is_file()
        assert [target.path for target in app._targets] == [saved.resolve()]
        assert app._ensure_targets_dir() == writable_targets
        log = app.log_box.get("1.0", "end-1c")
        assert "Snippet saved as snippet_test.png" in log
        assert "Could not use targets folder" not in log
    finally:
        main.TARGETS_DIR = original_targets
        main.filedialog.asksaveasfilename = original_save_dialog
        app._on_close()


SCENARIOS = {
    "defaults": scenario_defaults,
    "region_fields": scenario_region_fields,
    "targets": scenario_targets,
    "no_targets": scenario_no_targets,
    "invalid_timing": scenario_invalid_timing,
    "bad_region": scenario_bad_region,
    "settings_snapshot": scenario_settings_snapshot,
    "hotkey_queue": scenario_hotkey_queue,
    "focused_keys": scenario_focused_keys,
    "targets_directory": scenario_targets_directory,
}


def run() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in SCENARIOS:
        print(f"usage: {Path(__file__).name} <scenario> <tmp-dir>", file=sys.stderr)
        return 2
    name, directory = sys.argv[1], Path(sys.argv[2])
    try:
        SCENARIOS[name](directory)
    except Exception:
        traceback.print_exc()
        return 1
    print(f"scenario {name}: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
