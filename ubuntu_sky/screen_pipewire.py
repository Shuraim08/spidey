"""PipeWire screen capture backend using GStreamer (Wayland native)."""

from __future__ import annotations

import io
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import gi
from PIL import Image

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

Gst.init(None)


@dataclass
class CapturedFrame:
    image: Image.Image
    width: int
    height: int
    timestamp: float


class PipeWireScreenCapture:
    """Streams desktop frames from an XDG ScreenCast PipeWire node."""

    def __init__(self, pipewire_fd: int, node_id: int) -> None:
        # Dup so GStreamer's fd lifecycle stays independent from PortalGrants.close()
        self._pw_fd = os.dup(pipewire_fd)
        self._node_id = int(node_id)
        self._pipeline: Optional[Gst.Pipeline] = None
        self._appsink = None
        self._lock = threading.Lock()
        self._latest_rgb: Optional[Tuple[bytes, int, int, float]] = None
        self._jpeg_cache: Optional[Tuple[float, int, int, Tuple[bytes, int, int, int, int]]] = None
        self._frame_event = threading.Event()
        self._running = False
        self._error: Optional[str] = None
        self._bus_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._error = None
        pipeline_desc = (
            f"pipewiresrc name=pwsrc fd={self._pw_fd} path={self._node_id} "
            f"do-timestamp=true keepalive-time=500 always-copy=true client-name=Ubuntu-Sky ! "
            f"videoconvert ! video/x-raw,format=RGB ! "
            f"appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false"
        )
        self._pipeline = Gst.parse_launch(pipeline_desc)
        self._appsink = self._pipeline.get_by_name("sink")
        self._appsink.connect("new-sample", self._on_new_sample)

        ret = self._pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.stop()
            raise RuntimeError("Failed to set PipeWire GStreamer pipeline to PLAYING.")

        self._running = True
        self._bus_thread = threading.Thread(target=self._watch_bus, daemon=True, name="pw-bus")
        self._bus_thread.start()

    def _watch_bus(self) -> None:
        if not self._pipeline:
            return
        bus = self._pipeline.get_bus()
        while self._running:
            msg = bus.timed_pop_filtered(
                200 * Gst.MSECOND,
                Gst.MessageType.ERROR | Gst.MessageType.EOS,
            )
            if msg is None:
                continue
            if msg.type == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                self._error = f"{err} ({dbg})"
                self._frame_event.set()
                break
            if msg.type == Gst.MessageType.EOS:
                break

    def _on_new_sample(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        caps = sample.get_caps()
        struct = caps.get_structure(0)
        width = int(struct.get_value("width"))
        height = int(struct.get_value("height"))
        buf = sample.get_buffer()
        ok, map_info = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                raw = bytes(map_info.data)
                with self._lock:
                    self._latest_rgb = (raw, width, height, time.monotonic())
                self._frame_event.set()
            finally:
                buf.unmap(map_info)
        return Gst.FlowReturn.OK

    def wait_for_frame(self, timeout_sec: float = 5.0) -> CapturedFrame:
        deadline = time.monotonic() + timeout_sec
        while True:
            if self._error:
                raise RuntimeError(f"PipeWire capture error: {self._error}")
            frame = self.get_latest_frame()
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for PipeWire video frame.")
            self._frame_event.wait(timeout=min(0.25, remaining))

    def get_latest_frame(self) -> Optional[CapturedFrame]:
        with self._lock:
            item = self._latest_rgb
        if item is None:
            return None
        raw, width, height, ts = item
        stride = len(raw) // height if height > 0 else width * 3
        if stride == width * 3:
            img = Image.frombytes("RGB", (width, height), raw)
        else:
            img = Image.frombytes("RGB", (width, height), raw, "raw", "RGB", stride, 1)
        return CapturedFrame(image=img, width=width, height=height, timestamp=ts)

    def clear_cached_frame(self) -> None:
        """Immediately purges cached RGB and JPEG frames when screen sharing is toggled off."""
        with self._lock:
            self._latest_rgb = None
            self._jpeg_cache = None

    def get_latest_jpeg(
        self,
        max_width: int = 1280,
        quality: int = 75,
    ) -> Optional[Tuple[bytes, int, int, int, int]]:
        """Returns (jpeg_bytes, encoded_w, encoded_h, orig_w, orig_h), caching identical frame encodes."""
        with self._lock:
            item = self._latest_rgb
            cache = self._jpeg_cache
        if item is None:
            return None
        raw, width, height, ts = item
        if cache is not None and cache[0] == ts and cache[1] == max_width and cache[2] == quality:
            return cache[3]

        stride = len(raw) // height if height > 0 else width * 3
        if stride == width * 3:
            img = Image.frombytes("RGB", (width, height), raw)
        else:
            img = Image.frombytes("RGB", (width, height), raw, "raw", "RGB", stride, 1)
        orig_w, orig_h = width, height
        if max_width > 0 and orig_w > max_width:
            scale = max_width / float(orig_w)
            new_h = max(1, int(round(orig_h * scale)))
            img = img.resize((max_width, new_h), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=False)
        res = (buf.getvalue(), img.width, img.height, orig_w, orig_h)
        with self._lock:
            if self._latest_rgb is item:
                self._jpeg_cache = (ts, max_width, quality, res)
        return res

    @property
    def last_error(self) -> Optional[str]:
        return self._error

    def stop(self) -> None:
        self._running = False
        self.clear_cached_frame()
        self._frame_event.set()
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
        self._appsink = None
        if self._pw_fd >= 0:
            try:
                os.close(self._pw_fd)
            except OSError:
                pass
            self._pw_fd = -1
