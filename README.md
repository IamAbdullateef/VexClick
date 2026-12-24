# VexClick

A dark-mode Windows desktop tool that watches the screen for reference images
and clicks the best match automatically. VexClick runs as a **standard user by
default — its manifest is `asInvoker` and it never forces a UAC prompt**.

Image matching uses OpenCV. Pointer movement **and** mouse buttons now use the
Win32 **`SendInput`** API (version 1.2.0). The manifest stays `asInvoker`.

![VexClick dashboard after finding and clicking a target](docs/dashboard.png)

## The "cursor moves but Roblox ignores the click" root causes

Three independent input-layer problems were found and fixed. The original
implementation moved the cursor with PyAutoGUI (`SetCursorPos`) and pressed
buttons with PyAutoGUI's `mouse_event()` wrappers.

### 1. Roblox's game UI is a Raw Input consumer (fixed in 1.2.0)

`SetCursorPos` changes the OS cursor, but it does **not** generate mouse input in
Roblox's Raw Input (`WM_INPUT`) stream. The OS cursor visibly arrived at the
match point and `GetCursorPos` could verify it, yet Roblox's game UI never saw
that input. Roblox's native CoreGui (the pause menu / Resume) still reacted
because it uses ordinary cursor hit-testing — which is what made the bug look
intermittent.

Proof (Medium integrity, same Roblox client):

- With a `SetCursorPos` glide, clicking the game's Shop button did **not** open
  it; the floating purple `x2` bubble (`Screenshot_1.png`) stayed visible.
- Moving the pointer with **`SendInput MOUSEEVENTF_MOVE|ABSOLUTE`** events over
  the virtual desktop and then clicking opened the Shop; the Shop's X button
  (also clicked by the new clicker) closed it.
- The real `x2` bubble was caught live at (613, 341); the new clicker's 15-step
  `SendInput` move + click made the bubble disappear and the character changed
  state (buffer applied). This is the user's actual `Screenshot_1.png` target.

Every pointer move in 1.2.0 is now a real `SendInput` absolute move over the
whole virtual desktop (`MOUSEEVENTF_MOVE|MOUSEEVENTF_ABSOLUTE|MOUSEEVENTF_VIRTUALDESK`,
coordinates normalised 0..65535 after mapping physical virtual-screen pixels).

### 2. Low integrity vs. Roblox's Medium integrity (fixed in 1.1.0)

The `D:\DSH` workspace carries an inherited NTFS *Low mandatory integrity
label*. Both launchers inherited it:

```text
D:\DSH\VexClick\dist\VexClick.exe            Low (0x1000)
D:\DSH\VexClick\.venv\Scripts\python.exe     Low (0x1000)
RobloxPlayerBeta.exe                         Medium (0x2000)
```

Windows UIPI silently drops mouse-button input from a lower-integrity process
to a higher-integrity window. `SetCursorPos` still moved the pointer while
VexClick's own Low window was foreground. The original `mouse_event()` call
returns `void`, so the failure was invisible. Reproduced: a Low-integrity
`SendInput` click on Roblox's pause-menu Resume button leaves the menu open;
at Medium it closes. A Low process's `SetCursorPos` also fails (error 5) while
Roblox is foreground.

VexClick now reads the integrity of the window under the match point before
moving, refuses with an explanatory `InputBlockedError` (`Windows UIPI can block
clicking …`) and never claims a click it did not send. Running as administrator
(High) or running a Medium-integrity copy avoids the block. **You ran 1.1.0 as
administrator (High, 0x3000), so this layer was already satisfied in your log.**

### 3. Activating an inactive window eats the first click (fixed in 1.1.0)

While a non-Roblox window was foreground, Windows used the first click merely to
activate Roblox; the button never received it. VexClick now makes the window
under the target point foreground (with `AttachThreadInput` fallback) and
verifies the foreground changed before moving the pointer.

### About the `CursorMoveError` in your log

The log showed: requested (803, 666), actual (866, 688) after the glide, no
button pressed. Cursor verification did its job: it stopped before clicking at
the wrong place. We instrumented it further at Medium integrity:

- `GetCursorPos` returned the exact requested pixel after every single
  `SetCursorPos` call, and after delays of 0, 10, 30, 60, 120, 250 and 600 ms,
  from several start points (including the exact (803, 666) point).
