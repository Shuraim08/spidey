# SPIDEY Test & Verification Report

**Environment:** Ubuntu 24.04.5 LTS · GNOME Wayland (`wayland-0`) · GNOME Shell 46 · Intel Core i7 MacBook Pro · Python 3.12.3 · PipeWire 1.0.5 (`libspa-aec-webrtc.so`) · `libei` 1.2.1

## 0. Phase 3 Continuation Verification (2026-12-16)

| Test | Command | Result |
|---|---|---|
| Complete local unit/component suite | `.venv/bin/pytest -q` | **PASSED** (`42 passed`, `14.98s`) |
| Phase 3 unit/mocked IPC/security suite | `.venv/bin/pytest -q tests/test_phase3_desktop_and_security.py` | **PASSED** (`9 passed`, `4.46s`) |
| G02 nested GNOME Shell 46 scenario | `.venv/bin/python -u poc/09_gnome46_integration.py --only G02` | **PASSED** (Chrome MRU `10/10`, workspace override `10/10`, previous Chrome `10/10`, already-active `10/10`, minimized restore `1/1`, modal block `1/1`, maximized observed, ambiguity preserved) |
| Python PoC syntax | `.venv/bin/python -m py_compile poc/09_gnome46_integration.py` | **PASSED** |
| GNOME Shell service JS syntax | `node --check gnome_extension/spidey@local/desktopService.js` | **PASSED** |

**Scope:** G02 ran in a nested temporary GNOME Shell session and isolated Chrome profile. The original `G02_TRACE` was not present locally; the current scenario passed, so the historical failure's root cause remains unknown. The complete G01–G05/P01 PoC, logged-in Wayland session, live Chrome permissions/tab flow, live Gemini, live audio, and human conversation were not run in this continuation. Existing Phase 2 live results below are historical reports, not fresh verification.

## 1. Automated Unit & Component Tests (`pytest -v`)

Executed `.venv/bin/pytest -v` after final edits: **33 / 33 passed** (`10.47s`).

| Suite | Tests | Scope | Outcome |
|---|---|---|---|
| `tests/test_audio_intelligence.py` | 7 | Silence, fan noise, keyboard typing rejection, residual echo & 140 ms spike rejection, quiet speech + 300 ms pre-roll + ~900 ms EOT, 260–460 ms sustained barge-in confirmation, false server-interrupt protection (mocked Gemini session), `pactl` device enumeration | **7/7 PASSED** |
| `tests/test_gnome_integration.py` | 5 | GNOME Shell 46 `spidey@local` extension files & menu actions, ESM syntax check, global `spidey` CLI launcher, single-instance IPC & state reporting, enabled extension registration check | **5/5 PASSED** |
| `tests/test_phase2_continuity_and_retention.py` | 6 | 180 s (9,000-frame) continuous playback with fan noise & cough bursts (`0` false interruptions), multilingual (`EN`/`HI`/`UR`) turn-intent & adaptive EOT (`500–800` / `800–1200` / `1500–2500` ms), tentative soft-ducking & partial-response preservation on barge-in, persistent task recovery across restart + consequential-action confirmation guard, 15-day rolling retention boundary (`14d` / `<15d` kept, `16d` expired & purged from SQLite/FTS5/logs/derived facts while preserving explicit preferences & unfinished tasks) + measured WAL storage stats, immediate VAD-independent `emergency_stop` + stale audio suppression | **6/6 PASSED** |
| `tests/test_spidey_features.py` | 7 | Royal Liquid Glass palettes, `SpideyEnergyCore` painting across all 9 states, Pill/PiP/Orb/Drawer transitions preserving transcript, SQLite FTS5 persistence across reopen & temporary mode, chime synthesis + playback marking, local Vosk `"Spidey"` wake-word model load & silence rejection, 6-tab Settings dialog | **7/7 PASSED** |
| `tests/test_ubuntu_sky.py` | 8 | Default `gemini-4-live` config, `NON_BLOCKING` tool schemas, coordinate normalization & clamping, confirmation gate denial, emergency stop interruption, `.desktop` app resolution, evdev keycodes & RMS, UI smoke test | **8/8 PASSED** |

## 2. Live Gemini Live (`gemini-4-live`) End-to-End Verification

Executed `.venv/bin/python -u poc/08_live_gemini_e2e.py` against the live `gemini-4-live` WebSocket endpoint with GNOME Keyring credentials, PipeWire WebRTC AEC (`spidey_aec_sink`, `aec=True`), and strict client-controlled VAD (`client_vad=True`, `AutomaticActivityDetection(disabled=True)`): **EXIT 0 (ALL PASSED)**.

