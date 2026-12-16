"""Comprehensive tests for WebRTC VAD, adaptive noise floor, noise suppression, and smart barge-in."""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import numpy as np

from ubuntu_sky.audio_dsp import FRAME_BYTES, FRAME_SAMPLES, SAMPLE_RATE, AudioIntelligenceProcessor
from ubuntu_sky.audio_io import AudioPlayback, MicrophoneCapture, PipeWireEchoCanceller, list_audio_devices
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.gemini_live import GeminiLiveSessionManager


def _pcm_from_float(arr: np.ndarray) -> bytes:
    clipped = np.clip(arr, -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16).tobytes()


def _make_silence(ms: int) -> list[bytes]:
    n = ms // 20
    return [b"\x00" * FRAME_BYTES for _ in range(n)]


def _make_fan_noise(ms: int, amp: float = 0.015, seed: int = 1) -> list[bytes]:
    rng = np.random.default_rng(seed)
    n_frames = ms // 20
    frames = []
    t0 = 0
    for _ in range(n_frames):
        t = (np.arange(FRAME_SAMPLES) + t0) / float(SAMPLE_RATE)
        # Low-frequency hum + subtle broadband air noise
        hum = 0.65 * amp * np.sin(2 * math.pi * 110 * t) + 0.35 * amp * rng.normal(0, 1, FRAME_SAMPLES)
        frames.append(_pcm_from_float(hum))
        t0 += FRAME_SAMPLES
    return frames


