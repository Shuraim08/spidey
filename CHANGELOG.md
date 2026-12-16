# Changelog

## [1.0.0-phase4-x11] - 2026-12-16 — Phase 4: Native X11 (Xorg) Backend & General Computer Control

### Added
- Native X11 backend (`ubuntu_sky/desktop_backend.py`, `ubuntu_sky/x11_backend.py`) with automatic display-server detection (`detect_display_backend()`), EWMH `X11WindowManager`, XTest `X11InputController`, `X11ScreenCapture` (`2880×1800` grab `p50=47.6 ms`, `1280×800` JPEG `p50=42.8 ms`), and `QtClipboardBroker` (`ubuntu_sky/app.py`).
- `poc/12_x11_native.py` and `poc/13_phase4_x11_live_acceptance.py` for live X11 + `gemini-4-live` verification.
- `PHASE4_X11_REPORT.md` and `PHASE4_HANDOVER.md`.

### Fixed
- `X11WindowManager.activate_window()` (`ubuntu_sky/x11_backend.py`) now polls `self.connection.active_window() == window` (up to `1.0 s`) before returning `"verified"`.
- `open_application` / `launch_application` (`ubuntu_sky/desktop_tools.py`) now routes through `self.router.open_application(...)` when `self.router.native_desktop is not None`, focusing already-open X11 windows without launching duplicates.
- `open_browser_tab` (`ubuntu_sky/desktop_tools.py`) focuses an existing Chrome window (or falls back to `open_url`) before `Ctrl+T` when a non-browser window is active.
- Concurrent read-only query threads (`spidey-read-*` in `ubuntu_sky/desktop_tools.py`) now guard `fut.set_result(...)` against `InvalidStateError` on `emergency_stop()` cancellation.

### Verification
- `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q`: **59 passed in 17.71s**.
- `QT_QPA_PLATFORM=xcb .venv/bin/python ./poc/12_x11_native.py`: **passed**.
- Live X11 + `gemini-4-live` acceptance (`poc/13_phase4_x11_live_acceptance.py`): verified Calculator (`125×48`), Antigravity non-duplicating switch, VS Code scratch, Chrome hyperlink click, YouTube/Google tabs, workspace switching, multiline Chrome → editor transfer, `20/20` clipboard/keyboard rounds, `emergency_stop`, and reconnect.

## [Unreleased] - Phase 3 completion & verification (2026-12-16)

### Fixed
- Fixed multi-profile Chrome tab reference collision in `ubuntu_sky/desktop_bridge.py` (`BrowserTabInfo.ref` now keys by `profile_id` instead of `profile_alias`).
- Fixed `ubuntu_sky/browser_host.py` NMH detection/install/uninstall helpers to honor `XDG_CONFIG_HOME` rather than hard-coding `~/.config`.
- Backed up and synchronized the installed `~/.local/share/gnome-shell/extensions/spidey@local/` extension with repository source (matching SHA-256 checksums, including the `_serviceActionDepth` transition hold in `desktopService.js`).

### Added
- `poc/10_browser_bridge_e2e.py`: real `bin/spidey-browser-host` stdio + `browser.sock` + GNOME Shell 46 + isolated Chrome E2E suite (`B01–B02`).
- `poc/11_phase3_live_gemini.py`: quota-conscious live `gemini-4-live` and `local_only_mode` probe (`L01`, `P04`).

### Verification
- Isolated `.venv/bin/pytest -v`: **42 passed**.
- Nested GNOME Shell 46: `G01` (`30/30`, `p95=191.9ms`), `G02` (Copilot run, same `desktopService.js`), `G03` (`10/10`), `G04`, `G05` (`10/10` reloads / `11` epochs), and `P01` **all passed**.
- Browser bridge E2E: `B01` (`20/20`, `p95=10.7ms`) and `B02` **passed** (MV3 worker mocked; Chrome `159.0.8154.58` blocks `--load-extension`).
- Live PipeWire WebRTC AEC (`poc/07`) and live `gemini-4-live` (`poc/11`): **passed** (`TTFA` 407 ms / 439 ms, `0` false barge-ins on synthetic fan noise, live `emergency_stop` `6.17ms`, `local_only_mode` blocked cloud connection).

### Remaining
- Log out/in once so the active GNOME Shell 46 loads the synced `desktopService.js`.
- Load `chrome_extension/` manually via `chrome://extensions` Developer mode for personal-profile tab switching.
- Human microphone tests (`H01–H02`), interactive chart steering (`P02`), and extended 1 FPS live screen-share profiling remain pending user-session runs.

## [0.3.0] - 2026-12-16 — Phase 2: Human Conversation Intelligence, Task Continuity & 15-Day Retention

