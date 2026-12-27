# VexClick

A dark-mode Windows desktop tool that watches the screen for reference images
and clicks the best match automatically. VexClick runs as a **standard user by
default — its manifest is `asInvoker` and it never forces a UAC prompt**.

Image matching uses OpenCV. Pointer movement **and** mouse buttons use the
Win32 **`SendInput`** API (version 1.0.1). The manifest stays `asInvoker`.

![VexClick dashboard after finding and clicking a target](docs/dashboard.png)

## Fixed in 1.0.1 — interact while the target is still visible

The 1.2.0 loop detected a short-lived target (the purple finger **x2** bubble in
Roblox) but moved the pointer too late: by then the bubble had already
disappeared and the click landed on empty space. Two things caused the delay:

- every detection correlated the full screen **twice** (`pyautogui.locate` for
  a presence check, then a second `cv2.matchTemplate` to find the peak), and
- the whole click sequence then started from those old match coordinates.

On the 3840 × 1080 virtual desktop here, a 1.2.0 hit took ~100 ms to capture
plus ~610–640 ms of double correlation before the pointer could move, and the
glide/wobble added ~300 ms before the button went down. The bubble does not
live that long.

1.0.1 keeps the same OpenCV `TM_CCOEFF_NORMED` colour-template recognition and
confidence threshold, but each template is scored in **one** pass. A hit is
only a candidate: it is re-localized with a **brand-new capture** of the matched
area (the match rectangle + 64 px) immediately before any movement, and the
freshly measured centre is what gets clicked. The check runs again after the
glide and immediately before the button down. If the target is gone, the stale
coordinates are discarded and scanning continues at once — the pointer is not
moved towards the old spot. If the target has drifted a little, the clicker
re-aims at the new centre. Disappearance is never awaited; it can only cancel a
click, never enable one. After the click the scanner resumes immediately: the
configured post-click delay is a minimum gap between clicks, not a pause in
watching the screen.

### Follow-up fix: why the fresh-capture warning still appeared

After 1.0.1 the Activity Log could still show “Target at (…) is no longer
visible in the fresh capture — stale coordinates discarded; rescanning now.”
The initial match and the verification used the same pixels, monitor and
scale (checked against the real Win32 capture), so this was not a coordinate
mismatch: the screenshot had simply gone stale while detection was running.

- one full-resolution `TM_CCOEFF_NORMED` pass for one 178×174 template on the
  3840×1080 desktop costs ~0.17 s; with the six x2 screenshots loaded a scan
  measured ~1.03 s (plus ~55 ms capture) before the fresh confirmation ran;
- a match seen while the post-click cooldown was still running was held until
  the cooldown ended and only then confirmed, ageing it further;
- the fresh confirmation re-scored every loaded template in the local window,
  although only the winning template needs to be confirmed.

The follow-up changes:

- On large frames `find_best_match()` first runs a quarter-size correlation to
  propose up to 8 candidate areas per template, then scores only those areas
  at full resolution. The returned score and threshold are still the exact
  full-resolution `TM_CCOEFF_NORMED` value. Six x2 templates on a 1920×1080
  frame: ~612 ms → ~70 ms; on the 3840×1080 desktop: ~1035 ms → ~130 ms.
  Small frames keep the direct full-resolution pass.
- Fresh confirmation re-scores only the template that produced the candidate.
- A match found during the cooldown is skipped and the screen keeps being
  scanned at the scan interval; it is never held and confirmed after the wait.
- If the local ±64 px confirmation misses, VexClick immediately takes one new
  full-frame capture and re-locates the target. If it is still on screen
  elsewhere, its **new** centre is confirmed and used instead of logging
  “stale” and waiting for another loop. If it really is gone, nothing moves.

### Follow-up: hover highlight made the fresh verification reject a visible target

After the latency fix the pointer was arriving correctly, but the click could
still be cancelled by the visibility guard.  Reproduced live with the in-game
Shop button: before the move the template matched at 1.000; with the cursor
resting on the button its hover highlight/scale changed the pixels and the
same template correlated at only ~0.35–0.49 — below the user’s 0.80 detection
threshold.  The fresh verification therefore concluded “no longer visible in
the fresh capture” and threw away valid coordinates **without ever sending
DOWN**, even though the highlighted button was still on screen and clickable.