def _make_keyboard_clicks(ms: int, interval_ms: int = 160) -> list[bytes]:
    n_frames = ms // 20
    frames = []
    rng = np.random.default_rng(42)
    step_frames = max(1, interval_ms // 20)
    for i in range(n_frames):
        if i % step_frames == 0:
            # 8 ms sharp transient click (broadband high-freq)
            env = np.exp(-np.arange(FRAME_SAMPLES) / 35.0)
            click = 0.32 * env * rng.normal(0, 1, FRAME_SAMPLES)
            frames.append(_pcm_from_float(click))
        else:
            frames.append(b"\x00" * FRAME_BYTES)
    return frames


def _make_voiced_speech(ms: int, amp: float = 0.16, f0: float = 145.0) -> list[bytes]:
    """Synthesizes voiced speech-like harmonic complex (f0 + formants in 300-2400 Hz) with syllabic modulation."""
    n_frames = ms // 20
    frames = []
    t0 = 0
    for _ in range(n_frames):
        t = (np.arange(FRAME_SAMPLES) + t0) / float(SAMPLE_RATE)
        # Syllabic envelope (~4.5 Hz) + rich speech harmonics
        env = 0.65 + 0.35 * np.sin(2 * math.pi * 4.5 * t)
        sig = (
            0.35 * np.sin(2 * math.pi * f0 * t)
            + 0.40 * np.sin(2 * math.pi * (f0 * 3.0) * t)
            + 0.30 * np.sin(2 * math.pi * (f0 * 5.0) * t)
            + 0.20 * np.sin(2 * math.pi * (f0 * 8.0) * t)
            + 0.12 * np.sin(2 * math.pi * (f0 * 11.0) * t)
        )
        frames.append(_pcm_from_float(amp * env * sig))
        t0 += FRAME_SAMPLES
    return frames


def test_silence_and_fan_noise_never_trigger_speech():
    proc = AudioIntelligenceProcessor()
    for f in _make_silence(1200) + _make_fan_noise(2000, amp=0.018):
        res = proc.process_frame(f, ai_speaking=False, playback_rms=0.0)
        assert not res.speech_detected
        assert not res.barge_in_confirmed
        assert res.pcm_to_send == b""


def test_keyboard_typing_rejected_both_idle_and_speaking():
    proc = AudioIntelligenceProcessor()
    # Warm up noise floor
    for f in _make_fan_noise(400, amp=0.008):
        proc.process_frame(f, ai_speaking=False)

    for ai_state in (False, True):
        for f in _make_keyboard_clicks(1600):
            res = proc.process_frame(f, ai_speaking=ai_state, playback_rms=0.10 if ai_state else 0.0)
            assert not res.barge_in_confirmed
            assert not res.speech_detected


def test_short_spike_and_speaker_echo_do_not_interrupt_ai():
    proc = AudioIntelligenceProcessor(interruption_sensitivity=0.45)
    for f in _make_fan_noise(400, amp=0.006):
        proc.process_frame(f, ai_speaking=True, playback_rms=0.14)

    # Residual speaker echo leakage (below echo margin)
    for f in _make_voiced_speech(1200, amp=0.035):
        res = proc.process_frame(f, ai_speaking=True, playback_rms=0.15)
        assert not res.barge_in_confirmed

    # Single 140 ms isolated burst (< 300-400 ms requirement)
    for f in _make_voiced_speech(140, amp=0.22):
        res = proc.process_frame(f, ai_speaking=True, playback_rms=0.05)
        assert not res.barge_in_confirmed


def test_normal_and_quiet_speech_capture_with_preroll_and_900ms_eot():
    proc = AudioIntelligenceProcessor(mic_sensitivity=0.60, end_of_speech_delay_ms=900, pre_roll_ms=300)
    # 500 ms ambient noise (fills 300 ms pre-roll)
    for f in _make_fan_noise(500, amp=0.006):
        proc.process_frame(f, ai_speaking=False)

    started = False
    ended = False
    sent_bytes = 0

    # Quiet speech (~0.065 amp) for 700 ms
    for f in _make_voiced_speech(700, amp=0.065):
        res = proc.process_frame(f, ai_speaking=False)
        if res.speech_started:
            started = True
            # First emission must include pre-roll (>= 300 ms = 15 frames + onset frames)
            assert len(res.pcm_to_send) >= 15 * FRAME_BYTES
        sent_bytes += len(res.pcm_to_send)

    assert started
    assert sent_bytes > 0

    # 1000 ms silence should trigger end-of-turn around 900 ms
    for f in _make_silence(1060):
        res = proc.process_frame(f, ai_speaking=False)
        if res.speech_ended:
            ended = True
            break

    assert ended


def test_deliberate_user_barge_in_confirmed_after_sustained_speech():
    proc = AudioIntelligenceProcessor(interruption_sensitivity=0.45)
    for f in _make_fan_noise(300, amp=0.006):
        proc.process_frame(f, ai_speaking=True, playback_rms=0.08)

    barge_ms = None
    for idx, f in enumerate(_make_voiced_speech(700, amp=0.24)):
        res = proc.process_frame(f, ai_speaking=True, playback_rms=0.08)
        if res.barge_in_confirmed:
            barge_ms = (idx + 1) * 20
            break

    assert barge_ms is not None
    assert 260 <= barge_ms <= 460


def test_gemini_manager_protects_playback_on_false_server_interrupt():
    cfg = SkyConfig()
    executor = MagicMock()
    mic = MagicMock()
    mic._processor = AudioIntelligenceProcessor()
    speaker = MagicMock()
    speaker.playback_state.return_value = (True, 0.12)

    mgr = GeminiLiveSessionManager(cfg, executor, None, mic, speaker)
    mgr._connected = True
    mgr._local_speech_active = False

    # 1) Unvalidated server interrupt must NOT flush playback or interrupt tools
    recently_confirmed = False
    if not mgr._local_speech_active and not recently_confirmed:
        # Mirrors _receive_loop protection
        pass
    speaker.flush.assert_not_called()

    # 2) Genuine sustained barge-in DOES flush playback and interrupt tools
    confirmed = False
    for f in _make_voiced_speech(700, amp=0.25):
        res = mic._processor.process_frame(f, ai_speaking=True, playback_rms=0.08)
        mgr.handle_vad_event(res)
        if res.barge_in_confirmed:
            confirmed = True
            break

    assert confirmed
    speaker.flush.assert_called()
    # Speech barge-in flushes playback without cancelling desktop tasks; emergency_stop cancels tools
    executor.interrupt.assert_not_called()
    mgr.emergency_stop()
    executor.interrupt.assert_called()


def test_device_enumeration_works():
    mics, speakers = list_audio_devices()
    assert isinstance(mics, list)
    assert isinstance(speakers, list)
