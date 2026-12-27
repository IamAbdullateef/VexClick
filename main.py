"""VexClick — a smart, image-recognition desktop auto-clicker.

The application watches the desktop (or a chosen region) for one of several
target images.  When a match meets the configured confidence threshold it
moves the pointer there and performs the selected click, while a live activity
log and status indicator report what happened.

The scanning loop runs in a background thread.  All widget updates happen on
the Tk main thread via a thread-safe queue.
"""

from __future__ import annotations

import ctypes
import inspect
import json
import math
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog
from typing import Any, Literal

if sys.platform == "win32":
    from ctypes import wintypes as _wintypes
else:  # pragma: no cover - VexClick is a Windows application
    _wintypes = None


# ---------------------------------------------------------------------------
# DPI awareness must be set before Tk / Pillow / PyAutoGUI initialise.
# ---------------------------------------------------------------------------
def _enable_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # system DPI aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


_enable_dpi_awareness()

try:  # keyboard needs root on Linux; on Windows it is normally available
    import keyboard

    KEYBOARD_IMPORT_ERROR: Exception | None = None
except Exception as _exc:  # pragma: no cover - depends on host OS permissions
    keyboard = None  # type: ignore[assignment]
    KEYBOARD_IMPORT_ERROR = _exc

import customtkinter as ctk
import cv2
import numpy as np
import pyautogui
from PIL import Image, ImageDraw, ImageEnhance, ImageGrab, ImageOps, ImageTk

# PyAutoGUI's corner-of-screen kill switch (kept for the simple clicker).
pyautogui.FAILSAFE = True

APP_NAME = "VexClick"
APP_VERSION = "1.0.1"


def _runtime_directories() -> tuple[Path, Path]:
    """Return ``(writable user-data directory, bundled resource directory)``.

    Running from source, data lives next to ``main.py``.  A frozen Windows
    executable never writes into its install directory (which may be read-only
    or under Program Files): snippets and crash logs go to
    ``%LOCALAPPDATA%\\VexClick`` (or Documents when AppData is not
    available).  Bundled read-only resources come from PyInstaller's temporary
    ``_MEIPASS`` folder.
    """
    if getattr(sys, "frozen", False):
        local = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if local:
            app_dir = Path(local) / "VexClick"
        else:
            documents = Path.home() / "Documents"
            app_dir = (documents if documents.is_dir() else Path.home()) / "VexClick"
        bundle_dir = Path(getattr(sys, "_MEIPASS", app_dir)).resolve()
        return app_dir, bundle_dir
    source_dir = Path(__file__).resolve().parent
    return source_dir, source_dir


APP_DIR, BUNDLE_DIR = _runtime_directories()
ASSETS_DIR = BUNDLE_DIR / "assets"
if getattr(sys, "frozen", False):
    TARGETS_DIR = Path(os.path.join(str(APP_DIR), "targets"))
else:
    # Keep source-mode snippets beside the script, regardless of the shell's
    # current working directory.
    TARGETS_DIR = Path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "targets"))
CRASH_LOG_PATH = APP_DIR / "crash.log"

SUPPORTED_EXTENSIONS = {".png", ".jpg", ".jpeg"}
MIN_CONFIDENCE = 0.50
MAX_CONFIDENCE = 1.00
DEFAULT_CONFIDENCE = 0.80
MIN_SCAN_INTERVAL = 0.02
MAX_SCAN_INTERVAL = 60.0
MIN_CLICK_COOLDOWN = 0.0
MAX_CLICK_COOLDOWN = 60.0
DEFAULT_SCAN_INTERVAL = 0.10
DEFAULT_CLICK_COOLDOWN = 0.50
# Glide: 15 SendInput MOUSEEVENTF_MOVE|ABSOLUTE events (virtual desktop), each
# followed by a 0.015 s sleep (about 0.25 s in total).  SendInput is also the
# raw-input path Roblox's game UI expects.
CLICK_GLIDE_STEPS = 15
CLICK_GLIDE_STEP_SECONDS = 0.015
# If the pointer is still resting on the target from the previous click, it
# first glides 8 px aside in 5 small steps so the click still has a real path
# into the target.
CLICK_APPROACH_OFFSET_PIXELS = 8
CLICK_APPROACH_STEPS = 5
HOVER_WOBBLE_DELAY_SECONDS = 0.02
HOVER_DELAY_SECONDS = 0.05
BUTTON_HOLD_SECONDS = 0.10
MIN_BUTTON_HOLD_SECONDS = 0.02
MAX_BUTTON_HOLD_SECONDS = 1.00
CLICK_FOCUS_TIMEOUT_SECONDS = 0.45
DOUBLE_CLICK_INTERVAL = 0.08
# How far a target may drift from its last matched rectangle and still be
# re-localized by one fresh, local verification capture.  Anything further
# away counts as "gone": the stale coordinates are discarded and the normal
# full scan looks for it again.
TARGET_VERIFY_MARGIN_PIXELS = 64
# A target can change appearance while the pointer hovers over it (RGBA
# highlight/scale animation).  Detection still uses the user's full confidence
# threshold so new targets are found strictly.  Confirming an already detected
# target after the pointer arrived is allowed a lower "still there" floor:
# measured Shop-button correlation drops from 1.000 to 0.487 on hover, while
# a really vanished target matches far below this floor.  The confirmation
# still requires a fresh capture, the same template, and the peak inside the
# local verification window.
HOVER_CONFIRM_CONFIDENCE_FLOOR = 0.30
HOVER_CONFIRM_CONFIDENCE_RATIO = 0.40
# Multi-template scans on a real desktop are expensive: a full 3840 x 1080
# TM_CCOEFF_NORMED pass costs roughly 0.1-0.2 s per template.  With the six
# bubble images a scan took ~1.0 s, so the frame was already old when the
# fresh visibility capture ran.  For large frames the expensive full-res pass
# is therefore applied only to a few candidate areas suggested by a
# quarter-size pass.  The final score is still the exact full-res score.
COARSE_SEARCH_MIN_FRAME_PIXELS = 1_200_000
COARSE_SEARCH_DOWNSCALE = 4
COARSE_SEARCH_MIN_TEMPLATE_SIDE = 48
COARSE_SEARCH_GATE_MARGIN = 0.30
COARSE_SEARCH_MAX_CANDIDATES = 8
COARSE_SEARCH_REFINE_PAD = COARSE_SEARCH_DOWNSCALE * 3 + 2
# A target that is still moving is followed for a couple of small corrective
# glides at most; VexClick never chases it forever.
CLICK_AIM_CORRECTIONS = 2
MIN_TEMPLATE_SIZE = 8
MIN_SELECTION_SIZE = 8
MAX_TARGETS = 50
MAX_LOG_LINES = 500
MAX_CONSECUTIVE_CAPTURE_ERRORS = 3

CLICK_TYPES: dict[str, str] = {
    "Left Click": "left",
    "Right Click": "right",
    "Double Click": "double",
}
CLICK_VERBS: dict[str, str] = {
    "left": "clicked (left)",
    "right": "clicked (right)",
    "double": "double-clicked",
}
HOTKEYS: tuple[tuple[str, str, str], ...] = (
    ("f6", "start", "F6"),
    ("f7", "stop", "F7"),
    ("esc", "emergency", "ESC"),
)

FONT_FAMILY = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
MONO_FAMILY = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"

COLORS: dict[str, str] = {
    "bg": "#080D14",
    "card": "#101A28",
    "card_soft": "#0C1520",
    "row": "#0C1622",
    "row_border": "#1A2A3D",
    "border": "#223145",
    "border_soft": "#192739",
    "input": "#0B1522",
    "text": "#F1F5F9",
    "muted": "#8FA3BA",
    "dim": "#64748B",
    "accent": "#2DD4BF",
    "accent_hover": "#5EEAD4",
    "accent_soft": "#99F6E4",
    "accent_text": "#052E2B",
    "teal_dark": "#102A2B",
    "teal_border": "#1E5C55",
    "green": "#4ADE80",
    "amber": "#FBBF24",
    "red": "#F87171",
    "red_soft": "#FCA5A5",
    "red_deep": "#3B1720",
    "red_deep_hover": "#5A1D2A",
    "red_border": "#7F1D1D",
    "secondary": "#1B2B3E",
    "secondary_hover": "#263A53",
    "secondary_text": "#E2ECF6",
    "log_bg": "#070C13",
    "log_timestamp": "#64748B",
    "log_info": "#CBD5E1",
    "log_found": "#5EEAD4",
    "log_warn": "#FBBF24",
    "log_error": "#FCA5A5",
    "log_system": "#93C5FD",
    "thumb_bg": "#070D15",
}

LOG_TAG_LABELS: dict[str, str] = {
    "info": "INFO",
    "found": "FOUND",
    "warn": "WARN",
    "error": "ERROR",
    "system": "SYS",
}


# ---------------------------------------------------------------------------
# Errors and data models
# ---------------------------------------------------------------------------
class SettingsError(ValueError):
    """Raised when a user-entered automation setting is invalid."""


class TemplateLoadError(RuntimeError):
    """Raised when a target image cannot be used as a matching template."""