The fix keeps the fresh-capture check and the strict detection threshold:

- Detection of a new target still uses the full user confidence.  Only the
  confirmation of an already detected candidate after the pointer arrives uses
  a lower hover floor: `min(confidence, max(0.30, confidence * 0.40))`.  The
  same template must still match the fresh local capture.
- If the fresh match only shifts a few pixels (hover bob) but the cursor is
  already inside the central half of the new match box, VexClick accepts the
  verified pointer position and presses without another 225 ms corrective
  glide.
- A final 1 px hover nudge-return is sent immediately before button DOWN (no
  sleep) so the game sees fresh mouse movement right before the press.
- After button UP a fresh post-click probe reports the **Click execution
  result** (“target no longer visible … visual reaction observed” or “target
  still visible … no visible reaction yet”).  A successful `SendInput` return
  is never treated as proof that Roblox handled the click.
- Detailed stage logging now includes DOWN/UP flags, the cursor at the press,
  `GetAsyncKeyState` button state and the foreground window.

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

- Version **1.0.1**, 64-bit Windows, **79,285,373 bytes**.
- Standard-user manifest: `asInvoker`, `uiAccess="false"`.
- SHA-256:
  `A27DC7ED654A06C3F821C5A985B1B720D4EE293B2BCFBF34378097066C64AF22`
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
pyautogui (kept only for its top-left-corner fail-safe; template matching is
direct OpenCV and movement/clicks are SendInput).

### Rebuild and health check

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\build.bat
.\dist\VexClick.exe --self-test .\selftest.json
```

The headless self-test moves no real mouse. It checks template matching, the
engine click stage, the `SendInput` glide-move/wobble/button contract, the
repeat-click approach, the UIPI gate, the new visibility guard (a fresh local
capture re-finds the target, a vanished target is not clicked, no move/button
event happens for it), bundled assets, writable snippet folder, the fail-safe,
and reports process integrity (`input_backend`). A Low-integrity run still
passes the code checks but reports `uipi_risk: true`.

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
| Post-click delay | 0.50 s | Minimum gap between clicks (0–60 s). Scanning continues while it elapses. |
| Button hold | 0.10 s | Time between `SendInput` button down and up (0.02–1.00 s). |
| Smooth mouse move / Relative nudge | on | Kept for UI compatibility; the 15-step glide and 1 px wobble always run. |
| Search area | Full desktop | Whole virtual desktop or a validated custom rectangle. |

## Clicking pipeline (1.0.1)

```text
full-screen capture (Win32 BitBlt, BGR)
  → one OpenCV TM_CCOEFF_NORMED pass per template → best peak ≥ threshold
  → FRESH confirmation capture of the matched area + 64 px (one immediate look)
      → gone: discard the stale match, move nothing, continue scanning at once
      → visible: use the freshly measured centre (drift allowed up to 64 px)
  → refuse early if the window under that point has higher integrity (InputBlockedError)
  → foreground that window; verify GetForegroundWindow (TargetFocusError otherwise)
  → fresh visibility probe again (focusing the window may have taken time)
  → SendInput glide: 15 MOUSEEVENTF_MOVE|ABSOLUTE|VIRTUALDESK moves, 0.015 s each
      (+ 8 px approach in 5 steps when the pointer already rests on the target)
  → GetCursorPos check: within 1 px of the fresh centre (CursorMoveError otherwise)
  → fresh probe after the glide: gone → no button event; drifted → re-aim (max 2 corrections)
  → wobble: SendInput move to x±1 then back to x, 0.02 s + 0.05 s hover; cursor re-checked
  → fresh probe immediately before the button
  → SendInput button down → hold (Button hold) → button up
  → log "Click sent … application handling not verified"
  → immediately continue scanning (post-click delay is only a minimum gap between clicks)
