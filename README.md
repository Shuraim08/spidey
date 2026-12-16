# Ubuntu-Sky

Native Ubuntu 24.04 GNOME Wayland AI desktop assistant powered by **Gemini Live API** (`gemini-4-live`), **XDG Desktop Portal** (`ScreenCast` + `RemoteDesktop`), **PipeWire**, **libei**, and **PySide6**.

## Architecture

- **Wayland Screen Capture**: `ubuntu_sky/portal.py` + `ubuntu_sky/screen_pipewire.py` (`org.freedesktop.portal.ScreenCast` + GStreamer `pipewiresrc` with embedded cursor).
- **Authorized Input Control**: `native/sky_ei.c` (`libsky_ei.so`) + `ubuntu_sky/input_ei.py` (`org.freedesktop.portal.RemoteDesktop.ConnectToEIS` + `libei` + `libxkbcommon`). Preserves native GNOME touchpad gestures without grabbing `/dev/input` or requiring Xorg/root.
- **Low-latency Audio**: `ubuntu_sky/audio_io.py` (`pulsesrc` 16 kHz mono PCM input, `pulsesink` 24 kHz mono PCM output with instant flush on barge-in or emergency stop).
- **Gemini Live Integration**: `ubuntu_sky/gemini_live.py` + `ubuntu_sky/desktop_tools.py` (`google-genai` `v1beta` WebSocket Live session, prioritizing `gemini-4-live`, non-blocking tool execution, context window compression, and session resumption).
- **Floating Desktop Interface**: `ubuntu_sky/ui.py` + `ubuntu_sky/app.py` (translucent Skydive-style floating pill, live audio orb, expandable transcript/preview drawer, explicit consent dialog, consequential action confirmation modal, and emergency STOP button).

## Setup & Run

```bash
# Set your Google AI Studio Gemini API key (or enter it in Settings)
export GEMINI_API_KEY="your-api-key"

# Launch Ubuntu-Sky
./run.sh
```

## Proof-of-Concept & Unit Tests

```bash
# Unit & UI smoke tests
.venv/bin/pytest -v

# Live Wayland PoC suite (ScreenCast, pointer movement, click, typing, mic/playback)
.venv/bin/python poc/run_all_pocs.py

# Live Wayland scroll & drag verification
.venv/bin/python poc/06_scroll_and_drag.py
```
