"""GUI smoke tests, each run in a fresh process and off-screen.

The bundled Tcl/Tk runtime is not reliable when many Tk interpreters are
created and destroyed in one Python process (a test-runner-only pattern).
Every scenario therefore runs in its own interpreter, exactly like the real
desktop app.  Windows is required because the scenarios exercise the real
global-hotkey registration and Windows desktop capture.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32",
    reason="The GUI smoke tests exercise the Windows desktop window and global hotkeys.",
)

SCENARIOS = Path(__file__).resolve().with_name("gui_scenarios.py")


def run_scenario(name: str, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCENARIOS), name, str(tmp_path)],
        cwd=str(SCENARIOS.parents[1]),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(
            f"GUI scenario {name!r} failed with exit code {result.returncode}\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )


def test_window_starts_idle_with_documented_defaults(tmp_path: Path) -> None:
    run_scenario("defaults", tmp_path)


def test_region_fields_toggle_with_search_mode(tmp_path: Path) -> None:
    run_scenario("region_fields", tmp_path)


def test_add_remove_and_clear_targets(tmp_path: Path) -> None:
    run_scenario("targets", tmp_path)


def test_start_without_targets_is_blocked_with_feedback(tmp_path: Path) -> None:
    run_scenario("no_targets", tmp_path)


def test_invalid_timing_blocks_start_and_marks_field(tmp_path: Path) -> None:
    run_scenario("invalid_timing", tmp_path)


def test_custom_region_is_validated_against_the_desktop(tmp_path: Path) -> None:
    run_scenario("bad_region", tmp_path)


def test_valid_settings_snapshot_reflects_the_form(tmp_path: Path) -> None:
    run_scenario("settings_snapshot", tmp_path)


def test_queued_hotkey_starts_then_stops_the_engine(tmp_path: Path) -> None:
    run_scenario("hotkey_queue", tmp_path)


def test_focused_window_key_bindings_start_and_stop(tmp_path: Path) -> None:
    run_scenario("focused_keys", tmp_path)


def test_snippet_saves_to_writable_targets_directory(tmp_path: Path) -> None:
    run_scenario("targets_directory", tmp_path)