```

- `normalize_absolute_point()` maps virtual-desktop pixel coordinates (including
  negative multi-monitor coordinates) to the 0..65535 absolute range.
- The match is never treated as proof that the target is still visible: every
  pointer-moving step is preceded by a new local capture. A target that
  disappears mid-approach raises `TargetVanishedError` *before* any button
  event; the engine logs that the stale coordinates were discarded and
  immediately resumes scanning (it no longer stops with `Error — see log`).
- `confirm_match_visible()` accepts only the fresh local frame (or, for
  injected capture functions and the self-test, a full frame that is cropped
  exactly to the requested window); all returned coordinates are absolute
  screen pixels.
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

- Every loaded target is checked; the highest score at/above the threshold wins.
- Images under 8×8 px and nearly uniform images are rejected when added.
- Targets larger than the search area are skipped with a warning.
- "Not visible" is simply no template scoring at/above the threshold in the
  fresh frame.
- Targets match at native pixel size via normalized colour correlation
  (`cv2.TM_CCOEFF_NORMED`). On large frames (≥ 1.2 Mpx) a quarter-size pass
  proposes up to 8 candidate areas per template and only those are scored at
  full resolution; the returned score is the exact full-resolution value.
  Small frames use the straight full-resolution pass. There is no PyScreeze
  presence pass any more.
- A hit must pass the fresh-visibility check: a new capture of the match
  rectangle + 64 px must still contain the target.  Detection is strict (full
  user confidence); confirming an already detected target after the cursor
  arrives uses the hover-tolerant floor `max(0.30, confidence * 0.40)` because
  the hover highlight can lower correlation sharply.  Present → use the
  freshly measured centre (the bubble may drift). If the local window misses,
  one immediate fresh full-frame re-lookup re-localises the target and uses
  the NEW centre; if it really is gone → stale coordinates discarded, no
  pointer move.
- Scan interval is the wait after a miss; post-click delay is the minimum gap
  between clicks. A match seen during the cooldown is skipped and scanning
  continues; it is never held and confirmed after the wait. Capture and
  matching time add to the cycle.
- Fresh confirmation re-scores only the template that produced the candidate.
- `capture_region_bgr()` copies only the requested region with Win32
  `BitBlt`/`GetDIBits` (a few ms for a verification window, ~70 ms for the
  whole virtual desktop here) and falls back to Pillow if that path fails.

## Troubleshooting

- **`InputBlockedError` / UIPI in the log:** integrity problem; use a Medium
  copy, or run as administrator if the target is elevated. See above.
- **`CursorMoveError`:** the `SendInput` move did not leave the pointer at the
  match point (or GetCursorPos was blocked). No button was pressed. Check that
  nothing else is fighting the cursor and that the target window is foreground.
- **`TargetFocusError`:** the window could not be made foreground; nothing was
  clicked.
- **Shop / Index / x2 bubble do nothing but Roblox's pause menu works:** upgrade
  to 1.2.0 or later — 1.1.0 used `SetCursorPos` which Roblox's game UI ignores.
- **Target disappears before the click is executed:** the log reports "stale
  coordinates discarded; rescanning now". This is an ordinary race for a
  short-lived button: nothing was clicked for that capture and scanning
  continues immediately. It is not an error and never moves to the old spot.
- **Target not found:** recapture at the current resolution/scaling and ensure
  the search area covers it.
- **Focus stolen by the user:** VexClick re-checks for each click. The target
  window must be made foreground successfully before any button is sent.

## Project layout

```text
VexClick/
├── main.py                    # GUI, matcher, Win32 SendInput backend, clicker, engine
├── dist/VexClick.exe          # 1.0.1 build (Low-labelled in this workspace)
├── run_normal_integrity.bat   # starts %LOCALAPPDATA%\VexClick\VexClick.exe (Medium)
├── VexClick.spec, build.bat   # PyInstaller one-file recipe
├── requirements.txt / requirements-build.txt
├── run.bat                    # source-mode launcher (venv)
├── packaging/version_info.txt # 1.0.1.0
├── assets/, docs/dashboard.png
├── tests/ test_core.py, test_gui.py, gui_scenarios.py,
│          test_visibility_freshness.py, fixtures/ (real x2 bubble screenshots)
└── _artifacts/                # live diagnostics, logs and screenshots (git-ignored)
```

## Tests and verification

```powershell
.venv\Scripts\python.exe -m pytest tests -q
```

**98 passed** (65 original core + 23 visibility tests + 10 GUI scenarios in
fresh processes). The new file `tests/test_visibility_freshness.py` pins the
1.0.1 behaviour:

- the real purple finger **x2** screenshot (`tests/fixtures/`) matches at
  (1303, 396) with score 0.6347 and is re-localized 13 px right / 9 px down
  from a brand-new local capture;
- a fresh capture where the bubble was painted out returns `None`; the engine
  then calls no clicker and (on the next scan) logs "stale coordinates
  discarded", keeping running;
- when the target moved between the scan and the confirmation capture, the
  engine clicks the fresh centre (550, 410), never the old one (590, 360);
- a target that stays visible is clicked without any disappearance wait;
- the clicker guard aborts before any move when the probe returns `None`,
  aborts after the glide with no button event when the target vanishes, and
  re-aims to the freshly measured point when the target drifted;
- a real-time replay in which the bubble is visible for only 1.0 s: the first
  pointer move happens at ~0.2 s and the button down at ~0.52 s, both while the
  bubble is on screen.
- an end-to-end real-screen replay (real Win32 GDI capture, six real templates,
  real engine and clicker with a recording input platform, x2 window visible
  for only 0.75 s): first move at 235 ms, button down at 555 ms, button up at
  656 ms — the target at centre (1166, 481) was clicked while visible.
- six real x2 templates on a 1920×1080 frame still pick the same exact best
  match (alt4 at centre (966, 521), score 0.6364) and the short-lived replay
  (visible only 0.75 s) now clicks at ~0.06 s move / ~0.37 s button down;
  forcing the old full six-template scan misses that 0.75 s window and loops;
- a target that moved beyond the ±64 px verification window is immediately
  re-localized by a fresh full-frame lookup and clicked at its new centre
  (930, 620), not the old one (590, 360);
- after a click, a target that stays visible for only a moment during the
  cooldown is skipped rather than held, aged and confirmed after a wait; no
  stale-coordinates warning is produced.
- clean-versus-hover Shop crops pin the false disappearance: strict 0.80
  detection returns `None` on the hovered capture, while
  `hover_confirmation_confidence(0.80)` + a fresh local confirmation accepts
  the same still-visible button.
- guard tests verify the small-hover-drift path, DOWN/UP detail logs,
  `GetAsyncKeyState` state, and both post-click result messages.

Local before/after evidence (not committed, git-ignored): the scripts
`_artifacts/replay_visible_click.py` and `_artifacts/replay_baseline_visible.py`
replay the same 1920×1080 bubble screenshot against the fixed code and the
pre-fix `git HEAD` code. New: first move ~0.20 s, button down ~0.52 s. Old:
first move ~353 ms, button down ~655 ms (with an in-memory capture; a real
3840×1080 frame adds ~100 ms capture and the old double correlation was
~610–640 ms instead of the new ~310–325 ms).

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

Previous (1.2.0) frozen exe self-tests:

- `%LOCALAPPDATA%\VexClick\VexClick.exe` → `ok: true`, version 1.2.0,
  integrity `Medium (0x2000)`, `uipi_risk: false`, backend
  `Win32 SendInput (glide MOVE|ABSOLUTE + buttons)`.
- `dist\VexClick.exe` (in-place) → `ok: true`, Low (0x1000), `uipi_risk: true`.

1.0.1 rebuild self-tests (current):

- `%LOCALAPPDATA%\VexClick\VexClick.exe` → `ok: true`, version 1.0.1,
  frozen, integrity `Medium (0x2000)`, `uipi_risk: false`, and
  `visibility_guard: {ok: true, rechecked_center: [180, 115],
  vanished_is_none: true, moves_after_vanished: 0,
  buttons_after_vanished: 0}`.
- `dist\VexClick.exe` → `ok: true`, version 1.0.1, Low (0x1000),
  `uipi_risk: true`; same visibility-guard result.
- Both files SHA-256
  `A27DC7ED654A06C3F821C5A985B1B720D4EE293B2BCFBF34378097066C64AF22`
  (79,285,373 bytes).

The visibility bug was verified by replay of the real x2 screenshot (the
pointer is recorded by a fake platform, so the live cursor was not moved).
The actual Roblox client was not clicked during this verification because a
game was in active use on the desktop; the frozen exe was checked with its
headless `--self-test` only.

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
