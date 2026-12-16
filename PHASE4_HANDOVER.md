# SPIDEY Phase 4 — Handover Notes

**Branch:** `phase4-x11`  
**Base preservation tag:** `phase4-x11-pre-architecture-247c293`  
**Previous Copilot checkpoint:** `4fa64bc`  
**Runtime:** Ubuntu 24.04 · GNOME Shell 46 · Xorg (`DISPLAY=:0`, `2880×1800`) · PySide6 (`xcb`) · `libxcb-cursor0`

## What Changed Since `4fa64bc`
1. **`ubuntu_sky/x11_backend.py`**:
   - `X11WindowManager.activate_window()` now polls `self.connection.active_window() == window` (up to `1.0 s`) before returning `"verified"`, preventing false-positive focus reports.
2. **`ubuntu_sky/desktop_tools.py`**:
   - `open_application` / `launch_application` now routes through `self.router.open_application(...)` when `self.router.native_desktop is not None` (X11 EWMH) as well as when `self.bridge.desktop_connected` is true, so already-open apps focus without launching duplicates.
   - `open_browser_tab` focuses an existing browser window via `self.router.switch_to_application(app_query="chrome", ...)` (or falls back to `open_url`) before `Ctrl+T` when a non-browser window is focused.
   - Concurrent read-only query threads (`spidey-read-*`) guard `fut.set_result(...)` with `if not fut.done()` and catch `InvalidStateError` so `emergency_stop()` cancellation never raises thread tracebacks.
3. **`poc/13_phase4_x11_live_acceptance.py`**:
   - Added end-to-end X11 + live `gemini-4-live` acceptance harness covering Calculator (`125×48`), Antigravity focus-without-duplicate, VS Code scratch, Chrome hyperlink click, YouTube/Google tab navigation, workspace switching, Chrome-to-editor multiline clipboard transfer, 20× keyboard/clipboard loop, `emergency_stop`, and Gemini Live reconnect.
4. **Documentation**:
   - Added `PHASE4_X11_REPORT.md` and `PHASE4_HANDOVER.md`; updated `REGRESSION_REPORT.md`, `TEST_REPORT.md`, `README.md`, and `CHANGELOG.md`.

## Verification Summary
- Isolated unit/component suite (`QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q`): **59 passed in 17.71s**.
- Syntax & diff hygiene (`py_compile`, `git diff --check`): **passed**.
- Native X11 PoC (`QT_QPA_PLATFORM=xcb .venv/bin/python ./poc/12_x11_native.py`): **passed**.
- X11 `2880×1800` screen capture benchmark: `~47.6 ms` grab + `~42.8 ms` `1280×800` JPEG encode (`~90 ms` total).
- Live X11 + `gemini-4-live` acceptance (`poc/13_phase4_x11_live_acceptance.py`): all 10 scenario groups verified across runs (note: GTK4 Calculator/Chrome timing can be sensitive to compositor focus settle under rapid back-to-back automation).

## Launching SPIDEY on X11
```bash
./run.sh
```
(Or `spidey` from anywhere; `QT_QPA_PLATFORM=xcb` is selected automatically under Xorg.)
