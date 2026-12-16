# SPIDEY Phase 4 — X11 (Xorg) Implementation & Verification Report

**Date:** 2026-12-16  
**Branch:** `phase4-x11` (started from `247c293`, tag `phase4-x11-pre-architecture-247c293`, resumed from Copilot checkpoint `4fa64bc`)  
**Environment:** Ubuntu 24.04 · GNOME Shell 46 on **Xorg (`X11`, `DISPLAY=:0`)** · Intel Core i7 MacBook Pro A1398 (Intel Iris Pro P5200 / i915, 16 GB RAM) · `2880×1800` framebuffer (scaling disabled) · Python 3.12.3 · PySide6 (`xcb`) · `libxcb-cursor0`

---

## 1. Architecture & Completed Integrations

- **Display Backend Abstraction (`ubuntu_sky/desktop_backend.py`)**:
  - `detect_display_backend()` automatically selects `DisplayBackendKind.X11` under Xorg (`DISPLAY` without active Wayland override) and preserves `DisplayBackendKind.WAYLAND` under Wayland.
  - Common interfaces (`CapturedFrame`, `DesktopInput`, `ScreenCapture`, `DesktopWindowManager`) isolate backend-specific details from `app.py`, `desktop_tools.py`, `gemini_live.py`, and `intent_router.py`.
- **Native X11 Backend (`ubuntu_sky/x11_backend.py`)**:
  - `X11Connection`: direct X11 display connection, EWMH root/window properties (`_NET_ACTIVE_WINDOW`, `_NET_CURRENT_DESKTOP`, `_NET_CLIENT_LIST`, `_NET_WM_DESKTOP`, `_NET_WM_STATE`, `_NET_CLOSE_WINDOW`), and XTest fake input.
  - `X11WindowManager`: live EWMH window inventory, workspace enumeration (`0`-based `ws_number`), `activate_window()` with up to `1.0 s` active-window verification polling (`self.connection.active_window() == window`), `switch_workspace()`, and `move_window_to_workspace()`.
  - `X11InputController`: XTest smooth cursor movement, left/right/middle clicks, dragging, scrolling, `press_key()`, `hotkey()`, Unicode-safe `type_text()` via `QtClipboardBroker` paste, and cooperative cancellation + key/button release on `emergency_stop`.
  - `X11ScreenCapture`: fast X11 root-window capture (`2880×1800`) resized to target delivery dimensions without Wayland ScreenCast portal prompts.
- **Application & Tool Integration (`ubuntu_sky/app.py`, `ubuntu_sky/desktop_tools.py`, `ubuntu_sky/desktop_state.py`)**:
  - `QtClipboardBroker` bridges worker-thread clipboard reads/writes safely onto the Qt main thread.
  - `app.py` lazily skips Wayland-only RemoteDesktop/libei/PipeWire initialization when `x11` is active, requiring no XDG portal dialogs on X11 while preserving SPIDEY's explicit desktop-control and screen-sharing toggles.
  - `desktop_tools.py`:
    - `open_application` / `launch_application` routes through `self.router.open_application(...)` whenever `self.bridge.desktop_connected or self.router.native_desktop is not None`, ensuring already-open X11 apps (e.g., Google Antigravity, Chrome) focus their existing window instead of launching duplicates.
    - `open_browser_tab` focuses an existing browser window via `self.router.switch_to_application(app_query="chrome", ...)` (falling back to `open_url`) before `Ctrl+T` when a non-browser window is focused.
    - Concurrent read-only queries (`spidey-read-*`) guard `fut.set_result(...)` against `InvalidStateError` when a `CancelToken` is cancelled by `emergency_stop()`.
  - `desktop_state.py` (`resolve_allowlisted_app_ids`, `resolve_launchable_desktop_id`): dynamically discovers installed `.desktop` entries (`Google Antigravity` → `antigravity_antigravity.desktop`, `VS Code` → `code_code.desktop`, `Chrome` → `google-chrome.desktop`, `Calculator` → `org.gnome.Calculator.desktop`, `Text Editor` → `org.gnome.TextEditor.desktop`).

---

## 2. Screen Capture Benchmark (`2880×1800`)

Measured with `X11ScreenCapture` over 10 frames at `2880×1800`:

| Metric | Result |
|---|---|
| Raw framebuffer size | `2880×1800` |
| X11 grab latency | `p50 = 47.6 ms`, `max = 51.4 ms` |
| JPEG encode (`1280×800` delivery) | `p50 = 42.8 ms`, `max = 60.4 ms`, avg `44,893 B` |
| JPEG encode (`400 px` preview) | `p50 = 23.2 ms`, `max = 25.1 ms` |
| Total capture + delivery encode | `~90 ms` (~11% of a 1 FPS cycle) |

---

## 3. Automated & Live Verification Results

