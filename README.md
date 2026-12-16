# SPIDEY

Native Ubuntu 24.04 GNOME AI desktop assistant (**Xorg/X11** & **Wayland**) powered by **Gemini Live API** (`gemini-4-live`), **X11/XTest/EWMH** (under Xorg) and **XDG Desktop Portal** (`ScreenCast` + `RemoteDesktop` + `libei` under Wayland), **PipeWire WebRTC AEC**, **SQLite FTS5**, and **PySide6** in the **Royal Liquid Glass** aesthetic.

## Features

- **Native Wayland Operation & GNOME Top-Panel Integration**: Uses `org.freedesktop.portal.ScreenCast` + `PipeWire` (`pipewiresrc`) for screen capture and `org.freedesktop.portal.RemoteDesktop` (`ConnectToEIS`) + `libei` + `libxkbcommon` for smooth cursor movement, clicking, dragging, scrolling, typing, and shortcuts. Preserves native GNOME touchpad gestures without Xorg or root privileges. Includes a permanent GNOME Shell 46 top-panel indicator (`spidey@local`) and global `spidey` CLI command.
- **Human Conversation Intelligence & False Barge-In Protection**:
  - PipeWire `module-echo-cancel` (`libspa-aec-webrtc.so`) with actual speaker playback routed to `spidey_aec_sink` as the echo reference and `webrtc.gain_control=false`.
  - Two-stage barge-in (`ubuntu_sky/audio_dsp.py`, `ubuntu_sky/audio_io.py`, `ubuntu_sky/gemini_live.py`): gentle `0.25x` playback ducking on tentative speech (~80 ms), full speaker flush and post-interruption stale-audio suppression on sustained validated speech (~360 ms), plus cough/breath/keyclick rejection and strict client-controlled VAD (`activity_start` / `activity_end`) with server fallback.
  - Multilingual conversational turn manager (`ubuntu_sky/conversation_manager.py`): recognizes backchannels (`"Hmm"`, `"Okay"`, `"Haan"`, `"Theek hai"`), incomplete sentences and thinking pauses (extending end-of-turn silence up to `1500–2500 ms`), short complete commands (`500–800 ms`), self-corrections, and task resume/pause/query/forget commands.
- **Persistent Task Continuity & 4-Layer Context (`ubuntu_sky/task_manager.py`, `ubuntu_sky/context_manager.py`)**:
  - Tracks multi-step desktop tasks, completed/pending steps, checkpoints, and confirmation/re-verification guards independently of the active WebSocket connection across unrelated questions, disconnects, and app restarts.
  - Combines working conversational window + rolling summary, active task checkpoint, selective SQLite FTS5 retrieval, and explicit user preferences.
- **15-Day Rolling Retention & Storage Controls (`ubuntu_sky/memory_db.py`)**:
  - Automatically prunes historical sessions, messages, summaries, FTS5 entries, action logs, and session-derived facts older than the configurable retention period (default `15` days) while preserving explicit preferences, API/theme/voice settings, and unfinished tasks.
  - Displays actual measured DB/WAL/total disk usage and manual cleanup controls in **Settings → Memory**.
- **SPIDEY Identity, Royal Liquid Glass & Zero-Quota Wake Word**:
  - Custom SPIDEY spider emblem integrated into the 9-state audio-reactive energy core across **Horizontal Pill**, **Picture-in-Picture** (~200×200), **Mini Floating Orb** (72×72), and **Expanded Drawer**.
  - English, Hindi, and Urdu support (`Puck` default voice), offline Vosk `"Spidey"` wake word, GNOME custom shortcut (`Ctrl+Alt+Space`), and GNOME Keyring credential storage.
- **Phase 3 structured desktop control**: Uses the GNOME Shell/Mutter service and authenticated local IPC for existing-window selection, focus history, dynamic workspaces, minimized-window restoration, and explicit new-window actions. The optional [Chrome tab bridge](chrome_extension/README.md) is read-scoped and permission-gated.

## Quick Start

1. Launch **SPIDEY** from the Ubuntu Applications menu (`spidey.desktop`), the GNOME top-panel spider icon, or run:
   ```bash
   spidey
   ```
   (Or inside the repository: `./run.sh`.)
2. Open **Settings (⚙) → Intelligence** to store your Google AI Studio `GEMINI_API_KEY` (stored in GNOME Keyring, or exported as `GEMINI_API_KEY`).
3. Say **"Spidey"**, press **Ctrl+Alt+Space**, or click **Wake** and approve the GNOME Wayland ScreenCast + RemoteDesktop portal dialog.

## Verification

- Automated tests (isolated XDG): `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -v` (**42 passed**).
- Nested GNOME Shell 46 desktop integration (`G01–G05`, `P01`): `.venv/bin/python -u poc/09_gnome46_integration.py --skip G02` (and `--only G02` verified against identical `desktopService.js`).
- Browser Native Messaging host & tab bridge (`B01–B02`, MV3 worker mocked due to Chrome 159 blocking `--load-extension`): `.venv/bin/python -u poc/10_browser_bridge_e2e.py`.
- Live PipeWire WebRTC AEC + VAD check: `.venv/bin/python poc/07_audio_aec_vad.py`.
- Quota-conscious live `gemini-4-live` & `local_only_mode` check (`L01`, `P04`): `.venv/bin/python -u poc/11_phase3_live_gemini.py`.
- Full Phase 2 lecture/restart live E2E suite: `.venv/bin/python -u poc/08_live_gemini_e2e.py` (historical Phase 2 run).
- See [TEST_REPORT.md](TEST_REPORT.md), [CHANGELOG.md](CHANGELOG.md), [PHASE3_HANDOVER.md](PHASE3_HANDOVER.md), and [PHASE3_REPORT.md](PHASE3_REPORT.md) for detailed results, manual Chrome extension steps, and remaining user-session checks (`H01–H02`, `P02`).

## Screenshots

- Dark Pill: [assets/screenshots/01_pill_dark.png](assets/screenshots/01_pill_dark.png)
- Light Pill: [assets/screenshots/02_pill_light.png](assets/screenshots/02_pill_light.png)
- Picture-in-Picture: [assets/screenshots/03_pip_dark.png](assets/screenshots/03_pip_dark.png)
- Mini Floating Orb: [assets/screenshots/04_orb_dark.png](assets/screenshots/04_orb_dark.png)
- Expanded Dark Drawer: [assets/screenshots/05_expanded_dark.png](assets/screenshots/05_expanded_dark.png)
- Expanded Light Drawer: [assets/screenshots/06_expanded_light.png](assets/screenshots/06_expanded_light.png)
