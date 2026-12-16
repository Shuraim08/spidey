"""PoC 1: Wayland native screen capture via XDG Desktop Portal ScreenCast + PipeWire."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.portal import DesktopPortalSession
from ubuntu_sky.screen_pipewire import PipeWireScreenCapture


def main() -> int:
    cfg = SkyConfig.load()
    portal = DesktopPortalSession()
    print("[PoC 1] Requesting XDG Desktop Portal ScreenCast session...")
    grants = portal.open(
        screencast=True,
        remote_desktop=False,
        restore_token=cfg.portal_restore_token,
        timeout_sec=45.0,
    )
    if grants.restore_token:
        cfg.portal_restore_token = grants.restore_token
        cfg.save()

    stream = grants.streams[0]
    print(f"[PoC 1] Granted PipeWire node_id={stream.node_id}, size={stream.size}, pos={stream.position}")

    cap = PipeWireScreenCapture(grants.pipewire_fd, stream.node_id)
    try:
        cap.start()
        frame = cap.wait_for_frame(timeout_sec=5.0)
        out_path = Path(__file__).resolve().parent / "poc1_capture.png"
        frame.image.save(out_path)
        jpeg_res = cap.get_latest_jpeg(max_width=1280, quality=75)
        assert jpeg_res is not None
        jpeg_bytes, ew, eh, ow, oh = jpeg_res
        print(f"[PoC 1] PASS: Captured {ow}x{oh} frame -> JPEG {ew}x{eh} ({len(jpeg_bytes)} bytes). Saved {out_path}")
        return 0
    finally:
        cap.stop()
        portal.close()


if __name__ == "__main__":
    raise SystemExit(main())
