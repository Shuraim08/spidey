# Changelog

## [0.2.0] - 2026-12-16 — SPIDEY Transformation & Audio Intelligence Upgrade

### Added
- **PipeWire WebRTC Acoustic Echo Cancellation (`ubuntu_sky/audio_io.py`)**: Loads `module-echo-cancel` (`libspa-aec-webrtc.so`) with `webrtc.gain_control=false`, routing `AudioPlayback` to `spidey_aec_sink` as the speaker echo reference and `MicrophoneCapture` from `spidey_aec_src`.
- **Client-Side Audio Intelligence (`ubuntu_sky/audio_dsp.py`)**: Added 100 Hz high-pass filtering, spectral noise suppression, 250–3600 Hz speech-band validation, adaptive noise-floor tracking, `webrtcvad` dual-aggressiveness validation, 300 ms pre-roll ring buffer, 300–400 ms sustained-speech barge-in confirmation, and ~900 ms end-of-turn silence hang.
- **Intelligent Barge-In & VAD Control (`ubuntu_sky/gemini_live.py`)**: Configured `START_SENSITIVITY_LOW` / `END_SENSITIVITY_LOW`, added unconfirmed server-interrupt protection with automatic client-VAD (`activity_start` / `activity_end`) fallback, and ensured emergency `STOP` remains immediate and independent of VAD.
- **Royal Liquid Glass Theme & Living Energy Core (`ubuntu_sky/theme.py`, `ubuntu_sky/energy_core.py`)**: Warm ivory/champagne light palette, deep charcoal/champagne dark palette, automatic GNOME `color-scheme` adaptation, and 9-state audio-reactive `SpideyEnergyCore`.
- **Multi-Mode Floating Interface (`ubuntu_sky/ui.py`)**: Horizontal Pill, Picture-in-Picture (adjustable ~200×200), Mini Floating Orb (72×72), Expanded Conversation/History/Memory Drawer, and 6-tab Settings window with live mic meter and speech-detected indicator.
- **Permanent Local Memory (`ubuntu_sky/memory_db.py`)**: SQLite + FTS5 sessions, transcripts, facts, task logs, selective context retrieval, export (Markdown/JSON), and temporary conversation mode.
- **Local Wake Word, Shortcuts, Sound FX & Ubuntu Integration (`ubuntu_sky/wake_word.py`, `ubuntu_sky/sound_fx.py`, `ubuntu_sky/voices.py`, `ubuntu_sky/app.py`)**: Offline Vosk `"Spidey"` wake-word listener, GNOME custom keybinding registration with conflict detection, synthesized chimes, GNOME Keyring API key storage, single-instance IPC, system tray, and `assets/spidey.desktop` + original SVG/PNG icon.

## [0.1.0] - 2026-12-16 — Ubuntu-Sky Initial Wayland Release

### Added
- Native Wayland `ScreenCast` + `RemoteDesktop` portal session (`ubuntu_sky/portal.py`), PipeWire capture (`ubuntu_sky/screen_pipewire.py`), `libei` C bridge (`native/sky_ei.c`, `ubuntu_sky/input_ei.py`), Gemini Live integration, and initial floating PySide6 interface.
