# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the portable, single-file VexClick build.

Rebuild with:
    .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean VexClick.spec

The executable is windowed (no console) and extracts its Python runtime into a
temporary ``_MEI...`` folder in the current working directory.  A relative
runtime_tmpdir keeps the portable build independent of restricted/misconfigured
system TEMP folders; double-clicking the exe from its own writable folder is the
normal way to launch it.
"""

from PyInstaller.utils.hooks import collect_all

datas = [("assets", "assets")]
binaries = []
hiddenimports = [
    # Dynamically/conditionally imported Windows backends.
    "keyboard._winkeyboard",
    "keyboard._winmouse",
    "pyautogui._pyautogui_win",
    "pyscreeze",
    "mouseinfo",
    "pytweening",
    "pygetwindow",
    "PIL._tkinter_finder",
]

# CustomTkinter loads its theme JSON and font files at runtime.  PyInstaller's
# standard hook collects data files; collect_all also keeps every submodule.
ctk_datas, ctk_binaries, ctk_hiddenimports = collect_all("customtkinter")
datas += ctk_datas
binaries += ctk_binaries
hiddenimports += ctk_hiddenimports


a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="VexClick",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=".",
    console=False,
    # Standard-user executable: never request UAC elevation / uiAccess.
    uac_admin=False,
    uac_uiaccess=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version="packaging/version_info.txt",
    icon=["assets/app.ico"],
)