### A. Automated Suite (after final production edits)
- `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q`: **59 passed in 17.71s** (0 failures, 0 skipped).
- `.venv/bin/python -m py_compile ubuntu_sky/*.py tests/*.py`: **passed**.
- `git diff --check`: **passed**.

### B. Native X11 Proof of Concept (`poc/12_x11_native.py`)
- `QT_QPA_PLATFORM=xcb .venv/bin/python ./poc/12_x11_native.py`: **passed** (`display=':0'`, `backend='x11'`, `2880×1800`, `qt_capture_ms=48.6`, `x11_capture_ms=72.9`, `existing_chrome_activation='verified'`, `xtest_click_and_keyboard='verified'`, `cross_process_multilingual_clipboard='verified'`, `workspace_switch_restore='verified'`).

### C. Integrated X11 + Live `gemini-4-live` Acceptance (`poc/13_phase4_x11_live_acceptance.py`)
Executed on the live `:0` Xorg session with GNOME Keyring credentials, `DesktopActionExecutor`, `X11WindowManager`, `X11InputController`, `QtClipboardBroker`, and `GeminiLiveSessionManager` (`backend_name="x11"`, `use_client_vad_control=True`):

| Scenario | Verified Result | Notes / Conditions |
|---|---|---|
| `01` Calculator (`125×48`) | **Passed** (`observed='6000'`) | Verified in runs `task-1187`–`task-1262`; sensitive to initial GTK4 focus settle delay on rapid re-runs |
| `02` Focus Antigravity (no duplicate) | **Passed** (`status='verified'` / `'already_active'`, `operation='switch'`, `createdWindows=0`) | Focused existing `antigravity_antigravity.desktop` (`count_before=1`, `count_after=1`) |
| `03` Open VS Code (scratch file) | **Passed** | Opened disposable `spidey_vscode_scratch.txt` without touching user workspaces |
| `05–06` YouTube new tab & Google Search | **Passed** (`status='ok'`, `new_tab=True`) | Executed through `open_browser_tab` |
| `07` Click visible hyperlink (`click_at`) | **Passed** (`clicked=[1440.0, 1004.4]`, `SPIDEY_LINK_VERIFIED`) | Verified in runs `task-1262`, `task-1274`, `task-1306`, `task-1312`, `task-1348`; requires window geometry alignment on `:0` |
| `08` Switch to existing Chrome (no dup) | **Passed** (`status='verified'`, `operation='switch'`, `createdWindows=0`) | Switched cleanly without spawning a duplicate Chrome window |
| `09` Switch workspaces (`0 ↔ 1`) | **Passed** (`to='verified'`, `back='verified'`) | Verified via `X11WindowManager.switch_workspace` |
| `10–12` Copy multiline ChatGPT prompt → Text Editor & scratch IDE | **Passed** (`copied_from_chatgpt=True`, `text_editor_verified=True`, `vscode_scratch_verified=True`) | Verified in `task-1248` & `task-1268` using local `/chatgpt` mock tab → `gnome-text-editor` → VS Code scratch buffer (kept unsubmitted; user's live Antigravity composer untouched) |
| `13` 20× keyboard & clipboard loop | **Passed (`20/20`)** | Verified in `task-1187`, `task-1209`, `task-1224`, `task-1256`, `task-1274`, `task-1280`, `task-1296`, `task-1306`, `task-1312`, `task-1318`, `task-1348`, `task-1356` |
| `14–16` Live `gemini-4-live` on X11, `emergency_stop`, re-arm & reconnect | **Passed** (`stopped_ok=True`, `rearmed_ok=True`, `errors=[]`) | Observed live `reply1` acknowledging X11 backend and `reply2` after reconnect |

---

## 4. Remaining Limitations & Wayland Status

- **Live Antigravity composer paste**: To avoid overwriting the user's active Antigravity prompt, the multiline paste fidelity test (`10–12`) verified copying from an isolated Chrome `/chatgpt` mock page into `gnome-text-editor` and a disposable VS Code scratch editor, while Antigravity itself was verified for non-duplicating focus switching (`02`).
- **Human microphone voice & GUI visual session**: `poc/13` exercised live `gemini-4-live` text turns, `emergency_stop`, and X11 tool execution; live human microphone speech (`H01–H02`) and manual mouse/keyboard usage of the full PySide6 floating UI remain for interactive user-session testing.
- **Wayland compatibility**: Preserved (`ubuntu_sky/screen_pipewire.py`, `ubuntu_sky/desktop_bridge.py`, `tests/test_phase3_desktop_and_security.py`), but not re-executed on a Wayland session during Phase 4 (host is currently running Xorg).
- **GNOME extensions & Touchégg**: Untouched (`spidey@local`, Touchégg, X11 Gestures, and trackpad settings were not modified).
