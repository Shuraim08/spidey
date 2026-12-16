"""PoC 6: Verify Wayland scrolling and dragging via RemoteDesktop + libei."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.input_ei import WaylandInputController
from ubuntu_sky.portal import DesktopPortalSession
from ubuntu_sky.screen_pipewire import PipeWireScreenCapture


class DragPad(QtWidgets.QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(90)
        self.setStyleSheet("background-color: #F59E0B;")
        self.press_pos = None
        self.release_pos = None
        self.move_events = 0
        self.on_drag_done = None

    def paintEvent(self, event) -> None:
        opt = QtWidgets.QStyleOption()
        opt.initFrom(self)
        p = QtGui.QPainter(self)
        self.style().drawPrimitive(QtWidgets.QStyle.PrimitiveElement.PE_Widget, opt, p, self)

    def mousePressEvent(self, event) -> None:
        self.press_pos = event.position()
        self.move_events = 0

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            self.move_events += 1

    def mouseReleaseEvent(self, event) -> None:
        self.release_pos = event.position()
        if self.on_drag_done and self.press_pos is not None:
            dx = abs(self.release_pos.x() - self.press_pos.x())
            if dx >= 80 and self.move_events >= 3:
                self.on_drag_done(dx, self.move_events)


class ScrollDragTarget(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Ubuntu-Sky Scroll & Drag Target")
        self.setWindowFlags(
            QtCore.Qt.WindowType.Window | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        self.setFixedSize(480, 340)
        self.scrolled = threading.Event()
        self.dragged = threading.Event()
        self.scroll_delta_y = 0.0
        self.drag_info = (0.0, 0)

        layout = QtWidgets.QVBoxLayout(self)
        self.scroll_area = QtWidgets.QScrollArea(self)
        self.scroll_area.setStyleSheet("background-color: #2563EB;")
        inner = QtWidgets.QLabel("\n".join(f"Scrollable Row {i}" for i in range(40)), self.scroll_area)
        inner.setStyleSheet("color: white; font-size: 16px; padding: 8px;")
        self.scroll_area.setWidget(inner)
        self.scroll_area.verticalScrollBar().valueChanged.connect(self._on_scrolled)

        self.drag_pad = DragPad(self)
        self.drag_pad.on_drag_done = self._on_drag_done

        layout.addWidget(self.scroll_area, stretch=1)
        layout.addWidget(self.drag_pad)

    def _on_scrolled(self, val: int) -> None:
        if val > 0:
            self.scroll_delta_y = float(val)
            self.scrolled.set()

    def _on_drag_done(self, dx: float, moves: int) -> None:
        self.drag_info = (dx, moves)
        self.dragged.set()


def find_color_box(cap: PipeWireScreenCapture, rgb, tol=25):
    frame = cap.get_latest_frame()
    if frame is None:
        return None
    arr = np.asarray(frame.image, dtype=np.int16)
    diff = np.abs(arr - np.array(rgb, dtype=np.int16)).max(axis=2)
    ys, xs = np.where(diff <= tol)
    if len(xs) < 1000:
        return None
    # Use percentiles (5%..95%) to ignore stray desktop icon pixels
    return (
        float(np.percentile(xs, 5)) / frame.width,
        float(np.percentile(xs, 95)) / frame.width,
        float(np.percentile(ys, 5)) / frame.height,
        float(np.percentile(ys, 95)) / frame.height,
    )


def main() -> int:
    cfg = SkyConfig.load()
    portal = DesktopPortalSession()
    grants = portal.open(screencast=True, remote_desktop=True, restore_token=cfg.portal_restore_token)
    if grants.restore_token:
        cfg.portal_restore_token = grants.restore_token
        cfg.save()

    cap = PipeWireScreenCapture(grants.pipewire_fd, grants.streams[0].node_id)
    eis_fd = grants.eis_fd
    grants.eis_fd = None
    ctrl = WaylandInputController(eis_fd)

    app = QtWidgets.QApplication(sys.argv)
    win = ScrollDragTarget()
    win.show()
    win.raise_()
    win.activateWindow()
    app.processEvents()

    res = {}

    def run_test() -> None:
        try:
            cap.start()
            cap.wait_for_frame(5.0)
            ctrl.start(5.0)
            rx, ry, rw, rh = ctrl.logical_bounds
            time.sleep(0.4)

            box = find_color_box(cap, (37, 99, 235))
            if not box:
                raise RuntimeError("Scroll area not visible.")
            cx = rx + ((box[0] + box[1]) / 2.0) * rw
            cy = ry + ((box[2] + box[3]) / 2.0) * rh
            ctrl.scroll(dx=0.0, dy=120.0, x=cx, y=cy, steps=8)
            if not win.scrolled.wait(timeout=3.0):
                raise RuntimeError("Scroll event did not scroll QScrollArea.")
            print(f"[PoC 6] Scroll PASS (scrollbar value={win.scroll_delta_y})")

            sbox = find_color_box(cap, (245, 158, 11))
            if not sbox:
                raise RuntimeError("Drag pad not visible.")
            sx1 = rx + (sbox[0] + 0.15 * (sbox[1] - sbox[0])) * rw
            sx2 = rx + (sbox[0] + 0.85 * (sbox[1] - sbox[0])) * rw
            sy = ry + ((sbox[2] + sbox[3]) / 2.0) * rh
            ctrl.drag(sx1, sy, sx2, sy, duration=0.3)
            if not win.dragged.wait(timeout=3.0):
                raise RuntimeError("Drag event did not complete on DragPad.")
            print(f"[PoC 6] Drag PASS (delta_x={win.drag_info[0]:.1f}px, move_events={win.drag_info[1]})")
        except Exception as exc:
            res["error"] = str(exc)
        finally:
            QtCore.QMetaObject.invokeMethod(app, "quit", QtCore.Qt.ConnectionType.QueuedConnection)

    QtCore.QTimer.singleShot(250, lambda: threading.Thread(target=run_test, daemon=True).start())
    app.exec()

    cap.stop()
    ctrl.close()
    portal.close()

    if "error" in res:
        print(f"[PoC 6] FAIL: {res['error']}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
