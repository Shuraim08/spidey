# SPIDEY Development Guide

## Project Layout

| Path | Responsibility |
|---|---|
| `native/sky_ei.c` | C shared library (`libsky_ei.so`) wrapping `libei-1.0` sender context, seat binding, regions, XKB keymap extraction, pointer/button/scroll/key emission |
| `ubuntu_sky/portal.py` | XDG Desktop Portal `ScreenCast` + `RemoteDesktop` D-Bus client (`Gio.DBusConnection` + `UnixFDList`) |
| `ubuntu_sky/screen_pipewire.py` | GStreamer `pipewiresrc` video capture pipeline & JPEG frame scaler |
| `ubuntu_sky/input_ei.py` | Python `ctypes` wrapper for `libsky_ei.so`, `libxkbcommon.so.0` XKB char mapping, smooth ease-in-out motion, click, drag, scroll, shortcuts |
| `ubuntu_sky/audio_dsp.py` | `AudioIntelligenceProcessor`: high-pass filter, spectral noise suppression, speech-band ratio, adaptive noise floor, WebRTC VAD, 300 ms pre-roll, sustained-speech barge-in |
| `ubuntu_sky/audio_io.py` | `PipeWireEchoCanceller` (`module-echo-cancel` + `libspa-aec-webrtc.so`), device enumeration (`pactl`), 16 kHz `MicrophoneCapture`, 24 kHz `AudioPlayback` |
| `ubuntu_sky/gemini_live.py` | `GeminiLiveSessionManager`: `google-genai` `v1beta` WebSocket client (`gemini-4-live`), adaptive screen streaming, low-sensitivity/client VAD, confirmed barge-in, non-blocking tool dispatch |
| `ubuntu_sky/desktop_tools.py` | Normalized `0..1000` Wayland desktop tools, `.desktop` app launcher, window switcher, safety confirmation gate |
| `ubuntu_sky/memory_db.py` | `MemoryStore`: SQLite + FTS5 sessions, messages, facts, task history, retrieval, export, temporary mode |
| `ubuntu_sky/wake_word.py` | Offline Vosk `"Spidey"` wake-word detector + GNOME custom keybinding conflict checker & registrar |
| `ubuntu_sky/voices.py` | Gemini Live voice presets, `v1beta` model/voice discovery, voice audition preview |
| `ubuntu_sky/sound_fx.py` | Synthesized soft 24 kHz chimes (`activation`, `sleep`, `connected`, `task_complete`, `permission`, `error`) |
| `ubuntu_sky/theme.py` | Royal Liquid Glass light/dark palettes, live GNOME `color-scheme` watcher, QSS generator |
| `ubuntu_sky/energy_core.py` | `SpideyEnergyCore` (9 animated states driven by real RMS levels) & `MiniWaveformBar` |
| `ubuntu_sky/ui.py` | `FloatingSkyWindow` (Pill, PiP, Orb, Expanded Drawer), `ConsentDialog`, 6-tab `SettingsDialog` |
| `ubuntu_sky/app.py` | `SpideyApp` lifecycle controller, single-instance `QLocalServer`, tray icon, inactivity sleep |

## Building & Testing

```bash
# Recompile native libei bridge (if sky_ei.c changes)
gcc -O2 -Wall -Wextra -fPIC -shared native/sky_ei.c -o native/libsky_ei.so $(pkg-config --cflags --libs libei-1.0)

# Run automated pytest suite
.venv/bin/pytest -v

# Run live Wayland PoC scripts
.venv/bin/python poc/run_all_pocs.py
.venv/bin/python poc/06_scroll_and_drag.py
.venv/bin/python poc/07_audio_aec_vad.py
```

## Known Wayland / GNOME Compositor Constraints

1. **Always-on-top & window positioning**: Under GNOME Mutter Wayland, top-level client windows cannot programmatically force absolute `(x, y)` coordinates or unconditionally override focus-stealing rules; `startSystemMove()` provides native compositor dragging.
2. **Automatic PiP detection**: SPIDEY detects switching away from SPIDEY via `QApplication.applicationStateChanged` (`ApplicationInactive` -> Pill-to-PiP) because Wayland isolates per-app active window titles from non-privileged clients. Manual mode switching is always available in Pill, PiP, Orb, and Tray menus.
3. **Global shortcuts**: Ubuntu 24.04 (`xdg-desktop-portal` 1.18.4 / GNOME 46) does not expose `org.freedesktop.portal.GlobalShortcuts`, so SPIDEY registers a native GNOME custom keybinding via `gsettings` invoking `run.sh --activate` over `QLocalSocket`.