### Added
- **Human-Like Conversational Turn Manager (`ubuntu_sky/conversation_manager.py`)**: Multilingual (`EN`/`HI`/`UR`) turn-intent classification (`acknowledgement`, `stop_explicit`, `pause_task`, `resume_task`, `query_task`, `forget_task`, `correction`, `incomplete`, `short_command`, `normal_turn`), adaptive end-of-turn (`recommended_eot_ms`: `500–800 ms` short commands, `800–1200 ms` normal turns, `1500–2500 ms` incomplete/hesitant phrasing), backchannel protection (`"Hmm"`, `"Okay"`, `"Right"`, `"Haan"`, `"Theek hai"`, etc.), and `InterruptionDiagnostics` telemetry.
- **Persistent Independent Task Manager (`ubuntu_sky/task_manager.py`)**: SQLite-backed task lifecycle (`pending`, `planning`, `executing`, `paused`, `awaiting_clarification`, `awaiting_confirmation`, `completed`, `failed`, `cancelled`) preserving active objectives and step checkpoints across interruptions, side questions, disconnects, and application restarts, plus fresh-confirmation and screen-reverification guards (`manage_task` tool in `ubuntu_sky/desktop_tools.py`).
- **Four-Layer Context Manager (`ubuntu_sky/context_manager.py`)**: Combines (1) working conversational window + rolling summary + interrupted partial response, (2) active task checkpoint, (3) selective FTS5 historical retrieval, and (4) explicit user preferences, injecting restored context cleanly into Gemini system instructions and reconnections.
- **Audio DSP Soft-Ducking, Cough Rejection & Stale Audio Suppression (`ubuntu_sky/audio_dsp.py`, `ubuntu_sky/audio_io.py`, `ubuntu_sky/gemini_live.py`)**: Added two-stage barge-in (`~80 ms` gentle `0.25x` playback ducking → `~360 ms` sustained speech confirmation), high-crest cough/breath filtering, `AudioPlayback` buffer-underrun diagnostics, strict client-controlled VAD default (`use_client_vad_control=True`), adaptive EOT updates, and post-interruption / post-emergency-stop `_suppress_model_audio_until` gating.
- **15-Day Rolling Retention & Storage Controls (`ubuntu_sky/memory_db.py`, `ubuntu_sky/ui.py`, `ubuntu_sky/app.py`)**: Transactional retention cleanup at startup and every 6 hours purging sessions, messages, summaries, FTS5 entries, task logs, and session-derived facts older than the configured retention period (default `15` days) while preserving explicit preferences and unfinished tasks; WAL checkpoint/`VACUUM` maintenance; and exact on-disk DB/WAL/total storage telemetry + manual cleanup controls in **Settings → Memory**.
- **Phase 2 Tests & Live Verification (`tests/test_phase2_continuity_and_retention.py`, `poc/08_live_gemini_e2e.py`)**: Verified `33/33` pytest unit/component tests and live `gemini-4-live` multi-turn E2E suite.

## [0.2.5] - 2026-12-16 — SPIDEY Emblem & GNOME Shell 46 Top-Panel Integration

### Added
- Original geometric vector SPIDEY spider emblem integrated into the circular energy core (`ubuntu_sky/emblem.py`, `ubuntu_sky/energy_core.py`) and application launcher icons.
- Native GNOME Shell 46 user-level extension (`spidey@local` in `~/.local/share/gnome-shell/extensions/spidey@local/`), monochrome symbolic panel icon with live assistant state, quick menu, single-instance IPC, and global `spidey` terminal command (`/home/shuraim/.local/bin/spidey`).

## [0.2.0] - 2026-12-16 — SPIDEY Transformation & Audio Intelligence Upgrade

### Added
- **PipeWire WebRTC Acoustic Echo Cancellation (`ubuntu_sky/audio_io.py`)**: Loads `module-echo-cancel` (`libspa-aec-webrtc.so`) with `webrtc.gain_control=false`, routing `AudioPlayback` to `spidey_aec_sink` as the speaker echo reference and `MicrophoneCapture` from `spidey_aec_src`.
- **Client-Side Audio Intelligence (`ubuntu_sky/audio_dsp.py`)**: 100 Hz high-pass filtering, spectral noise suppression, 250–3600 Hz speech-band validation, adaptive noise-floor tracking, `webrtcvad` dual-aggressiveness validation, 300 ms pre-roll ring buffer, sustained-speech barge-in confirmation, and ~900 ms end-of-turn silence hang.
- **Royal Liquid Glass Theme & Living Energy Core (`ubuntu_sky/theme.py`, `ubuntu_sky/energy_core.py`)**: Warm ivory/champagne light palette, deep charcoal/champagne dark palette, automatic GNOME `color-scheme` adaptation, and 9-state audio-reactive `SpideyEnergyCore`.
- **Multi-Mode Floating Interface (`ubuntu_sky/ui.py`)**: Horizontal Pill, Picture-in-Picture (~200×200), Mini Floating Orb (72×72), Expanded Conversation/History/Memory Drawer, and 6-tab Settings window.
- **Permanent Local Memory & Ubuntu Integration (`ubuntu_sky/memory_db.py`, `ubuntu_sky/wake_word.py`, `ubuntu_sky/sound_fx.py`, `ubuntu_sky/voices.py`, `ubuntu_sky/app.py`)**: SQLite + FTS5 memory, offline Vosk `"Spidey"` wake word, GNOME shortcut, chimes, GNOME Keyring API key storage, and desktop entry.

## [0.1.0] - 2026-12-16 — Ubuntu-Sky Initial Wayland Release

### Added
- Native Wayland `ScreenCast` + `RemoteDesktop` portal session (`ubuntu_sky/portal.py`), PipeWire capture (`ubuntu_sky/screen_pipewire.py`), `libei` C bridge (`native/sky_ei.c`, `ubuntu_sky/input_ei.py`), Gemini Live integration, and initial floating PySide6 interface.