- `GetClipCursor` covered the full desktop; the cursor showed normal hide/show
  behaviour (hidden in the 3D view, visible over UI); there was no centre lock
  or recentring in those measurements.
- Roblox's window was maximized-windowed at that time (`WINDOWSCLIENT`,
  client origin (0,23), client 1920×1009) and screenshots/capture coordinates
  were in the same physical 1920×1080 space. DPI awareness is set before
  Tk/Pillow/PyAutoGUI and the display is 100 %.

We could **not reproduce the 63×22 px offset at Medium integrity**; after the
switch to `SendInput` moves, the real clicker verified (613, 341) and clicked
the bubble, and the Shop test verified (1465, 168 → cursor 1465, 167 within the
1 px tolerance). No verification was relaxed or disabled. What is certain is
that the old path used `SetCursorPos` while the foreground window/input state
was changing, which is exactly where Roblox's Raw Input handling differs; the
new path no longer depends on that API for movement. If a cursor mismatch
recurs, the `CursorMoveError` still fires before any button event and prints
the requested/actual coordinates.

### How to run at normal (Medium) integrity in this workspace

- **Use the working copy:** `%LOCALAPPDATA%\VexClick\VexClick.exe`
  (`run_normal_integrity.bat` starts it). Its self-test reports
  `process_integrity_rid: 8192` and `uipi_risk: false`.
- Copy `dist\VexClick.exe` to any ordinary folder and run it there, or
- clear the label from an elevated prompt:
  `icacls "D:\DSH\VexClick" /setintegritylevel Medium /T`, or
- right-click → Run as administrator (that also worked for you; the log confirms
  `High (0x3000)`).

Roblox's Terms of Use may restrict automating gameplay; only use VexClick where
the game and local law allow it. It is not a kernel driver, service, or exploit.

## Download and run

A single-file Windows executable is built locally at
[`dist/VexClick.exe`](dist/VexClick.exe):

- Version **1.2.0**, 64-bit Windows, **79,269,196 bytes**.
- Standard-user manifest: `asInvoker`, `uiAccess="false"`.
- SHA-256:
  `BEAD4FC1F79EF8D471BCE1D275FF420CB73FFDED816EC531F111A584D213B29D`
- The portable one-file build extracts its Python runtime into `_MEI...` in the
  current working directory and removes it on exit. Launch it from a writable
  folder.
- `dist/` and `_artifacts/` are git-ignored; `_artifacts/` holds local run
  evidence and live-test scripts.

