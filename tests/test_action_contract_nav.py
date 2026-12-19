"""Phase 3 (Group 1) tests: closed-loop ExecutionContractRunner & TurnLoopGuard for browser navigation."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import DesktopSnapshot
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.intent_router import IntentRouter
from ubuntu_sky.runtime_state import RuntimeState
from ubuntu_sky.security import ActionScope, ActionScopeKind, GenerationCoordinator


def _snap(*, locked: bool = False) -> DesktopSnapshot:
    return DesktopSnapshot.from_wire(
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
                    "title": "Workspace",
                    "ws": "ws_1",
                    "wsNumber": 1,
                    "focused": True,
                }
            ],
        }
    )


def test_browser_navigation_runs_closed_loop_contract_with_evidence():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, browser_bridge_consent=True)
    bridge = DesktopBridgeServer()
    bridge.browser.update_profile_snapshot(
        profile_id="p1",
        profile_alias="main",
        epoch="e1",
        extension_id="ext",
        background_navigation=True,
        raw_tabs=[{"id": 1, "windowId": 9, "active": True, "windowFocused": True}],
    )
    bridge.request_browser = MagicMock(
        return_value={"status": "verified", "effect": "url_loaded", "tabId": 2, "windowId": 9}
    )
    native_desk = MagicMock()
    native_desk.snapshot.return_value = _snap(locked=False)
    router = IntentRouter(bridge, coord, native_desktop=native_desk, runtime_state=rt)
    ex = DesktopActionExecutor(MagicMock(), None, coordinator=coord, bridge=bridge, router=router, runtime_state=rt)
    try:
        tok = coord.make_token(turn_id="turn_nav")
        res = ex.execute("open_browser_tab", {"url": "https://www.youtube.com/"}, token=tok)
        assert res["status"] == "verified"
        assert res["method"] == "chrome_background"
        assert res["evidence"]["action"] == "open_browser_tab"
        assert res["evidence"]["kind"] == "browser_navigation"
        assert res["evidence"]["idempotent"] is False
        assert res["evidence"]["beforeFocus"] == "100"
        assert res["evidence"]["afterFocus"] == "100"
        assert native_desk.snapshot.call_count >= 2  # pre-observe and post-observe
    finally:
        ex.close()


def test_non_idempotent_nav_never_retries_or_falls_back_after_outcome_unknown():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, browser_bridge_consent=True)
    bridge = DesktopBridgeServer()
    bridge.browser.update_profile_snapshot(
        profile_id="p1",
        profile_alias="main",
        epoch="e1",
        extension_id="ext",
        background_navigation=True,
        raw_tabs=[{"id": 1, "windowId": 9, "active": True, "windowFocused": True}],
    )
    bridge.request_browser = MagicMock(side_effect=TimeoutError("worker reply lost"))
    native_desk = MagicMock()
    native_desk.snapshot.return_value = _snap(locked=False)
    router = IntentRouter(bridge, coord, native_desktop=native_desk, runtime_state=rt)
    ex = DesktopActionExecutor(MagicMock(), None, coordinator=coord, bridge=bridge, router=router, runtime_state=rt)
    try:
        with patch("subprocess.Popen") as popen:
            tok = coord.make_token(turn_id="turn_timeout")
            scope = ActionScope(ActionScopeKind.BROWSER_NAVIGATION, "open youtube", navigation_url="https://www.youtube.com/", turn_id="turn_timeout")
            res1 = ex.execute("open_browser_tab", {"url": "https://www.youtube.com/"}, token=tok, scope=scope)
            assert res1["status"] == "outcome_unknown"
            assert res1["noRetry"] is True
            popen.assert_not_called()

            # Retry in same turn returns cached outcome_unknown without invoking bridge or launcher again
            res2 = ex.execute("open_url", {"url": "https://www.youtube.com/"}, token=tok, scope=scope)
            assert res2["status"] == "outcome_unknown"
            assert res2["deduplicated"] is True
            assert bridge.request_browser.call_count == 1
            popen.assert_not_called()
    finally:
        ex.close()


def test_turn_loop_guard_caps_identical_proposals_and_total_calls():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, runtime_state=rt)
    try:
        # 4th identical proposal in the same turn trips loop guard (max_identical_proposals=3)
        for _ in range(3):
            r = ex.execute("click_at", {"x": 100, "y": 100}, token=coord.make_token(turn_id="turn_loop"))
            assert r["status"] == "dispatched"
        blocked = ex.execute("click_at", {"x": 100, "y": 100}, token=coord.make_token(turn_id="turn_loop"))
        assert blocked["status"] == "interrupted"
        assert blocked["loopGuard"] is True
    finally:
        ex.close()
