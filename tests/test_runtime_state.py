"""Consolidation Phase 1 tests: single RuntimeState authority across executor, router, Gemini, UI, and CLI."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import DesktopSnapshot
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import GenerationCoordinator

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _fake_bridge(locked: bool = False) -> DesktopBridgeServer:
    snap = DesktopSnapshot.from_wire(
        {
            "v": 1,
            "epoch": "ep_1",
            "locked": locked,
            "activeWs": "ws_1",
            "activeWsNumber": 1,
            "focus": "100",
            "workspaces": [{"id": "ws_1", "number": 1, "active": True, "windowCount": 1}],
            "windows": [
                {
                    "id": "100",
                    "wmClass": "google-chrome",
                    "appId": "google-chrome.desktop",
                    "title": "Terminal",
                    "ws": "ws_1",
                    "wsNumber": 1,
                    "focused": True,
                }
            ],
        }
    )
    bridge = MagicMock(spec=DesktopBridgeServer)
    bridge.desktop_connected = True
    bridge.browser_connected = False
    bridge.refresh_snapshot.return_value = snap
    bridge.state = MagicMock()
    bridge.state.get.return_value = snap
    return bridge


def _fake_ctrl() -> MagicMock:
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.cursor_position = (200.0, 200.0)
    return ctrl


@pytest.mark.parametrize(
    "consent,ready,locked,mode,expected_ok",
    [
        (True, True, False, ControlMode.RUNNING, True),
        (False, True, False, ControlMode.RUNNING, False),
        (True, False, False, ControlMode.RUNNING, False),
        (True, True, True, ControlMode.RUNNING, False),
        (True, True, False, ControlMode.PAUSED, False),
        (True, True, False, ControlMode.STOPPED, False),
        (False, False, True, ControlMode.STOPPED, False),
    ],
)
def test_runtime_state_matrix_agreement(consent, ready, locked, mode, expected_ok):
    coord = GenerationCoordinator()
    rt = RuntimeState(
        "x11",
        coordinator=coord,
        desktop_control_consent=consent,
        screen_sharing_consent=True,
        browser_bridge_consent=True,
        window_service_ready=True,
        workspace_service_ready=True,
        gemini_connected=True,
        session_locked=locked,
    )
    if mode == ControlMode.PAUSED:
        rt.pause("paused_test")
    elif mode == ControlMode.STOPPED:
        rt.stop("stop_test")

    ctrl = _fake_ctrl() if ready else None
    bridge = _fake_bridge(locked=locked)
    router = IntentRouter(bridge, coord, runtime_state=rt)
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, bridge=bridge, router=router, runtime_state=rt)
    # Keep executor input_ready aligned cleanly when ctrl is attached
    assert ex.allow_desktop_control is consent

    live = GeminiLiveSessionManager(
        SkyConfig(),
        ex,
        None,
        MagicMock(),
        MagicMock(),
        coordinator=coord,
        runtime_state=rt,
        backend_name="x11",
    )

    try:
        can_ok, reason = rt.can("desktop_input")
        status_dict = rt.to_dict()
        summary = rt.render_capability_summary()
        sys_prompt = live._build_system_instruction()

        assert can_ok is expected_ok
        assert status_dict["desktop_ready"] is expected_ok
        assert status_dict["desktop_control"] is expected_ok
        assert status_dict["mode"] == mode.value
        assert summary in sys_prompt
        if expected_ok:
            assert "Desktop input (mouse & keyboard): authorized and ready." in summary
        else:
            assert reason in summary

        # Executor enforces the exact same authority
        ex_res = ex.execute("click_at", {"x": 500, "y": 500})
        if expected_ok:
            assert ex_res["status"] == "dispatched"
        else:
            assert ex_res["status"] in ("denied", "interrupted", "failed", "error", "unavailable")
            ctrl_called = ctrl.click.called if ctrl is not None else False
            assert ctrl_called is False
    finally:
        live._unsub_runtime_state()
        ex.mutation_queue.close()


def test_browser_bridge_disconnected_never_blocks_mouse_or_keyboard():
    coord = GenerationCoordinator()
    rt = RuntimeState(
        "x11",
        coordinator=coord,
        desktop_control_consent=True,
        screen_sharing_consent=True,
        browser_bridge_consent=False,
        input_ready=True,
        window_service_ready=True,
        workspace_service_ready=True,
        browser_bridge_ready=False,
        mode=ControlMode.RUNNING,
    )
    assert rt.can("browser_bridge")[0] is False
    assert rt.can("keyboard") == (True, "ready")
    assert rt.can("mouse") == (True, "ready")
    summary = rt.render_capability_summary()
    assert "Desktop input (mouse & keyboard): authorized and ready." in summary
    assert "optional/disconnected" in summary


def test_runtime_state_notifies_subscribers_on_transition():
    rt = RuntimeState("x11", desktop_control_consent=True, input_ready=True, mode=ControlMode.RUNNING)
    seen = []
    unsub = rt.subscribe(lambda snap: seen.append((snap.desktop_ready, snap.mode)))
    try:
        rt.revoke("desktop_input")
        rt.grant("desktop_input")
        rt.stop("emergency_stop")
        rt.resume(by_user=True)
        assert seen == [
            (False, ControlMode.STOPPED),
            (True, ControlMode.RUNNING),
            (False, ControlMode.STOPPED),
            (True, ControlMode.RUNNING),
        ]
    finally:
        unsub()


def test_spidey_doctor_prints_backend_on_first_line(tmp_path):
    env_x11 = {
        **os.environ,
        "XDG_SESSION_TYPE": "x11",
        "DISPLAY": ":0",
        "WAYLAND_DISPLAY": "",
        "XDG_RUNTIME_DIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
    }
    out_x11 = subprocess.check_output(
        [sys.executable, str(PROJECT_ROOT / "bin" / "spidey"), "doctor"],
        env=env_x11,
        text=True,
    )
    assert out_x11.splitlines()[0] == "Backend: X11"

    env_wl = {
        **os.environ,
        "XDG_SESSION_TYPE": "wayland",
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_RUNTIME_DIR": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
    }
    out_wl = subprocess.check_output(
        [sys.executable, str(PROJECT_ROOT / "bin" / "spidey"), "doctor"],
        env=env_wl,
        text=True,
    )
    assert out_wl.splitlines()[0] == "Backend: Wayland (limited input)"


def test_ui_backend_badge_and_separate_gemini_desktop_pills(monkeypatch):
    from PySide6 import QtWidgets
    from ubuntu_sky.desktop_backend import DisplayBackendInfo, DisplayBackendKind
    from ubuntu_sky.ui import FloatingSkyWindow, SkyUiBridge

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(
        "ubuntu_sky.ui.detect_display_backend",
        lambda: DisplayBackendInfo(DisplayBackendKind.WAYLAND, "wayland-0"),
    )
    win = FloatingSkyWindow(SkyConfig(), SkyUiBridge())
    try:
        assert "Wayland (limited input)" in win.status_lbl.text()
        assert win.backend_badge.text() == "Wayland (limited input)"
        assert "gemini" in win.cap_pills
        assert "desktop" in win.cap_pills

        win.update_capability_strip(
            {
                "backend_label": "X11",
                "gemini_connection": "ready",
                "desktop_ready": False,
                "microphone": "ready",
                "screen_sharing": False,
                "browser_metadata": "unavailable",
            }
        )
        assert win.backend_badge.text() == "X11"
        assert "● Gemini" in win.cap_pills["gemini"].text()
        assert "○ Desktop ready" in win.cap_pills["desktop"].text()
    finally:
        win.close()
        app.processEvents()


def test_router_and_executor_consent_shims_are_readonly():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, browser_bridge_consent=True)
    bridge = _fake_bridge()
    router = IntentRouter(bridge, coord, runtime_state=rt)
    ex = DesktopActionExecutor(_fake_ctrl(), None, coordinator=coord, bridge=bridge, router=router, runtime_state=rt)
    try:
        with pytest.raises(AttributeError):
            router.allow_desktop_control = False  # type: ignore[misc]
        with pytest.raises(AttributeError):
            router.allow_browser_bridge = False  # type: ignore[misc]
        with pytest.raises(AttributeError):
            ex.allow_desktop_control = False  # type: ignore[misc]
        with pytest.raises(AttributeError):
            ex.allow_browser_bridge = False  # type: ignore[misc]
    finally:
        ex.mutation_queue.close()


def test_capability_flip_and_back_within_debounce_sends_nothing():
    import asyncio
    import logging

    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True, gemini_connected=True)
    ex = DesktopActionExecutor(_fake_ctrl(), None, coordinator=coord, runtime_state=rt)
    live = GeminiLiveSessionManager(
        SkyConfig(),
        ex,
        None,
        MagicMock(),
        MagicMock(),
        coordinator=coord,
        runtime_state=rt,
        backend_name="x11",
    )
    try:
        live._build_system_instruction()
        live._cap_debounce_sec = 0.08
        loop = asyncio.new_event_loop()
        live._loop = loop
        live._text_queue = asyncio.Queue(maxsize=16)
        live._connected = True

        # Flip input_ready False -> True within debounce window: nothing should be queued or sent
        rt.set_ready(input_ready=False, input_reason="restarting")
        rt.set_ready(input_ready=True, input_reason="ready")
        time.sleep(0.16)
        loop.run_until_complete(asyncio.sleep(0))
        assert live._text_queue.empty()

        # Genuine persistent change queues a ("context", ...) update and sends with turn_complete=False
        rt.set_ready(input_ready=False, input_reason="disconnected")
        time.sleep(0.16)
        loop.run_until_complete(asyncio.sleep(0))
        assert not live._text_queue.empty()

        sent_client = []
        sent_realtime = []

        class FakeSession:
            async def send_client_content(self, **kwargs):
                sent_client.append(kwargs)
                live._stop_requested.set()

            async def send_realtime_input(self, **kwargs):
                sent_realtime.append(kwargs)

        log_records = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                log_records.append(record.getMessage())

        logger = logging.getLogger("spidey.live")
        handler = CaptureHandler()
        logger.addHandler(handler)
        prev_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            loop.run_until_complete(live._send_text_loop(FakeSession()))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prev_level)
            loop.close()

        assert sent_realtime == []
        assert len(sent_client) == 1
        assert sent_client[0]["turn_complete"] is False
        assert "turn_complete=False" in "\n".join(log_records)
    finally:
        live._unsub_runtime_state()
        ex.mutation_queue.close()

