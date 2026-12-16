"""Client-side audio intelligence: noise suppression, adaptive noise floor, VAD, pre-roll, and smart barge-in."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, List, Optional

import numpy as np
import webrtcvad

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = (SAMPLE_RATE * FRAME_MS) // 1000  # 320 samples
FRAME_BYTES = FRAME_SAMPLES * 2  # 640 bytes (S16LE mono)


@dataclass
class VadFrameResult:
    """Output from processing a single 20 ms 16 kHz PCM frame."""

    pcm_to_send: bytes
    display_level: float
    speech_detected: bool
    speech_started: bool
    speech_ended: bool
    barge_in_confirmed: bool
    noise_floor_rms: float
    frame_rms: float


class AudioIntelligenceProcessor:
    """Filters fan/keyboard/breathing/echo spikes and validates genuine human speech.

    Combines:
    - 1st-order DC/sub-100 Hz high-pass filter
    - Lightweight spectral noise reduction + 300-3400 Hz speech-band validation
    - Adaptive ambient noise-floor estimation (no fixed RMS threshold reliance)
    - WebRTC VAD with stricter mode during AI playback
    - 300 ms circular pre-roll buffer to preserve first syllables
    - Sustained-speech validation (~300-400 ms) before confirming barge-in
    - ~900 ms silence hang time for end-of-turn detection
    """

    def __init__(
        self,
        *,
        mic_sensitivity: float = 0.55,
        noise_suppression: bool = True,
        interruption_sensitivity: float = 0.45,
        end_of_speech_delay_ms: int = 900,
        pre_roll_ms: int = 300,
    ) -> None:
        self._vad_idle = webrtcvad.Vad(2)
        self._vad_barge = webrtcvad.Vad(3)

        self.mic_sensitivity = 0.55
        self.noise_suppression = True
        self.interruption_sensitivity = 0.45
        self.end_of_speech_delay_ms = 900
        self.pre_roll_ms = 300

        # State
        self._hp_prev_x = 0.0
        self._hp_prev_y = 0.0
        self._noise_floor = 0.004
        self._noise_spectrum: Optional[np.ndarray] = None
        self._freqs = np.fft.rfftfreq(FRAME_SAMPLES, d=1.0 / SAMPLE_RATE)
        self._speech_band_mask = (self._freqs >= 250.0) & (self._freqs <= 3600.0)
        self._window = np.hanning(FRAME_SAMPLES).astype(np.float32)

        self._pre_roll: Deque[bytes] = deque(maxlen=max(1, pre_roll_ms // FRAME_MS))
        self._pending_frames: List[bytes] = []
        self._speech_streak = 0
        self._gap_count = 0
        self._silence_frames = 0
        self._in_speech = False
        self._barge_confirmed_this_turn = False

        self.update_settings(
            mic_sensitivity=mic_sensitivity,
            noise_suppression=noise_suppression,
            interruption_sensitivity=interruption_sensitivity,
            end_of_speech_delay_ms=end_of_speech_delay_ms,
            pre_roll_ms=pre_roll_ms,
        )

    def update_settings(
        self,
        *,
        mic_sensitivity: Optional[float] = None,
        noise_suppression: Optional[bool] = None,
        interruption_sensitivity: Optional[float] = None,
        end_of_speech_delay_ms: Optional[int] = None,
        pre_roll_ms: Optional[int] = None,
    ) -> None:
        if mic_sensitivity is not None:
            self.mic_sensitivity = max(0.1, min(1.0, float(mic_sensitivity)))
        if noise_suppression is not None:
            self.noise_suppression = bool(noise_suppression)
        if interruption_sensitivity is not None:
            self.interruption_sensitivity = max(0.1, min(1.0, float(interruption_sensitivity)))
        if end_of_speech_delay_ms is not None:
            self.end_of_speech_delay_ms = max(300, min(2500, int(end_of_speech_delay_ms)))
        if pre_roll_ms is not None:
            self.pre_roll_ms = max(100, min(600, int(pre_roll_ms)))
            old = list(self._pre_roll)
            self._pre_roll = deque(old, maxlen=max(1, self.pre_roll_ms // FRAME_MS))

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pending_frames.clear()
        self._speech_streak = 0
        self._gap_count = 0
        self._silence_frames = 0
        self._in_speech = False
        self._barge_confirmed_this_turn = False

    def _high_pass(self, samples: np.ndarray) -> np.ndarray:
        """Removes DC offset and <100 Hz fan/handling rumble."""
        alpha = 0.96
        out = np.empty_like(samples, dtype=np.float32)
        px = self._hp_prev_x
        py = self._hp_prev_y
        for i, x in enumerate(samples):
            y = alpha * (py + x - px)
            out[i] = y
            px = float(x)
            py = float(y)
        self._hp_prev_x = px
        self._hp_prev_y = py
        return out

    def _spectral_denoise_and_ratio(self, samples: np.ndarray, is_quiet: bool) -> tuple[np.ndarray, float]:
        """Estimates speech-band ratio (250-3600 Hz) and applies gentle Wiener spectral attenuation."""
        spec = np.fft.rfft(samples)
        mag = np.abs(spec)
        power = mag * mag

        total_power = float(np.sum(power)) + 1e-9
        speech_power = float(np.sum(power[self._speech_band_mask]))
        speech_ratio = speech_power / total_power

        if self._noise_spectrum is None:
            if is_quiet:
                self._noise_spectrum = power.copy()
            else:
                # Start with a gentle flat baseline until a quiet frame arrives
                self._noise_spectrum = np.full_like(power, 1e-4)
        elif is_quiet:
            self._noise_spectrum = 0.92 * self._noise_spectrum + 0.08 * power

        if not self.noise_suppression:
            return samples, speech_ratio

        # Gentle Wiener-like spectral gain floor (0.18 prevents musical noise artifacts)
        noise_p = self._noise_spectrum + 1e-9
        gain = np.maximum(0.18, 1.0 - 1.15 * (noise_p / (power + 1e-9)))
        cleaned = np.fft.irfft(spec * gain, n=FRAME_SAMPLES).astype(np.float32)
        return cleaned, speech_ratio

    def process_frame(
        self,
        pcm_20ms: bytes,
        *,
        ai_speaking: bool = False,
        playback_rms: float = 0.0,
    ) -> VadFrameResult:
        """Processes exactly 20 ms (640 bytes) of 16 kHz S16LE mono PCM."""
        if len(pcm_20ms) != FRAME_BYTES:
            raise ValueError(f"Expected {FRAME_BYTES} bytes (20 ms @ 16 kHz), got {len(pcm_20ms)}.")

        raw_f = np.frombuffer(pcm_20ms, dtype=np.int16).astype(np.float32) / 32768.0
        hp = self._high_pass(raw_f)

        # Conservative sensitivity scale: 0.55 sensitivity -> ~1.0x gain (capped <= 1.35x)
        gain = 0.55 + (self.mic_sensitivity * 0.80)
        scaled = np.clip(hp * gain, -1.0, 1.0)
        raw_rms = float(np.sqrt(np.mean(scaled * scaled)))

        # Preliminary noise check before updating noise spectrum
        prelim_quiet = raw_rms < max(0.008, self._noise_floor * 2.2)
        cleaned, speech_ratio = self._spectral_denoise_and_ratio(scaled, is_quiet=prelim_quiet)
        frame_rms = float(np.sqrt(np.mean(cleaned * cleaned)))
        cleaned_i16 = np.clip(cleaned * 32767.0, -32768.0, 32767.0).astype(np.int16).tobytes()

        # Adaptive threshold derived from tracked noise floor + sensitivity
        # Lower mic_sensitivity => higher SNR bar
        snr_req = 3.4 - (self.mic_sensitivity * 1.6)  # 0.55 -> ~2.52x noise floor
        if ai_speaking:
            # Stronger speech-validation criteria while AI is speaking
            barge_factor = 1.8 - (self.interruption_sensitivity * 0.7)  # 0.45 -> ~1.48x stricter
            snr_req *= barge_factor

        min_floor = 0.0045 if not ai_speaking else 0.011
        echo_floor = playback_rms * (0.55 - 0.25 * self.interruption_sensitivity) if ai_speaking else 0.0
        energy_threshold = max(min_floor, self._noise_floor * snr_req, echo_floor)

        vad = self._vad_barge if ai_speaking else self._vad_idle
        try:
            vad_speech = bool(vad.is_speech(cleaned_i16, SAMPLE_RATE))
        except Exception:
            vad_speech = False

        # Reject sub-bass fan hum, high-freq clicks, and weak breathing
        min_band_ratio = 0.34 if not ai_speaking else 0.42
        is_valid_speech = (
            vad_speech
            and frame_rms >= energy_threshold
            and speech_ratio >= min_band_ratio
        )

        # Update adaptive noise floor only when not speaking
        if not is_valid_speech and not self._in_speech:
            if frame_rms < self._noise_floor:
                self._noise_floor = 0.85 * self._noise_floor + 0.15 * max(0.0015, frame_rms)
            else:
                self._noise_floor = 0.975 * self._noise_floor + 0.025 * min(frame_rms, self._noise_floor * 2.5)

        # Sustained-speech confirmation thresholds:
        # - During AI speaking: ~300-400 ms (default 0.45 sensitivity -> 360 ms = 18 frames)
        # - When AI is idle: ~120 ms (6 frames) so normal turns feel responsive while rejecting clicks
        if ai_speaking:
            req_ms = int(round(460 - self.interruption_sensitivity * 200))  # 0.45 -> 370 ms
            required_onset_frames = max(14, min(22, req_ms // FRAME_MS))  # 280..440 ms
            allowed_gap = 1
        else:
            required_onset_frames = 5  # 100 ms + 300 ms pre-roll
            allowed_gap = 2

        hang_frames = max(15, self.end_of_speech_delay_ms // FRAME_MS)

        speech_started = False
        speech_ended = False
        barge_in_confirmed = False
        pcm_out = b""

        if not self._in_speech:
            if is_valid_speech:
                self._speech_streak += 1
                self._gap_count = 0
                self._pending_frames.append(cleaned_i16)
                if self._speech_streak >= required_onset_frames:
                    # Confirmed genuine speech! Prepend pre-roll without duplicating pending frames
                    self._in_speech = True
                    self._silence_frames = 0
                    speech_started = True
                    if ai_speaking:
                        barge_in_confirmed = True
                        self._barge_confirmed_this_turn = True
                    # Prepend pre-roll frames recorded prior to pending onset
                    pre_frames = list(self._pre_roll)
                    pcm_out = b"".join(pre_frames + self._pending_frames)
                    self._pending_frames.clear()
                    self._pre_roll.clear()
            else:
                if self._speech_streak > 0 and self._gap_count < allowed_gap:
                    self._gap_count += 1
                    self._pending_frames.append(cleaned_i16)
                else:
                    # False spike (fan burst, key click, cough) -> push pending back into pre-roll and reset
                    for pf in self._pending_frames:
                        self._pre_roll.append(pf)
                    self._pending_frames.clear()
                    self._speech_streak = 0
                    self._gap_count = 0
                    self._pre_roll.append(cleaned_i16)
        else:
            # Active validated speech turn
            pcm_out = cleaned_i16
            if is_valid_speech or (vad_speech and frame_rms >= max(0.004, self._noise_floor * 1.7)):
                self._silence_frames = 0
            else:
                self._silence_frames += 1
                if self._silence_frames >= hang_frames:
                    self._in_speech = False
                    self._speech_streak = 0
                    self._gap_count = 0
                    self._silence_frames = 0
                    self._barge_confirmed_this_turn = False
                    speech_ended = True

        display_level = min(1.0, frame_rms * 4.2) if (self._in_speech or is_valid_speech) else min(0.18, frame_rms * 1.8)

        return VadFrameResult(
            pcm_to_send=pcm_out,
            display_level=display_level,
            speech_detected=self._in_speech,
            speech_started=speech_started,
            speech_ended=speech_ended,
            barge_in_confirmed=barge_in_confirmed,
            noise_floor_rms=self._noise_floor,
            frame_rms=frame_rms,
        )
