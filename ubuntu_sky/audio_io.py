"""Low-latency PipeWire/PulseAudio microphone capture and PCM playback via GStreamer."""

from __future__ import annotations

import threading
from typing import Callable, Optional

import gi
import numpy as np

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000


def compute_rms_level(pcm_s16le: bytes) -> float:
    """Returns normalized 0.0..1.0 RMS amplitude for 16-bit LE mono PCM."""
    if len(pcm_s16le) < 2:
        return 0.0
    arr = np.frombuffer(pcm_s16le, dtype=np.int16).astype(np.float32)
    rms = float(np.sqrt(np.mean(arr * arr))) / 32768.0
    return min(1.0, rms * 3.5)


class MicrophoneCapture:
    """Captures 16 kHz 16-bit LE mono PCM from default PipeWire/PulseAudio source."""

    def __init__(
        self,
        on_audio: Optional[Callable[[bytes, float], None]] = None,
        sample_rate: int = INPUT_SAMPLE_RATE,
        device: Optional[str] = None,
    ) -> None:
        self._on_audio = on_audio
        self._sample_rate = sample_rate
        self._device = device
        self._pipeline: Optional[Gst.Pipeline] = None
        self._appsink = None
        self._muted = False
        self._running = False

    def set_muted(self, muted: bool) -> None:
        self._muted = muted

    @property
    def is_muted(self) -> bool:
        return self._muted

    def start(self) -> None:
        if self._running:
            return
        dev_prop = f'device="{self._device}"' if self._device else ""
        desc = (
            f"pulsesrc {dev_prop} buffer-time=40000 latency-time=20000 ! "
            f"audioconvert ! audioresample ! "
            f"audio/x-raw,format=S16LE,channels=1,rate={self._sample_rate} ! "
            f"appsink name=micsink emit-signals=true max-buffers=32 drop=true sync=false"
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
        if ok:
            try:
                data = bytes(map_info.data)
            finally:
                buf.unmap(map_info)
            if self._muted:
                if self._on_audio is not None:
                    self._on_audio(b"", 0.0)
            else:
                level = compute_rms_level(data)
                if self._on_audio is not None:
                    self._on_audio(data, level)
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


class AudioPlayback:
    """Plays 24 kHz 16-bit LE mono PCM audio with instant interruptible flush."""

    def __init__(
        self,
        sample_rate: int = OUTPUT_SAMPLE_RATE,
        device: Optional[str] = None,
        on_level: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._sample_rate = sample_rate
        self._device = device
        self._on_level = on_level
        self._pipeline: Optional[Gst.Pipeline] = None
        self._appsrc = None
        self._lock = threading.Lock()
        self._running = False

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
        with self._lock:
            if not self._running or self._appsrc is None:
                return
            buf = Gst.Buffer.new_wrapped(pcm_bytes)
            self._appsrc.emit("push-buffer", buf)
        if self._on_level is not None:
            self._on_level(compute_rms_level(pcm_bytes))

    def flush(self) -> None:
        """Immediately clears buffered audio on barge-in or emergency stop."""
        with self._lock:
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
            if self._pipeline is not None:
                try:
                    self._pipeline.set_state(Gst.State.NULL)
                except Exception:
                    pass
                self._pipeline = None
            self._appsrc = None
