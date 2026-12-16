"""PoC 7: Live PipeWire WebRTC AEC + client-side VAD test with speaker playback."""

from __future__ import annotations

import math
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.audio_dsp import AudioIntelligenceProcessor
from ubuntu_sky.audio_io import (
    AudioPlayback,
    MicrophoneCapture,
    PipeWireEchoCanceller,
    list_audio_devices,
)


def make_speech_band_playback(duration_sec: float = 1.5, sr: int = 24000) -> bytes:
    n = int(sr * duration_sec)
    buf = bytearray()
    for i in range(n):
        t = i / float(sr)
        val = int(0.18 * 32767 * (0.6 * math.sin(2 * math.pi * 440 * t) + 0.4 * math.sin(2 * math.pi * 880 * t)))
        buf += struct.pack("<h", val)
    return bytes(buf)


def main() -> int:
    mics, speakers = list_audio_devices()
    print(f"[PoC 7] Found {len(mics)} mic(s), {len(speakers)} speaker(s)")

    aec = PipeWireEchoCanceller()
    aec_ok = aec.start(noise_suppression=True)
    print(f"[PoC 7] PipeWire WebRTC AEC active={aec_ok} (src={aec.source_name}, sink={aec.sink_name})")

    proc = AudioIntelligenceProcessor(
        mic_sensitivity=0.55,
        noise_suppression=True,
        interruption_sensitivity=0.45,
        end_of_speech_delay_ms=900,
    )

    spk = AudioPlayback(device=aec.sink_name)
    barge_count = 0
    frames_seen = 0

    def on_vad(res) -> None:
        nonlocal barge_count, frames_seen
        frames_seen += 1
        if res.barge_in_confirmed:
            barge_count += 1

    mic = MicrophoneCapture(
        device=aec.source_name,
        processor=proc,
        on_vad_event=on_vad,
        playback_state_provider=spk.playback_state,
    )

    try:
        spk.start()
        mic.start()
        # Play 1.5s loudspeaker tone through AEC sink reference while room is silent
        spk.write(make_speech_band_playback(1.5))
        time.sleep(1.8)
        print(
            f"[PoC 7] Processed {frames_seen} 20ms frames during speaker playback; "
            f"false_barge_ins={barge_count}, adaptive_noise_floor={proc._noise_floor:.5f}"
        )
        if frames_seen < 20:
            print("[PoC 7] FAIL: Too few frames captured.")
            return 1
        if barge_count > 0:
            print("[PoC 7] FAIL: False barge-in occurred during playback.")
            return 1
        print("[PoC 7] PASS: PipeWire WebRTC AEC + client VAD completed with 0 false interruptions.")
        return 0
    finally:
        mic.stop()
        spk.stop()
        aec.stop()


if __name__ == "__main__":
    raise SystemExit(main())
