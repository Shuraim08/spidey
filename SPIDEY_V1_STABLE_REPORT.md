# SPIDEY v1.0 Stable Report

**Release Classification:** `RELEASE CANDIDATE — HUMAN VERIFICATION REQUIRED`  
**Environment:** Ubuntu 24.04 · GNOME Shell 46 · Xorg (`DISPLAY=:0`, `2880×1800`) · Intel Core i7 MacBook Pro A1398 · Python 3.12.3 · `gemini-4-live`

## 1. Original Failures & Confirmed Root Causes
1. **Startup `desktop_control=False` / `screen_sharing=False`:** `allow_desktop_control` was persisted `false` in `~/.config/ubuntu-sky/config.json`, `screen_stream_on_start` defaulted `False` in `SkyConfig`, and UI toggles did not persist consistently.
2. **Browser bridge disconnect (`browser_bridge=False`) & refusals:** `DesktopBridgeServer._handle_browser_client` ignored `tabs_snapshot` before `hello`, and `browser_query` / `switch_to_tab` returned `"unavailable"` when disconnected instead of using native X11 visual interaction.
3. **Device input refusal (`Physical user pointer takeover detected` / `CHAT_ONLY` / `OPEN_APP`):** `_step_cursor` was never reset in `set_turn_context()`, partial voice transcriptions fell into `CHAT_ONLY`, and `OPEN_APP` forbade `click_at`/`type_text`/`open_browser_tab`.
4. **Voice barge-in cancelling desktop automation:** `trigger_barge_in()` incremented `_cancel_gen` and `handle_vad_event()` called `executor.interrupt("voice_barge_in")`, killing active desktop tools on speech/noise overlap.
5. **Stale Gemini capabilities:** Toggling permissions mid-session or reconnecting did not push refreshed runtime capability state.

## 2. Architectural & Implementation Corrections
- **Centralized `CapabilityRegistry` (`ubuntu_sky/capabilities.py`)**: Single authoritative runtime state shared by `SpideyApp`, `GeminiLiveSessionManager`, `FloatingSkyWindow`, and `spidey status`/`spidey doctor`.
- **Native X11 Primary Visual Execution (`ubuntu_sky/x11_backend.py`, `ubuntu_sky/atspi_helper.py`, `ubuntu_sky/desktop_tools.py`)**: Distance-scaled cubic-eased `move_smooth` (`~240–580 ms`), `X11WindowManager.window_geometry` + `close_window`/`minimize_window`/`maximize_window`, AT-SPI2 dynamic target location for Chrome `+` new-tab, Chrome address bar, and GNOME Overview search results, plus automatic native visual fallbacks when optional bridges are disconnected.
- **Audio & Task Separation (`ubuntu_sky/security.py`, `ubuntu_sky/gemini_live.py`)**: Speech barge-in flushes playback and pauses task metadata without cancelling active desktop execution; only explicit stop/pause or Emergency STOP cancels tools.
- **Expanded JARVIS × Spider-Man UI & Diagnostics (`ubuntu_sky/ui.py`, `bin/spidey`)**: Added live capability telemetry strip, active-task progress banner, and `spidey doctor`.

## 3. Remaining Limitations
- Human microphone voice acceptance (`TEST 10` real room ambient noise & `TEST 13` real personal ChatGPT → Antigravity voice workflow) requires live user participation and is marked `HUMAN VERIFICATION REQUIRED`.
- Wayland backend is preserved (`tests/test_v1_release_gate.py`, `tests/test_phase3_desktop_and_security.py`) but not re-executed live on a Wayland session during X11 Phase 4/v1.0 testing.
