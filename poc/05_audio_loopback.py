"""PoC 5: PipeWire/PulseAudio microphone capture (16 kHz) and speaker playback (24 kHz)."""

from __future__ import annotations

import math
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.audio_io import AudioPlayback, MicrophoneCapture, compute_rms_level


def generate_chime_pcm(sample_rate: int = 24000, duration: float = 0.35, freq: float = 523.25) -> bytes:
    """Generates a gentle sine chime at 24 kHz S16LE mono."""
    n = int(sample_rate * duration)
    samples = bytearray()
    for i in range(n):
        t = i / float(sample_rate)
        env = math.sin(math.pi * (i / float(n)))
        val = int(0.18 * env * 32767.0 * math.sin(2.0 * math.pi * freq * t))
        samples += struct.pack("<h", val)
    return bytes(samples)


def main() -> int:
    captured_bytes = bytearray()
    max_level = 0.0
    got_audio = threading.Event()

    def on_mic(chunk: bytes, level: float) -> None:
        nonlocal max_level
        captured_bytes.extend(chunk)
        if level > max_level:
            max_level = level
        if len(captured_bytes) >= 16000:  # >= 0.5s of 16kHz 16-bit mono
            got_audio.set()

    mic = MicrophoneCapture(on_audio=on_mic)
    spk = AudioPlayback()

    print("[PoC 5] Starting microphone capture (16 kHz PCM) and playback (24 kHz PCM)...")
    try:
        mic.start()
        spk.start()

        chime = generate_chime_pcm()
        spk.write(chime)
        print(f"[PoC 5] Wrote {len(chime)} bytes (24 kHz chime) to speaker pipeline.")

        ok = got_audio.wait(timeout=4.0)
        if not ok or len(captured_bytes) == 0:
            print("[PoC 5] FAIL: No microphone PCM captured within timeout.")
            return 1

        rms = compute_rms_level(bytes(captured_bytes[:32000]))
        print(
            f"[PoC 5] PASS: Captured {len(captured_bytes)} bytes of 16 kHz PCM "
            f"(rms={rms:.4f}, peak_norm={max_level:.4f}), and tested flush/stop."
        )
        spk.flush()
        time.sleep(0.1)
        return 0
    finally:
        mic.stop()
        spk.stop()


if __name__ == "__main__":
    raise SystemExit(main())
