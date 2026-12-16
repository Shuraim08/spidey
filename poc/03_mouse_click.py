"""PoC 3: Authorized Wayland mouse clicking on a live PySide6 target window."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

from PySide6 import QtCore, QtWidgets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.input_ei import WaylandInputController
from ubuntu_sky.portal import DesktopPortalSession


class ClickTargetWindow(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Ubuntu-Sky PoC 3 Click Target")
        self.setFixedSize(360, 220)
        self.clicked_event = threading.Event()
        self.click_count = 0

        layout = QtWidgets.QVBoxLayout(self)
        self.label = QtWidgets.QLabel("Waiting for Wayland EIS left-click...", self)
        self.label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.button = QtWidgets.QPushButton("Click Me (libei)", self)
        self.button.setMinimumHeight(80)
        self.button.clicked.connect(self._on_clicked)
        layout.addWidget(self.label)
        layout.addWidget(self.button)

    def _on_clicked(self) -> None:
        self.click_count += 1
        self.label.setText(f"Clicked {self.click_count} time(s) via libei!")
        self.clicked_event.set()


def main() -> int:
    app = QtWidgets.QApplication(sys.argv)
    win = ClickTargetWindow()
    win.show()
    # Center on primary screen
    screen_geo = app.primaryScreen().availableGeometry()
    win.move(
        screen_geo.center().x() - win.width() // 2,
        screen_geo.center().y() - win.height() // 2,
    )
    app.processEvents()

    cfg = SkyConfig.load()
    portal = DesktopPortalSession()
    grants = portal.open(
        screencast=False,
        remote_desktop=True,
        restore_token=cfg.portal_restore_token,
        timeout_sec=45.0,
    )
    if grants.restore_token:
        cfg.portal_restore_token = grants.restore_token
        cfg.save()

    eis_fd = grants.eis_fd
    grants.eis_fd = None
    ctrl = WaylandInputController(eis_fd)

    result = {"ok": False, "error": None}

    def worker() -> None:
        try:
            ctrl.start(timeout_sec=5.0)
            time.sleep(0.3)
            # Compute global coordinates of the button center
            rx, ry, rw, rh = ctrl.logical_bounds
            btn_center = win.button.mapToGlobal(win.button.rect().center())
            tx = float(btn_center.x())
            ty = float(btn_center.y())
            # Under Wayland, top-level Qt windows may report (0,0)-relative coords if compositor doesn't expose window position;
            # fallback to screen center if mapped coords are near origin while window is centered.
            if tx < 50 and ty < 50:
                tx = rx + rw / 2.0
                ty = ry + rh / 2.0 + 30.0
            print(f"[PoC 3] Moving cursor to ({tx:.1f}, {ty:.1f}) and clicking...")
            ctrl.click(tx, ty, button="left", clicks=1, move_duration=0.25)
            if win.clicked_event.wait(timeout=3.0):
                result["ok"] = True
            else:
                result["error"] = "Click event did not trigger button."
        except Exception as exc:
            result["error"] = str(exc)
        finally:
            QtCore.QMetaObject.invokeMethod(app, "quit", QtCore.Qt.ConnectionType.QueuedConnection)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    app.exec()

    ctrl.close()
    portal.close()

    if result["ok"]:
        print(f"[PoC 3] PASS: Received {win.click_count} verified Wayland button click(s).")
        return 0
    print(f"[PoC 3] FAIL: {result['error']}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
