"""Combined Wayland PoC suite (PoC 1..5) using one authorized Portal session."""

from __future__ import annotations

import math
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
from PySide6 import QtCore, QtWidgets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.audio_io import AudioPlayback, MicrophoneCapture, compute_rms_level
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.input_ei import WaylandInputController
from ubuntu_sky.portal import DesktopPortalSession, PortalError
from ubuntu_sky.screen_pipewire import PipeWireScreenCapture


def find_color_centroid(
    cap: PipeWireScreenCapture,
    target_rgb: Tuple[int, int, int],
    tolerance: int = 25,
    min_pixels: int = 1500,
) -> Optional[Tuple[float, float, int, int, int]]:
    """Finds normalized (0..1, 0..1) centroid of pixels matching target_rgb in latest frame."""
    frame = cap.get_latest_frame()
    if frame is None:
        return None
    arr = np.asarray(frame.image, dtype=np.int16)
    diff = np.abs(arr - np.array(target_rgb, dtype=np.int16)).max(axis=2)
    ys, xs = np.where(diff <= tolerance)
    if len(xs) < min_pixels:
        return None
    cx = float(np.median(xs)) / float(frame.width)
    cy = float(np.median(ys)) / float(frame.height)
    return (cx, cy, frame.width, frame.height, len(xs))


