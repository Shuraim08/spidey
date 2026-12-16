# SPIDEY Test & Verification Report

**Environment:** Ubuntu 24.04.5 LTS · GNOME Shell 46 · Xorg (`DISPLAY=:0`, `2880×1800`) & Wayland preserved · Intel Core i7 MacBook Pro A1398 · Python 3.12.3

## Phase 4 X11 Verification (2026-12-16)

| Test | Command | Result |
|---|---|---|
| Full isolated unit/component suite (after final edits) | `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q` | **PASSED (`59 passed in 17.71s`)** |
| Syntax & diff hygiene | `.venv/bin/python -m py_compile ubuntu_sky/*.py tests/*.py && git diff --check` | **PASSED** |
| Native X11 proof of concept | `QT_QPA_PLATFORM=xcb .venv/bin/python ./poc/12_x11_native.py` | **PASSED** (`2880×1800`, `qt_capture_ms=48.6`, `x11_capture_ms=72.9`, Chrome activation, XTest click/keyboard, multilingual clipboard, workspace switch/restore) |
| `X11ScreenCapture` `2880×1800` benchmark (10 frames) | Inline `X11ScreenCapture` probe | **PASSED** (`grab p50=47.6 ms`, `JPEG 1280×800 p50=42.8 ms`, `~90 ms` total) |
| Integrated X11 + live `gemini-4-live` acceptance | `QT_QPA_PLATFORM=xcb .venv/bin/python -u poc/13_phase4_x11_live_acceptance.py` | **PASSED across scenarios** (Calculator `125×48='6000'`, Antigravity non-dup switch `createdWindows=0`, VS Code scratch, Chrome link click `SPIDEY_LINK_VERIFIED`, YouTube/Google tabs, workspace `0↔1`, ChatGPT mock → Text Editor & VS Code scratch multiline copy/paste, `20/20` clipboard/keyboard rounds, live `gemini-4-live` `emergency_stop` + reconnect; see [PHASE4_X11_REPORT.md](PHASE4_X11_REPORT.md) for timing notes & scope) |

## 0. Phase 3 Completion Verification (2026-12-16)

| Test | Command | Result |
|---|---|---|
| Complete local unit/component suite (isolated XDG) | `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -v` | **PASSED** (`42 passed in 17.49s`) |
| Nested GNOME Shell 46 `G01, G03, G04, G05, P01` | `.venv/bin/python -u poc/09_gnome46_integration.py --skip G02` | **PASSED** (`G01` 30/30 `p50=127.9ms` `p95=191.9ms` `max=201.2ms`; `G03` 10/10 cycles; `G04` closed-zero-launch / open=1 / repeat=`already_active` / new_window=2; `P01` non-reactive overlay zero focus theft; `G05` 10/10 reloads, 11 epochs, stale rejected, offline switch verified) |
| Nested GNOME Shell 46 `G02` (Copilot run, same `desktopService.js`) | `.venv/bin/python -u poc/09_gnome46_integration.py --only G02` | **PASSED** (MRU `10/10`, workspace override `10/10`, previous Chrome `10/10`, already-active `10/10`, minimized restore `1/1`, modal block `1/1`, maximized observed, tie `ambiguous`) |
| Browser Native Messaging host & tab bridge (`B01–B02`) | `.venv/bin/python -u poc/10_browser_bridge_e2e.py` | **PASSED (scoped)** (`B01` 20/20 `p50=8.5ms` `p95=10.7ms` `max=12.5ms` `createdWindows=0`; `B02` NMH isolated, lookalike & incognito excluded, multi-profile refs distinct, tab replacement `42→99`, disconnect honest fallback, reconnect verified; MV3 worker mocked because Chrome `159.0.8154.58` blocks `--load-extension`) |
| Live PipeWire WebRTC AEC + client VAD | `.venv/bin/python poc/07_audio_aec_vad.py` | **PASSED** (`aec=True`, `90` 20 ms frames during playback, `false_barge_ins=0`, `adaptive_noise_floor=0.00150`) |
| Live `gemini-4-live` + `local_only_mode` (`L01`, `P04`) | `.venv/bin/python -u poc/11_phase3_live_gemini.py` | **PASSED (synthetic audio + live API)** (`local_only_mode` blocked cloud connection; `aec=True`, `client_vad=True`; EN+fan `TTFA=407ms` `false_barge=0`; HI/UR/EN `TTFA=439ms`; synthetic sustained barge-in flushed; live `emergency_stop` `flush_ms=6.17`; `ERRORS=[]`) |
| Direct STOP coordinator latency (`P03`) | Inline 30x `GenerationCoordinator.trigger_stop` | **PASSED** (`p50=1.57µs`, `p95=3.14µs`, `max=11.09µs`; baseline RSS `86.0 MB`) |
| Extension & CLI checksum sync | `diff -rq` + `sha256sum` + `gnome-extensions info spidey@local` | **IDENTICAL / ACTIVE** (`desktopService.js`: `44c421289...`; log out/in needed for active host session to load updated ESM) |

**Scope & honest gaps:** `H01–H02` (genuine human microphone speech/room noise/takeover) and `P02` (interactive editable chart steering) were **not run** automatically and require live user interaction. Branded Chrome `159.0.8154.58` requires manual unpacked installation of `chrome_extension/`. Extended 1 FPS video profiling during live screen sharing was not run in the headless compositor. Full matrix: [PHASE3_REPORT.md](PHASE3_REPORT.md).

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
