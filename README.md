# SPIDEY

Native Ubuntu 24.04 GNOME Wayland AI desktop assistant powered by **Gemini Live API** (`gemini-4-live`), **XDG Desktop Portal** (`ScreenCast` + `RemoteDesktop`), **PipeWire WebRTC AEC**, **libei**, **SQLite FTS5**, and **PySide6** in the **Royal Liquid Glass** aesthetic.

## Features

- **Native Wayland Operation**: Uses `org.freedesktop.portal.ScreenCast` + `PipeWire` (`pipewiresrc`) for screen capture and `org.freedesktop.portal.RemoteDesktop` (`ConnectToEIS`) + `libei` + `libxkbcommon` for smooth cursor movement, clicking, dragging, scrolling, typing, and shortcuts. Preserves native GNOME touchpad gestures without Xorg or root privileges.
- **Audio Intelligence & False Barge-In Fix**:
  - PipeWire `module-echo-cancel` (`libspa-aec-webrtc.so`) with actual speaker playback routed to `spidey_aec_sink` as the echo reference and `webrtc.gain_control=false`.
  - Client-side `AudioIntelligenceProcessor` (`ubuntu_sky/audio_dsp.py`): 100 Hz high-pass filter, spectral noise suppression + 250–3600 Hz speech-band validation, adaptive noise-floor estimation, WebRTC VAD, 300 ms pre-roll buffer, 300–400 ms sustained-speech confirmation for barge-in, and ~900 ms end-of-turn silence hang.
  - Low-sensitivity Gemini Live VAD (`START_SENSITIVITY_LOW` / `END_SENSITIVITY_LOW`) plus optional client-controlled `activity_start` / `activity_end` messages.
- **SPIDEY Persona & Multilingual Voice**:
  - Warm, quick-witted, approachable persona supporting English, Hindi, and Urdu (including natural code-switching), defaulting to `Puck` with in-app voice preview/audition.
- **Royal Liquid Glass Interface & Living Energy Core**:
  - Automatic GNOME light/dark theme adaptation (`org.freedesktop.portal.Settings` / `gsettings`) plus manual Light (`#F8F5EF` / `#392E25`) and Dark (`#161513` / `#F3ECE1`) overrides.
  - Three synchronized modes: **Horizontal Pill**, **Picture-in-Picture** (~200×200), and **Mini Floating Orb** (72×72), plus an **Expanded Conversation, History & Memory Drawer**.
- **Zero-Quota Dormant Activation & Permanent Memory**:
  - Local `"Spidey"` wake-word detection via offline Vosk grammar (`vosk-model-small-en-us-0.15`), GNOME custom global shortcut (`Ctrl+Alt+Space`), single-instance IPC, system tray integration, and local SQLite + FTS5 conversational memory.
  - GNOME Keyring storage (`keyring` / Secret Service) for `GEMINI_API_KEY`.

## Quick Start

1. Launch **SPIDEY** from the Ubuntu Applications menu (`spidey.desktop`) or run:
   ```bash
   ./run.sh
   ```
2. Open **Settings (⚙) → Intelligence** to store your Google AI Studio `GEMINI_API_KEY` (stored in GNOME Keyring, or exported as `GEMINI_API_KEY`).
3. Say **"Spidey"**, press **Ctrl+Alt+Space**, or click **Wake** and approve the GNOME Wayland ScreenCast + RemoteDesktop portal dialog.

## Screenshots

- Dark Pill: [assets/screenshots/01_pill_dark.png](assets/screenshots/01_pill_dark.png)
- Light Pill: [assets/screenshots/02_pill_light.png](assets/screenshots/02_pill_light.png)
- Picture-in-Picture: [assets/screenshots/03_pip_dark.png](assets/screenshots/03_pip_dark.png)
- Mini Floating Orb: [assets/screenshots/04_orb_dark.png](assets/screenshots/04_orb_dark.png)
- Expanded Dark Drawer: [assets/screenshots/05_expanded_dark.png](assets/screenshots/05_expanded_dark.png)
- Expanded Light Drawer: [assets/screenshots/06_expanded_light.png](assets/screenshots/06_expanded_light.png)