@dataclass(frozen=True)
class ScreenRegion:
    """A rectangle in physical desktop pixels.

    ``left``/``top`` may be negative: the virtual desktop can include monitors
    positioned to the left of or above the primary monitor.
    """

    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def bbox(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    def contains(self, other: ScreenRegion) -> bool:
        """Return True when *other* lies fully inside this region."""
        return (
            other.left >= self.left
            and other.top >= self.top
            and other.right <= self.right
            and other.bottom <= self.bottom
        )

    def describe(self) -> str:
        return f"{self.width} × {self.height} px at ({self.left}, {self.top})"


@dataclass(frozen=True)
class AutomationSettings:
    confidence: float = DEFAULT_CONFIDENCE
    click_type: Literal["left", "right", "double"] = "left"
    scan_interval: float = DEFAULT_SCAN_INTERVAL
    click_cooldown: float = DEFAULT_CLICK_COOLDOWN
    button_hold: float = BUTTON_HOLD_SECONDS
    smooth_move: bool = True
    relative_nudge: bool = True
    search_region: ScreenRegion | None = None  # None = whole virtual desktop

    def validate(self, desktop: ScreenRegion) -> None:
        if not MIN_CONFIDENCE <= self.confidence <= MAX_CONFIDENCE:
            raise SettingsError(
                f"Confidence must be between {MIN_CONFIDENCE:.2f} and {MAX_CONFIDENCE:.2f}."
            )
        if self.click_type not in CLICK_VERBS:
            raise SettingsError("Choose Left Click, Right Click or Double Click.")
        if (
            not math.isfinite(self.scan_interval)
            or not MIN_SCAN_INTERVAL <= self.scan_interval <= MAX_SCAN_INTERVAL
        ):
            raise SettingsError(
                f"Scan interval must be from {MIN_SCAN_INTERVAL:g} to {MAX_SCAN_INTERVAL:g} seconds."
            )
        if (
            not math.isfinite(self.click_cooldown)
            or not MIN_CLICK_COOLDOWN <= self.click_cooldown <= MAX_CLICK_COOLDOWN
        ):
            raise SettingsError(
                f"Post-click delay must be from {MIN_CLICK_COOLDOWN:g} to {MAX_CLICK_COOLDOWN:g} seconds."
            )
        if (
            not math.isfinite(self.button_hold)
            or not MIN_BUTTON_HOLD_SECONDS <= self.button_hold <= MAX_BUTTON_HOLD_SECONDS
        ):
            raise SettingsError(
                f"Button hold must be from {MIN_BUTTON_HOLD_SECONDS:g} to "
                f"{MAX_BUTTON_HOLD_SECONDS:g} seconds."
            )
        if self.search_region is not None:
            region = self.search_region
            if region.width < MIN_TEMPLATE_SIZE or region.height < MIN_TEMPLATE_SIZE:
                raise SettingsError(
                    f"Search region must be at least {MIN_TEMPLATE_SIZE} × {MIN_TEMPLATE_SIZE} px."
                )
            if not desktop.contains(region):
                raise SettingsError(
                    f"Search region must lie inside the desktop "
                    f"({desktop.left}, {desktop.top}) to ({desktop.right - 1}, {desktop.bottom - 1})."
                )


@dataclass(frozen=True)
class TargetImage:
    """A user-selected target image plus its cached thumbnail."""

    path: Path
    width: int
    height: int
    thumbnail: Image.Image = field(repr=False, compare=False)

    @property
    def name(self) -> str:
        return self.path.name


@dataclass(frozen=True)
class LoadedTemplate:
    path: Path
    image_bgr: np.ndarray = field(repr=False)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def width(self) -> int:
        return int(self.image_bgr.shape[1])

    @property
    def height(self) -> int:
        return int(self.image_bgr.shape[0])


@dataclass(frozen=True)
class MatchResult:
    path: Path
    confidence: float
    left: int
    top: int
    width: int
    height: int

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def center_x(self) -> int:
        return self.left + self.width // 2

    @property
    def center_y(self) -> int:
        return self.top + self.height // 2


@dataclass(frozen=True)
class EngineEvent:
    """A message from the background engine or a global hotkey."""

    kind: Literal["status", "log", "finished"]
    status: str = ""
    level: str = "info"
    message: str = ""
    reason: str = ""
    created_at: float = field(default_factory=time.time)

    @classmethod
    def status_event(cls, status: str) -> EngineEvent:
        return cls(kind="status", status=status)

    @classmethod
    def log_event(cls, level: str, message: str) -> EngineEvent:
        return cls(kind="log", level=level, message=message)

    @classmethod
    def finished_event(cls, reason: str) -> EngineEvent:
        return cls(kind="finished", reason=reason)


# ---------------------------------------------------------------------------
# Screen, image and settings helpers
# ---------------------------------------------------------------------------
def get_virtual_screen() -> ScreenRegion:
    """Return the virtual desktop rectangle in physical pixels."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            left = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
            top = int(user32.GetSystemMetrics(77))
            width = int(user32.GetSystemMetrics(78))
            height = int(user32.GetSystemMetrics(79))
            if width > 0 and height > 0:
                return ScreenRegion(left, top, width, height)
        except Exception:
            pass
    try:
        width, height = pyautogui.size()
        return ScreenRegion(0, 0, int(width), int(height))
    except Exception:
        with ImageGrab.grab() as image:
            return ScreenRegion(0, 0, image.width, image.height)


def get_primary_screen() -> ScreenRegion:
    """Return the primary monitor rectangle (its origin is 0, 0 on Windows)."""
    try:
        width, height = pyautogui.size()
        return ScreenRegion(0, 0, int(width), int(height))
    except Exception:
        return get_virtual_screen()


def normalize_absolute_point(
    x: int, y: int, desktop: ScreenRegion
) -> tuple[int, int]:
    """Map physical virtual-desktop pixels to SendInput absolute 0..65535 units.

    MOUSEEVENTF_ABSOLUTE|MOUSEEVENTF_VIRTUALDESK maps 0..65535 across the
    virtual desktop from (left, top) to (right-1, bottom-1).  Round-tripping
    must land on the exact physical pixel on every monitor.
    """
    if desktop.width <= 1 or desktop.height <= 1:
        raise ValueError(f"Invalid virtual desktop size: {desktop.describe()}")
    nx = int(round((int(x) - desktop.left) * 65535 / (desktop.width - 1)))
    ny = int(round((int(y) - desktop.top) * 65535 / (desktop.height - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def capture_screen_rgb(region: ScreenRegion | None = None) -> Image.Image:
    """Capture a desktop region as an RGB Pillow image.

    ``region=None`` captures the whole virtual desktop, including monitors at
    negative coordinates.  The returned image always matches the requested
    region's physical pixel size; a mismatch is treated as an error so the
    clicker can never use mis-aligned coordinates.
    """
    bounds = region or get_virtual_screen()
    try:
        if sys.platform == "win32":
            image = ImageGrab.grab(bbox=bounds.bbox, all_screens=True)
        else:
            image = ImageGrab.grab(bbox=bounds.bbox)
        if image.mode != "RGB":
            image = image.convert("RGB")
    except Exception as exc:
        raise RuntimeError(f"screen capture failed ({exc})") from exc
    if image.size != bounds.size:
        raise RuntimeError(
            f"captured {image.width} × {image.height} px but expected "
            f"{bounds.width} × {bounds.height} px"
        )
    return image


def capture_region_bgr(region: ScreenRegion) -> np.ndarray:
    """Capture *region* as a contiguous OpenCV-style BGR array.

    On Windows a BitBlt/GetDIBits capture of just *region* is used when
    possible.  Pillow's ``ImageGrab`` captures the whole virtual desktop even
    when a tiny bbox is requested (about 55 ms here), while GDI copies only
    the requested pixels (a few milliseconds for a verification window).  If
    the native path is unavailable the Pillow path below is used unchanged.
    """
    if sys.platform == "win32":
        try:
            return _capture_region_bgr_gdi(region)
        except Exception:
            pass  # fall back to the portable Pillow path
    rgb = np.asarray(capture_screen_rgb(region), dtype=np.uint8)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


if sys.platform == "win32":
    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", _wintypes.DWORD),
            ("biWidth", _wintypes.LONG),
            ("biHeight", _wintypes.LONG),
            ("biPlanes", _wintypes.WORD),
            ("biBitCount", _wintypes.WORD),
            ("biCompression", _wintypes.DWORD),
            ("biSizeImage", _wintypes.DWORD),
            ("biXPelsPerMeter", _wintypes.LONG),
            ("biYPelsPerMeter", _wintypes.LONG),
            ("biClrUsed", _wintypes.DWORD),
            ("biClrImportant", _wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", _wintypes.DWORD * 3)]

    _gdi_capture_user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi_capture_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _gdi_capture_user32.GetDC.argtypes = [_wintypes.HWND]
    _gdi_capture_user32.GetDC.restype = _wintypes.HDC
    _gdi_capture_user32.ReleaseDC.argtypes = [_wintypes.HWND, _wintypes.HDC]
    _gdi_capture_user32.ReleaseDC.restype = ctypes.c_int
    _gdi_capture_gdi32.CreateCompatibleDC.argtypes = [_wintypes.HDC]
    _gdi_capture_gdi32.CreateCompatibleDC.restype = _wintypes.HDC
    _gdi_capture_gdi32.CreateCompatibleBitmap.argtypes = [
        _wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
    ]
    _gdi_capture_gdi32.CreateCompatibleBitmap.restype = _wintypes.HBITMAP
    _gdi_capture_gdi32.SelectObject.argtypes = [_wintypes.HDC, _wintypes.HGDIOBJ]
    _gdi_capture_gdi32.SelectObject.restype = _wintypes.HGDIOBJ
    _gdi_capture_gdi32.BitBlt.argtypes = [
        _wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        _wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        _wintypes.DWORD,
    ]
    _gdi_capture_gdi32.BitBlt.restype = _wintypes.BOOL
    _gdi_capture_gdi32.GetDIBits.argtypes = [
        _wintypes.HDC,
        _wintypes.HBITMAP,
        _wintypes.UINT,
        _wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        _wintypes.UINT,
    ]
    _gdi_capture_gdi32.GetDIBits.restype = ctypes.c_int
    _gdi_capture_gdi32.DeleteObject.argtypes = [_wintypes.HGDIOBJ]
    _gdi_capture_gdi32.DeleteObject.restype = _wintypes.BOOL
    _gdi_capture_gdi32.DeleteDC.argtypes = [_wintypes.HDC]
    _gdi_capture_gdi32.DeleteDC.restype = _wintypes.BOOL


def _capture_region_bgr_gdi(region: ScreenRegion) -> np.ndarray:
    """Copy exactly *region* from the desktop with a single BitBlt.

    Returns a contiguous BGR ``uint8`` array of the requested physical pixel
    size.  The caller falls back to Pillow on any failure.
    """
    if sys.platform != "win32":  # pragma: no cover - Windows only
        raise OSError("GDI capture is only available on Windows")
    width, height = int(region.width), int(region.height)
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid capture region: {region.describe()}")
    screen_dc = _gdi_capture_user32.GetDC(None)
    if not screen_dc:
        raise OSError("GetDC(NULL) returned no device context")
    memory_dc = None
    bitmap = None
    previous = None
    try:
        memory_dc = _gdi_capture_gdi32.CreateCompatibleDC(screen_dc)
        if not memory_dc:
            raise OSError("CreateCompatibleDC failed")
        bitmap = _gdi_capture_gdi32.CreateCompatibleBitmap(screen_dc, width, height)
        if not bitmap:
            raise OSError(f"CreateCompatibleBitmap({width} x {height}) failed")
        previous = _gdi_capture_gdi32.SelectObject(memory_dc, bitmap)
        # SRCCOPY | CAPTUREBLT: copy the composed desktop, including layered UI.
        if not _gdi_capture_gdi32.BitBlt(
            memory_dc, 0, 0, width, height, screen_dc, region.left, region.top,
            0x00CC0020 | 0x40000000,
        ):
            raise OSError(
                f"BitBlt for {region.describe()} failed: "
                f"{_win_error_text(ctypes.get_last_error())}"
            )
        info = _BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # negative: top-down rows
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = 0  # BI_RGB
        buffer = ctypes.create_string_buffer(width * height * 4)
        lines = _gdi_capture_gdi32.GetDIBits(
            memory_dc, bitmap, 0, height, buffer, ctypes.byref(info), 0
        )
        if lines != height:
            raise OSError(f"GetDIBits copied {lines} of {height} rows")
        bgra = np.frombuffer(buffer, dtype=np.uint8).reshape(height, width, 4)
        return bgra[:, :, :3].copy()
    finally:
        if memory_dc and previous:
            _gdi_capture_gdi32.SelectObject(memory_dc, previous)
        if bitmap:
            _gdi_capture_gdi32.DeleteObject(bitmap)
        if memory_dc:
            _gdi_capture_gdi32.DeleteDC(memory_dc)
        _gdi_capture_user32.ReleaseDC(None, screen_dc)


def load_template(path: Path) -> LoadedTemplate:
    """Load and validate one target image for template matching."""
    try:
        with Image.open(path) as image:
            image.load()
            rgb = image.convert("RGB")
            array = np.asarray(rgb, dtype=np.uint8)[:, :, ::-1].copy()
    except Exception as exc:
        raise TemplateLoadError(f"could not read image ({exc})") from exc
    height, width = array.shape[:2]
    if width < MIN_TEMPLATE_SIZE or height < MIN_TEMPLATE_SIZE:
        raise TemplateLoadError(
            f"image is too small ({width} × {height} px; minimum is "
            f"{MIN_TEMPLATE_SIZE} × {MIN_TEMPLATE_SIZE} px)"
        )
    gray = cv2.cvtColor(array, cv2.COLOR_BGR2GRAY)
    if float(gray.std()) < 2.0:
        raise TemplateLoadError(
            "image has almost no visual detail; capture an area with contrast "
            "so it can be distinguished on screen"
        )
    return LoadedTemplate(path=Path(path), image_bgr=array)


def make_thumbnail(image: Image.Image, size: tuple[int, int] = (86, 54)) -> Image.Image:
    """Fit an image inside a dark thumbnail tile without cropping it."""
    rgb = image.convert("RGB")
    contained = ImageOps.contain(rgb, size, Image.Resampling.LANCZOS)
    tile = Image.new("RGB", size, COLORS["thumb_bg"])
    tile.paste(contained, ((size[0] - contained.width) // 2, (size[1] - contained.height) // 2))
    return tile


def ellipsize(text: str, max_chars: int) -> str:
    """Shorten long filenames while preserving their extension."""
    if len(text) <= max_chars:
        return text
    suffix = Path(text).suffix
    keep = max(4, max_chars - len(suffix) - 1)
    return f"{text[:keep]}…{suffix}"


def parse_timing_value(raw: str, label: str, minimum: float, maximum: float) -> float:
    """Parse and range-check a seconds field."""
    text = str(raw).strip()
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise SettingsError(
            f"{label} must be a number from {minimum:g} to {maximum:g} seconds."
        ) from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise SettingsError(
            f"{label} must be a number from {minimum:g} to {maximum:g} seconds."
        )
    return value


def parse_region_fields(values: dict[str, str], desktop: ScreenRegion) -> ScreenRegion:
    """Parse X/Y/W/H field text into a validated desktop-relative region."""
    parsed: dict[str, int] = {}
    for key, label in (("left", "X"), ("top", "Y"), ("width", "Width"), ("height", "Height")):
        raw = str(values.get(key, "")).strip()
        try:
            parsed[key] = int(raw)
        except (TypeError, ValueError) as exc:
            raise SettingsError(f"{label} must be a whole number.") from exc
    region = ScreenRegion(parsed["left"], parsed["top"], parsed["width"], parsed["height"])
    if region.width < MIN_SELECTION_SIZE or region.height < MIN_SELECTION_SIZE:
        raise SettingsError(
            f"Region width and height must be at least {MIN_SELECTION_SIZE} px."
        )
    if not desktop.contains(region):
        raise SettingsError(
            f"Region must stay inside ({desktop.left}, {desktop.top}) to "
            f"({desktop.right - 1}, {desktop.bottom - 1})."
        )
    return region


def _exact_template_peak(
    frame_bgr: np.ndarray, template_bgr: np.ndarray
) -> tuple[float, int, int] | None:
    """Return ``(score, left, top)`` of the full-resolution correlation peak."""
    try:
        result = cv2.matchTemplate(frame_bgr, template_bgr, cv2.TM_CCOEFF_NORMED)
    except cv2.error:
        return None
    result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
    _, max_value, _, max_location = cv2.minMaxLoc(result)
    return float(max_value), int(max_location[0]), int(max_location[1])


def _coarse_candidate_peak(
    frame_bgr: np.ndarray,
    template: LoadedTemplate,
    coarse_frame: np.ndarray,
    confidence: float,
) -> tuple[float, int, int] | None:
    """Cheap localisation on a downscaled frame, exact scoring at full size.

    The coarse pass only proposes where to look; it is never used as the
    score.  Every candidate is re-matched against the untouched full-resolution
    frame with the same ``TM_CCOEFF_NORMED`` metric and the returned value is
    that exact score.  This keeps colour-template recognition and the
    confidence threshold unchanged while removing most of the per-template
    full-frame work when several target images are loaded.
    """
    scale = COARSE_SEARCH_DOWNSCALE
    frame_h, frame_w = frame_bgr.shape[:2]
    small_w, small_h = template.width // scale, template.height // scale
    if small_w < 8 or small_h < 8:
        return _exact_template_peak(frame_bgr, template.image_bgr)
    try:
        small_template = cv2.resize(
            template.image_bgr, (small_w, small_h), interpolation=cv2.INTER_AREA
        )
        scores = cv2.matchTemplate(coarse_frame, small_template, cv2.TM_CCOEFF_NORMED)
    except cv2.error:
        return _exact_template_peak(frame_bgr, template.image_bgr)
    scores = np.nan_to_num(scores, nan=-1.0, posinf=-1.0, neginf=-1.0)
    gate = max(0.15, confidence - COARSE_SEARCH_GATE_MARGIN)
    work = scores.copy()
    suppress = max(2, min(small_w, small_h) // 3)
    peaks: list[tuple[int, int]] = []
    for _ in range(COARSE_SEARCH_MAX_CANDIDATES):
        _, peak_score, _, peak_location = cv2.minMaxLoc(work)
        if peak_score < gate:
            break
        peaks.append((int(peak_location[0]), int(peak_location[1])))
        left = max(0, peak_location[0] - suppress)
        top = max(0, peak_location[1] - suppress)
        work[
            top : peak_location[1] + suppress + 1,
            left : peak_location[0] + suppress + 1,
        ] = -1.0

    best: tuple[float, int, int] | None = None
    seen: set[tuple[int, int]] = set()
    pad = COARSE_SEARCH_REFINE_PAD
    for coarse_left, coarse_top in peaks:
        x0 = max(0, coarse_left * scale - pad)
        y0 = max(0, coarse_top * scale - pad)
        x1 = min(frame_w, coarse_left * scale + template.width + pad)
        y1 = min(frame_h, coarse_top * scale + template.height + pad)
        if x1 - x0 < template.width or y1 - y0 < template.height:
            continue
        refined = _exact_template_peak(frame_bgr[y0:y1, x0:x1], template.image_bgr)
        if refined is None:
            continue
        score, rel_left, rel_top = refined
        left, top = x0 + rel_left, y0 + rel_top
        if (left, top) in seen:
            continue
        seen.add((left, top))
        if best is None or score > best[0]:
            best = (score, left, top)
    return best


def find_best_match(
    frame_bgr: np.ndarray,
    templates: Sequence[LoadedTemplate],
    confidence: float,
    region: ScreenRegion,
    *,
    should_stop: Callable[[], bool] | None = None,
    allow_below_min_confidence: bool = False,
) -> MatchResult | None:
    """Find the highest-scoring target at or above *confidence*.

    Every score is the exact full-resolution OpenCV ``TM_CCOEFF_NORMED``
    correlation peak.  On a large desktop a single full pass costs roughly
    0.1-0.2 s per template; with several target images loaded the screenshot
    went stale while it was still being searched (the x2 bubble was then gone
    in the fresh verification capture).  For large frames a quarter-size pass
    now proposes a few candidate areas and only those are scored at full
    resolution; small frames keep the straight full-resolution pass.  The
    metric, threshold and (for the retained candidates) the returned peak are
    the same as before, and multiple templates still compete on exact score.
    """
    if not templates:
        return None
    low = 0.0 if allow_below_min_confidence else MIN_CONFIDENCE
    confidence = max(low, min(1.0, float(confidence)))
    frame_h, frame_w = frame_bgr.shape[:2]
    best: MatchResult | None = None

    coarse_frame: np.ndarray | None = None
    if frame_w * frame_h >= COARSE_SEARCH_MIN_FRAME_PIXELS:
        try:
            coarse_frame = cv2.resize(
                frame_bgr,
                (
                    max(1, frame_w // COARSE_SEARCH_DOWNSCALE),
                    max(1, frame_h // COARSE_SEARCH_DOWNSCALE),
                ),
                interpolation=cv2.INTER_AREA,
            )
        except cv2.error:
            coarse_frame = None

    for template in templates:
        if should_stop is not None and should_stop():
            return None
        if template.width > frame_w or template.height > frame_h:
            continue
        if (
            coarse_frame is not None
            and min(template.width, template.height) >= COARSE_SEARCH_MIN_TEMPLATE_SIDE
        ):
            peak = _coarse_candidate_peak(
                frame_bgr, template, coarse_frame, confidence
            )
        else:
            peak = _exact_template_peak(frame_bgr, template.image_bgr)
        if peak is None:
            continue
        max_value, rel_left, rel_top = peak
        score = max(0.0, min(1.0, float(max_value)))
        if score + 1e-6 < confidence:
            continue
        if best is None or score > best.confidence:
            best = MatchResult(
                path=template.path,
                confidence=score,
                left=region.left + rel_left,
                top=region.top + rel_top,
                width=template.width,
                height=template.height,
            )
    return best


def match_verification_region(
    match: MatchResult,
    bounds: ScreenRegion,
    margin: int = TARGET_VERIFY_MARGIN_PIXELS,
) -> ScreenRegion:
    """Return the part of *bounds* to recapture for re-checking *match*.

    The matched rectangle plus a small margin lets a live target drift a few
    pixels while it is re-localized.  A target that is further away is treated
    as gone: the stale coordinates are discarded and the ordinary full scan
    finds it again at its new location.
    """
    margin = max(0, int(margin))
    left = max(bounds.left, match.left - margin)
    top = max(bounds.top, match.top - margin)
    right = min(bounds.right, match.left + match.width + margin)
    bottom = min(bounds.bottom, match.top + match.height + margin)
    return ScreenRegion(left, top, max(0, right - left), max(0, bottom - top))


def hover_confirmation_confidence(confidence: float) -> float:
    """Lower 'still there' threshold for an already-detected hovered target.

    Detection of new targets keeps the user's confidence.  This floor is only
    used when re-checking the same template around the same target after the
    pointer has moved onto it (the hover highlight can drop correlation a lot:
    the in-game Shop button measured 1.000 -> 0.487).
    """
    return min(
        confidence,
        max(HOVER_CONFIRM_CONFIDENCE_FLOOR, confidence * HOVER_CONFIRM_CONFIDENCE_RATIO),
    )


def confirm_match_visible(
    expected: MatchResult,
    templates: Sequence[LoadedTemplate],
    confidence: float,
    bounds: ScreenRegion,
    capture_fn: Callable[[ScreenRegion], np.ndarray],
    *,
    margin: int = TARGET_VERIFY_MARGIN_PIXELS,
    should_stop: Callable[[], bool] | None = None,
    verification_confidence: float | None = None,
) -> MatchResult | None:
    """Recapture *now* and locate the target again in the fresh pixels.

    Returns the match found in the new capture (its coordinates may have moved
    a little inside the verification window) or ``None`` when the target is no
    longer visible.  No waiting for a disappearance ever happens here: this
    is a single immediate capture of the matched area plus the margin.

    Only the template that produced *expected* is re-scored: this is a
    confirmation of that candidate, not a second multi-target search.

    ``verification_confidence`` can be lower than the detection threshold when
    the pointer already hovers the target and its appearance is highlighted.
    The capture is still fresh and the exact same template must match inside
    the local window.
    """
    roi = match_verification_region(expected, bounds, margin)
    if roi.width < MIN_TEMPLATE_SIZE or roi.height < MIN_TEMPLATE_SIZE:
        return None
    frame = capture_fn(roi)
    if (
        not isinstance(frame, np.ndarray)
        or frame.ndim != 3
        or frame.shape[2] < 3
    ):
        raise ValueError("visibility capture returned an unexpected image format")
    frame_h, frame_w = frame.shape[:2]
    if (frame_w, frame_h) != roi.size:
        # Some capture callables always return the whole search area (tests do
        # this, and older backends may).  Accept that, but crop exactly the
        # requested window so absolute screen coordinates stay correct.
        if (frame_w, frame_h) != bounds.size:
            raise ValueError(
                f"visibility capture returned {frame_w} x {frame_h} px; "
                f"expected {roi.width} x {roi.height} px for {roi.describe()}"
            )
        frame = frame[
            roi.top - bounds.top : roi.bottom - bounds.top,
            roi.left - bounds.left : roi.right - bounds.left,
        ]
    matching = [template for template in templates if template.path == expected.path]
    limit = confidence if verification_confidence is None else verification_confidence
    return find_best_match(
        frame,
        matching or templates,
        limit,
        roi,
        should_stop=should_stop,
        allow_below_min_confidence=True,
    )


# ---------------------------------------------------------------------------
# Windows input: integrity diagnostics and a checked SendInput backend
# ---------------------------------------------------------------------------
# Two independent Windows/Roblox input rules caused the original failures:
#   1. Roblox's game UI reads mouse input via Raw Input (WM_INPUT). SetCursorPos
#      moves the OS cursor without generating that input, so game buttons never
#      received the click even when GetCursorPos verified the pointer location.
#      Every pointer move therefore uses SendInput MOUSEEVENTF_MOVE|ABSOLUTE.
#   2. UIPI silently drops input sent from a lower-integrity process to a
#      higher-integrity window.  VexClick therefore checks integrity levels,
#      makes the target window foreground, and verifies the cursor position
#      before asking SendInput for button down/up - checking every return value.
INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
INTEGRITY_LOW_RID = 0x1000
INTEGRITY_MEDIUM_RID = 0x2000
INTEGRITY_HIGH_RID = 0x3000

if sys.platform == "win32":
    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", _wintypes.LONG),
            ("dy", _wintypes.LONG),
            ("mouseData", _wintypes.DWORD),
            ("dwFlags", _wintypes.DWORD),
            ("time", _wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", _wintypes.WORD),
            ("wScan", _wintypes.WORD),
            ("dwFlags", _wintypes.DWORD),
            ("time", _wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", _wintypes.DWORD),
            ("wParamL", _wintypes.WORD),
            ("wParamH", _wintypes.WORD),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [
            ("mi", _MOUSEINPUT),
            ("ki", _KEYBDINPUT),
            ("hi", _HARDWAREINPUT),
        ]

    class _INPUT(ctypes.Structure):
        _anonymous_ = ("data",)
        _fields_ = [("type", _wintypes.DWORD), ("data", _INPUTUNION)]

    _input_user32 = ctypes.WinDLL("user32", use_last_error=True)
    _input_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _input_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _input_user32.SendInput.argtypes = [
        _wintypes.UINT,
        ctypes.POINTER(_INPUT),
        ctypes.c_int,
    ]
    _input_user32.SendInput.restype = _wintypes.UINT
    _input_user32.WindowFromPoint.argtypes = [_wintypes.POINT]
    _input_user32.WindowFromPoint.restype = _wintypes.HWND
    _input_user32.GetCursorPos.argtypes = [ctypes.POINTER(_wintypes.POINT)]
    _input_user32.GetCursorPos.restype = _wintypes.BOOL
    _input_user32.GetAncestor.argtypes = [_wintypes.HWND, _wintypes.UINT]
    _input_user32.GetAncestor.restype = _wintypes.HWND
    _input_user32.GetForegroundWindow.restype = _wintypes.HWND
    _input_user32.GetWindowTextLengthW.argtypes = [_wintypes.HWND]
    _input_user32.GetWindowTextLengthW.restype = ctypes.c_int
    _input_user32.GetWindowTextW.argtypes = [
        _wintypes.HWND,
        _wintypes.LPWSTR,
        ctypes.c_int,
    ]
    _input_user32.GetWindowTextW.restype = ctypes.c_int
    _input_user32.GetClassNameW.argtypes = [
        _wintypes.HWND,
        _wintypes.LPWSTR,
        ctypes.c_int,
    ]
    _input_user32.GetClassNameW.restype = ctypes.c_int
    _input_user32.GetWindowThreadProcessId.argtypes = [
        _wintypes.HWND,
        ctypes.POINTER(_wintypes.DWORD),
    ]
    _input_user32.GetWindowThreadProcessId.restype = _wintypes.DWORD
    _input_user32.IsIconic.argtypes = [_wintypes.HWND]
    _input_user32.IsIconic.restype = _wintypes.BOOL
    _input_user32.ShowWindow.argtypes = [_wintypes.HWND, ctypes.c_int]
    _input_user32.ShowWindow.restype = _wintypes.BOOL
    _input_user32.SetForegroundWindow.argtypes = [_wintypes.HWND]
    _input_user32.SetForegroundWindow.restype = _wintypes.BOOL
    _input_user32.BringWindowToTop.argtypes = [_wintypes.HWND]
    _input_user32.BringWindowToTop.restype = _wintypes.BOOL
    _input_user32.AttachThreadInput.argtypes = [
        _wintypes.DWORD,
        _wintypes.DWORD,
        _wintypes.BOOL,
    ]
    _input_user32.AttachThreadInput.restype = _wintypes.BOOL
    _input_user32.SetActiveWindow.argtypes = [_wintypes.HWND]
    _input_user32.SetActiveWindow.restype = _wintypes.HWND
    _input_user32.SetFocus.argtypes = [_wintypes.HWND]
    _input_user32.SetFocus.restype = _wintypes.HWND
    _input_kernel32.GetCurrentThreadId.restype = _wintypes.DWORD
    _input_kernel32.OpenProcess.argtypes = [
        _wintypes.DWORD,
        _wintypes.BOOL,
        _wintypes.DWORD,
    ]
    _input_kernel32.OpenProcess.restype = _wintypes.HANDLE
    _input_kernel32.CloseHandle.argtypes = [_wintypes.HANDLE]
    _input_kernel32.CloseHandle.restype = _wintypes.BOOL
    _input_advapi32.OpenProcessToken.argtypes = [
        _wintypes.HANDLE,
        _wintypes.DWORD,
        ctypes.POINTER(_wintypes.HANDLE),
    ]
    _input_advapi32.OpenProcessToken.restype = _wintypes.BOOL
    _input_advapi32.GetTokenInformation.argtypes = [
        _wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        _wintypes.DWORD,
        ctypes.POINTER(_wintypes.DWORD),
    ]
    _input_advapi32.GetTokenInformation.restype = _wintypes.BOOL
    _input_advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    _input_advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    _input_advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, _wintypes.DWORD]
    _input_advapi32.GetSidSubAuthority.restype = ctypes.POINTER(_wintypes.DWORD)


class MouseInputError(RuntimeError):
    """The click could not be injected into the target window."""


class InputBlockedError(MouseInputError):
    """Windows UIPI will block (or blocked) the synthetic mouse input."""


class CursorMoveError(MouseInputError):
    """The pointer did not end up at the image-match coordinates."""


class TargetFocusError(MouseInputError):
    """The window under the click point could not be made foreground."""


class TargetVanishedError(MouseInputError):
    """The target left the screen before the click could be delivered.

    This is an ordinary race with a short-lived UI element, not a broken
    input backend: the engine discards the stale coordinates and keeps
    scanning immediately.
    """


def integrity_level_name(rid: int | None) -> str:
    """Return a readable name for a Windows mandatory-integrity RID."""
    if rid is None:
        return "unknown"
    if rid >= 0x4000:
        return f"System ({rid:#06x})"
    if rid >= INTEGRITY_HIGH_RID:
        return f"High ({rid:#06x})"
    if rid >= INTEGRITY_MEDIUM_RID:
        return f"Medium ({rid:#06x})"
    if rid >= INTEGRITY_LOW_RID:
        return f"Low ({rid:#06x})"
    return f"Untrusted ({rid:#06x})"


def _win_error_text(code: int) -> str:
    if not code:
        return "GetLastError() reported no code"
    try:
        message = ctypes.FormatError(code).strip()
    except Exception:
        message = ""
    return f"{message} (error {code})" if message else f"error {code}"


def get_process_integrity_level(pid: int) -> int | None:
    """Return the mandatory-integrity RID of *pid*, or None if unavailable."""
    if sys.platform != "win32":
        return None
    process = _input_kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        token = _wintypes.HANDLE()
        if not _input_advapi32.OpenProcessToken(process, 0x0008, ctypes.byref(token)):
            return None
        try:
            needed = _wintypes.DWORD(0)
            # TokenIntegrityLevel = 25
            _input_advapi32.GetTokenInformation(
                token, 25, None, 0, ctypes.byref(needed)
            )
            if needed.value == 0:
                return None
            buffer = ctypes.create_string_buffer(needed.value)
            if not _input_advapi32.GetTokenInformation(
                token, 25, buffer, needed.value, ctypes.byref(needed)
            ):
                return None
            sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents.value
            if not sid:
                return None
            count = _input_advapi32.GetSidSubAuthorityCount(sid)
            if not count or count[0] == 0:
                return None
            sub = _input_advapi32.GetSidSubAuthority(sid, count[0] - 1)
            return int(sub[0]) if sub else None
        finally:
            _input_kernel32.CloseHandle(token)
    finally:
        _input_kernel32.CloseHandle(process)


def get_current_integrity_level() -> int | None:
    return get_process_integrity_level(os.getpid())


@dataclass(frozen=True)
class ClickTargetInfo:
    """The top-level window that would receive a click at a screen point."""

    hwnd: int
    pid: int
    title: str
    class_name: str
    integrity: int | None = None

    def describe(self) -> str:
        return (
            f"{self.title or '(untitled)'!r} "
            f"[class {self.class_name or '?'}, pid {self.pid}, "
            f"integrity {integrity_level_name(self.integrity)}]"
        )


def get_window_info(hwnd: int) -> ClickTargetInfo | None:
    if sys.platform != "win32" or not hwnd:
        return None
    pid = _wintypes.DWORD(0)
    _input_user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    length = max(0, int(_input_user32.GetWindowTextLengthW(hwnd)))
    title_buffer = ctypes.create_unicode_buffer(length + 1)
    _input_user32.GetWindowTextW(hwnd, title_buffer, length + 1)
    class_buffer = ctypes.create_unicode_buffer(256)
    _input_user32.GetClassNameW(hwnd, class_buffer, 256)
    return ClickTargetInfo(
        hwnd=int(hwnd),
        pid=int(pid.value),
        title=title_buffer.value,
        class_name=class_buffer.value,
        integrity=get_process_integrity_level(int(pid.value)),
    )


def get_root_window_at(x: int, y: int) -> int:
    """Return the top-level window at physical screen position (x, y), or 0."""
    if sys.platform != "win32":
        return 0
    point = _wintypes.POINT(int(x), int(y))
    hwnd = _input_user32.WindowFromPoint(point)
    if not hwnd:
        return 0
    root = _input_user32.GetAncestor(hwnd, 2)  # GA_ROOT
    return int(root or hwnd)


def get_click_target_info(x: int, y: int) -> ClickTargetInfo | None:
    return get_window_info(get_root_window_at(x, y))


def get_foreground_window_info() -> ClickTargetInfo | None:
    if sys.platform != "win32":
        return None
    return get_window_info(int(_input_user32.GetForegroundWindow() or 0))


def get_foreground_window_handle() -> int:
    if sys.platform != "win32":
        return 0
    return int(_input_user32.GetForegroundWindow() or 0)


def wait_for_foreground(hwnd: int, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if hwnd and get_foreground_window_handle() == hwnd:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def activate_window(hwnd: int, timeout: float = 0.45) -> bool:
    """Make *hwnd* the foreground window; return True once the switch happened."""
    if sys.platform != "win32" or not hwnd:
        return False
    if get_foreground_window_handle() == hwnd:
        return True
    if _input_user32.IsIconic(hwnd):
        _input_user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        _input_user32.ShowWindow(hwnd, 5)  # SW_SHOW
    _input_user32.SetForegroundWindow(hwnd)
    if wait_for_foreground(hwnd, min(0.15, max(0.02, timeout * 0.35))):
        return True
    # A background process may be refused foreground rights.  Attaching our
    # input queue to the current foreground thread and the target thread (the
    # documented AttachThreadInput technique) lifts that restriction.
    current_tid = int(_input_kernel32.GetCurrentThreadId())
    foreground = get_foreground_window_handle()
    thread_ids = [
        int(_input_user32.GetWindowThreadProcessId(hwnd, None) or 0),
    ]
    if foreground:
        thread_ids.insert(
            0, int(_input_user32.GetWindowThreadProcessId(foreground, None) or 0)
        )
    attached: list[int] = []
    for tid in thread_ids:
        if tid and tid != current_tid and tid not in attached:
            if _input_user32.AttachThreadInput(current_tid, tid, True):
                attached.append(tid)
    try:
        _input_user32.BringWindowToTop(hwnd)
        _input_user32.SetForegroundWindow(hwnd)
        _input_user32.SetActiveWindow(hwnd)
        _input_user32.SetFocus(hwnd)
    finally:
        for tid in attached:
            _input_user32.AttachThreadInput(current_tid, tid, False)
    remaining = max(0.05, timeout - min(0.15, max(0.02, timeout * 0.35)))
    return wait_for_foreground(hwnd, remaining)


def _uipi_blocked_message(own: int, target: ClickTargetInfo, x: int, y: int) -> str:
    target_level = (
        integrity_level_name(target.integrity)
        if target.integrity is not None
        else "an unreadable (higher or protected) integrity level"
    )
    return (
        f"Windows UIPI can block clicking {target.describe()} at ({x}, {y}): "
        f"VexClick runs at {integrity_level_name(own)} integrity but the target "
        f"window is at {target_level}. Windows drops injected mouse buttons "
        "from a lower-integrity process; the cursor can still move, which is "
        "why the pointer can reach the target without a click. "
        "Fix: right-click VexClick.exe and choose 'Run as administrator', or give "
        "the VexClick folder a normal integrity label from an elevated Command "
        f'Prompt: icacls "{_clicker_folder()}" /setintegritylevel Medium /T'
    )


def _clicker_folder() -> str:
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve().parent)
    return str(Path(__file__).resolve().parent)


class WindowsInputPlatform:
    """OS-level operations used by the clicker; replaceable in tests."""

    def own_integrity(self) -> int | None:
        return get_current_integrity_level()

    def window_at(self, x: int, y: int) -> ClickTargetInfo | None:
        return get_click_target_info(x, y)

    def foreground_window(self) -> ClickTargetInfo | None:
        return get_foreground_window_info()

    def activate_window(self, hwnd: int, timeout: float = 0.45) -> bool:
        return activate_window(hwnd, timeout)

    def _send_mouse_input(
        self, flags: int, dx: int = 0, dy: int = 0, mouse_data: int = 0, *, action: str
    ) -> None:
        """Insert one mouse INPUT through user32!SendInput and verify it was accepted."""
        if sys.platform != "win32":
            raise MouseInputError("SendInput is only available on Windows.")
        event = _INPUT()
        event.type = INPUT_MOUSE
        event.mi.dx = int(dx)
        event.mi.dy = int(dy)
        event.mi.mouseData = int(mouse_data)
        event.mi.dwFlags = int(flags)
        event.mi.time = 0
        event.mi.dwExtraInfo = 0
        ctypes.set_last_error(0)
        sent = int(
            _input_user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))
        )
        if sent != 1:
            error = ctypes.get_last_error()
            raise MouseInputError(
                f"SendInput({action}) failed: {sent} of 1 events were inserted; "
                f"{_win_error_text(error)}. Windows UIPI rejects injected input "
                "when the foreground window belongs to a higher-integrity process."
            )

    def send_button(self, button: str, down: bool) -> None:
        """Insert one mouse-button INPUT through user32!SendInput."""
        if button == "left":
            flag = MOUSEEVENTF_LEFTDOWN if down else MOUSEEVENTF_LEFTUP
        elif button == "right":
            flag = MOUSEEVENTF_RIGHTDOWN if down else MOUSEEVENTF_RIGHTUP
        else:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        self._send_mouse_input(
            flag, action=f"{button} button {'down' if down else 'up'}"
        )

    def button_state(self, button: str) -> bool | None:
        """Return whether Windows currently reports *button* as logically down."""
        if sys.platform != "win32":
            return None
        virtual_key = {"left": 0x01, "right": 0x02}.get(button)
        if virtual_key is None:
            return None
        try:
            state = int(ctypes.windll.user32.GetAsyncKeyState(virtual_key)) & 0xFFFF
        except Exception:
            return None
        return bool(state & 0x8000)

    def cursor_position(self) -> tuple[int, int]:
        """Read the system cursor position with GetCursorPos."""
        if sys.platform != "win32":
            raise MouseInputError("GetCursorPos is only available on Windows.")
        point = _wintypes.POINT()
        if not _input_user32.GetCursorPos(ctypes.byref(point)):
            raise MouseInputError(
                f"GetCursorPos failed: {_win_error_text(ctypes.get_last_error())}"
            )
        return int(point.x), int(point.y)

    def move_absolute(self, x: int, y: int) -> None:
        """Move the pointer with a real SendInput MOVE event (not SetCursorPos).

        Roblox reads mouse input through Raw Input for game/UI input.  SetCursorPos
        changes the OS cursor without generating that input, so the game never
        updates its own pointer position.  SendInput MOUSEEVENTF_MOVE|ABSOLUTE
        produces the raw-input stream a physical mouse would and still moves the
        system cursor.  MOUSEEVENTF_VIRTUALDESK maps 0..65535 across the whole
        virtual desktop, so negative multi-monitor coordinates work too.
        """
        if sys.platform != "win32":
            raise MouseInputError("SendInput is only available on Windows.")
        desktop = get_virtual_screen()
        try:
            norm_x, norm_y = normalize_absolute_point(x, y, desktop)
        except ValueError as exc:
            raise MouseInputError(str(exc)) from exc
        self._send_mouse_input(
            MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            norm_x,
            norm_y,
            action=f"move to ({x}, {y})",
        )


# ---------------------------------------------------------------------------
# Automation engine
# ---------------------------------------------------------------------------
class PyAutoGUIClicker:
    """Image-match click engine: checked SendInput glide, hover wobble and buttons.

    The historical class name is kept for API compatibility.  Movement is no
    longer done with PyAutoGUI/SetCursorPos: Roblox (and other raw-input games)
    does not treat SetCursorPos as mouse input.  It moves the OS cursor but
    never enters the game's input stream, so game UI such as Shop / Index /
    floating x2 bubbles never received the click, even though GetCursorPos
    verified the pointer had arrived.

    Every pointer move now uses SendInput MOUSEEVENTF_MOVE|ABSOLUTE over the
    virtual desktop - the same raw-input path as a physical mouse - and the
    button events use SendInput too.

    Sequence per click:

      1. Inspect the top-level window under (x, y) and refuse early when
         Windows UIPI would drop the input (target integrity > our integrity).
      2. Bring that window to the foreground (Windows consumes the click that
         activates an inactive window, so it must already be active).
      3. Glide to (x, y) in 15 small SendInput moves (or 8 px aside and back
         when the pointer already rests on the target), then verify GetCursorPos.
      4. Hover wobble: SendInput move to a point 1 px aside and back, 0.05 s
         hover, then re-check the cursor.
      5. SendInput: button down, configurable hold, button up.

    Double Click runs the down/up cycle twice with an 80 ms gap.  Exceptions
    are not caught inside the clicker; they propagate to the engine, which
    writes the exact exception type/message to the Activity log and stops.
    The optional ``sleep_fn``, ``platform`` and ``log`` arguments keep the
    sequence testable without moving the real mouse.
    """

    def __init__(
        self,
        *,
        relative_nudge: bool = True,
        sleep_fn: Callable[[float], None] | None = None,
        platform: Any | None = None,
        hold_seconds: float = BUTTON_HOLD_SECONDS,
        log: Callable[[str], None] | None = None,
        use_pyautogui_failsafe: bool | None = None,
    ) -> None:
        # Retained for settings/API compatibility; the hover wobble below is
        # always performed as part of the click sequence.
        self.relative_nudge = bool(relative_nudge)
        self._sleep_fn = sleep_fn
        self._platform = platform if platform is not None else WindowsInputPlatform()
        self._log = log
        # The real PyAutoGUI failsafe (top-left corner) is only meaningful for
        # the real Windows platform; injected test platforms start at (0, 0).
        self._use_pyautogui_failsafe = (
            (platform is None)
            if use_pyautogui_failsafe is None
            else bool(use_pyautogui_failsafe)
        )
        hold = float(hold_seconds)
        if (
            not math.isfinite(hold)
            or not MIN_BUTTON_HOLD_SECONDS <= hold <= MAX_BUTTON_HOLD_SECONDS
        ):
            raise ValueError(
                f"Button hold must be between {MIN_BUTTON_HOLD_SECONDS:g} and "
                f"{MAX_BUTTON_HOLD_SECONDS:g} seconds, got {hold_seconds!r}"
            )
        self.hold_seconds = hold
        self.last_target: ClickTargetInfo | None = None

    def _sleep(self, seconds: float) -> None:
        if self._sleep_fn is not None:
            self._sleep_fn(seconds)
        else:
            time.sleep(seconds)

    def _emit(self, message: str) -> None:
        if self._log is not None:
            self._log(message)

    def _failsafe_check(self) -> None:
        if self._use_pyautogui_failsafe and pyautogui.FAILSAFE:
            pyautogui.failSafeCheck()

    def _safe_foreground_description(self) -> str:
        try:
            info = self._platform.foreground_window()
        except Exception as exc:  # diagnostics must never mask the real error
            return f"<unavailable: {exc}>"
        return info.describe() if info is not None else "none"

    def _ensure_clickable_target(self, x: int, y: int) -> ClickTargetInfo | None:
        """Refuse a click that UIPI would drop and focus the window under (x, y)."""
        target = self._platform.window_at(x, y)
        self.last_target = target
        own = self._platform.own_integrity()
        if target is not None and own is not None and sys.platform == "win32":
            # A process at a higher integrity level cannot be opened for token
            # queries by a lower-integrity process, so an unreadable level is
            # treated as "higher" (refuse instead of silently losing the click).
            if target.integrity is None or target.integrity > own:
                raise InputBlockedError(_uipi_blocked_message(own, target, x, y))
        if target is None:
            return None
        foreground = self._platform.foreground_window()
        if foreground is not None and foreground.hwnd == target.hwnd:
            return target
        if self._platform.activate_window(target.hwnd, CLICK_FOCUS_TIMEOUT_SECONDS):
            foreground = self._platform.foreground_window()
            if foreground is not None and foreground.hwnd == target.hwnd:
                self._emit(f"Focused target window {target.describe()}.")
                return target
        raise TargetFocusError(
            f"Target window {target.describe()} could not be made the foreground "
            f"window; foreground is {self._safe_foreground_description()}. "
            "The click was NOT sent to avoid clicking the wrong window."
        )

    def _verify_cursor(self, x: int, y: int, stage: str) -> tuple[int, int]:
        try:
            position = self._platform.cursor_position()
            px, py = int(position[0]), int(position[1])
        except Exception as exc:
            raise CursorMoveError(
                f"Could not read the cursor position after {stage}: {exc}"
            ) from exc
        if abs(px - x) > 1 or abs(py - y) > 1:
            raise CursorMoveError(
                f"Cursor verification failed after {stage}: the pointer is at "
                f"({px}, {py}) instead of ({x}, {y}). No mouse button was pressed. "
                "The SendInput move did not land on the match point (or "
                "GetCursorPos was blocked). Check that the target window is "
                "foreground and that no cursor lock/capture or UIPI restriction "
                "is active."
            )
        return px, py

    def _button_state(self, button: str) -> bool | None:
        probe = getattr(self._platform, "button_state", None)
        if not callable(probe):
            return None
        try:
            return bool(probe(button))
        except Exception:
            return None

    def _click_button(
        self, button: str, x: int | None = None, y: int | None = None
    ) -> None:
        down_flag = (
            MOUSEEVENTF_LEFTDOWN if button == "left" else MOUSEEVENTF_RIGHTDOWN
        )
        up_flag = MOUSEEVENTF_LEFTUP if button == "left" else MOUSEEVENTF_RIGHTUP
        self._platform.send_button(button, True)
        try:
            self._emit(f"Mouse button down: {button} (SendInput).")
            down_state = self._button_state(button)
            try:
                cursor_at_down = self._platform.cursor_position()
            except Exception:
                cursor_at_down = "unavailable"
            self._emit(
                f"Click stage: DOWN accepted by SendInput (1/1 event, "
                f"dwFlags=0x{down_flag:04X}); cursor={cursor_at_down} "
                f"requested=({x}, {y}); button_down_state="
                f"{down_state if down_state is not None else 'unknown'}; "
                f"foreground={self._safe_foreground_description()}."
            )
            self._sleep(self.hold_seconds)
        finally:
            self._platform.send_button(button, False)
            self._emit(f"Mouse button up: {button} (SendInput).")
            up_state = self._button_state(button)
            self._emit(
                f"Click stage: UP accepted by SendInput (1/1 event, "
                f"dwFlags=0x{up_flag:04X}); button_down_state="
                f"{up_state if up_state is not None else 'unknown'}; "
                f"foreground={self._safe_foreground_description()}."
            )

    def _glide(self, sx: int, sy: int, x: int, y: int, steps: int) -> None:
        """Walk from (sx, sy) to (x, y) with *steps* small SendInput MOVE events."""
        for step in range(1, steps + 1):
            self._platform.move_absolute(
                round(sx + (x - sx) * step / steps),
                round(sy + (y - sy) * step / steps),
            )
            self._sleep(CLICK_GLIDE_STEP_SECONDS)

    @staticmethod
    def _probe_target(
        locate_target: Callable[[], Sequence[int] | None], x: int, y: int
    ) -> tuple[int, int, int | None, int | None]:
        """Read the target's fresh centre (and size); abort when it vanished.

        The engine probe returns ``(centre_x, centre_y, width, height)`` from
        the fresh match rectangle.  Two-value probes are kept supported for
        simple callers/tests that only know the centre.
        """
        point = locate_target()
        if point is None:
            raise TargetVanishedError(
                f"The target at ({x}, {y}) is no longer visible in the fresh "
                "capture; its stale coordinates were discarded and no mouse "
                "button was pressed."
            )
        fx, fy = int(point[0]), int(point[1])
        fw = int(point[2]) if len(point) >= 4 else None
        fh = int(point[3]) if len(point) >= 4 else None
        return fx, fy, fw, fh

    @staticmethod
    def _pointer_inside_fresh_target(
        px: int,
        py: int,
        fx: int,
        fy: int,
        fw: int | None,
        fh: int | None,
    ) -> bool:
        """True when the pointer is safely inside the freshly matched box.

        Hover animation makes the best-match rectangle jitter a few pixels
        after the glide ends.  Re-gliding for that tiny shift costs another
        225 ms and can burn the remaining lifetime of a floating button.  If
        the pointer is already inside the central half of the freshly
        verified target rectangle, the press is valid at the pointer's
        current position without another glide.
        """
        if fw is None or fh is None or fw <= 0 or fh <= 0:
            return False
        return (
            abs(px - fx) <= max(2, int(fw * 0.25))
            and abs(py - fy) <= max(2, int(fh * 0.25))
        )

    def _follow_target(
        self,
        locate_target: Callable[[], Sequence[int] | None],
        x: int,
        y: int,
        target: ClickTargetInfo | None,
    ) -> tuple[int, int, ClickTargetInfo | None]:
        """Keep aiming at a visible target that drifted during the approach.

        Each iteration takes a brand-new capture.  When it still shows the
        target at (x, y) the verified pointer is already there and the caller
        may continue.  When the target moved a little, the freshly measured
        centre becomes the new aim point and the glide is corrected.  A
        ``None`` probe result means it disappeared: the stale aim is dropped
        before any button event is sent.
        """
        for _attempt in range(CLICK_AIM_CORRECTIONS + 1):
            fx, fy, fw, fh = self._probe_target(locate_target, x, y)
            if abs(fx - x) <= 1 and abs(fy - y) <= 1:
                return x, y, target
            if self._pointer_inside_fresh_target(x, y, fx, fy, fw, fh):
                self._emit(
                    f"Target shifted slightly to ({fx}, {fy}) but the pointer "
                    f"at ({x}, {y}) is still inside its fresh match box; "
                    "clicking without another glide."
                )
                return x, y, target
            self._emit(f"Target moved to ({fx}, {fy}) while aiming; following it.")
            sx, sy = x, y  # the cursor was verified at the old aim point
            x, y = fx, fy
            target = self._ensure_clickable_target(x, y)
            self._glide(sx, sy, x, y, CLICK_GLIDE_STEPS)
            self._failsafe_check()
            self._verify_cursor(x, y, "the target-tracking glide")
        raise TargetVanishedError(
            f"The target kept moving around ({x}, {y}) during the approach; "
            "its stale coordinates were discarded and no mouse button was pressed."
        )

    def click(
        self,
        x: int,
        y: int,
        click_type: str,
        smooth: bool,
        *,
        locate_target: Callable[[], Sequence[int] | None] | None = None,
    ) -> None:
        """Click at the visible target centre.

        When *locate_target* is supplied it is called before the pointer is
        moved (and again after the glide and hover) to confirm from a brand-new
        capture that the target is still on screen.  It returns the current
        centre, or ``None`` when the target has disappeared.  Disappearance is
        never waited for: it can only cancel a click, never enable one.
        """
        if click_type not in ("left", "right", "double"):
            raise ValueError(f"Unsupported click type: {click_type!r}")
        x, y = int(x), int(y)
        self._failsafe_check()

        # 1-2. Refuse a click Windows UIPI would silently drop; then make the
        # window under the image match the foreground window.  Activating an
        # inactive window consumes one click, so this has to happen first.
        target = self._ensure_clickable_target(x, y)

        # The match coordinates came from a screenshot taken before the window
        # checks above.  Re-read the target's centre from one fresh capture
        # now: an already-vanished target must never move the pointer, and a
        # target that drifted slightly gets its latest coordinates.
        if locate_target is not None:
            fx, fy, _fw, _fh = self._probe_target(locate_target, x, y)
            if abs(fx - x) > 1 or abs(fy - y) > 1:
                self._emit(f"Target moved to ({fx}, {fy}) before the move; re-aiming.")
                x, y = fx, fy
                target = self._ensure_clickable_target(x, y)

        # Always glide: nothing here skips the movement, whatever the Smooth
        # mouse move / Relative nudge switches say. Read the current pointer
        # position, then walk to the target in 15 small SendInput MOVE events
        # (raw input, so Roblox's own pointer state follows along).
        sx, sy = self._platform.cursor_position()
        if abs(sx - x) <= 1 and abs(sy - y) <= 1:
            # The previous click left the pointer resting on the target, where
            # a plain glide would have zero distance to cover. Glide 8 px
            # aside in small steps first, then walk back in.
            offset = CLICK_APPROACH_OFFSET_PIXELS
            approach_x = x - offset if x >= offset else x + offset
            self._glide(sx, sy, approach_x, y, CLICK_APPROACH_STEPS)
            sx, sy = approach_x, y
        self._glide(sx, sy, x, y, CLICK_GLIDE_STEPS)
        self._failsafe_check()
        # 3. The image match is only a target if the pointer really got there.
        self._verify_cursor(x, y, "the glide")
        self._emit(f"Mouse moved: cursor verified at ({x}, {y}).")

        # Still visible at the freshly measured point?  If the target drifted
        # during the glide, correct the aim; if it vanished, stop right here.
        if locate_target is not None:
            x, y, target = self._follow_target(locate_target, x, y, target)

        # 1 px hover wobble via SendInput (keeps the raw-input stream alive),
        # then the short hover wait.
        wobble_x = x - 1 if x > 0 else x + 1
        self._platform.move_absolute(wobble_x, y)
        self._sleep(HOVER_WOBBLE_DELAY_SECONDS)
        self._platform.move_absolute(x, y)
        self._sleep(HOVER_DELAY_SECONDS)
        self._failsafe_check()
        self._verify_cursor(x, y, "the hover wobble")

        # Final freshness gate, immediately before the button events: the
        # movement and hover took time, so only press if a brand-new capture
        # still shows the target at the point the pointer has reached.
        if locate_target is not None:
            x, y, target = self._follow_target(locate_target, x, y, target)
            # The screenshot verification above leaves the pointer still for
            # a moment.  Put a fresh 1 px hover move immediately before the
            # press (no sleep) so Roblox sees the mouse arrive/hover just
            # before DOWN, as it does for a physical click.
            hover_x = x - 1 if x > 0 else x + 1
            self._platform.move_absolute(hover_x, y)
            self._platform.move_absolute(x, y)
            self._verify_cursor(x, y, "the pre-click hover refresh")
            self._emit(f"Click stage: hover refreshed at ({x}, {y}) immediately before button DOWN.")

        button = "right" if click_type == "right" else "left"
        presses = 2 if click_type == "double" else 1
        for index in range(presses):
            if index:
                self._sleep(DOUBLE_CLICK_INTERVAL)
            self._click_button(button, x, y)
        label = "double-click" if click_type == "double" else f"{button} click"
        target_text = target.describe() if target is not None else "the desktop"
        self._emit(
            f"Click sent: {label} at ({x}, {y}) via SendInput to {target_text}. "
            "Windows accepted the input; the target application's own handling "
            "is not verified."
        )
        if locate_target is not None:
            # Visual receipt check: SendInput accepting a button event does
            # not prove the game used it.  Look at the target one more time
            # after button-up.  This is reported honestly and never upgrades
            # a dispatch into a claimed success.
            try:
                after_point = locate_target()
            except Exception as exc:
                self._emit(
                    "Click execution result: could not check the target after "
                    f"the click ({type(exc).__name__}: {exc})."
                )
            else:
                if after_point is None:
                    self._emit(
                        "Click execution result: target is no longer visible in "
                        "the fresh post-click capture — visual reaction observed."
                    )
                else:
                    self._emit(
                        f"Click execution result: target still visible at "
                        f"({int(after_point[0])}, {int(after_point[1])}) in the "
                        "fresh post-click capture — the click produced no "
                        "visible reaction yet."
                    )


def _clicker_accepts_visibility_guard(clicker: Any) -> bool:
    """True when ``clicker.click`` accepts the ``locate_target=`` keyword.

    The built-in clicker does.  Simple injected clickers used by callers and
    tests keep their historical 4-argument contract and are called unchanged.
    """
    try:
        return "locate_target" in inspect.signature(clicker.click).parameters
    except (TypeError, ValueError):
        return False


class AutomationEngine(threading.Thread):
    """Background scanning/clicking loop.

    It never touches Tk widgets.  Progress is published with ``emit`` (the UI
    passes ``queue.Queue.put``), which keeps the GUI responsive and thread-safe.
    """

    def __init__(
        self,
        *,
        targets: Sequence[Path],
        settings: AutomationSettings,
        emit: Callable[[EngineEvent], None],
        capture_fn: Callable[[ScreenRegion], np.ndarray] = capture_region_bgr,
        clicker: Any | None = None,
    ) -> None:
        super().__init__(name="vexclick-engine", daemon=True)
        self._target_paths = [Path(path) for path in targets]
        self.settings = settings
        self._emit = emit
        self._capture_fn = capture_fn
        self._clicker = (
            clicker
            if clicker is not None
            else PyAutoGUIClicker(
                relative_nudge=settings.relative_nudge,
                hold_seconds=settings.button_hold,
                log=self._log_stage,
            )
        )
        self.stop_event = threading.Event()

    def request_stop(self) -> None:
        """Ask the loop to finish; responsive because all waits use the event."""
        self.stop_event.set()

    def _log(self, level: str, message: str) -> None:
        self._emit(EngineEvent.log_event(level, message))

    def _status(self, status: str) -> None:
        self._emit(EngineEvent.status_event(status))

    def _log_stage(self, message: str) -> None:
        self._log("info", message)

    def _make_visibility_probe(
        self,
        match: MatchResult,
        templates: Sequence[LoadedTemplate],
        scan_region: ScreenRegion,
    ) -> Callable[[], tuple[int, int, int, int] | None]:
        """Return a callable that re-localizes the target on a fresh capture.

        The clicker calls it before moving, after the glide and immediately
        before the button events.  Each call captures the target's small
        verification window again, so the answer is never a cached detection.
        The probe is a confirmation of the already detected candidate, so it
        uses the lower hover-tolerant threshold: after the pointer arrives the
        button may be highlighted/scaled and correlate below the strict
        detection threshold while still being plainly visible.
        """
        latest: dict[str, MatchResult] = {"match": match}

        def locate_target() -> tuple[int, int, int, int] | None:
            fresh = confirm_match_visible(
                latest["match"],
                templates,
                self.settings.confidence,
                scan_region,
                self._capture_fn,
                should_stop=self.stop_event.is_set,
                verification_confidence=hover_confirmation_confidence(
                    self.settings.confidence
                ),
            )
            if fresh is None:
                return None
            latest["match"] = fresh
            return fresh.center_x, fresh.center_y, fresh.width, fresh.height

        return locate_target

    def _relocalize_visible(
        self,
        templates: Sequence[LoadedTemplate],
        scan_region: ScreenRegion,
    ) -> MatchResult | None:
        """One immediate full-frame re-lookup after a local confirmation miss.

        The target may have drifted further than the verification margin while
        the scan was running.  In that case the old local window is empty but
        the target is still on screen at a new place.  Take a fresh full-frame
        capture (never the old frame), locate it again, and confirm the new
        position with one more immediate local capture.  Returns ``None``
        only when the fresh pixels really do not show the target.
        """
        try:
            frame = self._capture_fn(scan_region)
        except Exception as exc:
            self._log(
                "warn",
                f"Could not re-locate the target after a confirmation miss: {exc}.",
            )
            return None
        if (
            not isinstance(frame, np.ndarray)
            or frame.ndim != 3
            or frame.shape[2] < 3
        ):
            return None
        located = find_best_match(
            frame,
            templates,
            self.settings.confidence,
            scan_region,
            should_stop=self.stop_event.is_set,
        )
        if located is None or self.stop_event.is_set():
            return None
        try:
            return confirm_match_visible(
                located,
                templates,
                self.settings.confidence,
                scan_region,
                self._capture_fn,
                should_stop=self.stop_event.is_set,
            )
        except Exception as exc:
            self._log("warn", f"Could not confirm the re-located target: {exc}.")
            return None

    def run(self) -> None:
        reason = "stopped"
        final_status = "Idle"
        self._status("Scanning...")

        try:
            desktop = get_virtual_screen()
            self.settings.validate(desktop)
            scan_region = self.settings.search_region or desktop
            click_verb = CLICK_VERBS.get(self.settings.click_type, "clicked")
            self._log(
                "info",
                f"Engine started — {len(self._target_paths)} target(s), "
                f"threshold {self.settings.confidence:.0%}, {click_verb}, "
                f"scan {self.settings.scan_interval:.2f}s, "
                f"post-click {self.settings.click_cooldown:.2f}s.",
            )

            templates: list[LoadedTemplate] = []
            for path in self._target_paths:
                if self.stop_event.is_set():
                    return
                try:
                    templates.append(load_template(path))
                except TemplateLoadError as exc:
                    self._log("warn", f"Skipped {path.name}: {exc}.")

            if self.stop_event.is_set():
                return
            if not templates:
                reason = "error"
                final_status = "Error — see log"
                self._log(
                    "error",
                    "No usable target images. Add a sharper image or capture a new snippet.",
                )
                return

            self._log("info", f"Search area: {scan_region.describe()}.")
            own_integrity = get_current_integrity_level()
            self._log(
                "info",
                f"Input: Win32 SendInput MOVE|ABSOLUTE glide + buttons (raw-input "
                f"compatible). VexClick process integrity: "
                f"{integrity_level_name(own_integrity)}.",
            )
            if own_integrity is not None and own_integrity < INTEGRITY_MEDIUM_RID:
                self._log(
                    "warn",
                    "VexClick is running at Low integrity. Windows UIPI blocks "
                    "injected mouse buttons into normal-integrity apps such as "
                    "Roblox (the cursor can still move). Run VexClick as "
                    "administrator or give its folder a normal integrity label: "
                    f'icacls "{_clicker_folder()}" /setintegritylevel Medium /T',
                )
            self._log(
                "info",
                "Click input: 15-step SendInput glide → cursor check → target window "
                "foreground → SendInput button down → "
                f"{self.settings.button_hold * 1000:.0f} ms hold → button up. "
                "The target is re-checked on a fresh capture before the move and "
                "again immediately before the button; a vanished target is skipped.",
            )

            capture_failures = 0
            first_frame = True
            clicker_accepts_guard = _clicker_accepts_visibility_guard(self._clicker)
            next_click_at = 0.0
            while not self.stop_event.is_set():
                try:
                    frame = self._capture_fn(scan_region)
                except Exception as exc:
                    capture_failures += 1
                    self._log("error", f"Screen capture failed: {exc}.")
                    if capture_failures >= MAX_CONSECUTIVE_CAPTURE_ERRORS:
                        reason = "error"
                        final_status = "Error — see log"
                        self._log(
                            "error",
                            "Stopped after repeated screen capture failures.",
                        )
                        break
                    if self.stop_event.wait(0.5):
                        break
                    continue
                capture_failures = 0

                if (
                    not isinstance(frame, np.ndarray)
                    or frame.ndim != 3
                    or frame.shape[2] < 3
                ):
                    reason = "error"
                    final_status = "Error — see log"
                    self._log("error", "Screen capture returned an unexpected image format.")
                    break

                frame_h, frame_w = frame.shape[:2]
                if first_frame:
                    first_frame = False
                    usable: list[LoadedTemplate] = []
                    for template in templates:
                        if template.width <= frame_w and template.height <= frame_h:
                            usable.append(template)
                        else:
                            self._log(
                                "warn",
                                f"Skipped {template.name}: it is larger than the search "
                                f"area ({frame_w} × {frame_h} px).",
                            )
                    templates = usable
                    if not templates:
                        reason = "error"
                        final_status = "Error — see log"
                        self._log(
                            "error",
                            "No target fits inside the selected search area. "
                            "Choose a larger region or another image.",
                        )
                        break

                match = find_best_match(
                    frame,
                    templates,
                    self.settings.confidence,
                    scan_region,
                    should_stop=self.stop_event.is_set,
                )
                if self.stop_event.is_set():
                    break

                if match is not None:
                    # The post-click delay is only a minimum gap between clicks:
                    # it never pauses watching the screen.  A match seen while
                    # still cooling down is NOT held until the cooldown ends:
                    # that wait used to age it until its fresh re-check failed.
                    # Skip it and keep scanning at the normal cadence; a match
                    # found after the cooldown is confirmed straight away.
                    now = time.monotonic()
                    if now < next_click_at:
                        pause = min(
                            next_click_at - now,
                            max(0.0, self.settings.scan_interval),
                        )
                        if pause > 0 and self.stop_event.wait(pause):
                            break
                        continue

                    # The match came from the frame captured above.  Re-check
                    # it right now with a fresh capture of the matched area
                    # before anything moves: never steer the pointer with
                    # stale coordinates, and never wait for the target to
                    # disappear first.
                    try:
                        confirmed = confirm_match_visible(
                            match,
                            templates,
                            self.settings.confidence,
                            scan_region,
                            self._capture_fn,
                            should_stop=self.stop_event.is_set,
                        )
                    except Exception as exc:
                        self._log(
                            "warn",
                            f"Could not re-check the target before moving: {exc}. "
                            "Stale coordinates discarded; rescanning.",
                        )
                        continue
                    if self.stop_event.is_set():
                        break
                    if confirmed is None:
                        # It may only have moved beyond the local verification
                        # window.  Re-look at the whole fresh screen and use
                        # the new centre if the target is still there.
                        relocated = self._relocalize_visible(templates, scan_region)
                        if relocated is None:
                            self._log(
                                "info",
                                f"Target at ({match.center_x}, {match.center_y}) is no "
                                "longer visible in the fresh capture — stale coordinates "
                                "discarded; rescanning now.",
                            )
                            continue
                        if self.stop_event.is_set():
                            break
                        self._log(
                            "info",
                            f"Target moved out of its local window — "
                            f"re-located at ({relocated.center_x}, {relocated.center_y}) "
                            "in the fresh capture; using the latest coordinates.",
                        )
                        confirmed = relocated
                    match = confirmed
                    x, y = match.center_x, match.center_y
                    self._log(
                        "found",
                        f"Target detected: {match.name} at ({x}, {y}) — "
                        f"{match.confidence * 100:.1f}% match; verified still visible; "
                        f"sending {self.settings.click_type} click now.",
                    )
                    try:
                        if clicker_accepts_guard:
                            self._clicker.click(
                                x,
                                y,
                                self.settings.click_type,
                                self.settings.smooth_move,
                                locate_target=self._make_visibility_probe(
                                    match, templates, scan_region
                                ),
                            )
                        else:
                            self._clicker.click(
                                x,
                                y,
                                self.settings.click_type,
                                self.settings.smooth_move,
                            )
                    except TargetVanishedError as exc:
                        self._log("info", f"{exc} Rescanning now.")
                        continue
                    except pyautogui.FailSafeException:
                        raise
                    except Exception as exc:
                        self._log(
                            "error",
                            f"Click failed at ({x}, {y}): {type(exc).__name__}: {exc}.",
                        )
                        reason = "error"
                        final_status = "Error — see log"
                        break

                    self._status("Target Found — Click Sent")
                    next_click_at = time.monotonic() + max(
                        0.0, self.settings.click_cooldown
                    )
                    if self.stop_event.is_set():
                        break
                    self._status("Scanning...")
                else:
                    if self.stop_event.wait(max(0.0, self.settings.scan_interval)):
                        break

        except pyautogui.FailSafeException:
            reason = "failsafe"
            final_status = "Emergency stop"
            self._log(
                "warn",
                "PyAutoGUI failsafe triggered: the pointer reached the top-left corner. "
                "Automation stopped.",
            )
        except SettingsError as exc:
            reason = "error"
            final_status = "Error — see log"
            self._log("error", f"Invalid automation settings: {exc}")
        except Exception as exc:
            reason = "error"
            final_status = "Error — see log"
            self._log("error", f"Automation stopped by an unexpected error: {exc}")
        finally:
            if reason == "stopped":
                self._log("info", "Engine stopped.")
            elif reason == "failsafe":
                self._log("warn", "Emergency stop complete — review the log before restarting.")
            self._status(final_status)
            self._emit(EngineEvent.finished_event(reason))


# ---------------------------------------------------------------------------
# Screen selection overlay (share by "Capture snippet" and "Pick region")
# ---------------------------------------------------------------------------
class SelectionOverlay:
    """Full-virtual-desktop dimmed overlay for drag-selecting a rectangle.

    A screenshot is captured *before* the overlay is shown.  The chosen part is
    brightened back inside the selection, so pixels from the overlay chrome are
    never part of a captured target.
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        screenshot: Image.Image,
        desktop: ScreenRegion,
        mode: Literal["snip", "region"],
        on_complete: Callable[[Image.Image, int, int, int, int], None],
        on_cancel: Callable[[], None],
    ) -> None:
        self.screenshot = screenshot
        self.desktop = desktop
        self.mode = mode
        self.on_complete = on_complete
        self.on_cancel = on_cancel
        self._closed = False
        self._dragging = False
        self._start: tuple[int, int] | None = None
        self._current = (0, 0)
        self._motion_job: str | None = None
        self._crop_photo: ImageTk.PhotoImage | None = None
        self._hud_sub_id: int | None = None
        self._hud_sub_default = (
            "Release to apply  ·  ESC or right-click to cancel"
            if mode == "region"
            else "Release to capture  ·  ESC or right-click to cancel"
        )

        self.window = tk.Toplevel(master)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.configure(bg="#000000")
        self.window.geometry(
            f"{desktop.width}x{desktop.height}+{desktop.left}+{desktop.top}"
        )
        self.window.attributes("-topmost", True)

        self.canvas = tk.Canvas(
            self.window,
            width=desktop.width,
            height=desktop.height,
            highlightthickness=0,
            bd=0,
            bg="#050912",
            cursor="crosshair",
        )
        self.canvas.pack(fill="both", expand=True)

        dimmed = ImageEnhance.Brightness(screenshot).enhance(0.44)
        self._base_photo = ImageTk.PhotoImage(dimmed)
        self.canvas.create_image(0, 0, anchor="nw", image=self._base_photo, tags=("base",))
        self._draw_hud()

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_cancel_event)
        self.canvas.bind("<Escape>", self._on_cancel_event)
        self.window.bind("<Escape>", self._on_cancel_event)
        self.window.bind("<Button-3>", self._on_cancel_event)
        self.window.protocol("WM_DELETE_WINDOW", self.cancel)

        self.window.deiconify()
        self.window.lift()
        self._activate()
        self.window.after(35, self._activate)

    # -- public API ---------------------------------------------------------
    def cancel(self, _event: tk.Event[Any] | None = None) -> str:
        if self._closed:
            return "break"
        self._teardown()
        self.on_cancel()
        return "break"

    def dispose(self) -> None:
        """Close without invoking callbacks (used while the app shuts down)."""
        if self._closed:
            return
        self._teardown()

    # -- window helpers -----------------------------------------------------
    def _activate(self) -> None:
        if self._closed:
            return
        try:
            self.window.lift()
            self.window.focus_force()
            self.window.grab_set()
        except tk.TclError:
            pass

    def _teardown(self) -> None:
        self._closed = True
        self._cancel_motion_job()
        try:
            self.window.grab_release()
        except tk.TclError:
            pass
        try:
            self.window.destroy()
        except tk.TclError:
            pass

    def _on_cancel_event(self, event: tk.Event[Any]) -> str:
        return self.cancel(event)

    def _draw_hud(self) -> None:
        width = self.desktop.width
        primary = get_primary_screen()
        center_x = int(primary.left + primary.width / 2 - self.desktop.left)
        hud_width = min(640, max(300, width - 40))
        center_x = max(hud_width // 2 + 4, min(width - hud_width // 2 - 4, center_x))
        top = max(14, int(primary.top - self.desktop.top + 24))
        left = center_x - hud_width // 2
        right = left + hud_width
        bottom = top + 68

        self.canvas.create_rectangle(
            left + 4, top + 5, right + 4, bottom + 5,
            fill="#000000", outline="", tags=("hud",),
        )
        self.canvas.create_rectangle(
            left, top, right, bottom,
            fill="#0B1522", outline=COLORS["teal_border"], width=1, tags=("hud",),
        )
        self.canvas.create_rectangle(
            left, top, left + 5, bottom,
            fill=COLORS["accent"], outline="", tags=("hud",),
        )
        title = (
            "Drag to capture a new target"
            if self.mode == "snip"
            else "Drag to choose the search area"
        )
        self.canvas.create_text(
            left + 24, top + 23, anchor="w", text=title,
            fill="#F1F5F9", font=(FONT_FAMILY, 13, "bold"), tags=("hud",),
        )
        self._hud_sub_id = self.canvas.create_text(
            left + 24, top + 46, anchor="w", text=self._hud_sub_default,
            fill="#93A8BF", font=(FONT_FAMILY, 10), tags=("hud",),
        )

    def _clamp(self, x: int, y: int) -> tuple[int, int]:
        return (
            max(0, min(self.desktop.width, int(x))),
            max(0, min(self.desktop.height, int(y))),
        )

    def _cancel_motion_job(self) -> None:
        if self._motion_job is not None:
            try:
                self.canvas.after_cancel(self._motion_job)
            except (tk.TclError, ValueError):
                pass
            self._motion_job = None

    def _clear_selection_items(self) -> None:
        self.canvas.delete("selection")
        self._crop_photo = None

    def _reset_hud_hint(self) -> None:
        if self._hud_sub_id is not None:
            self.canvas.itemconfigure(
                self._hud_sub_id, text=self._hud_sub_default, fill="#93A8BF"
            )

    # -- mouse handlers -----------------------------------------------------
    def _on_press(self, event: tk.Event[Any]) -> None:
        if self._closed:
            return
        self._cancel_motion_job()
        self._clear_selection_items()
        self._reset_hud_hint()
        x, y = self._clamp(event.x, event.y)
        self._start = (x, y)
        self._current = (x, y)
        self._dragging = True

    def _on_drag(self, event: tk.Event[Any]) -> None:
        if self._closed or not self._dragging:
            return
        self._current = self._clamp(event.x, event.y)
        if self._motion_job is None:
            self._motion_job = self.canvas.after(16, self._render_drag)

    def _on_release(self, event: tk.Event[Any]) -> None:
        if self._closed or not self._dragging or self._start is None:
            return
        self._current = self._clamp(event.x, event.y)
        self._dragging = False
        self._cancel_motion_job()

        x0, y0 = self._start
        x1, y1 = self._current
        left, right = sorted((x0, x1))
        top, bottom = sorted((y0, y1))
        width, height = right - left, bottom - top

        if width < MIN_SELECTION_SIZE or height < MIN_SELECTION_SIZE:
            self._clear_selection_items()
            self._start = None
            if self._hud_sub_id is not None:
                self.canvas.itemconfigure(
                    self._hud_sub_id,
                    text="Selection too small — drag a larger area, or press ESC to cancel.",
                    fill=COLORS["amber"],
                )
            return

        crop = self.screenshot.crop((left, top, right, bottom)).copy()
        screen_x = self.desktop.left + left
        screen_y = self.desktop.top + top
        self._teardown()
        self.on_complete(crop, screen_x, screen_y, width, height)

    def _render_drag(self) -> None:
        self._motion_job = None
        if self._closed or not self._dragging or self._start is None:
            return
        x0, y0 = self._start
        x1, y1 = self._current
        left, right = sorted((x0, x1))
        top, bottom = sorted((y0, y1))
        width, height = right - left, bottom - top
        self._clear_selection_items()
        if width < 1 or height < 1:
            return

        crop = self.screenshot.crop((left, top, right, bottom))
        self._crop_photo = ImageTk.PhotoImage(crop)
        self.canvas.create_image(
            left, top, anchor="nw", image=self._crop_photo, tags=("selection",)
        )
        self.canvas.create_rectangle(
            left, top, right, bottom,
            outline=COLORS["accent"], width=3, tags=("selection",),
        )
        # Small corner ticks to make the boundary easy to read.
        tick = 12
        for cx, cy, dx, dy in (
            (left, top, 1, 1),
            (right, top, -1, 1),
            (left, bottom, 1, -1),
            (right, bottom, -1, -1),
        ):
            self.canvas.create_line(
                cx, cy, cx + dx * tick, cy, fill="#F0FDFA", width=4, tags=("selection",)
            )
            self.canvas.create_line(
                cx, cy, cx, cy + dy * tick, fill="#F0FDFA", width=4, tags=("selection",)
            )

        label = f"{width} × {height} px"
        label_w = max(96, len(label) * 7 + 20)
        label_h = 24
        lx = min(max(left, 6), max(6, self.desktop.width - label_w - 6))
        if top >= label_h + 12:
            ly = top - label_h - 7
        else:
            ly = min(
                max(6, self.desktop.height - label_h - 6),
                bottom + 7,
            )
        self.canvas.create_rectangle(
            lx, ly, lx + label_w, ly + label_h,
            fill="#0B1522", outline=COLORS["teal_border"], tags=("selection",),
        )
        self.canvas.create_text(
            lx + label_w // 2, ly + label_h // 2, text=label,
            fill="#E6FFFA", font=(FONT_FAMILY, 10, "bold"), tags=("selection",),
        )
        self.canvas.tag_raise("hud")


# ---------------------------------------------------------------------------
# App icon
# ---------------------------------------------------------------------------
def build_app_icon(size: int = 256) -> Image.Image:
    """Draw the reticle + pointer app icon at high resolution."""
    scale = 4
    s = size * scale
    image = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    pad = int(s * 0.02)
    draw.rounded_rectangle(
        (pad, pad, s - pad, s - pad),
        radius=int(s * 0.23),
        fill="#0E2229",
        outline=COLORS["accent"],
        width=max(2, int(s * 0.032)),
    )

    cx, cy = int(s * 0.43), int(s * 0.43)
    outer = int(s * 0.235)
    inner = int(s * 0.075)
    stroke = max(2, int(s * 0.052))
    tick = max(2, int(s * 0.03))
    tick_len = int(s * 0.085)
    tick_gap = int(s * 0.035)
    for x0, y0, x1, y1 in (
        (cx, cy - outer - tick_gap - tick_len, cx, cy - outer - tick_gap),
        (cx, cy + outer + tick_gap, cx, cy + outer + tick_gap + tick_len),
        (cx - outer - tick_gap - tick_len, cy, cx - outer - tick_gap, cy),
        (cx + outer + tick_gap, cy, cx + outer + tick_gap + tick_len, cy),
    ):
        draw.line((x0, y0, x1, y1), fill="#5EEAD4", width=tick)

    draw.ellipse(
        (cx - outer, cy - outer, cx + outer, cy + outer),
        outline="#5EEAD4",
        width=stroke,
    )
    draw.ellipse(
        (cx - inner, cy - inner, cx + inner, cy + inner),
        fill=COLORS["accent"],
    )

    arrow = [
        (int(s * 0.575), int(s * 0.525)),
        (int(s * 0.865), int(s * 0.665)),
        (int(s * 0.745), int(s * 0.715)),
        (int(s * 0.695), int(s * 0.865)),
    ]
    draw.polygon(arrow, fill="#F8FAFC")
    draw.line(arrow + [arrow[0]], fill="#07121A", width=max(2, int(s * 0.024)), joint="curve")

    return image.resize((size, size), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# Tk application
# ---------------------------------------------------------------------------
class VexClickApp(ctk.CTk):
    """The dark-mode VexClick desktop window."""

    def __init__(self) -> None:
        ctk.set_appearance_mode("dark")
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.configure(fg_color=COLORS["bg"])
        self._set_initial_geometry()

        self._targets: list[TargetImage] = []
        self._events: queue.Queue[EngineEvent | tuple[str, str]] = queue.Queue()
        self._phase = "idle"  # idle | running | stopping
        self._worker: AutomationEngine | None = None
        self._overlay: SelectionOverlay | None = None
        self._pending_overlay_mode: Literal["snip", "region"] = "snip"
        self._overlay_mode: Literal["snip", "region"] = "snip"
        self._ignore_idle_emergency_until = 0.0
        self._closing = False
        self._current_status = "Idle"
        self._status_reset_token = 0
        self._last_hotkey_action: str | None = None
        self._last_hotkey_at = 0.0
        self._settings_scrollbar_job: str | None = None
        self._hotkey_handles: list[Any] = []
        self._thumbnails: dict[str, ctk.CTkImage] = {}
        self._target_action_buttons: list[ctk.CTkButton] = []
        self._last_browse_dir: Path | None = None

        self._build_ui()
        self._refresh_target_list()
        self._apply_control_states()
        self._apply_window_icon()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        # The keyboard library provides the global hotkeys.  The same three
        # shortcuts also work as ordinary Tk bindings while this window has
        # focus, which keeps the controls usable if the OS blocks keyboard
        # hooks (and avoids depending on a hook for the on-screen workflow).
        self.bind("<F6>", lambda _event: self._queue_hotkey("start"))
        self.bind("<F7>", lambda _event: self._queue_hotkey("stop"))
        self.bind("<Escape>", lambda _event: self._queue_hotkey("emergency"))

        self._append_log(
            "Ready. Add a target image or capture a snippet to begin.", "system"
        )
        self._register_hotkeys()
        self.after(40, self._poll_events)
        self.after(150, self._apply_dark_titlebar)

    # -- window setup -------------------------------------------------------
    def _set_initial_geometry(self) -> None:
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = min(1280, max(980, screen_w - 80))
        height = min(900, max(760, screen_h - 110))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - 12)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(1180, width), min(860, height))

    def _apply_window_icon(self) -> None:
        icon_path = ASSETS_DIR / "app.ico"
        if icon_path.exists():
            try:
                self.iconbitmap(str(icon_path))
            except tk.TclError:
                pass

    def _apply_dark_titlebar(self) -> None:
        if sys.platform != "win32" or self._closing:
            return
        try:
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id()) or self.winfo_id()
            enabled = ctypes.c_int(1)
            for attribute in (20, 19):  # Win10/11 immersive dark title bar
                result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(enabled), ctypes.sizeof(enabled)
                )
                if result == 0:
                    break
        except Exception:
            pass

    def _font(self, size: int, weight: str = "normal", family: str | None = None) -> ctk.CTkFont:
        return ctk.CTkFont(family=family or FONT_FAMILY, size=size, weight=weight)

    # -- UI construction ----------------------------------------------------
    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()

        self._body = ctk.CTkFrame(self, fg_color="transparent")
        self._body.grid(row=1, column=0, sticky="nsew", padx=24)
        self._body.grid_rowconfigure(0, weight=1)
        self._body.grid_columnconfigure(0, weight=5, uniform="main")
        self._body.grid_columnconfigure(1, weight=7, uniform="main")

        left = ctk.CTkFrame(self._body, fg_color="transparent")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.grid_columnconfigure(0, weight=1)
        left.grid_rowconfigure(0, weight=1)
        left.grid_rowconfigure(1, weight=0)
        self._build_target_card(left)
        self._build_log_card(left)

        right = ctk.CTkFrame(self._body, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=1)
        self._build_settings_card(right)

        self._build_footer()

    def _build_header(self) -> None:
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(16, 10))
        header.grid_columnconfigure(1, weight=1)

        logo = build_app_icon(58)
        self._logo_image = ctk.CTkImage(light_image=logo, dark_image=logo, size=(54, 54))
        logo_label = ctk.CTkLabel(header, image=self._logo_image, text="", width=58, height=58)
        logo_label.grid(row=0, column=0, rowspan=2, sticky="w", padx=(0, 14))

        title = ctk.CTkLabel(
            header, text="VexClick", anchor="w",
            font=self._font(25, "bold"), text_color=COLORS["text"], height=34,
        )
        title.grid(row=0, column=1, sticky="sw")
        subtitle = ctk.CTkLabel(
            header, text="Find it on screen. Click it automatically.", anchor="w",
            font=self._font(12), text_color=COLORS["muted"], height=20,
        )
        subtitle.grid(row=1, column=1, sticky="nw", pady=(1, 0))

        right = ctk.CTkFrame(header, fg_color="transparent")
        right.grid(row=0, column=2, rowspan=2, sticky="e")

        for _key, _action, label in HOTKEYS:
            key = label.split()[0]
            chip = ctk.CTkFrame(
                right, fg_color="#0D1724", border_width=1, border_color=COLORS["border"],
                corner_radius=9, height=32,
            )
            chip.pack(side="left", padx=(0, 7))
            key_color = COLORS["red"] if key == "ESC" else COLORS["accent"]
            key_label = ctk.CTkLabel(
                chip, text=key, font=self._font(10, "bold"), text_color=key_color,
                height=20,
            )
            key_label.pack(side="left", padx=(9, 4))
            action_label = ctk.CTkLabel(
                chip, text={"F6": "Start", "F7": "Stop", "ESC": "Stop now"}[key],
                font=self._font(10), text_color="#C6D4E3", height=20,
            )
            action_label.pack(side="left", padx=(0, 9))

        self.status_pill = ctk.CTkFrame(
            right, fg_color="#0E1825", border_width=1, border_color=COLORS["border"],
            corner_radius=16, height=34,
        )
        self.status_pill.pack(side="left", padx=(5, 0))
        self.status_dot = ctk.CTkLabel(
            self.status_pill, text="●", text_color=COLORS["dim"],
            font=self._font(16), width=18, height=28,
        )
        self.status_dot.pack(side="left", padx=(10, 3), pady=2)
        self.status_label = ctk.CTkLabel(
            self.status_pill, text="Idle", font=self._font(12, "bold"),
            text_color=COLORS["text"], height=28,
        )
        self.status_label.pack(side="left", padx=(0, 13), pady=2)

    def _build_target_card(self, parent: ctk.CTkFrame) -> None:
        card = ctk.CTkFrame(
            parent, fg_color=COLORS["card"], border_color=COLORS["border"],
            border_width=1, corner_radius=16,
        )
        card.grid(row=0, column=0, sticky="nsew", pady=(0, 14))
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(2, weight=1)

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 8))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            head, text="TARGET LIBRARY", anchor="w", font=self._font(10, "bold"),
            text_color=COLORS["accent"], height=16,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            head, text="Target images", anchor="w", font=self._font(19, "bold"),
            text_color=COLORS["text"], height=28,
        ).grid(row=1, column=0, sticky="w")
        ctk.CTkLabel(
            head, text="The clicker watches for any image in this list.", anchor="w",
            font=self._font(11), text_color=COLORS["muted"], height=18,
        ).grid(row=2, column=0, sticky="w")
        self.target_count_label = ctk.CTkLabel(
            head, text="0 added", font=self._font(11, "bold"),
            text_color=COLORS["accent_soft"], fg_color="#123038",
            corner_radius=10, height=26, width=72,
        )
        self.target_count_label.grid(row=0, column=1, rowspan=2, sticky="ne", padx=(10, 0))

        actions = ctk.CTkFrame(card, fg_color="transparent")
        actions.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 8))
        actions.grid_columnconfigure(0, weight=1, uniform="target_actions")
        actions.grid_columnconfigure(1, weight=1, uniform="target_actions")

        self.add_button = ctk.CTkButton(
            actions, text="Add images", height=36, corner_radius=9,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            text_color=COLORS["accent_text"], font=self._font(12, "bold"),
            command=self._choose_target_images,
        )
        self.add_button.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self.snip_button = ctk.CTkButton(
            actions, text="Capture snippet", height=36, corner_radius=9,
            fg_color=COLORS["secondary"], hover_color=COLORS["secondary_hover"],
            text_color=COLORS["secondary_text"], border_width=1,
            border_color=COLORS["border"], font=self._font(12, "bold"),
            command=self._capture_snippet,
        )
        self.snip_button.grid(row=0, column=1, sticky="ew", padx=(5, 0))

        self.target_scroll = ctk.CTkScrollableFrame(
            card, fg_color="transparent", corner_radius=0,
            scrollbar_fg_color="transparent",
            scrollbar_button_color="#2A3B51",
            scrollbar_button_hover_color="#3B526E",
        )
        self.target_scroll.grid(row=2, column=0, sticky="nsew", padx=(10, 6))
        self.target_scroll.grid_columnconfigure(0, weight=1)
        self.target_scroll.grid_rowconfigure(0, weight=1)

        foot = ctk.CTkFrame(card, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=18, pady=(6, 11))
        foot.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            foot, text="PNG / JPG  ·  PNG crops with crisp detail work best.",
            anchor="w", font=self._font(10), text_color=COLORS["dim"],
        ).grid(row=0, column=0, sticky="w")
        self.clear_targets_button = ctk.CTkButton(
            foot, text="Clear all", width=72, height=28, corner_radius=8,
            fg_color="transparent", hover_color=COLORS["red_deep"],
            text_color=COLORS["red_soft"], font=self._font(11, "bold"),
            command=self._clear_targets,
        )
        self.clear_targets_button.grid(row=0, column=1, sticky="e")

    def _build_log_card(self, parent: ctk.CTkFrame) -> None:
        card = ctk.CTkFrame(
            parent, fg_color=COLORS["card"], border_color=COLORS["border"],
            border_width=1, corner_radius=16, height=206,
        )
        card.grid(row=1, column=0, sticky="ew")
        card.grid_propagate(False)
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(11, 6))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            head, text="Activity log", anchor="w", font=self._font(13, "bold"),
            text_color=COLORS["text"], height=24,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            head, text="Clear log", width=70, height=26, corner_radius=7,
            fg_color="transparent", hover_color=COLORS["secondary"],
            text_color=COLORS["muted"], font=self._font(10, "bold"),
            command=self._clear_log,
        ).grid(row=0, column=1, sticky="e")

        self.log_box = ctk.CTkTextbox(
            card, height=132, corner_radius=10, border_width=1,
            border_color=COLORS["border_soft"], fg_color=COLORS["log_bg"],
            text_color=COLORS["log_info"], font=ctk.CTkFont(family=MONO_FAMILY, size=10),
            wrap="word", activate_scrollbars=True,
            scrollbar_button_color="#26384F",
            scrollbar_button_hover_color="#3D5673",
        )
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 12))
        self.log_box.tag_config("timestamp", foreground=COLORS["log_timestamp"])
        for tag, color in (
            ("info", COLORS["log_info"]),
            ("found", COLORS["log_found"]),
            ("warn", COLORS["log_warn"]),
            ("error", COLORS["log_error"]),
            ("system", COLORS["log_system"]),
        ):
            self.log_box.tag_config(tag, foreground=color)
        self.log_box.configure(state="disabled")

    def _build_settings_card(self, parent: ctk.CTkFrame) -> None:
        card = ctk.CTkFrame(
            parent, fg_color=COLORS["card"], border_color=COLORS["border"],
            border_width=1, corner_radius=16,
        )
        card.grid(row=0, column=0, sticky="nsew")
        self.settings_card = card
        # Keeping the settings inside a scrollable sheet makes the dashboard
        # usable on shorter laptop displays without shrinking any controls.
        # The scrollbar auto-hides when everything fits (the normal case).
        content = ctk.CTkScrollableFrame(
            card, fg_color="transparent", corner_radius=0,
            scrollbar_fg_color="transparent",
            scrollbar_button_color="#2A3B51",
            scrollbar_button_hover_color="#3B526E",
        )
        content.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(0, weight=1)
        self._settings_scroll = content
        content._parent_canvas.bind(
            "<Configure>", self._schedule_settings_scrollbar_refresh, add="+"
        )
        content.bind(
            "<Configure>", self._schedule_settings_scrollbar_refresh, add="+"
        )
        self.after(30, self._refresh_settings_scrollbar)

        ctk.CTkLabel(
            content, text="AUTOMATION", anchor="w", font=self._font(10, "bold"),
            text_color=COLORS["accent"], height=16,
        ).pack(fill="x", padx=22, pady=(16, 0))
        ctk.CTkLabel(
            content, text="Detection & clicking", anchor="w", font=self._font(19, "bold"),
            text_color=COLORS["text"], height=28,
        ).pack(fill="x", padx=22)
        ctk.CTkLabel(
            content, text="Tune how the clicker finds and reacts to your targets.",
            anchor="w", font=self._font(11), text_color=COLORS["muted"], height=18,
        ).pack(fill="x", padx=22)

        # ---- Confidence --------------------------------------------------
        conf = ctk.CTkFrame(content, fg_color="transparent")
        conf.pack(fill="x", padx=22, pady=(10, 0))
        conf.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            conf, text="Match confidence", anchor="w", font=self._font(13, "bold"),
            text_color=COLORS["text"], height=24,
        ).grid(row=0, column=0, sticky="w")
        self.confidence_value_label = ctk.CTkLabel(
            conf, text=f"{DEFAULT_CONFIDENCE:.2f}", font=self._font(12, "bold"),
            text_color=COLORS["accent_soft"], fg_color=COLORS["teal_dark"],
            corner_radius=8, height=24, width=56,
        )
        self.confidence_value_label.grid(row=0, column=1, sticky="e")
        self.confidence_slider = ctk.CTkSlider(
            conf, from_=MIN_CONFIDENCE, to=MAX_CONFIDENCE, number_of_steps=50,
            height=16, fg_color="#1B2C40", progress_color=COLORS["accent"],
            button_color="#CCFBF1", button_hover_color="#FFFFFF",
            command=self._on_confidence_changed,
        )
        self.confidence_slider.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.confidence_slider.set(DEFAULT_CONFIDENCE)
        conf_hint = ctk.CTkFrame(conf, fg_color="transparent")
        conf_hint.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(2, 0))
        conf_hint.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            conf_hint, text="0.50", anchor="w", font=self._font(9),
            text_color=COLORS["dim"], height=16,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            conf_hint, text="Higher is stricter  ·  default 0.80", anchor="center",
            font=self._font(10), text_color=COLORS["muted"], height=16,
        ).grid(row=0, column=1, sticky="ew")
        ctk.CTkLabel(
            conf_hint, text="1.00", anchor="e", font=self._font(9),
            text_color=COLORS["dim"], height=16,
        ).grid(row=0, column=2, sticky="e")

        self._section_divider(content)

        # ---- Click type --------------------------------------------------
        click = ctk.CTkFrame(content, fg_color="transparent")
        click.pack(fill="x", padx=22)
        click.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            click, text="Click action", anchor="w", font=self._font(13, "bold"),
            text_color=COLORS["text"], height=22,
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))
        self.click_type_var = tk.StringVar(value="Left Click")
        self.click_type_seg = ctk.CTkSegmentedButton(
            click, values=list(CLICK_TYPES.keys()), variable=self.click_type_var,
            height=34, corner_radius=9, font=self._font(12, "bold"),
            fg_color="#09131F", selected_color="#17504C", selected_hover_color="#1D625B",
            unselected_color="#0B1624", unselected_hover_color="#16273A",
            text_color="#E6F2F5", text_color_disabled="#53687F",
        )
        self.click_type_seg.grid(row=1, column=0, sticky="ew")
        self.click_type_seg.set("Left Click")

        self._section_divider(content)

        # ---- Timing ------------------------------------------------------
        timing = ctk.CTkFrame(content, fg_color="transparent")
        timing.pack(fill="x", padx=22)
        timing.grid_columnconfigure(0, weight=1, uniform="timing")
        timing.grid_columnconfigure(1, weight=1, uniform="timing")
        timing.grid_columnconfigure(2, weight=1, uniform="timing")
        self.scan_interval_var = tk.StringVar(value=f"{DEFAULT_SCAN_INTERVAL:.2f}")
        self.click_cooldown_var = tk.StringVar(value=f"{DEFAULT_CLICK_COOLDOWN:.2f}")
        self.button_hold_var = tk.StringVar(value=f"{BUTTON_HOLD_SECONDS:.2f}")

        self.scan_entry = self._build_timing_field(
            timing, 0, "Scan interval", self.scan_interval_var,
            "Pause between scans", padx=(0, 8),
        )
        self.click_cooldown_entry = self._build_timing_field(
            timing, 1, "Post-click delay", self.click_cooldown_var,
            "Cooldown after each click", padx=(8, 0),
        )
        self.button_hold_entry = self._build_timing_field(
            timing, 2, "Button hold", self.button_hold_var,
            "Mouse down → up time", padx=(8, 0),
        )
        self.timing_error_label = ctk.CTkLabel(
            content, text="", anchor="w", font=self._font(10), text_color=COLORS["red"],
            height=16,
        )
        self.timing_error_label.pack(fill="x", padx=22, pady=(2, 0))

        # ---- Smooth movement --------------------------------------------
        cursor = ctk.CTkFrame(content, fg_color="transparent")
        cursor.pack(fill="x", padx=22, pady=(0, 0))
        cursor.grid_columnconfigure(0, weight=1)
        cursor_text = ctk.CTkFrame(cursor, fg_color="transparent")
        cursor_text.grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            cursor_text, text="Smooth mouse move", anchor="w", font=self._font(13, "bold"),
            text_color=COLORS["text"], height=22,
        ).pack(anchor="w")
        ctk.CTkLabel(
            cursor_text, text="On: 0.20 s glide   ·   Off: instant cursor jump",
            anchor="w", font=self._font(10), text_color=COLORS["muted"], height=16,
        ).pack(anchor="w")
        self.smooth_var = tk.BooleanVar(value=True)
        self.smooth_switch = ctk.CTkSwitch(
            cursor, text="", variable=self.smooth_var, onvalue=True, offvalue=False,
            width=46, height=28, switch_width=46, switch_height=25,
            progress_color=COLORS["accent"], button_color="#F8FAFC",
            button_hover_color="#E2E8F0", fg_color="#27384D",
        )
        self.smooth_switch.grid(row=0, column=1, sticky="e", padx=(10, 0))
        self._smooth_state_label = ctk.CTkLabel(
            cursor, text="Smooth", anchor="e", font=self._font(10, "bold"),
            text_color=COLORS["accent_soft"], width=48, height=20,
        )
        self._smooth_state_label.grid(row=0, column=2, sticky="e", padx=(6, 0))
        self.smooth_var.trace_add("write", self._on_smooth_var_changed)

        nudge_row = ctk.CTkFrame(cursor, fg_color="transparent")
        nudge_row.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(5, 0))
        nudge_row.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            nudge_row, text="Relative nudge", anchor="w", font=self._font(11, "bold"),
            text_color=COLORS["text"], height=24,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            nudge_row, text="1 px out and back  ·  helps games register hover",
            anchor="w", font=self._font(10), text_color=COLORS["muted"], height=24,
        ).grid(row=0, column=1, sticky="w", padx=(8, 4))
        self.relative_nudge_var = tk.BooleanVar(value=True)
        self.relative_nudge_switch = ctk.CTkSwitch(
            nudge_row, text="", variable=self.relative_nudge_var, onvalue=True, offvalue=False,
            width=46, height=28, switch_width=46, switch_height=25,
            progress_color=COLORS["accent"], button_color="#F8FAFC",
            button_hover_color="#E2E8F0", fg_color="#27384D",
        )
        self.relative_nudge_switch.grid(row=0, column=2, sticky="e", padx=(4, 0))
        self._nudge_state_label = ctk.CTkLabel(
            nudge_row, text="On", anchor="e", font=self._font(10, "bold"),
            text_color=COLORS["accent_soft"], width=26, height=20,
        )
        self._nudge_state_label.grid(row=0, column=3, sticky="e", padx=(6, 0))
        self.relative_nudge_var.trace_add("write", self._on_nudge_var_changed)

        self._section_divider(content)

        # ---- Search area -------------------------------------------------
        search_head = ctk.CTkFrame(content, fg_color="transparent")
        search_head.pack(fill="x", padx=22)
        search_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            search_head, text="Search area", anchor="w", font=self._font(13, "bold"),
            text_color=COLORS["text"], height=22,
        ).grid(row=0, column=0, sticky="w")
        self.search_mode_var = tk.StringVar(value="Full desktop")
        self.search_mode_seg = ctk.CTkSegmentedButton(
            search_head, values=["Full desktop", "Custom region"],
            variable=self.search_mode_var, command=self._on_search_mode_changed,
            height=30, width=224, corner_radius=8, font=self._font(11, "bold"),
            fg_color="#09131F", selected_color="#17504C", selected_hover_color="#1D625B",
            unselected_color="#0B1624", unselected_hover_color="#16273A",
            text_color="#E6F2F5", text_color_disabled="#53687F",
        )
        self.search_mode_seg.grid(row=0, column=1, sticky="e")
        self.search_mode_seg.set("Full desktop")
        ctk.CTkLabel(
            search_head, text="Watch every monitor, or limit scanning to part of the screen.",
            anchor="w", font=self._font(10), text_color=COLORS["muted"], height=17,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))

        region_row = ctk.CTkFrame(content, fg_color="transparent")
        region_row.pack(fill="x", padx=18, pady=(7, 0))
        for index in range(4):
            region_row.grid_columnconfigure(index, weight=1, uniform="region")
        self.region_vars: dict[str, tk.StringVar] = {
            "left": tk.StringVar(value="0"),
            "top": tk.StringVar(value="0"),
            "width": tk.StringVar(value="960"),
            "height": tk.StringVar(value="540"),
        }
        self.region_entries: dict[str, ctk.CTkEntry] = {}
        for index, (key, title) in enumerate(
            (("left", "X"), ("top", "Y"), ("width", "WIDTH"), ("height", "HEIGHT"))
        ):
            cell = ctk.CTkFrame(region_row, fg_color="transparent")
            cell.grid(row=0, column=index, sticky="ew", padx=4)
            ctk.CTkLabel(
                cell, text=title, anchor="w", font=self._font(9, "bold"),
                text_color=COLORS["muted"], height=15,
            ).pack(anchor="w", padx=2)
            entry = ctk.CTkEntry(
                cell, textvariable=self.region_vars[key], height=31, corner_radius=8,
                fg_color=COLORS["input"], border_color=COLORS["border"],
                border_width=1, text_color=COLORS["text"], justify="center",
                font=self._font(12, "bold"),
            )
            entry.pack(fill="x")
            self.region_entries[key] = entry

        search_bottom = ctk.CTkFrame(content, fg_color="transparent")
        search_bottom.pack(fill="x", padx=22, pady=(6, 0))
        search_bottom.grid_columnconfigure(1, weight=1)
        self.pick_region_button = ctk.CTkButton(
            search_bottom, text="Pick region on screen", width=166, height=30,
            corner_radius=8, fg_color=COLORS["secondary"],
            hover_color=COLORS["secondary_hover"], text_color=COLORS["secondary_text"],
            border_width=1, border_color=COLORS["border"], font=self._font(11, "bold"),
            command=self._pick_region,
        )
        self.pick_region_button.grid(row=0, column=0, sticky="w")
        self.desktop_info_label = ctk.CTkLabel(
            search_bottom, text="", anchor="e", justify="right", font=self._font(9),
            text_color=COLORS["dim"], height=30, wraplength=330,
        )
        self.desktop_info_label.grid(row=0, column=1, sticky="e", padx=(10, 0))
        self.region_error_label = ctk.CTkLabel(
            content, text="", anchor="w", justify="left", font=self._font(10),
            text_color=COLORS["red"], height=16, wraplength=580,
        )
        self.region_error_label.pack(fill="x", padx=22, pady=(2, 0))

        tips = ctk.CTkFrame(content, fg_color="transparent")
        tips.pack(fill="x", padx=22, pady=(7, 0))
        self._tips_frame = tips
        ctk.CTkLabel(
            tips, text="QUICK TIPS", anchor="w", font=self._font(9, "bold"),
            text_color=COLORS["dim"], height=15,
        ).pack(anchor="w")
        ctk.CTkLabel(
            tips, text="Matches use native pixels  ·  crisp PNG crops work best.\n"
                        "Clicks: 15-step glide (~0.25 s) · 1 px wobble · 50 ms hover · SendInput down/up (hold below).",
            anchor="w", justify="left", font=self._font(10),
            text_color=COLORS["muted"], height=36,
        ).pack(anchor="w", pady=(1, 0))

        # ---- Failsafe strip ---------------------------------------------
        safety = ctk.CTkFrame(
            content, fg_color="#0B211F", border_color="#1D544E",
            border_width=1, corner_radius=11,
        )
        self._safety_strip = safety
        safety.pack(fill="x", padx=22, pady=(8, 14))
        safety_inner = ctk.CTkFrame(safety, fg_color="transparent")
        safety_inner.pack(fill="x", padx=12, pady=7)
        ctk.CTkLabel(
            safety_inner, text="●", text_color=COLORS["green"],
            font=self._font(13), width=18, height=22,
        ).pack(side="left", padx=(0, 5))
        safety_text = ctk.CTkFrame(safety_inner, fg_color="transparent")
        safety_text.pack(side="left", fill="x", expand=True)
        ctk.CTkLabel(
            safety_text, text="Failsafe armed", anchor="w", font=self._font(11, "bold"),
            text_color="#D1FAE5", height=18,
        ).pack(anchor="w")
        ctk.CTkLabel(
            safety_text, text="Top-left corner or ESC stops the clicker.",
            anchor="w", font=self._font(10), text_color="#8FC9BF", height=16,
        ).pack(anchor="w")

        self._update_desktop_info()
        self._sync_smooth_label()
        self._sync_nudge_label()
        for entry in (
            self.scan_entry,
            self.click_cooldown_entry,
            self.button_hold_entry,
            *self.region_entries.values(),
        ):
            entry.bind("<KeyRelease>", self._on_entry_edited, add="+")

    def _build_timing_field(
        self,
        parent: ctk.CTkFrame,
        column: int,
        title: str,
        variable: tk.StringVar,
        caption: str,
        *,
        padx: tuple[int, int],
    ) -> ctk.CTkEntry:
        col = ctk.CTkFrame(parent, fg_color="transparent")
        col.grid(row=0, column=column, sticky="ew", padx=padx)
        ctk.CTkLabel(
            col, text=title, anchor="w", font=self._font(13, "bold"),
            text_color=COLORS["text"], height=22,
        ).pack(anchor="w")
        row = ctk.CTkFrame(col, fg_color="transparent")
        row.pack(anchor="w", pady=(4, 3))
        entry = ctk.CTkEntry(
            row, textvariable=variable, width=92, height=33, corner_radius=8,
            fg_color=COLORS["input"], border_color=COLORS["border"], border_width=1,
            text_color=COLORS["text"], justify="center",
            font=self._font(12, "bold"),
        )
        entry.pack(side="left")
        ctk.CTkLabel(
            row, text="sec", anchor="w", font=self._font(11),
            text_color=COLORS["muted"], height=24,
        ).pack(side="left", padx=(8, 0))
        ctk.CTkLabel(
            col, text=caption, anchor="w", font=self._font(10),
            text_color=COLORS["muted"], height=16,
        ).pack(anchor="w")
        return entry

    def _section_divider(self, parent: Any) -> None:
        ctk.CTkFrame(parent, height=1, fg_color=COLORS["border_soft"]).pack(
            fill="x", padx=22, pady=8
        )

    def _schedule_settings_scrollbar_refresh(self, _event: tk.Event[Any] | None = None) -> None:
        """Auto-hide the settings scrollbar while the whole sheet fits."""
        if self._closing or self._settings_scrollbar_job is not None:
            return
        try:
            self._settings_scrollbar_job = self.after_idle(self._refresh_settings_scrollbar)
        except tk.TclError:
            self._settings_scrollbar_job = None

    def _refresh_settings_scrollbar(self) -> None:
        self._settings_scrollbar_job = None
        content = getattr(self, "_settings_scroll", None)
        if content is None or self._closing:
            return
        try:
            needed = content.winfo_reqheight() > content._parent_canvas.winfo_height() + 1
            mapped = bool(content._scrollbar.winfo_ismapped())
            if needed and not mapped:
                content._scrollbar.grid()
            elif not needed and mapped:
                content._scrollbar.grid_remove()
        except (AttributeError, tk.TclError):
            pass

    def _build_footer(self) -> None:
        bar = ctk.CTkFrame(
            self, fg_color="#0D1724", border_color=COLORS["border"],
            border_width=1, corner_radius=14,
        )
        bar.grid(row=2, column=0, sticky="ew", padx=24, pady=(12, 16))
        bar.grid_columnconfigure(0, weight=1)

        summary = ctk.CTkFrame(bar, fg_color="transparent")
        summary.grid(row=0, column=0, sticky="w", padx=(16, 10), pady=9)
        ctk.CTkLabel(
            summary, text="RUN CONTROL", anchor="w", font=self._font(9, "bold"),
            text_color=COLORS["accent"], height=15,
        ).pack(anchor="w")
        self.control_summary_label = ctk.CTkLabel(
            summary, text="Ready  ·  no targets loaded", anchor="w",
            font=self._font(11), text_color=COLORS["muted"], height=20,
        )
        self.control_summary_label.pack(anchor="w")

        buttons = ctk.CTkFrame(bar, fg_color="transparent")
        buttons.grid(row=0, column=1, sticky="e", padx=(8, 12), pady=9)

        self.start_button = ctk.CTkButton(
            buttons, text="Start  (F6)", width=138, height=40, corner_radius=10,
            fg_color=COLORS["accent"], hover_color=COLORS["accent_hover"],
            text_color=COLORS["accent_text"], font=self._font(13, "bold"),
            command=self._start_clicking,
        )
        self.start_button.pack(side="left", padx=(0, 8))
        self.stop_button = ctk.CTkButton(
            buttons, text="Stop  (F7)", width=114, height=40, corner_radius=10,
            fg_color=COLORS["secondary"], hover_color=COLORS["secondary_hover"],
            text_color=COLORS["secondary_text"], font=self._font(13, "bold"),
            command=self._stop_from_button,
        )
        self.stop_button.pack(side="left", padx=(0, 8))
        self.emergency_button = ctk.CTkButton(
            buttons, text="Emergency  (ESC)", width=166, height=40, corner_radius=10,
            fg_color=COLORS["red_deep"], hover_color=COLORS["red_deep_hover"],
            text_color=COLORS["red_soft"], border_width=1,
            border_color=COLORS["red_border"], font=self._font(12, "bold"),
            command=self._emergency_from_button,
        )
        self.emergency_button.pack(side="left")

    # -- logging ------------------------------------------------------------
    def _append_log(
        self, message: str, level: str = "info", created_at: float | None = None
    ) -> None:
        tag = level if level in LOG_TAG_LABELS else "info"
        timestamp = datetime.fromtimestamp(created_at if created_at is not None else time.time())
        stamp = timestamp.strftime("%H:%M:%S")
        label = f"{LOG_TAG_LABELS[tag]:<5}"
        try:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", f"{stamp}  ", ("timestamp",))
            self.log_box.insert("end", f"{label} ", (tag,))
            self.log_box.insert("end", f"{message}\n", (tag,))
            content = self.log_box.get("1.0", "end-1c")
            line_count = content.count("\n") + 1
            excess = line_count - MAX_LOG_LINES
            if excess > 0:
                self.log_box.delete("1.0", f"{excess + 1}.0")
            self.log_box.see("end")
        except tk.TclError:
            pass
        finally:
            try:
                self.log_box.configure(state="disabled")
            except tk.TclError:
                pass

    def _clear_log(self) -> None:
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end")
        except tk.TclError:
            return
        finally:
            try:
                self.log_box.configure(state="disabled")
            except tk.TclError:
                pass
        self._append_log("Activity cleared.", "system")

    # -- status and controls ------------------------------------------------
    def _set_status(self, status: str) -> None:
        style = {
            "Idle": (COLORS["dim"], COLORS["border"], "#0E1825"),
            "Scanning...": (COLORS["accent"], "#1F5C56", "#0C2224"),
            "Target Found — Click Sent": (COLORS["green"], "#1F6B45", "#0B261E"),
            "Stopping...": (COLORS["amber"], "#6B531A", "#231C0D"),
            "Emergency stop": (COLORS["red"], "#7F1D1D", "#2A1015"),
            "Error — see log": (COLORS["red"], "#7F1D1D", "#2A1015"),
            "Setup required": (COLORS["amber"], "#6B531A", "#231C0D"),
        }.get(status, (COLORS["dim"], COLORS["border"], "#0E1825"))
        dot_color, border_color, bg_color = style
        self._current_status = status
        self._status_reset_token += 1
        try:
            self.status_label.configure(text=status)
            self.status_dot.configure(text_color=dot_color)
            self.status_pill.configure(border_color=border_color, fg_color=bg_color)
        except tk.TclError:
            pass

    def _schedule_status_reset(self, expected: str, delay_ms: int) -> None:
        self._status_reset_token += 1
        token = self._status_reset_token

        def reset_if_still_current() -> None:
            if self._closing:
                return
            if (
                token == self._status_reset_token
                and self._phase == "idle"
                and self._current_status == expected
            ):
                self._set_status("Idle")

        self.after(delay_ms, reset_if_still_current)

    def _update_run_summary(self) -> None:
        count = len(self._targets)
        noun = "target" if count == 1 else "targets"
        prefix = {"idle": "Ready", "running": "Automation active", "stopping": "Stopping..."}.get(
            self._phase, "Ready"
        )
        text = f"{prefix}  ·  {count} {noun} loaded" if count else f"{prefix}  ·  no targets loaded"
        try:
            self.control_summary_label.configure(text=text)
        except (AttributeError, tk.TclError):
            pass

    def _apply_control_states(self) -> None:
        idle = self._phase == "idle"
        interactive = "normal" if idle else "disabled"
        for widget in (
            self.confidence_slider,
            self.click_type_seg,
            self.scan_entry,
            self.click_cooldown_entry,
            self.button_hold_entry,
            self.smooth_switch,
            self.relative_nudge_switch,
            self.search_mode_seg,
            self.add_button,
            self.snip_button,
            self.clear_targets_button,
        ):
            try:
                widget.configure(state=interactive)
            except (AttributeError, tk.TclError):
                pass
        for button in list(self._target_action_buttons):
            try:
                button.configure(state=interactive)
            except tk.TclError:
                pass
        self._update_region_field_states()
        try:
            self.start_button.configure(state="normal" if idle else "disabled")
            self.stop_button.configure(state="normal" if self._phase == "running" else "disabled")
            self.emergency_button.configure(state="disabled" if self._phase == "stopping" else "normal")
        except (AttributeError, tk.TclError):
            pass
        self._update_run_summary()

    def _update_region_field_states(self) -> None:
        enabled = self._phase == "idle" and self.search_mode_var.get() == "Custom region"
        state = "normal" if enabled else "disabled"
        for entry in self.region_entries.values():
            try:
                entry.configure(
                    state=state,
                    text_color=COLORS["text"] if enabled else "#566B82",
                )
            except tk.TclError:
                pass
        try:
            self.pick_region_button.configure(
                state=state,
                fg_color=COLORS["secondary"] if enabled else "#0D1724",
                hover_color=COLORS["secondary_hover"] if enabled else "#0D1724",
                text_color=COLORS["secondary_text"] if enabled else "#566B82",
                border_color=COLORS["border"] if enabled else "#1A283A",
            )
        except (AttributeError, tk.TclError):
            pass

    def _on_search_mode_changed(self, _value: str) -> None:
        self._clear_validation_markers()
        self._update_region_field_states()

    def _on_confidence_changed(self, value: float) -> None:
        try:
            self.confidence_value_label.configure(text=f"{float(value):.2f}")
        except (AttributeError, tk.TclError):
            pass

    def _on_smooth_var_changed(self, *_args: Any) -> None:
        self._sync_smooth_label()

    def _sync_smooth_label(self) -> None:
        try:
            self._smooth_state_label.configure(
                text="Smooth" if self.smooth_var.get() else "Instant"
            )
        except (AttributeError, tk.TclError):
            pass

    def _on_nudge_var_changed(self, *_args: Any) -> None:
        self._sync_nudge_label()

    def _sync_nudge_label(self) -> None:
        enabled = bool(self.relative_nudge_var.get())
        try:
            self._nudge_state_label.configure(
                text="On" if enabled else "Off",
                text_color=COLORS["accent_soft"] if enabled else COLORS["dim"],
            )
        except (AttributeError, tk.TclError):
            pass

    def _update_desktop_info(self) -> None:
        desktop = get_virtual_screen()
        monitor_text = "all monitors" if desktop != get_primary_screen() else "primary"
        self.desktop_info_label.configure(
            text=f"Desktop {desktop.width} × {desktop.height} px ({monitor_text})  ·  "
            f"X {desktop.left}…{desktop.right - 1}  ·  Y {desktop.top}…{desktop.bottom - 1}"
        )

    def _on_entry_edited(self, _event: tk.Event[Any] | None = None) -> None:
        self._clear_validation_markers()

    def _clear_validation_markers(self) -> None:
        entries: list[ctk.CTkEntry] = [
            self.scan_entry,
            self.click_cooldown_entry,
            self.button_hold_entry,
        ]
        entries.extend(self.region_entries.values())
        for entry in entries:
            try:
                entry.configure(border_color=COLORS["border"])
            except tk.TclError:
                pass
        try:
            self.timing_error_label.configure(text="")
            self.region_error_label.configure(text="")
        except (AttributeError, tk.TclError):
            pass

    def _mark_entry_error(self, entry: ctk.CTkEntry) -> None:
        try:
            entry.configure(border_color=COLORS["red"])
        except tk.TclError:
            pass

    # -- target list --------------------------------------------------------
    def _refresh_target_list(self) -> None:
        for child in self.target_scroll.winfo_children():
            child.destroy()
        self._thumbnails.clear()
        self._target_action_buttons.clear()

        count = len(self._targets)
        self.target_count_label.configure(text=f"{count} added")
        if count == 0:
            self._build_empty_target_state()
        else:
            for index, target in enumerate(self._targets):
                self._build_target_row(index, target)
        self._update_run_summary()

    def _build_empty_target_state(self) -> None:
        empty = ctk.CTkFrame(self.target_scroll, fg_color="transparent")
        empty.grid(row=0, column=0, sticky="nsew", padx=6)
        ctk.CTkLabel(
            empty, text="+", font=self._font(25, "bold"), text_color=COLORS["accent"],
            fg_color=COLORS["teal_dark"], corner_radius=24, width=48, height=48,
        ).pack(pady=(34, 10))
        ctk.CTkLabel(
            empty, text="No target images yet", anchor="center",
            font=self._font(13, "bold"), text_color=COLORS["text"], height=22,
        ).pack()
        ctk.CTkLabel(
            empty, text="Add a screenshot or capture a snippet from the screen.",
            anchor="center", font=self._font(11), text_color=COLORS["muted"],
            height=20, wraplength=360,
        ).pack(pady=(2, 24))

    def _build_target_row(self, index: int, target: TargetImage) -> None:
        row = ctk.CTkFrame(
            self.target_scroll, fg_color=COLORS["row"], border_color=COLORS["row_border"],
            border_width=1, corner_radius=12,
        )
        row.grid(row=index, column=0, sticky="ew", padx=(4, 6), pady=(0, 7))
        row.grid_columnconfigure(1, weight=1)

        thumbnail_key = str(target.path).casefold()
        ctk_image = ctk.CTkImage(
            light_image=target.thumbnail, dark_image=target.thumbnail, size=(86, 54)
        )
        self._thumbnails[thumbnail_key] = ctk_image
        ctk.CTkLabel(
            row, image=ctk_image, text="", width=88, height=56,
            fg_color=COLORS["thumb_bg"], corner_radius=8,
        ).grid(row=0, column=0, rowspan=2, padx=(8, 10), pady=8, sticky="w")
        ctk.CTkLabel(
            row, text=ellipsize(target.name, 34), anchor="w",
            font=self._font(12, "bold"), text_color=COLORS["text"], height=22,
        ).grid(row=0, column=1, sticky="sw", pady=(8, 0))
        ctk.CTkLabel(
            row, text=f"{target.width} × {target.height} px  ·  {target.path.suffix.lstrip('.').upper()}",
            anchor="w", font=self._font(10), text_color=COLORS["muted"], height=18,
        ).grid(row=1, column=1, sticky="nw", pady=(0, 8))
        remove = ctk.CTkButton(
            row, text="Remove", width=66, height=28, corner_radius=8,
            fg_color="transparent", hover_color=COLORS["red_deep"],
            text_color=COLORS["red_soft"], font=self._font(10, "bold"),
            command=lambda p=target.path: self._remove_target(p),
        )
        remove.grid(row=0, column=2, rowspan=2, padx=(4, 8), pady=18)
        self._target_action_buttons.append(remove)
        remove.configure(state="normal" if self._phase == "idle" else "disabled")

    def _ensure_targets_dir(self) -> Path:
        """Create and return a writable snippet folder without needing admin rights."""
        try:
            directory, warnings = _prepare_writable_targets_directory()
        except OSError as exc:
            self._append_log(f"Could not prepare a snippet folder: {exc}", "error")
            raise
        for warning in warnings:
            self._append_log(warning, "warn")
        return directory

    def _choose_target_images(self) -> None:
        if self._phase != "idle" or self._overlay is not None:
            return
        initial_dir = (
            self._last_browse_dir
            if self._last_browse_dir is not None and self._last_browse_dir.is_dir()
            else self._ensure_targets_dir()
        )
        paths = filedialog.askopenfilenames(
            parent=self,
            title="Add target images",
            initialdir=str(initial_dir),
            filetypes=[
                ("Image files", "*.png *.jpg *.jpeg"),
                ("PNG images", "*.png"),
                ("JPEG images", "*.jpg *.jpeg"),
            ],
        )
        if paths:
            self._last_browse_dir = Path(paths[0]).parent
            self._add_target_paths([Path(p) for p in paths])

    def _add_target_paths(
        self, paths: Sequence[Path], *, announce: bool = True
    ) -> int:
        if self._phase != "idle" or self._overlay is not None:
            return 0
        existing = {str(target.path).casefold() for target in self._targets}
        added = 0
        for raw_path in paths:
            try:
                path = Path(raw_path).expanduser().resolve()
            except OSError as exc:
                self._append_log(f"Could not add image: {exc}.", "warn")
                continue
            name = path.name
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                self._append_log(
                    f"Could not add {name}: only PNG, JPG and JPEG files are supported.",
                    "warn",
                )
                continue
            key = str(path).casefold()
            if key in existing:
                self._append_log(f"{name} is already in the target list.", "info")
                continue
            if len(self._targets) + added >= MAX_TARGETS:
                self._append_log(
                    f"Target limit reached ({MAX_TARGETS}); {name} was not added.", "warn"
                )
                continue
            try:
                load_template(path)  # validates size, readability and visible detail
                with Image.open(path) as image:
                    image.load()
                    width, height = image.size
                    thumbnail = make_thumbnail(image)
            except Exception as exc:
                self._append_log(f"Could not add {name}: {exc}", "warn")
                continue
            self._targets.append(
                TargetImage(path=path, width=width, height=height, thumbnail=thumbnail)
            )
            existing.add(key)
            added += 1
            self._last_browse_dir = path.parent
            if announce:
                self._append_log(f"Added target: {name} ({width} × {height} px).", "info")

        if added:
            self._refresh_target_list()
            self._apply_control_states()
        return added

    def _remove_target(self, path: Path) -> None:
        if self._phase != "idle":
            return
        key = str(path).casefold()
        remaining = [target for target in self._targets if str(target.path).casefold() != key]
        if len(remaining) != len(self._targets):
            self._targets = remaining
            self._refresh_target_list()
            self._apply_control_states()
            self._append_log(f"Removed target: {path.name}.", "info")

    def _clear_targets(self) -> None:
        if self._phase != "idle" or not self._targets:
            return
        count = len(self._targets)
        self._targets.clear()
        self._refresh_target_list()
        self._apply_control_states()
        noun = "target" if count == 1 else "targets"
        self._append_log(f"Cleared all {count} {noun} from the list.", "info")

    # -- settings collection ------------------------------------------------
    def _collect_settings(self) -> AutomationSettings | None:
        self._clear_validation_markers()
        errors: list[str] = []
        scan_value: float | None = None
        cooldown_value: float | None = None
        hold_value: float | None = None
        region: ScreenRegion | None = None

        try:
            scan_value = parse_timing_value(
                self.scan_interval_var.get(), "Scan interval",
                MIN_SCAN_INTERVAL, MAX_SCAN_INTERVAL,
            )
        except SettingsError as exc:
            errors.append(str(exc))
            self._mark_entry_error(self.scan_entry)
        try:
            cooldown_value = parse_timing_value(
                self.click_cooldown_var.get(), "Post-click delay",
                MIN_CLICK_COOLDOWN, MAX_CLICK_COOLDOWN,
            )
        except SettingsError as exc:
            errors.append(str(exc))
            self._mark_entry_error(self.click_cooldown_entry)
        try:
            hold_value = parse_timing_value(
                self.button_hold_var.get(), "Button hold",
                MIN_BUTTON_HOLD_SECONDS, MAX_BUTTON_HOLD_SECONDS,
            )
        except SettingsError as exc:
            errors.append(str(exc))
            self._mark_entry_error(self.button_hold_entry)
        if errors:
            self.timing_error_label.configure(
                text="Use numbers: scan 0.02–60 s, post-click delay 0–60 s, "
                     "button hold 0.02–1 s."
            )

        desktop = get_virtual_screen()
        if self.search_mode_var.get() == "Custom region":
            values = {key: var.get() for key, var in self.region_vars.items()}
            try:
                region = parse_region_fields(values, desktop)
            except SettingsError as exc:
                errors.append(str(exc))
                self.region_error_label.configure(text=str(exc))
                for entry in self.region_entries.values():
                    self._mark_entry_error(entry)

        if errors or scan_value is None or cooldown_value is None or hold_value is None:
            self._append_log("Settings need attention: " + " ".join(errors), "warn")
            return None

        confidence = round(float(self.confidence_slider.get()), 2)
        click_type = CLICK_TYPES.get(self.click_type_var.get(), "left")
        candidate = AutomationSettings(
            confidence=confidence,
            click_type=click_type,  # type: ignore[arg-type]
            scan_interval=scan_value,
            click_cooldown=cooldown_value,
            button_hold=hold_value,
            smooth_move=bool(self.smooth_var.get()),
            relative_nudge=bool(self.relative_nudge_var.get()),
            search_region=region,
        )
        try:
            candidate.validate(desktop)
        except SettingsError as exc:
            self._append_log(f"Settings need attention: {exc}", "warn")
            self._set_status("Setup required")
            self._schedule_status_reset("Setup required", 2800)
            return None
        return candidate

    # -- start / stop -------------------------------------------------------
    def _start_clicking(self) -> None:
        if self._closing or self._overlay is not None or self._phase != "idle":
            return
        if not self._targets:
            self._append_log(
                "Cannot start: add a target image or capture a snippet first.", "warn"
            )
            self._set_status("Setup required")
            self._schedule_status_reset("Setup required", 2600)
            return
        settings = self._collect_settings()
        if settings is None:
            self._set_status("Setup required")
            self._schedule_status_reset("Setup required", 2800)
            return

        self._phase = "running"
        self._set_status("Scanning...")
        self._apply_control_states()
        worker = AutomationEngine(
            targets=[target.path for target in self._targets],
            settings=settings,
            emit=self._events.put,
        )
        self._worker = worker
        try:
            worker.start()
        except Exception as exc:
            self._worker = None
            self._phase = "idle"
            self._set_status("Error — see log")
            self._apply_control_states()
            self._append_log(f"Could not start the automation thread: {exc}", "error")

    def _stop_from_button(self) -> None:
        self._request_stop("stop")

    def _emergency_from_button(self) -> None:
        self._request_stop("emergency")

    def _request_stop(self, source: str) -> None:
        if self._closing:
            return
        if self._phase == "running" and self._worker is not None:
            self._phase = "stopping"
            self._worker.request_stop()
            self._set_status("Stopping...")
            self._apply_control_states()
            if source == "emergency":
                self._append_log("Emergency stop received — stopping immediately.", "warn")
            else:
                self._append_log("Stop requested — waiting for the engine to finish.", "info")
        elif self._phase == "idle" and source == "emergency":
            if time.monotonic() < self._ignore_idle_emergency_until:
                return
            self._append_log("Emergency stop pressed — the clicker is already idle.", "info")

    def _handle_hotkey(self, action: str) -> None:
        if self._overlay is not None:
            return  # ESC is handled by the overlay itself; other hotkeys are paused
        now = time.monotonic()
        if action == self._last_hotkey_action and now - self._last_hotkey_at < 0.15:
            return  # a global hook and the focused-window binding both fired
        self._last_hotkey_action = action
        self._last_hotkey_at = now
        if action == "start":
            self._start_clicking()
        elif action == "stop":
            self._request_stop("stop")
        elif action == "emergency":
            self._request_stop("emergency")

    def _handle_event(self, event: EngineEvent | tuple[str, str]) -> None:
        if isinstance(event, tuple):
            if event and event[0] == "hotkey":
                self._handle_hotkey(event[1])
            return
        if event.kind == "status":
            if self._phase in ("running", "stopping"):
                self._set_status(event.status)
        elif event.kind == "log":
            self._append_log(event.message, event.level, event.created_at)
        elif event.kind == "finished":
            self._on_engine_finished(event.reason)

    def _on_engine_finished(self, reason: str) -> None:
        self._worker = None
        self._phase = "idle"
        if reason == "failsafe":
            self._set_status("Emergency stop")
            self._schedule_status_reset("Emergency stop", 2800)
        elif reason == "error":
            self._set_status("Error — see log")
        else:
            self._set_status("Idle")
        self._apply_control_states()

    def _poll_events(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(120):
                try:
                    event = self._events.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_event(event)
                except Exception as exc:
                    self._append_log(f"Could not process an engine event: {exc}", "error")
        finally:
            if not self._closing:
                self.after(40, self._poll_events)

    # -- global hotkeys -----------------------------------------------------
    def _register_hotkeys(self) -> None:
        if keyboard is None:
            self._append_log(
                f"Global hotkeys unavailable ({KEYBOARD_IMPORT_ERROR}); "
                "F6/F7/ESC still work while this window has focus.",
                "warn",
            )
            return
        try:
            for key, action, _label in HOTKEYS:
                handle = keyboard.add_hotkey(
                    key,
                    lambda a=action: self._events.put(("hotkey", a)),
                )
                self._hotkey_handles.append(handle)
        except Exception as exc:
            self._unregister_hotkeys()
            self._append_log(
                f"Global hotkeys unavailable: {exc}. "
                "F6/F7/ESC still work while this window has focus.",
                "warn",
            )
        else:
            self._append_log(
                "Hotkeys active: F6 Start · F7 Stop · ESC Emergency stop.",
                "info",
            )

    def _queue_hotkey(self, action: str) -> str:
        """Route a focused-window key binding through the same thread-safe queue."""
        self._events.put(("hotkey", action))
        return "break"

    def _unregister_hotkeys(self) -> None:
        if keyboard is None:
            return
        for handle in self._hotkey_handles:
            try:
                keyboard.remove_hotkey(handle)
            except Exception:
                pass
        self._hotkey_handles.clear()

    # -- overlay: snippets and region picking -------------------------------
    def _capture_snippet(self) -> None:
        self._begin_selection("snip")

    def _pick_region(self) -> None:
        if self.search_mode_var.get() != "Custom region":
            self.search_mode_var.set("Custom region")
            self._update_region_field_states()
        self._begin_selection("region")

    def _begin_selection(self, mode: Literal["snip", "region"]) -> None:
        if (
            self._closing
            or self._phase != "idle"
            or self._overlay is not None
        ):
            return
        self._pending_overlay_mode = mode
        self._ignore_idle_emergency_until = time.monotonic() + 0.45
        self.withdraw()
        self.after(200, self._show_selection_overlay)

    def _show_selection_overlay(self) -> None:
        if self._closing or self._overlay is not None:
            return
        mode = self._pending_overlay_mode
        try:
            desktop = get_virtual_screen()
            screenshot = capture_screen_rgb(desktop)
            overlay = SelectionOverlay(
                self,
                screenshot=screenshot,
                desktop=desktop,
                mode=mode,
                on_complete=self._on_overlay_complete,
                on_cancel=self._on_overlay_cancel,
            )
            self._overlay = overlay
            self._overlay_mode = mode
        except Exception as exc:
            self._append_log(f"Could not start the screen capture: {exc}", "error")
            self._set_status("Error — see log")
            self._restore_main_window()

    def _on_overlay_complete(
        self,
        crop: Image.Image,
        screen_x: int,
        screen_y: int,
        width: int,
        height: int,
    ) -> None:
        mode = self._overlay_mode
        self._overlay = None
        self._ignore_idle_emergency_until = time.monotonic() + 0.35
        try:
            if mode == "snip":
                # Bring the main window back before showing the native Save
                # dialog so the dialog has a visible owner window.
                self._restore_main_window()
                self._save_snippet(crop)
            else:
                self._apply_picked_region(screen_x, screen_y, width, height)
        except Exception as exc:
            self._append_log(f"Could not finish the screen selection: {exc}", "error")
            self._set_status("Error — see log")
        finally:
            self._restore_main_window()

    def _on_overlay_cancel(self) -> None:
        self._overlay = None
        self._ignore_idle_emergency_until = time.monotonic() + 0.35
        self._restore_main_window()

    def _restore_main_window(self) -> None:
        if self._closing:
            return
        try:
            self.deiconify()
            self.lift()
            self.after(25, self._focus_main_window)
        except tk.TclError:
            pass

    def _focus_main_window(self) -> None:
        if self._closing:
            return
        try:
            self.lift()
            self.focus_force()
        except tk.TclError:
            pass

    def _save_snippet(self, crop: Image.Image) -> None:
        target_dir = self._ensure_targets_dir()
        default_name = datetime.now().strftime("target_%Y%m%d_%H%M%S.png")
        save_path = filedialog.asksaveasfilename(
            parent=self,
            title="Save target snippet",
            initialdir=str(target_dir),
            initialfile=default_name,
            defaultextension=".png",
            filetypes=[("PNG image", "*.png"), ("JPEG image", "*.jpg *.jpeg")],
        )
        if not save_path:
            return
        path = Path(save_path)
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            path = path.with_suffix(".png")
        try:
            rgb = crop.convert("RGB")
            rgb.save(path)
        except Exception as exc:
            self._append_log(f"Could not save snippet: {exc}", "error")
            self._set_status("Error — see log")
            return
        self._last_browse_dir = path.parent
        added = self._add_target_paths([path], announce=False)
        if added:
            self._append_log(
                f"Snippet saved as {path.name} ({crop.width} × {crop.height} px) "
                "and added to targets.",
                "found",
            )
        else:
            self._append_log(
                f"Snippet saved to {path.name} ({crop.width} × {crop.height} px), "
                "but it was not added.",
                "warn",
            )

    def _apply_picked_region(self, x: int, y: int, width: int, height: int) -> None:
        self.search_mode_var.set("Custom region")
        self.region_vars["left"].set(str(x))
        self.region_vars["top"].set(str(y))
        self.region_vars["width"].set(str(width))
        self.region_vars["height"].set(str(height))
        self._clear_validation_markers()
        self._update_region_field_states()
        self._append_log(
            f"Search region set: X={x}, Y={y}, {width} × {height} px.", "info"
        )

    # -- reporting and shutdown --------------------------------------------
    def report_callback_exception(self, exc: type[BaseException], val: BaseException, tb: Any) -> None:
        details = "".join(traceback.format_exception(exc, val, tb))
        print(details, file=sys.stderr)
        try:
            self._append_log(f"Unexpected UI error: {val}", "error")
        except Exception:
            pass

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        overlay = self._overlay
        self._overlay = None
        if overlay is not None:
            overlay.dispose()
        self._unregister_hotkeys()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.request_stop()
            worker.join(timeout=1.2)
        self._worker = None
        try:
            self.destroy()
        except tk.TclError:
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _prepare_writable_targets_directory() -> tuple[Path, list[str]]:
    """Create a writable snippet directory, preferring the user-data folder.

    Preferred order: TARGETS_DIR (next to main.py in source mode, or
    %LOCALAPPDATA%\\VexClick\\targets when frozen), Documents,
    Pictures, then the OS temp directory.  Each candidate is created with
    os.makedirs(..., exist_ok=True) and write-probed with a temporary file.
    """
    candidates: list[Path] = [TARGETS_DIR]
    documents = Path.home() / "Documents"
    if documents.is_dir():
        candidates.append(documents / "VexClick" / "targets")
    pictures = Path.home() / "Pictures"
    if pictures.is_dir():
        candidates.append(pictures / "VexClick" / "targets")
    candidates.append(Path(tempfile.gettempdir()) / "VexClick" / "targets")

    warnings: list[str] = []
    tried: list[str] = []
    seen: set[str] = set()
    for index, candidate in enumerate(candidates):
        key = str(candidate).casefold()
        if key in seen:
            continue
        seen.add(key)
        tried.append(str(candidate))
        try:
            os.makedirs(str(candidate), exist_ok=True)
            probe = candidate / f".write_test_{os.getpid()}.tmp"
            with open(probe, "wb") as handle:
                handle.write(b"ok")
            os.remove(probe)
        except OSError as exc:
            warnings.append(
                f"Could not use targets folder {candidate}: {exc}. Trying a fallback."
            )
            continue
        if index > 0:
            warnings.append(f"Using fallback targets folder: {candidate}")
        return candidate, warnings
    raise OSError(
        "Could not create a writable targets folder. Tried: " + "; ".join(tried)
    )


def _write_crash_log(details: str) -> Path | None:
    """Append crash details to the first writable data location."""
    candidates = [
        CRASH_LOG_PATH,
        Path(tempfile.gettempdir()) / "VexClick" / "crash.log",
    ]
    for path in candidates:
        try:
            os.makedirs(str(path.parent), exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"\n[{datetime.now().isoformat(timespec='seconds')}]\n{details}\n"
                )
            return path
        except OSError:
            continue
    return None


def _run_self_test(report_path: Path) -> int:
    """Run a headless health check of the bundled runtime and write JSON results.

    Used to verify the PyInstaller executable without moving the real mouse:
        VexClick.exe --self-test path\\to\\report.json
    """
    report: dict[str, Any] = {
        "ok": False,
        "app_name": APP_NAME,
        "app_version": APP_VERSION,
        "frozen": bool(getattr(sys, "frozen", False)),
        "app_dir": str(APP_DIR),
        "bundle_dir": str(BUNDLE_DIR),
        "checks": {},
    }
    checks: dict[str, Any] = report["checks"]

    try:
        # Build a deterministic synthetic screen and target in memory.
        frame = np.full((160, 240, 3), (38, 30, 26), dtype=np.uint8)
        cv2.rectangle(frame, (12, 18), (228, 142), (95, 145, 62), -1)
        cv2.circle(frame, (128, 78), 38, (24, 62, 224), -1)
        cv2.circle(frame, (128, 78), 15, (226, 238, 250), -1)
        cv2.line(frame, (50, 112), (188, 42), (215, 130, 24), 5)
        cv2.putText(
            frame, "IAC", (30, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
            (240, 240, 240), 2, cv2.LINE_AA,
        )
        template_bgr = frame[50:100, 90:170].copy()
        region = ScreenRegion(50, 40, 240, 160)
        expected_center = (region.left + 90 + 40, region.top + 50 + 25)

        with tempfile.TemporaryDirectory(prefix="vexclick_selftest_") as temp_dir:
            target_path = Path(temp_dir) / "self_test_target.png"
            Image.fromarray(cv2.cvtColor(template_bgr, cv2.COLOR_BGR2RGB)).save(target_path)
            template = load_template(target_path)

            match = find_best_match(frame, [template], 0.8, region)
            assert match is not None, "template matching returned no result"
            assert (match.center_x, match.center_y) == expected_center, (
                f"match landed at {(match.center_x, match.center_y)}, expected {expected_center}"
            )
            checks["template_match"] = {
                "ok": True,
                "confidence": round(match.confidence, 4),
                "center": [match.center_x, match.center_y],
                "expected_center": list(expected_center),
            }

            events: list[EngineEvent] = []
            clicks: list[tuple[int, int, str, bool]] = []

            class _SelfTestClicker:
                def click(self, x: int, y: int, click_type: str, smooth: bool) -> None:
                    clicks.append((x, y, click_type, smooth))
                    engine.request_stop()

            engine = AutomationEngine(
                targets=[target_path],
                settings=AutomationSettings(
                    confidence=0.8,
                    click_type="left",
                    scan_interval=0.02,
                    click_cooldown=0.02,
                    smooth_move=False,
                    search_region=region,
                ),
                emit=events.append,
                capture_fn=lambda _bounds: frame,
                clicker=_SelfTestClicker(),
            )
            engine.run()

            statuses = [event.status for event in events if event.kind == "status"]
            finished = [event.reason for event in events if event.kind == "finished"]
            assert clicks == [(expected_center[0], expected_center[1], "left", False)], clicks
            assert "Target Found — Click Sent" in statuses, statuses
            assert finished and finished[-1] == "stopped", finished
            checks["engine"] = {
                "ok": True,
                "click": list(clicks[0]),
                "statuses": statuses,
                "finished": finished[-1],
            }

            # Verify the 15-step SendInput glide, 1 px wobble, 50 ms hover and
            # SendInput button contract without moving the real mouse.
            class _SelfTestPlatform:
                """Fake Win32 input platform: records SendInput moves and buttons.

                Pretends the target is foreground at the clicker's integrity level.
                """

                def __init__(self) -> None:
                    self.button_events: list[list[Any]] = []
                    self.activated: list[int] = []
                    self.cursor = (100, 100)
                    self.moves: list[list[int]] = []

                def own_integrity(self) -> int | None:
                    return INTEGRITY_MEDIUM_RID

                def window_at(self, x: int, y: int) -> ClickTargetInfo:
                    return ClickTargetInfo(
                        hwnd=0x5151, pid=1, title="SelfTest target",
                        class_name="VexClickSelfTest", integrity=INTEGRITY_MEDIUM_RID,
                    )

                def foreground_window(self) -> ClickTargetInfo:
                    return ClickTargetInfo(
                        hwnd=0x5151, pid=1, title="SelfTest target",
                        class_name="VexClickSelfTest", integrity=INTEGRITY_MEDIUM_RID,
                    )

                def activate_window(self, hwnd: int, timeout: float = 0.45) -> bool:
                    self.activated.append(hwnd)
                    return True

                def cursor_position(self) -> tuple[int, int]:
                    return self.cursor

                def move_absolute(self, x: int, y: int) -> None:
                    self.moves.append([int(x), int(y)])
                    self.cursor = (int(x), int(y))

                def send_button(self, button: str, down: bool) -> None:
                    self.button_events.append(["down" if down else "up", button])

            def glide_moves(
                sx: int, sy: int, x: int, y: int, steps: int
            ) -> list[list[int]]:
                return [
                    [
                        round(sx + (x - sx) * step / steps),
                        round(sy + (y - sy) * step / steps),
                    ]
                    for step in range(1, steps + 1)
                ]

            click_platform = _SelfTestPlatform()
            click_sleeps: list[float] = []
            PyAutoGUIClicker(
                sleep_fn=click_sleeps.append,
                platform=click_platform,
            ).click(180, 115, "double", True)
            assert click_platform.moves == [
                *glide_moves(100, 100, 180, 115, CLICK_GLIDE_STEPS),
                [179, 115],
                [180, 115],
            ], click_platform.moves
            assert click_platform.cursor == (180, 115), click_platform.cursor
            assert click_platform.button_events == [
                ["down", "left"], ["up", "left"], ["down", "left"], ["up", "left"],
            ], click_platform.button_events
            assert click_sleeps == (
                [CLICK_GLIDE_STEP_SECONDS] * CLICK_GLIDE_STEPS
                + [
                    HOVER_WOBBLE_DELAY_SECONDS,
                    HOVER_DELAY_SECONDS,
                    BUTTON_HOLD_SECONDS,
                    DOUBLE_CLICK_INTERVAL,
                    BUTTON_HOLD_SECONDS,
                ]
            ), click_sleeps
            checks["clicker_contract"] = {
                "ok": True,
                "moves": click_platform.moves,
                "button_events": click_platform.button_events,
                "sleeps": click_sleeps,
            }

            # A second click on the same spot must still glide: the pointer is
            # resting on the target, so it first glides 8 px aside in 5 small
            # steps and then back in with the 15-step glide — never a teleport.
            repeat_platform = _SelfTestPlatform()
            repeat_platform.cursor = (180, 115)
            repeat_sleeps: list[float] = []
            repeat_clicker = PyAutoGUIClicker(
                sleep_fn=repeat_sleeps.append,
                platform=repeat_platform,
            )
            repeat_clicker.click(180, 115, "left", True)
            assert repeat_platform.moves == [
                *glide_moves(180, 115, 172, 115, CLICK_APPROACH_STEPS),
                *glide_moves(172, 115, 180, 115, CLICK_GLIDE_STEPS),
                [179, 115],
                [180, 115],
            ], repeat_platform.moves
            assert repeat_platform.button_events == [
                ["down", "left"], ["up", "left"],
            ], repeat_platform.button_events
            assert repeat_sleeps == (
                [CLICK_GLIDE_STEP_SECONDS] * (CLICK_APPROACH_STEPS + CLICK_GLIDE_STEPS)
                + [HOVER_WOBBLE_DELAY_SECONDS, HOVER_DELAY_SECONDS, BUTTON_HOLD_SECONDS]
            ), repeat_sleeps
            checks["repeat_click_approach"] = {
                "ok": True,
                "moves": repeat_platform.moves,
                "button_events": repeat_platform.button_events,
                "sleeps": repeat_sleeps,
            }

            # A lower-integrity process must be refused before the pointer moves,
            # with an explanation instead of a silent no-op click.
            class _BlockedPlatform(_SelfTestPlatform):
                def own_integrity(self) -> int | None:
                    return INTEGRITY_LOW_RID

                def window_at(self, x: int, y: int) -> ClickTargetInfo:
                    return ClickTargetInfo(
                        hwnd=0x5151, pid=1, title="Elevated target",
                        class_name="VexClickSelfTest", integrity=INTEGRITY_MEDIUM_RID,
                    )

            blocked_platform = _BlockedPlatform()
            blocked_message = ""
            try:
                PyAutoGUIClicker(
                    sleep_fn=lambda _seconds: None,
                    platform=blocked_platform,
                ).click(180, 115, "left", True)
            except InputBlockedError as exc:
                blocked_message = str(exc)
            assert "UIPI" in blocked_message, blocked_message
            assert blocked_platform.moves == [], blocked_platform.moves
            assert blocked_platform.button_events == [], blocked_platform.button_events
            checks["uipi_gate"] = {"ok": True, "message": blocked_message}

            # Visibility freshness: a brand-new local capture re-finds the
            # target at its live centre; a vanished target gives None; and the
            # clicker refuses to move or press for a target that is gone.
            def _verify_capture(bounds: ScreenRegion) -> np.ndarray:
                return frame[
                    bounds.top - region.top : bounds.bottom - region.top,
                    bounds.left - region.left : bounds.right - region.left,
                ].copy()

            rechecked = confirm_match_visible(
                match, [template], 0.8, region, _verify_capture
            )
            assert rechecked is not None and (
                rechecked.center_x, rechecked.center_y
            ) == expected_center, rechecked
            blank = np.full_like(frame, (40, 40, 40))
            vanished = confirm_match_visible(
                match,
                [template],
                0.8,
                region,
                lambda bounds: blank[
                    bounds.top - region.top : bounds.bottom - region.top,
                    bounds.left - region.left : bounds.right - region.left,
                ],
            )
            assert vanished is None
            vanish_platform = _SelfTestPlatform()
            vanish_message = ""
            try:
                PyAutoGUIClicker(
                    sleep_fn=lambda _seconds: None,
                    platform=vanish_platform,
                ).click(180, 115, "left", True, locate_target=lambda: None)
            except TargetVanishedError as exc:
                vanish_message = str(exc)
            assert "stale coordinates" in vanish_message, vanish_message
            assert vanish_platform.moves == [], vanish_platform.moves
            assert vanish_platform.button_events == [], vanish_platform.button_events
            checks["visibility_guard"] = {
                "ok": True,
                "rechecked_center": [rechecked.center_x, rechecked.center_y],
                "vanished_is_none": vanished is None,
                "moves_after_vanished": len(vanish_platform.moves),
                "buttons_after_vanished": len(vanish_platform.button_events),
            }

        # The snippet folder must be writable without administrator privileges.
        targets_error = ""
        targets_warnings: list[str] = []
        target_dir: Path | None = None
        try:
            target_dir, targets_warnings = _prepare_writable_targets_directory()
            targets_ok = True
        except OSError as exc:
            targets_ok = False
            targets_error = str(exc)
        checks["targets_directory"] = {
            "ok": targets_ok,
            "path": str(target_dir) if target_dir is not None else "",
            "preferred": str(TARGETS_DIR),
            "warnings": targets_warnings,
            "error": targets_error,
        }
        assert targets_ok, f"No writable targets directory: {targets_error}"

        checks["icon_bundled"] = (ASSETS_DIR / "app.ico").is_file()
        checks["keyboard_imported"] = keyboard is not None
        checks["opencv_version"] = cv2.__version__
        checks["pillow_version"] = Image.__version__
        checks["pyautogui_failsafe"] = bool(pyautogui.FAILSAFE)
        own_integrity = get_current_integrity_level()
        checks["input_backend"] = {
            "kind": "Win32 SendInput (glide MOVE|ABSOLUTE + buttons)",
            "platform": sys.platform,
            "input_struct_size": (
                ctypes.sizeof(_INPUT) if sys.platform == "win32" else None
            ),
            "process_integrity": integrity_level_name(own_integrity),
            "process_integrity_rid": own_integrity,
            "uipi_risk": (
                own_integrity is not None and own_integrity < INTEGRITY_MEDIUM_RID
            ),
        }
        assert checks["icon_bundled"], "bundled icon asset is missing"
        assert checks["keyboard_imported"], "keyboard library failed to import"
        assert checks["pyautogui_failsafe"], "PyAutoGUI failsafe is disabled"
        report["ok"] = True
    except Exception as exc:
        report["ok"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()

    try:
        destination = Path(report_path).expanduser().resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as exc:
        report["ok"] = False
        report["report_write_error"] = str(exc)
        return 1
    return 0 if report["ok"] else 1


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--self-test":
        return _run_self_test(Path(sys.argv[2]))
    try:
        ctk.set_appearance_mode("dark")
        app = VexClickApp()
        app.mainloop()
        return 0
    except Exception as exc:
        details = traceback.format_exc()
        saved_log = _write_crash_log(details)
        log_note = (
            f"Details were saved to:\n{saved_log}"
            if saved_log is not None
            else "A crash log could not be written."
        )
        try:
            if sys.platform == "win32":
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"{APP_NAME} could not start.\n\n{exc}\n\n"
                    f"{log_note}",
                    APP_NAME,
                    0x10,
                )
            else:
                print(details, file=sys.stderr)
        except Exception:
            print(details, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