SHA-256 of the Medium copy is identical to the dist build (the file content is
the same; only the folder's integrity label differs).

### Run from source

The included `.venv` is installed. **Inside this workspace the venv launcher is
Low integrity**, so source runs hit the same UIPI refusal; use the working exe,
fix the label, or run from a normal folder:

```powershell
.venv\Scripts\python.exe main.py
```

For a fresh checkout outside a Low-labelled folder:

```powershell
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe main.py
```

Runtime dependencies: customtkinter, keyboard, numpy, opencv-python, pillow,
pyautogui (now used for template `locate`/`size` and the fail-safe, not for
movement or clicks).

### Rebuild and health check

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\build.bat
.\dist\VexClick.exe --self-test .\selftest.json
```

The headless self-test moves no real mouse. It checks template matching, the
engine click stage, the `SendInput` glide-move/wobble/button contract, the
repeat-click approach, the UIPI gate, bundled assets, writable snippet folder,
the fail-safe, and reports process integrity (`input_backend`). A Low-integrity
run still passes the code checks but reports `uipi_risk: true`.

## Quick start

1. **Add images** to load PNG/JPG/JPEG targets, or **Capture snippet** and drag
   over the screen element to click.
2. Adjust confidence (default 0.80), click action (Left / Right / Double), scan
   interval (0.10 s), post-click delay (0.50 s), button hold (0.10 s), smooth
   movement, relative nudge, search area.
3. **Start (F6)**. Status becomes `Scanning...`; on a match the log reports the
   detected image, target-window focus, verified cursor, button down, button up
   and "Click sent" (status `Target Found — Click Sent`).
4. **Stop (F7)** or **Esc** (emergency stop).

## Settings

| Control | Default | Meaning |
| --- | --- | --- |
| Match confidence | 0.80 | OpenCV correlation threshold (0.50–1.00). |
| Click action | Left Click | Left Click, Right Click, or Double Click. |
| Scan interval | 0.10 s | Wait after a scan that found nothing. |
| Post-click delay | 0.50 s | Cooldown after a click (0–60 s): the delay between clicks. |
| Button hold | 0.10 s | Time between `SendInput` button down and up (0.02–1.00 s). |
| Smooth mouse move / Relative nudge | on | Kept for UI compatibility; the 15-step glide and 1 px wobble always run. |
| Search area | Full desktop | Whole virtual desktop or a validated custom rectangle. |

## Clicking pipeline (1.2.0)

```text
OpenCV match at physical screen pixel (x, y)
  → refuse early if the window under (x, y) has higher integrity (InputBlockedError)
  → foreground that window; verify GetForegroundWindow (TargetFocusError otherwise)
  → SendInput glide: 15 MOUSEEVENTF_MOVE|ABSOLUTE|VIRTUALDESK moves, 0.015 s each
      (+ 8 px approach in 5 steps when the pointer already rests on the target)
  → GetCursorPos check: within 1 px of (x, y) (CursorMoveError otherwise)
  → wobble: SendInput move to x±1 then back to x, 0.02 s + 0.05 s hover; cursor re-checked
  → SendInput button down → hold (Button hold) → button up
  → log "Click sent … application handling not verified"
```

- `normalize_absolute_point()` maps virtual-desktop pixel coordinates (including
  negative multi-monitor coordinates) to the 0..65535 absolute range.
- Double Click repeats down/hold/up twice with an 80 ms gap.
- A single click sends one down and one up. The up event is sent in `finally`
  if the hold sleep is interrupted. If the down fails, no up is sent.
- The PyAutoGUI fail-safe (top-left corner) is checked around the moves; the
  engine still reports `Emergency stop`.
- The engine stops on any integrity, focus, cursor or `SendInput` error instead
  of clicking at the wrong place.

## Window focus, integrity, fullscreen, DPI

- Target window = top-level window under the match point via `WindowFromPoint`
  + `GetAncestor(GA_ROOT)`; must be foreground before the move.
- Roblox's native CoreGui and its game UI were both exercised at Medium
  integrity in the borderless windowed/maximized client (`WINDOWSCLIENT`,
  client origin (0,23), 1920×1009). A previous fullscreen session was also
  verified earlier for CoreGui Resume.
- Exclusive fullscreen was not exercised; borderless/windowed is recommended.
- Process is system-DPI aware before Tk/Pillow/PyAutoGUI; display scale here
  was 100 %, so captured pixels == physical screen pixels. All matching and
  pointer coordinates are physical virtual-screen pixels; `WindowFromPoint`
  uses the same space.

## File locations

- Source snippets: `targets` beside `main.py`.
- Frozen snippets: `%LOCALAPPDATA%\VexClick\targets` (fallbacks: Documents,
  Pictures, temp; write-tested, failures logged).
- crash.log: `%LOCALAPPDATA%\VexClick\crash.log` when frozen, beside main.py
  from source; temp fallback.
- Working exe copy: `%LOCALAPPDATA%\VexClick\VexClick.exe`.

## Hotkeys and safety

| Key | Action |
| --- | --- |
| F6 | Start scanning and clicking |
| F7 | Stop after the current step |
| Esc | Emergency stop, or cancel an open capture overlay |

Global hotkeys use the `keyboard` library; the same shortcuts are Tk bindings
while VexClick has focus. `pyautogui.FAILSAFE` remains True; a third consecutive
capture failure stops the run; Start/Stop are ignored while an overlay is open;
Esc cancels it.

## How matching works

- Targets match at native pixel size via normalized colour correlation
  (`cv2.TM_CCOEFF_NORMED`), after a PyAutoGUI `locate` presence check.
- Every loaded target is checked; the highest score at/above the threshold wins.
- Images under 8×8 px and nearly uniform images are rejected when added.
- Targets larger than the search area are skipped with a warning.
- `ImageNotFoundException` is the normal "not visible" case.
- Scan interval is the wait after a miss; post-click delay is the cooldown after
  a click. Capture and matching time add to the cycle.

## Troubleshooting

- **`InputBlockedError` / UIPI in the log:** integrity problem; use a Medium
  copy, or run as administrator if the target is elevated. See above.
- **`CursorMoveError`:** the `SendInput` move did not leave the pointer at the
  match point (or GetCursorPos was blocked). No button was pressed. Check that
  nothing else is fighting the cursor and that the target window is foreground.
- **`TargetFocusError`:** the window could not be made foreground; nothing was
  clicked.
- **Shop / Index / x2 bubble do nothing but Roblox's pause menu works:** upgrade
  to 1.2.0 — 1.1.0 used `SetCursorPos` which Roblox's game UI ignores.
- **Target not found:** recapture at the current resolution/scaling and ensure
  the search area covers it.
- **Focus stolen by the user:** VexClick re-checks for each click. The target
  window must be made foreground successfully before any button is sent.

## Project layout

```text
VexClick/
├── main.py                    # GUI, matcher, Win32 SendInput backend, clicker, engine
├── dist/VexClick.exe          # 1.2.0 build (Low-labelled in this workspace)
├── run_normal_integrity.bat   # starts %LOCALAPPDATA%\VexClick\VexClick.exe (Medium)
├── VexClick.spec, build.bat   # PyInstaller one-file recipe
├── requirements.txt / requirements-build.txt
├── run.bat                    # source-mode launcher (venv)
├── packaging/version_info.txt # 1.2.0.0
├── assets/, docs/dashboard.png
├── tests/ test_core.py, test_gui.py, gui_scenarios.py
└── _artifacts/                # live diagnostics, logs and screenshots (git-ignored)
```

## Tests and verification

```powershell
.venv\Scripts\python.exe -m pytest -q
```

**75 passed** (65 core + 10 GUI scenarios in fresh processes). Core tests
include: validation, matching, engine events, glide steps, cursor verification,
target activation, higher/unreadable-integrity refusal, `SendInput` failure
propagation, guaranteed button-up, configurable hold, stage logging, absolute
coordinate normalisation for multi-monitor virtual-screen round-trips, frozen
paths, and the packaged self-test contract.

Live checks at Medium integrity (base Python, source 1.2.0):

| Check | Result |
| --- | --- |
| Standard Tk window (1.2.0, Medium) | press/release/invoke received; clicker focused the inactive Tk window first |
| Roblox pause menu Resume (1.1.0, Medium) | menu closed, game resumed; also with inactive-window focus path |
| Game Shop button, SetCursorPos glide + SendInput click (1.1.0) | **did not open** |
| Game Shop button, SendInput MOVE glide + SendInput click (1.2.0) | **opened** the Shop (screenshot `_artifacts/live/sendmove_after_shop_click.png`) |
| Shop X button, new clicker | **closed** the Shop (1 px tolerance) |
| `Screenshot_1.png` x2 bubble (1.2.0) | matched 0.592 at (613, 341) → glide verified (613, 341) → click → bubble gone (score 0.30), character buff visual changed |
| Cursor diagnostics | `GetCursorPos` tracked every `SetCursorPos`/SendInput sample; no centre lock/recentring; clip = full desktop |
| Low `.venv` Python vs Roblox | UIPI refusal; new `InputBlockedError` message instead of silent loss |

Frozen exe self-tests:

- `%LOCALAPPDATA%\VexClick\VexClick.exe` → `ok: true`, version 1.2.0,
  integrity `Medium (0x2000)`, `uipi_risk: false`, backend
  `Win32 SendInput (glide MOVE|ABSOLUTE + buttons)`.
- `dist\VexClick.exe` (in-place) → `ok: true`, Low (0x1000), `uipi_risk: true`.

**Not verified or not supported:** exclusive fullscreen, a classic windowed
(non-maximized) Roblox layout, the user's exact High-integrity reproduction of
the 63×22 px cursor offset (could not be reproduced at Medium), or any
game-specific anti-cheat policy. No kernel driver, DLL injection, memory
access, or anti-cheat bypass is used.

## Notes and limits

- Pixel template matching only: no OCR, semantic AI, or multi-scale search.
- Settings are not persisted between launches.
- Automation may violate a game's terms; use only where allowed.
- **License:** MIT (see `LICENSE`).
