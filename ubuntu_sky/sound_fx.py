"""Subtle synthesized Royal Liquid Glass sound effects for SPIDEY."""

from __future__ import annotations

import math
import struct
from typing import Dict, List, Optional, Tuple

from ubuntu_sky.audio_io import OUTPUT_SAMPLE_RATE, AudioPlayback


def _synth_chime(
    notes: List[Tuple[float, float, float]],
    volume: float = 0.55,
    sample_rate: int = OUTPUT_SAMPLE_RATE,
) -> Tuple[bytes, float]:
    """Synthesizes warm soft-attack sine+harmonic chimes as 24 kHz S16LE mono PCM.

    notes: list of (start_sec, duration_sec, freq_hz)
    """
    total_sec = max((s + d for s, d, _ in notes), default=0.0) + 0.04
    total_samples = int(total_sec * sample_rate)
    mix = [0.0] * total_samples
    master = max(0.0, min(1.0, float(volume))) * 0.16

    for start_s, dur_s, freq in notes:
        i0 = int(start_s * sample_rate)
        n = int(dur_s * sample_rate)
        for k in range(n):
            idx = i0 + k
            if idx >= total_samples:
                break
            t = k / float(sample_rate)
            u = k / float(max(1, n - 1))
            # Soft bell envelope: gentle 12ms attack + exponential release
            attack = min(1.0, t / 0.012)
            decay = math.exp(-4.2 * u) * (1.0 - u * 0.25)
            env = attack * decay
            sample = (
                0.80 * math.sin(2.0 * math.pi * freq * t)
                + 0.20 * math.sin(2.0 * math.pi * (freq * 2.0) * t)
            )
            mix[idx] += master * env * sample

    pcm = bytearray(total_samples * 2)
    for i, v in enumerate(mix):
        val = max(-32767, min(32767, int(v * 32767.0)))
        struct.pack_into("<h", pcm, i * 2, val)
    return bytes(pcm), total_sec


CHIME_PATTERNS: Dict[str, List[Tuple[float, float, float]]] = {
    "activation": [(0.00, 0.14, 523.25), (0.09, 0.22, 659.25)],
    "sleep": [(0.00, 0.14, 587.33), (0.10, 0.22, 440.00)],
    "connected": [(0.00, 0.16, 440.00), (0.07, 0.18, 554.37), (0.14, 0.24, 659.25)],
    "task_complete": [(0.00, 0.12, 659.25), (0.10, 0.20, 783.99)],
    "permission": [(0.00, 0.24, 587.33)],
    "error": [(0.00, 0.14, 329.63), (0.13, 0.20, 293.66)],
}


class SoundEffectsPlayer:
    """Plays short soft chimes through AudioPlayback while suppressing echo/false barge-in."""

    def __init__(
        self,
        speaker: Optional[AudioPlayback] = None,
        *,
        enabled: bool = True,
        volume: float = 0.55,
    ) -> None:
        self.speaker = speaker
        self.enabled = bool(enabled)
        self.volume = max(0.0, min(1.0, float(volume)))

    def play(self, cue: str) -> bool:
        if not self.enabled or self.volume <= 0.01 or self.speaker is None:
            return False
        pattern = CHIME_PATTERNS.get(cue)
        if not pattern:
            return False
        pcm, dur = _synth_chime(pattern, volume=self.volume)
        self.speaker.mark_external_playback(dur, rms=0.09 * self.volume)
        self.speaker.write(pcm)
        return True
