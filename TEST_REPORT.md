# SPIDEY Test & Verification Report

**Environment:** Ubuntu 24.04.5 LTS · GNOME Wayland (`wayland-0`) · Intel Core i7 MacBook Pro · Python 3.12.3 · PipeWire 1.0.5 (`libspa-aec-webrtc.so`) · `libei` 1.2.1

## 1. Automated Unit & Component Tests (`pytest -v`)

Executed `.venv/bin/pytest -v` after final edits: **22 / 22 passed** (`3.78s`).

| Suite | Tests | Scope | Outcome |
|---|---|---|---|
| `tests/test_audio_intelligence.py` | 7 | Silence, fan noise, keyboard typing rejection, residual echo & 140 ms spike rejection, quiet speech + 300 ms pre-roll + ~900 ms EOT, 260–460 ms sustained barge-in confirmation, false server-interrupt protection (mocked Gemini session), `pactl` device enumeration | **7/7 PASSED** |
| `tests/test_spidey_features.py` | 7 | Royal Liquid Glass palettes, `SpideyEnergyCore` painting across all 9 states, Pill/PiP/Orb/Drawer transitions preserving transcript, SQLite FTS5 persistence across reopen & temporary mode, chime synthesis + playback marking, local Vosk `"Spidey"` wake-word model load & silence rejection, 6-tab Settings dialog | **7/7 PASSED** |
| `tests/test_ubuntu_sky.py` | 8 | Default `gemini-4-live` config, `NON_BLOCKING` tool schemas, coordinate normalization & clamping, confirmation gate denial, emergency stop interruption, `.desktop` app resolution, evdev keycodes & RMS, UI smoke test | **8/8 PASSED** |

## 2. Live System & Wayland Proof-of-Concept Tests

| Test | Command | Result |
|---|---|---|
| Live PipeWire WebRTC AEC + VAD | `.venv/bin/python poc/07_audio_aec_vad.py` | **PASSED** (`PipeWire WebRTC AEC active=True`, `88` 20 ms frames processed during 1.5 s speaker playback, `false_barge_ins=0`, `adaptive_noise_floor=0.00150`) |
| Wayland Screen Capture (PoC 1) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (`2880x1800` PipeWire frame, `56998B` JPEG; verified in interactive portal session) |
| Visible Pointer Movement (PoC 2) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (`EIS mask=0x3f`, logical bounds `2304x1440`) |
| Mouse Clicking (PoC 3) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (vision-located button clicked via `libei` at `310.4, 298.4`) |
| Keyboard Typing & Shortcut (PoC 4) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (typed & verified `'Ubuntu-Sky Wayland OK! #1'`) |
| Mic Capture & Playback (PoC 5) | `.venv/bin/python poc/run_all_pocs.py` | **PASSED** (`16000B` 16 kHz PCM captured, 24 kHz tone playback) |
| Scrolling & Dragging (PoC 6) | `.venv/bin/python poc/06_scroll_and_drag.py` | **PASSED** (`scrollbar value=514.0`, drag `delta_x=296.0px`, `28` move events) |
| Desktop Launcher Validation | `desktop-file-validate ~/.local/share/applications/spidey.desktop` | **PASSED** (exit code 0, zero warnings/hints) |

## 3. Visual & Theme Screenshots Verified

Rendered and visually inspected all 6 interface states in `assets/screenshots/`:
- `01_pill_dark.png`, `02_pill_light.png`, `03_pip_dark.png`, `04_orb_dark.png`, `05_expanded_dark.png`, `06_expanded_light.png`.

## 4. Honest Limitations & Notes

- **Live Gemini API Conversation**: End-to-end live WebSocket audio/multilingual (`EN`/`HI`/`UR`) dialogue against Google's `gemini-4-live` endpoint was not executed in this environment because `GEMINI_API_KEY` is not configured. All Gemini Live session management, VAD configs, voice preview, and barge-in protection were verified structurally and with mocked sessions.
- **Wayland Portal Re-prompting**: GNOME `xdg-desktop-portal-gnome` manages `restore_token` lifetime; if a portal token expires or is invalidated, the user is prompted once by GNOME's native authorization dialog.
- **Wayland PiP / Global Shortcuts**: GNOME Mutter isolates per-window focus titles on Wayland, so auto-PiP relies on Qt `ApplicationInactive` state transitions, and global shortcuts use GNOME custom keybindings (`gsettings`) rather than `org.freedesktop.portal.GlobalShortcuts` (unavailable in `xdg-desktop-portal` 1.18.4).
