"""PoC 4: Authorized Wayland keyboard typing and shortcuts via RemoteDesktop + libei."""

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


class TypingTargetWindow(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Ubuntu-Sky PoC 4 Keyboard Target")
        self.setFixedSize(460, 180)
        layout = QtWidgets.QVBoxLayout(self)
        self.info = QtWidgets.QLabel("Waiting for Wayland EIS keyboard input...", self)
        self.edit = QtWidgets.QLineEdit(self)
        self.edit.setMinimumHeight(44)
        layout.addWidget(self.info)
        layout.addWidget(self.edit)


def main() -> int:
    app = QtWidgets.QApplication(sys.argv)
    win = TypingTargetWindow()
    win.show()
    win.raise_()
    win.activateWindow()
    win.edit.setFocus()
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

    expected = "Hello Ubuntu-Sky 2026!"
    result = {"typed_text": "", "error": None}

    def worker() -> None:
        try:
            ctrl.start(timeout_sec=5.0)
            time.sleep(0.3)
            # Click center of window to ensure Wayland keyboard focus
            rx, ry, rw, rh = ctrl.logical_bounds
            ctrl.click(rx + rw / 2.0, ry + rh / 2.0, move_duration=0.15)
            time.sleep(0.15)
            ctrl.hotkey(["ctrl", "a"])
            time.sleep(0.05)
            ctrl.type_text(expected, char_delay=0.02)
            time.sleep(0.25)
            result["typed_text"] = win.edit.text()
        except Exception as exc:
            result["error"] = str(exc)
        finally:
            QtCore.QMetaObject.invokeMethod(app, "quit", QtCore.Qt.ConnectionType.QueuedConnection)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    app.exec()

    ctrl.close()
    portal.close()

    if result["error"]:
        print(f"[PoC 4] FAIL: {result['error']}")
        return 1
    if result["typed_text"] == expected:
        print(f"[PoC 4] PASS: Typed and verified {result['typed_text']!r}")
        return 0
    print(f"[PoC 4] FAIL: Expected {expected!r}, got {result['typed_text']!r}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
