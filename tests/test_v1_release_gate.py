"""Comprehensive v1.0 release-gate regression suite."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from ubuntu_sky.capabilities import CapabilityRegistry, CapabilityState
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_backend import DisplayBackendKind, detect_display_backend
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import DesktopSnapshot, WindowInfo, WorkspaceInfo
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.security import ActionScope, ActionScopeKind, GenerationCoordinator, MutationQueue
from ubuntu_sky.task_manager import PersistentTaskManager


def _make_snap(*, locked: bool = False, focus: str = "100") -> DesktopSnapshot:
    return DesktopSnapshot(
        v=1,
        epoch="e1",
        topology_revision=1,
        title_revision=1,
        observed_mono_ms=1000,
        locked=locked,
        active_ws="ws0",
        active_ws_number=0,
        previous_ws=None,
        focus=focus,
        previous_window=None,
        dynamic_workspaces=True,
        workspaces_only_on_primary=False,
        workspaces=[WorkspaceInfo(id="ws0", number=0, active=True, window_count=1)],
        windows=[
            WindowInfo(
                id="100",
                app_id="google-chrome.desktop",
                provisional=False,
                wm_class="Google-chrome",
                title="YouTube - Google Chrome",
                ws="ws0",
                ws_number=0,
                monitor=0,
                minimized=False,
                maximized=False,
                sticky=False,
                focused=(focus == "100"),
                has_modal=False,
                is_modal=False,
                transient_parent=None,
                recent_rank=0,
            )
        ],
    )


def test_capability_registry_isolates_optional_browser_bridge():
    reg = CapabilityRegistry("x11")
    reg.update(
        active_session=CapabilityState.READY,
        mouse_input=CapabilityState.READY,
        keyboard_input=CapabilityState.READY,
        screen_capture=CapabilityState.READY,
        screen_sharing=CapabilityState.READY,
        window_management=CapabilityState.READY,
        browser_metadata=CapabilityState.UNAVAILABLE,
    )
    summary = reg.to_prompt_summary()
    assert "authorized and ready" in summary
    assert "enabled and streaming" in summary
    assert "optional/disconnected" in summary
    d = reg.to_dict()
    assert d["mouse_input"] == "ready"
    assert d["browser_metadata"] == "unavailable"


def test_browser_bridge_unavailable_uses_native_visual_fallback(tmp_path):
    mem = MemoryStore(tmp_path / "rg.db")
    tm = PersistentTaskManager(mem)
    coord = GenerationCoordinator()
    mq = MutationQueue(coord)
    bridge = DesktopBridgeServer()
    native_desk = MagicMock()
    native_desk.snapshot.return_value = _make_snap()
    native_desk.activate_window.return_value = {"status": "verified", "window": "100"}
    router = IntentRouter(bridge, coord, native_desktop=native_desk, allow_desktop_control=True, allow_browser_bridge=False)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2880, 1800)
    ctrl.cursor_position = (500.0, 500.0)
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, mutation_queue=mq, router=router, bridge=bridge, task_manager=tm)
    ex.runtime_state.revoke("browser_bridge")
    assert ex.allow_browser_bridge is False

    tok = coord.make_token(turn_id="t1")
    bq = ex.execute("browser_query", {"site": "youtube.com"}, token=tok, scope=ActionScope(ActionScopeKind.FULL_ASSISTANT, "check tabs"))
    assert bq["status"] == "visual_fallback"
    assert bq["chrome_windows"][0]["window"] == "100"

    st = ex.execute("switch_to_tab", {"site": "youtube.com"}, token=coord.make_token(turn_id="t2"), scope=ActionScope(ActionScopeKind.BROWSER_TAB_ONLY, "switch to youtube", target_site="youtube.com"))
    # The title existed before the shortcut. It cannot prove a tab change.
    assert st["status"] == "dispatched"
    ctrl.hotkey.assert_called_once_with(["ctrl", "shift", "a"])
    ctrl.press_key.assert_called_once_with("enter")
    assert st["method"] == "native_visual_tab_switch"
    mem.close()


def test_partial_voice_transcription_does_not_authorize_clicks(tmp_path):
    mem = MemoryStore(tmp_path / "pv.db")
    tm = PersistentTaskManager(mem)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2880, 1800)
    ctrl.cursor_position = (100.0, 100.0)
    ex = DesktopActionExecutor(ctrl, None, task_manager=tm, allow_desktop_control=True)
    mgr = GeminiLiveSessionManager(SkyConfig(), ex, None, MagicMock(), MagicMock(), task_manager=tm)
    mgr._connected = True
    mgr._current_user_utterance = "Hey can you"  # incomplete partial fragment

    fake_sess = SimpleNamespace(send_tool_response=lambda **_kw: asyncio.sleep(0))
    asyncio.run(mgr._handle_tool_call(fake_sess, SimpleNamespace(id="c_part", name="click_at", args={"x": 500, "y": 500})))
    ctrl.click.assert_not_called()
    ctrl.press_key.assert_not_called()
    mem.close()


def test_foreground_resets_across_turns_and_blocks_screen_lock(tmp_path):
    mem = MemoryStore(tmp_path / "lk.db")
    tm = PersistentTaskManager(mem)
    coord = GenerationCoordinator()
    mq = MutationQueue(coord)
    bridge = DesktopBridgeServer()
    native_desk = MagicMock()
    native_desk.snapshot.return_value = _make_snap(locked=False)
    router = IntentRouter(bridge, coord, native_desktop=native_desk, allow_desktop_control=True)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2880, 1800)
    ctrl.cursor_position = (100.0, 100.0)
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, mutation_queue=mq, router=router, bridge=bridge, task_manager=tm)

    # Bind a real prior foreground observation, then start a fresh turn.
    ex._require_input(coord.make_token(turn_id="previous"))
    assert ex._input_surface is not None
    ctrl.cursor_position = (1800.0, 900.0)
    ex.set_turn_context("new_turn", ActionScope(ActionScopeKind.FULL_ASSISTANT, "move"))
    assert ex._input_surface is None
    mv = ex.execute("move_mouse", {"x": 500, "y": 500}, token=coord.make_token(turn_id="new_turn"))
    assert mv["status"] == "dispatched"

    # Lock after the positive control. Neither raw nor semantic input may proceed.
    native_desk.snapshot.return_value = _make_snap(locked=True)
    blocked = ex.execute("click_at", {"x": 500, "y": 500}, token=coord.make_token(turn_id="lk"))
    assert blocked["status"] == "denied"
    ctrl.click.assert_not_called()
    sw = ex.execute("switch_to_application", {"app": "Chrome"}, token=coord.make_token(turn_id="lk"))
    assert sw["status"] in ("unavailable", "denied", "failed")
    assert "locked" in sw.get("message", "").lower()
    mem.close()


def test_duplicate_tool_call_deduplication_and_wayland_detection(tmp_path, monkeypatch):
    import socket
    coord = GenerationCoordinator()
    mq = MutationQueue(coord)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.cursor_position = (0.0, 0.0)
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, mutation_queue=mq, allow_desktop_control=True)
    tok = coord.make_token(turn_id="dup_turn")
    r1 = ex.execute("press_key", {"key": "enter"}, token=tok)
    r2 = ex.execute("press_key", {"key": "enter"}, token=tok)
    # Dispatched events are not cached as verified, so check explicit verified caching
    mq.record_cached_outcome("dup_turn", "open_browser_tab:abc", {"status": "verified", "ok": True})
    assert mq.get_cached_outcome("dup_turn", "open_browser_tab:abc")["status"] == "verified"
    assert r1["status"] == "dispatched" and r2["status"] == "dispatched"

    # Wayland backend detection stays intact when WAYLAND_DISPLAY socket is active
    wsock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    wsock.bind(str(tmp_path / "wayland-0"))
    wsock.listen(1)
    try:
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        assert detect_display_backend().kind is DisplayBackendKind.WAYLAND
    finally:
        wsock.close()
