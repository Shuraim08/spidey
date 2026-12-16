"""Client-side audio intelligence: noise suppression, adaptive noise floor, VAD, pre-roll, cough/echo rejection, and smart barge-in."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time
from typing import Callable, Deque, List, Optional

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
    barge_in_tentative: bool
    barge_in_confirmed: bool
    noise_floor_rms: float
    frame_rms: float
    rejection_reason: str = ""


class AudioIntelligenceProcessor:
    """Filters fan/keyboard/breathing/cough/echo spikes and validates genuine human speech.

    Combines:
    - 1st-order DC/sub-100 Hz high-pass filter
    - Lightweight spectral noise reduction + 250-3600 Hz speech-band validation
    - Impulsive cough/click crest-factor + breathing filter
    - Adaptive ambient noise-floor estimation (no fixed RMS threshold reliance)
    - WebRTC VAD with stricter mode during AI playback
    - 300 ms circular pre-roll buffer to preserve first syllables
    - Tentative soft-ducking (~80 ms) + sustained-speech validation (~300-420 ms) before confirming barge-in
    - Dynamic adaptive end-of-turn silence hang time (550 ms .. 2500 ms)
    """

    def __init__(
        self,
        *,
        mic_sensitivity: float = 0.55,
        noise_suppression: bool = True,
        interruption_sensitivity: float = 0.45,
        end_of_speech_delay_ms: int = 900,
        pre_roll_ms: int = 300,
        on_diag: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self._vad_idle = webrtcvad.Vad(2)
        self._vad_barge = webrtcvad.Vad(3)
        self._on_diag = on_diag

        self.mic_sensitivity = 0.55
        self.noise_suppression = True
        self.interruption_sensitivity = 0.45
        self.end_of_speech_delay_ms = 900
        self._dynamic_eot_ms: Optional[int] = None
        self.pre_roll_ms = 300

        # State
        self._hp_prev_x = 0.0
        self._hp_prev_y = 0.0
        self._noise_floor = 0.004
        self._noise_spectrum: Optional[np.ndarray] = None
        self._freqs = np.fft.rfftfreq(FRAME_SAMPLES, d=1.0 / SAMPLE_RATE)
        self._speech_band_mask = (self._freqs >= 250.0) & (self._freqs <= 3600.0)
        self._breath_high_mask = self._freqs >= 4000.0

        self._pre_roll: Deque[bytes] = deque(maxlen=max(1, pre_roll_ms // FRAME_MS))
        self._pending_frames: List[bytes] = []
        self._speech_streak = 0
        self._gap_count = 0
        self._silence_frames = 0
        self._in_speech = False
        self._tentative_ducking = False
        self._barge_confirmed_this_turn = False
        self._echo_reject_streak = 0
        self._cough_reject_streak = 0
        self._last_speech_frame_mono = 0.0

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

    def set_dynamic_eot_ms(self, eot_ms: Optional[int]) -> None:
        """Sets per-turn adaptive end-of-turn silence hang (None resets to base setting)."""
        if eot_ms is None:
            self._dynamic_eot_ms = None
        else:
            self._dynamic_eot_ms = max(450, min(2500, int(eot_ms)))

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pending_frames.clear()
        self._speech_streak = 0
        self._gap_count = 0
        self._silence_frames = 0
        self._in_speech = False
        self._tentative_ducking = False
        self._barge_confirmed_this_turn = False
        self._dynamic_eot_ms = None
        self._last_speech_frame_mono = 0.0

    def _emit_diag(self, cat: str, detail: str) -> None:
        if self._on_diag is not None:
            try:
                self._on_diag(cat, detail)
            except Exception:
                pass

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

    def _spectral_denoise_and_ratios(
        self, samples: np.ndarray, is_quiet: bool
    ) -> tuple[np.ndarray, float, float]:
        """Returns (cleaned_samples, speech_band_ratio, high_breath_ratio)."""
        spec = np.fft.rfft(samples)
        mag = np.abs(spec)
        power = mag * mag

        total_power = float(np.sum(power)) + 1e-9
        speech_power = float(np.sum(power[self._speech_band_mask]))
        high_power = float(np.sum(power[self._breath_high_mask]))
        speech_ratio = speech_power / total_power
        high_ratio = high_power / total_power

        if self._noise_spectrum is None:
            if is_quiet:
                self._noise_spectrum = power.copy()
            else:
                self._noise_spectrum = np.full_like(power, 1e-4)
        elif is_quiet:
            self._noise_spectrum = 0.92 * self._noise_spectrum + 0.08 * power

        if not self.noise_suppression:
            return samples, speech_ratio, high_ratio

        noise_p = self._noise_spectrum + 1e-9
        gain = np.maximum(0.18, 1.0 - 1.15 * (noise_p / (power + 1e-9)))
        cleaned = np.fft.irfft(spec * gain, n=FRAME_SAMPLES).astype(np.float32)
        return cleaned, speech_ratio, high_ratio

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

        prelim_quiet = raw_rms < max(0.008, self._noise_floor * 2.2)
        cleaned, speech_ratio, high_ratio = self._spectral_denoise_and_ratios(scaled, is_quiet=prelim_quiet)
        frame_rms = float(np.sqrt(np.mean(cleaned * cleaned)))
        peak_abs = float(np.max(np.abs(cleaned)))
        crest_factor = peak_abs / max(frame_rms, 1e-6)
        cleaned_i16 = np.clip(cleaned * 32767.0, -32768.0, 32767.0).astype(np.int16).tobytes()

        snr_req = 3.4 - (self.mic_sensitivity * 1.6)
        if ai_speaking:
            barge_factor = 1.8 - (self.interruption_sensitivity * 0.7)
            snr_req *= barge_factor

        min_floor = 0.0045 if not ai_speaking else 0.011
        echo_floor = playback_rms * (0.55 - 0.25 * self.interruption_sensitivity) if ai_speaking else 0.0
        energy_threshold = max(min_floor, self._noise_floor * snr_req, echo_floor)

        vad = self._vad_barge if ai_speaking else self._vad_idle
        try:
            vad_speech = bool(vad.is_speech(cleaned_i16, SAMPLE_RATE))
        except Exception:
            vad_speech = False

        min_band_ratio = 0.34 if not ai_speaking else 0.42
        # Breathing has high >4kHz air noise ratio with weak harmonic band; impulsive coughs have huge crest factor
        is_breath_or_impulse = (high_ratio > 0.42 and speech_ratio < 0.50) or (crest_factor > 6.8 and ai_speaking)
        is_echo_blocked = ai_speaking and vad_speech and frame_rms < echo_floor and frame_rms >= min_floor

        rejection_reason = ""
        if is_echo_blocked:
            rejection_reason = "acoustic_echo"
            self._echo_reject_streak += 1
            if self._echo_reject_streak == 5:
                self._emit_diag("acoustic_echo_rejected", f"Rejected residual speaker echo (rms={frame_rms:.4f} < echo_floor={echo_floor:.4f})")
        else:
            self._echo_reject_streak = 0

        if is_breath_or_impulse and vad_speech:
            rejection_reason = "cough_or_breath"
            self._cough_reject_streak += 1
            if self._cough_reject_streak == 3:
                self._emit_diag("cough_breath_rejected", f"Rejected breath/impulse burst (crest={crest_factor:.2f}, hi={high_ratio:.2f})")
        else:
            self._cough_reject_streak = 0

        is_valid_speech = (
            vad_speech
            and frame_rms >= energy_threshold
            and speech_ratio >= min_band_ratio
            and not is_breath_or_impulse
        )

        # Update adaptive noise floor only when not speaking
        if not is_valid_speech and not self._in_speech:
            if frame_rms < self._noise_floor:
                self._noise_floor = 0.85 * self._noise_floor + 0.15 * max(0.0015, frame_rms)
            else:
                self._noise_floor = 0.975 * self._noise_floor + 0.025 * min(frame_rms, self._noise_floor * 2.5)

        if ai_speaking:
            req_ms = int(round(460 - self.interruption_sensitivity * 200))
            required_onset_frames = max(14, min(22, req_ms // FRAME_MS))  # 280..440 ms
            allowed_gap = 1
        else:
            required_onset_frames = 5  # 100 ms + 300 ms pre-roll
            allowed_gap = 2

        effective_eot_ms = self._dynamic_eot_ms if self._dynamic_eot_ms is not None else self.end_of_speech_delay_ms
        hang_frames = max(15, effective_eot_ms // FRAME_MS)

        speech_started = False
        speech_ended = False
        barge_in_tentative = False
        barge_in_confirmed = False
        pcm_out = b""

        if not self._in_speech:
            if is_valid_speech:
                self._speech_streak += 1
                self._gap_count = 0
                self._last_speech_frame_mono = time.monotonic()
                if len(self._pending_frames) < 40:
                    self._pending_frames.append(cleaned_i16)
                if ai_speaking and self._speech_streak >= 4 and not self._tentative_ducking:
                    self._tentative_ducking = True
                    barge_in_tentative = True

                if self._speech_streak >= required_onset_frames:
                    self._in_speech = True
                    self._silence_frames = 0
                    self._tentative_ducking = False
                    speech_started = True
                    if ai_speaking:
                        barge_in_confirmed = True
                        self._barge_confirmed_this_turn = True
                    pre_frames = list(self._pre_roll)
                    pcm_out = b"".join(pre_frames + self._pending_frames)
                    self._pending_frames.clear()
                    self._pre_roll.clear()
            else:
                if self._speech_streak > 0 and self._gap_count < allowed_gap:
                    self._gap_count += 1
                    self._pending_frames.append(cleaned_i16)
                else:
                    if self._tentative_ducking:
                        self._tentative_ducking = False
                        if not rejection_reason:
                            rejection_reason = "short_burst_unconfirmed"
                    for pf in self._pending_frames:
                        self._pre_roll.append(pf)
                    self._pending_frames.clear()
                    self._speech_streak = 0
                    self._gap_count = 0
                    self._pre_roll.append(cleaned_i16)
        else:
            pcm_out = cleaned_i16
            if len(self._pending_frames) < 40:
                pass
            if is_valid_speech or (vad_speech and frame_rms >= max(0.004, self._noise_floor * 1.7) and not is_breath_or_impulse):
                self._silence_frames = 0
                self._last_speech_frame_mono = time.monotonic()
            else:
                self._silence_frames += 1
                if self._silence_frames >= hang_frames:
                    self._in_speech = False
                    self._speech_streak = 0
                    self._gap_count = 0
                    self._silence_frames = 0
                    self._barge_confirmed_this_turn = False
                    self._dynamic_eot_ms = None
                    speech_ended = True

        display_level = min(1.0, frame_rms * 4.2) if (self._in_speech or is_valid_speech) else min(0.18, frame_rms * 1.8)

        return VadFrameResult(
            pcm_to_send=pcm_out,
            display_level=display_level,
            speech_detected=self._in_speech,
            speech_started=speech_started,
            speech_ended=speech_ended,
            barge_in_tentative=barge_in_tentative,
            barge_in_confirmed=barge_in_confirmed,
            noise_floor_rms=self._noise_floor,
            frame_rms=frame_rms,
            rejection_reason=rejection_reason,
        )
