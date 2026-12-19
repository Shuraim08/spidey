"""Regression tests for the failures in SPIDEY_EVALUATION_REPORT.md (19 Dec 2026).
Each test names the report item it reproduces. No display, network or Gemini account is used."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from test_concurrent_navigation import snapshot as base_snapshot
from ubuntu_sky.app import SpideyApp
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import WindowInfo
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator


def window(wid, wm_class, title, focused=False):
    return WindowInfo(id=wid, app_id=f"{wm_class.lower()}.desktop", provisional=False, wm_class=wm_class,
                      title=title, ws="ws0", ws_number=0, monitor=0, minimized=False, maximized=False,
                      sticky=False, focused=focused, has_modal=False, is_modal=False, transient_parent=None,
                      recent_rank=0)


# ---------------------------------------------------------------- scope rules (B2, B7, A6)

def test_b2_new_window_sentence_may_type_and_save():
    scope = derive_action_scope("Open a new text editor window, type a three-line note and save it")
    for tool, args in (("open_new_window", {}), ("type_text", {"text": "x"}), ("click_at", {"x": 1, "y": 1}),
                       ("press_shortcut", {"keys": ["ctrl", "s"]})):
        assert scope.allows(tool, args)[0], (scope.kind, tool)


@pytest.mark.parametrize("text", ["close this YouTube tab", "save this page on chatgpt", "reload the youtube tab",
                                  "youtube tab band karo"])
def test_b7_tab_actions_are_not_pure_switches(text):
    scope = derive_action_scope(text)
    assert scope.kind != ActionScopeKind.BROWSER_TAB_ONLY, text
    assert scope.allows("press_shortcut", {"keys": ["ctrl", "w"]})[0], text


@pytest.mark.parametrize("text", ["hum calculator pe kaam kar rahe the.", "aap kya kar rahe the", "maine kal kiya tha"])
def test_a6_hindi_past_tense_is_complete(text):
    assert derive_action_scope(text).allows("click_at", {"x": 1, "y": 1})[0], text


def test_a6_english_fragments_still_wait():
    assert not derive_action_scope("open the").allows("click_at", {"x": 1, "y": 1})[0]


def test_pure_tab_switch_still_cannot_create_duplicates():
    scope = derive_action_scope("switch back to the YouTube tab")
    assert scope.kind == ActionScopeKind.BROWSER_TAB_ONLY
    assert not scope.allows("open_url", {"url": "https://www.youtube.com/"})[0]


# ---------------------------------------------------------------- D2 typed "resume"

def test_d2_typed_resume_resumes_a_stopped_live_session():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, mode=ControlMode.RUNNING)
    rt.stop("emergency_stop")
    live = MagicMock()
    live.resume_after_stop.side_effect = lambda: rt.resume(by_user=True)
    stub = SimpleNamespace(coordinator=coord, runtime_state=rt, live=live, executor=None,
                           window=MagicMock())
    SpideyApp._on_text_submitted(stub, "resume")
    live.resume_after_stop.assert_called_once()
    live.send_text.assert_called_once_with("resume")
    assert rt.snapshot().mode == ControlMode.RUNNING
    assert "stopped" not in str(stub.window.append_feed.call_args_list).lower()


# ---------------------------------------------------------------- D3 pause race

def make_live():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True,
                      mode=ControlMode.RUNNING)
    ex = DesktopActionExecutor(MagicMock(), None, coordinator=coord, runtime_state=rt)
    live = GeminiLiveSessionManager(SkyConfig(), ex, None, MagicMock(), MagicMock(), coordinator=coord,
                                    runtime_state=rt, backend_name="x11")
    return live, ex, rt


def test_d3_gemini_is_told_immediately_when_a_pause_ends():
    live, ex, rt = make_live()
    try:
        rt.pause("paused_by_user", cancel_pending=True)
        assert "a pause ends as soon as the user gives a new instruction" in rt.render_capability_summary()
        with patch.object(live, "notify_capabilities_changed") as notify:
            live._end_pause_for_new_instruction(derive_action_scope("open calculator"), None)
            notify.assert_called_once()
        assert rt.snapshot().mode == ControlMode.RUNNING
    finally:
        live._unsub_runtime_state()
        ex.close()


# ---------------------------------------------------------------- unconfirmed success claims (A2, B4, B5, C7)

def test_success_claim_after_a_failed_action_gets_a_visible_warning():
    live, ex, rt = make_live()
    lines = []
    live.on_transcript = lambda role, text: lines.append((role, text))
    try:
        live._turn_last_action, live._turn_spoken = ("type_text", "needs_replan"), "I've typed robotics and submitted it."
        live._flag_unconfirmed_claim()
        assert lines and "Not confirmed" in lines[-1][1] and "needs_replan" in lines[-1][1]
        lines.clear()
        live._turn_last_action, live._turn_spoken = ("type_text", "dispatched"), "I've typed it."
        live._flag_unconfirmed_claim()
        live._turn_last_action, live._turn_spoken = ("click_at", "needs_replan"), "The screen changed, let me look again."
        live._flag_unconfirmed_claim()
        assert lines == []
    finally:
        live._unsub_runtime_state()
        ex.close()


# ---------------------------------------------------------------- A2 duplicate Calculator windows

def test_a2_opening_the_same_app_again_reuses_the_window():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True,
                      mode=ControlMode.RUNNING)
    ex = DesktopActionExecutor(MagicMock(), None, coordinator=coord, runtime_state=rt)
    calc = window("500", "gnome-calculator", "Calculator", focused=True)
    snap = replace(base_snapshot(), focus="500", windows=[calc])
    ex.router.native_desktop = MagicMock()
    ex.router.native_desktop.snapshot.return_value = snap
    ex.router._fresh_snapshot = lambda tok: (snap, "")
    calls = {"n": 0}

    def first_time_not_found(*a, **k):
        calls["n"] += 1
        return {"status": "verified", "operation": "open_application", "handle": "500", "createdWindows": 1}
    ex.router.open_application = MagicMock(side_effect=first_time_not_found)
    ex.router.activate_handle_verified = MagicMock(return_value={"status": "verified"})
    try:
        with patch("ubuntu_sky.desktop_state.resolve_window_candidates", return_value=("none", [])):
            for turn in ("t1", "t2", "t3"):
                res = ex.execute("open_application", {"app": "Calculator"}, token=coord.make_token(turn_id=turn),
                                 scope=derive_action_scope("calculator kholo", turn_id=turn))
                assert res["status"] == "verified", res
        assert ex.router.open_application.call_count == 1
        ex.router.activate_handle_verified.assert_called_with("500", expected_app_id=None, token=ex.router.activate_handle_verified.call_args.kwargs["token"])
    finally:
        ex.close()


# ---------------------------------------------------------------- C5 tab switch when the bridge misses the tab

def test_c5_switch_falls_back_to_the_chrome_window_title():
    coord = GenerationCoordinator()
    bridge = DesktopBridgeServer()
    router = IntentRouter(bridge, coord, native_desktop=MagicMock(), allow_desktop_control=True,
                          allow_browser_bridge=True)
    yt = window("48234500", "Google-chrome", "(423) YouTube - YouTube - Google Chrome")
    other = window("48234788", "Google-chrome", "Example Domain - Google Chrome", focused=True)
    snap = replace(base_snapshot(), focus="48234788", windows=[yt, other])
    router._fresh_snapshot = lambda tok=None: (snap, "")
    router.activate_handle_verified = MagicMock(return_value={"status": "verified"})
    bridge.browser.update_profile_snapshot(profile_id="p", profile_alias="main", epoch="e", extension_id="x",
                                           raw_tabs=[])
    with patch.object(type(bridge), "browser_connected", property(lambda self: True)):
        res = router.switch_to_tab_by_query(site="youtube.com", token=coord.make_token())
    assert res["status"] == "verified" and res["method"] == "window_title_fallback"
    assert router.activate_handle_verified.call_args.args[0] == "48234500"