| Test Scenario | Observed Output & Metrics | Outcome |
|---|---|---|
| Live connection & strict client VAD negotiation | Connected to `gemini-4-live` with `client_vad=True, aec=True` | **PASSED** |
| Uninterrupted spoken lecture + silence / fan noise / key clicks / cough & breath streams | `duration=95.0s`, `TTFA=482ms`, `audio_chunks=335`, `words=243`, **`false_barge_ins=0`** (`acoustic_echo_rejected=31`, `cough_breath_rejected=55`) | **PASSED** |
| Genuine interruption (tentative ~80 ms ducking → confirmed ~360 ms flush + replacement turn) | Flushed & suppressed stale playback cleanly; `barge_detect+end_ms=1733ms`; answered `'Eight times nine is equal to seventy-two.'` | **PASSED** |
| Multilingual Hindi & Urdu turns | Natural Hindi & Urdu spoken replies transcribed (`assistant_end_of_turn` clean) | **PASSED** |
| Multi-step task continuity across side question & full DB/session restart | Preserved `completed_steps=['Open Files']` during side question (`12 * 7 = 84`); after closing & restarting `MemoryStore` + `PersistentTaskManager` + `GeminiLiveSessionManager`, recalled `'We were working on preparing your workspace report... locate the report dot txt file and summarize its contents.'` | **PASSED** |
| Immediate Emergency STOP during live `gemini-4-live` stream | Speaker flushed immediately in **`6.35ms`** (`playback_state()[0] == False`, stale chunks suppressed) | **PASSED** |

Session diagnostic totals recorded by `InterruptionDiagnostics`:
`client_vad_interruption=1`, `server_vad_interruption=1` (suppressed without interrupting playback), `acoustic_echo_rejected=31`, `cough_breath_rejected=55`, `playback_buffer_underrun=1`, `network_disconnection=0`, `session_timeout=0`, `assistant_end_of_turn=7`.

## 3. System, Wayland & Desktop Integration Verification

| Test | Command | Result |
|---|---|---|
| Live PipeWire WebRTC AEC + VAD | `.venv/bin/python poc/07_audio_aec_vad.py` | **PASSED** (`PipeWire WebRTC AEC active=True`, `88` 20 ms frames processed during playback, `false_barge_ins=0`, `adaptive_noise_floor=0.00150`) |
| Wayland Screen Capture (PoC 1) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (Phase 1 baseline: `2880x1800` PipeWire frame, `56998B` JPEG) |
| Visible Pointer Movement & Clicking (PoC 2–3) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (Phase 1 baseline: `EIS mask=0x3f`, logical bounds `2304x1440`, `libei` click) |
| Keyboard Typing, Scrolling & Dragging (PoC 4–6) | `.venv/bin/python poc/06_scroll_and_drag.py` | **PASSED** (Phase 1 baseline: `delta_x=296.0px`, `28` move events, scrollbar `514.0`) |
| Desktop Launcher & CLI Validation | `desktop-file-validate ~/.local/share/applications/spidey.desktop && which spidey` | **PASSED** (`DESKTOP OK`, `/home/shuraim/.local/bin/spidey`) |
| GNOME Shell 46 Top-Panel Extension | `gnome-extensions info spidey@local` | **ACTIVE** (`Enabled: Yes`, `State: ACTIVE`) |

## 4. Honest Limitations & Scope Notes

- **Uninterrupted 3-Minute Speech Test**: Against live `gemini-4-live`, asking for a 12-paragraph lecture produced a single uninterrupted spoken response of **`95.0s`** (`335` audio chunks, `0` false interruptions) before the model concluded its turn; the full **`180s` (9,000-frame)** continuous playback endurance check with fan noise and cough bursts is verified deterministically in `tests/test_phase2_continuity_and_retention.py`.
- **Voice Input Source in Automated Live E2E**: In `poc/08_live_gemini_e2e.py`, noise/cough/speech frames during playback were synthesized acoustic waveforms fed through `AudioIntelligenceProcessor` and `handle_vad_event`, combined with `send_realtime_input(text=...)` for conversational turns (no TTS-generated human voice WAV was available offline). Live microphone capture is validated in `poc/05` and `poc/07`.
- **Wayland Platform Constraints**: GNOME `xdg-desktop-portal-gnome` manages `restore_token` lifetime, and Mutter isolates per-window focus titles on Wayland, so auto-PiP relies on Qt `ApplicationInactive` state transitions and global shortcuts use GNOME custom keybindings (`gsettings`).