class CombinedTargetWindow(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Ubuntu-Sky PoC Verification Target")
        self.setWindowFlags(
            QtCore.Qt.WindowType.Window
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        self.setFixedSize(520, 320)
        self.clicked_event = threading.Event()
        self.click_count = 0

        layout = QtWidgets.QVBoxLayout(self)
        self.status = QtWidgets.QLabel("PoC Target Ready", self)
        self.status.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)

        # Unique vivid magenta color #FF00AA -> RGB(255, 0, 170) for PoC 3 click target
        self.btn = QtWidgets.QPushButton("PoC 3 Click Target", self)
        self.btn.setMinimumHeight(110)
        self.btn.setStyleSheet(
            "QPushButton { background-color: #FF00AA; color: #FFFFFF; font-size: 18px; font-weight: bold; border: none; border-radius: 8px; }"
        )
        self.btn.clicked.connect(self._on_click)

        # Unique vivid lime-cyan color #00FF88 -> RGB(0, 255, 136) for PoC 4 typing target
        self.edit = QtWidgets.QLineEdit(self)
        self.edit.setMinimumHeight(70)
        self.edit.setPlaceholderText("PoC 4 Keyboard Target")
        self.edit.setStyleSheet(
            "QLineEdit { background-color: #00FF88; color: #000000; font-size: 18px; font-weight: bold; padding: 8px; border: none; border-radius: 8px; }"
        )

        layout.addWidget(self.status)
        layout.addWidget(self.btn)
        layout.addWidget(self.edit)

    def _on_click(self) -> None:
        self.click_count += 1
        self.status.setText(f"Clicked {self.click_count}x via libei!")
        self.clicked_event.set()


def main() -> int:
    cfg = SkyConfig.load()
    portal = DesktopPortalSession()
    print("[PoC] Opening combined XDG Desktop Portal session (ScreenCast + RemoteDesktop)...")
    try:
        grants = portal.open(
            screencast=True,
            remote_desktop=True,
            restore_token=cfg.portal_restore_token,
            timeout_sec=60.0,
        )
    except PortalError as exc:
        print(f"[PoC] BLOCKED/CANCELLED: {exc}")
        return 2

    if grants.restore_token:
        cfg.portal_restore_token = grants.restore_token
        cfg.save()
        print("[PoC] Saved portal restore_token for persistent consent.")

    stream = grants.streams[0]
    cap = PipeWireScreenCapture(grants.pipewire_fd, stream.node_id)
    eis_fd = grants.eis_fd
    grants.eis_fd = None
    ctrl = WaylandInputController(eis_fd)

    app = QtWidgets.QApplication(sys.argv)
    win = CombinedTargetWindow()
    win.show()
    win.raise_()
    win.activateWindow()
    app.processEvents()

    results = {}

    def run_tests() -> None:
        try:
            # 1. Screen capture
            cap.start()
            frame = cap.wait_for_frame(timeout_sec=5.0)
            out_png = Path(__file__).resolve().parent / "poc_combined_capture.png"
            frame.image.save(out_png)
            jpeg = cap.get_latest_jpeg(max_width=1280, quality=75)
            assert jpeg is not None
            results["poc1"] = f"PASS ({frame.width}x{frame.height}, JPEG {len(jpeg[0])}B)"
            print(f"[PoC 1] {results['poc1']}")

            # 2. Visible pointer movement
            mask = ctrl.start(timeout_sec=5.0)
            rx, ry, rw, rh = ctrl.logical_bounds
            cx, cy = rx + rw / 2.0, ry + rh / 2.0
            for dx, dy in [(-180, -90), (180, -90), (180, 90), (-180, 90), (0, 0)]:
                ctrl.move_smooth(cx + dx, cy + dy, duration=0.16, steps=16)
            results["poc2"] = f"PASS (EIS mask=0x{mask:x}, bounds={rw}x{rh})"
            print(f"[PoC 2] {results['poc2']}")

            # 3. Mouse clicking using vision centroid on PipeWire frame
            btn_hit = None
            for _ in range(20):
                btn_hit = find_color_centroid(cap, (255, 0, 170))
                if btn_hit is not None:
                    break
                time.sleep(0.15)
            if btn_hit is None:
                f = cap.get_latest_frame()
                if f:
                    f.image.save(Path(__file__).resolve().parent / "poc_debug_no_btn.png")
                raise RuntimeError("Could not locate PoC 3 button in PipeWire capture.")
            # If GNOME Activities Overview is active, the window thumbnail is shrunk (<45k px).
            # Clicking it or pressing Esc exits Overview so the full window is interactive.
            if btn_hit[4] < 45000:
                print(f"[PoC 3] Window appears zoomed out ({btn_hit[4]}px, likely GNOME Overview); exiting Overview...")
                ctrl.press_key("esc")
                time.sleep(0.6)
                btn_hit = find_color_centroid(cap, (255, 0, 170))
                if btn_hit is None:
                    raise RuntimeError("Lost PoC 3 button after exiting Overview.")
            nx, ny, fw, fh, npix = btn_hit
            tx, ty = rx + nx * rw, ry + ny * rh
            print(f"[PoC 3] Found target ({npix}px) at norm=({nx:.3f},{ny:.3f}) -> logical=({tx:.1f},{ty:.1f})")
            ctrl.click(tx, ty, button="left", clicks=1, move_duration=0.22)
            if not win.clicked_event.wait(timeout=3.0):
                raise RuntimeError("Button click did not fire.")
            results["poc3"] = f"PASS (clicked at logical {tx:.1f},{ty:.1f}, count={win.click_count})"
            print(f"[PoC 3] {results['poc3']}")

            # 4. Keyboard typing & shortcut
            edit_hit = None
            for _ in range(15):
                edit_hit = find_color_centroid(cap, (0, 255, 136))
                if edit_hit is not None:
                    break
                time.sleep(0.15)
            if edit_hit is None:
                raise RuntimeError("Could not locate PoC 4 input box in PipeWire capture.")
            ex, ey = rx + edit_hit[0] * rw, ry + edit_hit[1] * rh
            ctrl.click(ex, ey, button="left", clicks=1, move_duration=0.18)
            time.sleep(0.2)
            ctrl.hotkey(["ctrl", "a"])
            expected_text = "Ubuntu-Sky Wayland OK! #1"
            ctrl.type_text(expected_text, char_delay=0.015)
            time.sleep(0.3)
            actual_text = win.edit.text()
            if actual_text != expected_text:
                raise RuntimeError(f"Expected {expected_text!r}, got {actual_text!r}")
            results["poc4"] = f"PASS (typed {actual_text!r})"
            print(f"[PoC 4] {results['poc4']}")

            # 5. Audio capture + playback
            got = threading.Event()
            captured = bytearray()
            mic = MicrophoneCapture(
                on_audio=lambda b, _l: (
                    captured.extend(b),
                    got.set() if len(captured) >= 16000 else None,
                )
            )
            spk = AudioPlayback()
            try:
                mic.start()
                spk.start()
                tone = b"".join(
                    struct.pack("<h", int(0.15 * 32767 * math.sin(2 * math.pi * 440 * i / 24000)))
                    for i in range(6000)
                )
                spk.write(tone)
                if not got.wait(timeout=4.0):
                    raise RuntimeError("Timed out capturing mic audio.")
                results["poc5"] = (
                    f"PASS (captured {len(captured)}B 16kHz PCM, "
                    f"rms={compute_rms_level(bytes(captured[:16000])):.3f})"
                )
                print(f"[PoC 5] {results['poc5']}")
            finally:
                mic.stop()
                spk.stop()

        except Exception as exc:
            results["error"] = str(exc)
            print(f"[PoC] ERROR: {exc}")
        finally:
            QtCore.QMetaObject.invokeMethod(app, "quit", QtCore.Qt.ConnectionType.QueuedConnection)

    QtCore.QTimer.singleShot(250, lambda: threading.Thread(target=run_tests, daemon=True).start())
    app.exec()

    cap.stop()
    ctrl.close()
    portal.close()

    if "error" in results:
        return 1
    print("[PoC] ALL 5 PROOFS OF CONCEPT PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
