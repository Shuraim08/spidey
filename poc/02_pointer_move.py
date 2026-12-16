"""PoC 2: Visible smooth Wayland pointer movement via RemoteDesktop + libei."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.input_ei import WaylandInputController
from ubuntu_sky.portal import DesktopPortalSession


def main() -> int:
    cfg = SkyConfig.load()
    portal = DesktopPortalSession()
    print("[PoC 2] Requesting XDG Desktop Portal RemoteDesktop session...")
    grants = portal.open(
        screencast=False,
        remote_desktop=True,
        restore_token=cfg.portal_restore_token,
        timeout_sec=45.0,
    )
    if grants.restore_token:
        cfg.portal_restore_token = grants.restore_token
        cfg.save()

    assert grants.eis_fd is not None
    eis_fd = grants.eis_fd
    grants.eis_fd = None  # libei takes ownership
    ctrl = WaylandInputController(eis_fd)
    try:
        mask = ctrl.start(timeout_sec=5.0)
        rx, ry, rw, rh = ctrl.logical_bounds
        print(f"[PoC 2] EIS ready (mask=0x{mask:x}), logical_bounds=({rx},{ry},{rw}x{rh})")
        cx, cy = rx + rw / 2.0, ry + rh / 2.0
        waypoints = [
            (cx - 220, cy - 120),
            (cx + 220, cy - 120),
            (cx + 220, cy + 120),
            (cx - 220, cy + 120),
            (cx, cy),
        ]
        for wx, wy in waypoints:
            ctrl.move_smooth(wx, wy, duration=0.22, steps=22)
            time.sleep(0.05)
        print(f"[PoC 2] PASS: Smooth pointer sweep completed at {ctrl.cursor_position}")
        return 0
    finally:
        ctrl.close()
        portal.close()


if __name__ == "__main__":
    raise SystemExit(main())
