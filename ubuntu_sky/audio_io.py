"""PipeWire WebRTC AEC, device enumeration, 16 kHz mic capture, and 24 kHz PCM playback."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import gi
import numpy as np

from ubuntu_sky.audio_dsp import (
    FRAME_BYTES,
    SAMPLE_RATE as INPUT_SAMPLE_RATE,
    AudioIntelligenceProcessor,
    VadFrameResult,
)

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)

OUTPUT_SAMPLE_RATE = 24000
AEC_SOURCE_NAME = "spidey_aec_src"
AEC_SINK_NAME = "spidey_aec_sink"


@dataclass
class AudioDeviceInfo:
    name: str
    description: str


def compute_rms_level(pcm_s16le: bytes) -> float:
    """Returns normalized 0.0..1.0 RMS amplitude for 16-bit LE mono PCM."""
    if len(pcm_s16le) < 2:
        return 0.0
    arr = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32)
    rms = float(np.sqrt(np.mean(arr * arr))) / 32768.0
    return min(1.0, rms * 3.5)


def compute_raw_rms(pcm_s16le: bytes) -> float:
    if len(pcm_s16le) < 2:
        return 0.0
    arr = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(arr * arr)))


def list_audio_devices() -> Tuple[List[AudioDeviceInfo], List[AudioDeviceInfo]]:
    """Enumerates (microphones, speakers) via pactl, excluding monitors and virtual AEC nodes."""
    mics: List[AudioDeviceInfo] = []
    speakers: List[AudioDeviceInfo] = []
    if not shutil.which("pactl"):
        return mics, speakers

    def _parse(kind: str) -> List[AudioDeviceInfo]:
        out: List[AudioDeviceInfo] = []
        try:
            res = subprocess.run(
                ["pactl", "list", kind],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode != 0:
                return out
            cur_name: Optional[str] = None
            cur_desc: Optional[str] = None
            for line in res.stdout.splitlines():
                s = line.strip()
                if s.startswith("Name:"):
                    if cur_name and not cur_name.endswith(".monitor") and not cur_name.startswith("spidey_aec_"):
                        out.append(AudioDeviceInfo(cur_name, cur_desc or cur_name))
                    cur_name = s.split("Name:", 1)[1].strip()
                    cur_desc = None
                elif s.startswith("Description:"):
                    cur_desc = s.split("Description:", 1)[1].strip()
            if cur_name and not cur_name.endswith(".monitor") and not cur_name.startswith("spidey_aec_"):
                out.append(AudioDeviceInfo(cur_name, cur_desc or cur_name))
        except Exception:
            pass
        return out

    mics = _parse("sources")
    speakers = _parse("sinks")
    return mics, speakers


class PipeWireEchoCanceller:
    """Manages PipeWire's WebRTC module-echo-cancel so speaker playback is the AEC reference."""

    def __init__(self) -> None:
        self._module_id: Optional[str] = None
        self._active = False
        self._lock = threading.RLock()

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def source_name(self) -> Optional[str]:
        return AEC_SOURCE_NAME if self._active else None

    @property
    def sink_name(self) -> Optional[str]:
        return AEC_SINK_NAME if self._active else None

    @staticmethod
    def cleanup_stale_modules() -> None:
        if not shutil.which("pactl"):
            return
        try:
            res = subprocess.run(
                ["pactl", "list", "short", "modules"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode != 0:
                return
            for line in res.stdout.splitlines():
                if "module-echo-cancel" in line and AEC_SOURCE_NAME in line:
                    mod_id = line.split()[0]
                    subprocess.run(["pactl", "unload-module", mod_id], capture_output=True, timeout=3)
        except Exception:
            pass

    def start(
        self,
        *,
        source_master: str = "",
        sink_master: str = "",
        noise_suppression: bool = True,
    ) -> bool:
        with self._lock:
            self.stop()
            if not shutil.which("pactl"):
                return False
            self.cleanup_stale_modules()

            aec_args = (
                f"webrtc.gain_control=false "
                f"webrtc.noise_suppression={'true' if noise_suppression else 'false'} "
                f"webrtc.high_pass_filter=true "
                f"webrtc.extended_filter=true "
                f"webrtc.delay_agnostic=true"
            )
            cmd = [
                "pactl",
                "load-module",
                "module-echo-cancel",
                "aec_method=webrtc",
                f"source_name={AEC_SOURCE_NAME}",
                f"sink_name={AEC_SINK_NAME}",
                "rate=48000",
                "channels=1",
                f"aec_args={aec_args}",
            ]
            if source_master:
                cmd.append(f"source_master={source_master}")
            if sink_master:
                cmd.append(f"sink_master={sink_master}")

            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=4)
                if res.returncode == 0 and res.stdout.strip():
                    self._module_id = res.stdout.strip()
                    self._active = True
                    return True
            except Exception:
                pass
            self._module_id = None
            self._active = False
            return False

    def stop(self) -> None:
        with self._lock:
            if self._module_id and shutil.which("pactl"):
                try:
                    subprocess.run(
                        ["pactl", "unload-module", self._module_id],
                        capture_output=True,
                        timeout=3,
                    )
                except Exception:
                    pass
            self._module_id = None
            self._active = False


class MicrophoneCapture:
    """Captures 16 kHz 16-bit LE mono PCM with optional AudioIntelligenceProcessor gating."""

    def __init__(
        self,
        on_audio: Optional[Callable[[bytes, float], None]] = None,
        sample_rate: int = INPUT_SAMPLE_RATE,
        device: Optional[str] = None,
        processor: Optional[AudioIntelligenceProcessor] = None,
        on_vad_event: Optional[Callable[[VadFrameResult], None]] = None,
        playback_state_provider: Optional[Callable[[], Tuple[bool, float]]] = None,
    ) -> None:
        self._on_audio = on_audio
        self._sample_rate = sample_rate
        self._device = device
        self._processor = processor
        self._on_vad_event = on_vad_event
        self._playback_state_provider = playback_state_provider
        self._pipeline: Optional[Gst.Pipeline] = None
        self._appsink = None
        self._muted = False
        self._running = False
        self._pcm_buf = bytearray()

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        if muted and self._processor is not None:
            self._processor.reset()
            self._pcm_buf.clear()

    @property
    def is_muted(self) -> bool:
        return self._muted

    def set_device(self, device: Optional[str]) -> None:
        self._device = device

    def start(self) -> None:
        if self._running:
            return
        self._pcm_buf.clear()
        if self._processor is not None:
            self._processor.reset()
        dev_prop = f'device="{self._device}"' if self._device else ""
        desc = (
            f"pulsesrc {dev_prop} buffer-time=40000 latency-time=20000 ! "
            f"audioconvert ! audioresample ! "
            f"audio/x-raw,format=S16LE,channels=1,rate={self._sample_rate} ! "
            f"appsink name=micsink emit-signals=true max-buffers=48 drop=true sync=false"
        )
        self._pipeline = Gst.parse_launch(desc)
        self._appsink = self._pipeline.get_by_name("micsink")
        self._appsink.connect("new-sample", self._on_sample)
        ret = self._pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise RuntimeError("Failed to start microphone capture pipeline.")
        self._running = True

    def _on_sample(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            data = bytes(map_info.data)
        finally:
            buf.unmap(map_info)

        if self._muted:
            if self._on_audio is not None:
                self._on_audio(b"", 0.0)
            return Gst.FlowReturn.OK

        if self._processor is None:
            level = compute_rms_level(data)
            if self._on_audio is not None:
                self._on_audio(data, level)
            return Gst.FlowReturn.OK

        self._pcm_buf.extend(data)
        while len(self._pcm_buf) >= FRAME_BYTES:
            frame = bytes(self._pcm_buf[:FRAME_BYTES])
            del self._pcm_buf[:FRAME_BYTES]
            ai_speaking, pb_rms = (False, 0.0)
            if self._playback_state_provider is not None:
                ai_speaking, pb_rms = self._playback_state_provider()
            res = self._processor.process_frame(
                frame,
                ai_speaking=ai_speaking,
                playback_rms=pb_rms,
            )
            if self._on_vad_event is not None:
                self._on_vad_event(res)
            if self._on_audio is not None:
                self._on_audio(res.pcm_to_send, res.display_level)
        return Gst.FlowReturn.OK

    def stop(self) -> None:
        self._running = False
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
        self._appsink = None
        self._pcm_buf.clear()


class AudioPlayback:
    """Plays 24 kHz 16-bit LE mono PCM audio with echo-reference routing, soft-ducking, and instant flush."""

    def __init__(
        self,
        sample_rate: int = OUTPUT_SAMPLE_RATE,
        device: Optional[str] = None,
        on_level: Optional[Callable[[float], None]] = None,
        on_underrun: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._sample_rate = sample_rate
        self._device = device
        self._on_level = on_level
        self._on_underrun = on_underrun
        self._pipeline: Optional[Gst.Pipeline] = None
        self._appsrc = None
        self._lock = threading.Lock()
        self._running = False
        self._last_write_time = 0.0
        self._buffered_until = 0.0
        self._last_raw_rms = 0.0
        self._external_active_until = 0.0
        self._duck_gain = 1.0
        self._expecting_stream = False

    def set_device(self, device: Optional[str]) -> None:
        self._device = device

    def set_ducked(self, ducked: bool) -> None:
        """Gently ducks playback during tentative speech before confirming interruption."""
        self._duck_gain = 0.25 if ducked else 1.0

    def set_expecting_stream(self, active: bool) -> None:
        self._expecting_stream = bool(active)

    def mark_external_playback(self, duration_sec: float, rms: float = 0.12) -> None:
        """Marks short local chime playback so echo/reverb guard stays aware."""
        now = time.monotonic()
        self._external_active_until = max(self._external_active_until, now + duration_sec + 0.25)
        self._last_raw_rms = max(self._last_raw_rms, rms)

    def playback_state(self) -> Tuple[bool, float]:
        """Returns (is_playback_active_including_reverb_tail, smoothed_raw_rms)."""
        now = time.monotonic()
        active = now < max(self._buffered_until, self._external_active_until)
        if not active:
            self._last_raw_rms *= 0.85
            return False, 0.0
        return True, self._last_raw_rms

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._build_pipeline_locked()
            self._running = True

    def _build_pipeline_locked(self) -> None:
        dev_prop = f'device="{self._device}"' if self._device else ""
        desc = (
            f"appsrc name=spksrc is-live=true format=time block=false "
            f"caps=audio/x-raw,format=S16LE,channels=1,rate={self._sample_rate},layout=interleaved ! "
            f"audioconvert ! audioresample ! "
            f"pulsesink {dev_prop} buffer-time=80000 latency-time=20000 sync=false"
        )
        self._pipeline = Gst.parse_launch(desc)
        self._appsrc = self._pipeline.get_by_name("spksrc")
        ret = self._pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Failed to start speaker playback pipeline.")

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        now = time.monotonic()
        if self._expecting_stream and self._buffered_until > 0 and now > self._buffered_until:
            if self._on_underrun is not None:
                self._on_underrun(f"Playback buffer gap of {(now - self._buffered_until)*1000:.0f} ms")
        chunk_sec = len(pcm_bytes) / float(self._sample_rate * 2)
        self._last_write_time = now
        self._buffered_until = max(now, self._buffered_until) + chunk_sec + 0.30
        raw_rms = compute_raw_rms(pcm_bytes)
        self._last_raw_rms = 0.6 * self._last_raw_rms + 0.4 * raw_rms

        out_bytes = pcm_bytes
        if self._duck_gain < 0.99:
            arr = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) * self._duck_gain
            out_bytes = np.clip(arr, -32768.0, 32767.0).astype(np.int16).tobytes()

        with self._lock:
            if not self._running or self._appsrc is None:
                return
            buf = Gst.Buffer.new_wrapped(out_bytes)
            self._appsrc.emit("push-buffer", buf)
        if self._on_level is not None:
            self._on_level(compute_rms_level(out_bytes))

    def flush(self) -> None:
        """Immediately clears buffered audio on confirmed barge-in or emergency stop."""
        with self._lock:
            self._buffered_until = 0.0
            self._last_raw_rms = 0.0
            self._duck_gain = 1.0
            self._expecting_stream = False
            if not self._running or self._pipeline is None:
                return
            try:
                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
            self._appsrc = None
            self._build_pipeline_locked()
        if self._on_level is not None:
            self._on_level(0.0)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._buffered_until = 0.0
            self._last_raw_rms = 0.0
            if self._pipeline is not None:
                try:
                    self._pipeline.set_state(Gst.State.NULL)
                except Exception:
                    pass
                self._pipeline = None
            self._appsrc = None
