"""SPIDEY must not restrict itself during normal conversation (live report 19 Dec 2026:
works at first, then "I'm restricted" a minute or two later while status says running)."""
from unittest.mock import MagicMock

import pytest

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.conversation_manager import ConversationTurnManager, TurnIntent
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import derive_action_scope
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator

FOLLOW_UPS = ["yes do it", "try again", "type it there", "now the next one", "haan karo",
              "that one", "do the same thing again", "ok go ahead"]


@pytest.mark.parametrize("text", FOLLOW_UPS)
def test_follow_up_sentences_may_act_inside_open_apps(text):
    scope = derive_action_scope(text)
    for tool, args in (("click_at", {"x": 1, "y": 1}), ("type_text", {"text": "x"}),
                       ("scroll_at", {"x": 1, "y": 1}), ("press_key", {"key": "tab"}),
                       ("switch_to_application", {"app": "chrome"})):
        assert scope.allows(tool, args)[0], (text, scope.kind, tool)


@pytest.mark.parametrize("text", FOLLOW_UPS)
def test_follow_ups_cannot_create_windows_or_workspaces(text):
    scope = derive_action_scope(text)
    if scope.kind == ActionScopeKind.CHAT_ONLY:
        for tool in ("open_new_window", "create_workspace"):
            assert not scope.allows(tool, {})[0], (text, tool)


@pytest.mark.parametrize("text", ["Hey can you", "spidey could you", "open the", "type it into", "I want to"])
def test_unfinished_fragments_still_authorize_nothing(text):
    scope = derive_action_scope(text)
    assert not scope.allows("click_at", {"x": 1, "y": 1})[0], (text, scope.kind)
    assert not scope.allows("type_text", {"text": "x"})[0], (text, scope.kind)


@pytest.mark.parametrize("text", ["open calculator please", "can you open calculator for me", "type hello",
                                  "click the blue button", "scroll down a bit"])
def test_complete_requests_are_not_mistaken_for_fragments(text):
    assert derive_action_scope(text).allows("click_at", {"x": 1, "y": 1})[0], text


@pytest.mark.parametrize("text", ["wait", "Wait.", "hold on spidey", "ek minute", "ruko", "wait wait", "रुको"])
def test_standalone_pause_words_still_pause(text):
    assert ConversationTurnManager().analyze_utterance(text, has_active_task=True).intent == TurnIntent.PAUSE_TASK


@pytest.mark.parametrize("text", ["wait, open Chrome", "wait for the page to load and then click submit",
                                  "ek minute, search YouTube for robotics", "hold on let me think about it",
                                  "it can wait till tomorrow"])
def test_pause_word_inside_a_sentence_does_not_pause(text):
    assert ConversationTurnManager().analyze_utterance(text, has_active_task=True).intent != TurnIntent.PAUSE_TASK


def test_a_new_instruction_ends_a_pause_but_not_a_stop():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True,
                      mode=ControlMode.RUNNING)
    ex = DesktopActionExecutor(MagicMock(), None, coordinator=coord, runtime_state=rt)
    live = GeminiLiveSessionManager(SkyConfig(), ex, None, MagicMock(), MagicMock(), coordinator=coord,
                                    runtime_state=rt, backend_name="x11")
    try:
        rt.pause("paused_by_user", cancel_pending=True)
        live.send_text("type hello in the text box")
        assert rt.snapshot().mode == ControlMode.RUNNING
        assert rt.can("desktop_input")[0]

        rt.stop("emergency_stop")
        live.send_text("type hello in the text box")
        assert rt.snapshot().mode == ControlMode.STOPPED      # Stop still needs an explicit resume
    finally:
        live._unsub_runtime_state()
        ex.close()


def test_loop_guard_never_disables_desktop_control():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True,
                      mode=ControlMode.RUNNING)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, runtime_state=rt)
    try:
        for _ in range(5):
            ex.execute("scroll_at", {"x": 500, "y": 500, "dy": -3}, token=coord.make_token(turn_id="t"))
        assert rt.snapshot().mode == ControlMode.RUNNING
        assert ex.execute("type_text", {"text": "hi"}, token=coord.make_token(turn_id="t"))["status"] == "dispatched"
    finally:
        ex.close()


# ---------------------------------------------------------------- live log 19 Dec 22:08-22:32

@pytest.mark.parametrize("text", ["log in", "turn it on", "switch the wifi on", "zoom in"])
def test_complete_phrasal_verbs_are_not_fragments(text):
    assert derive_action_scope(text).allows("click_at", {"x": 1, "y": 1})[0], text


@pytest.mark.parametrize("text", ["launch whatsapp", "start the calculator please", "calculator kholo",
                                  "can you get me the text editor"])
def test_unrecognised_open_wording_may_open_apps(text):
    scope = derive_action_scope(text)
    assert scope.allows("open_application", {"app": "x"})[0], (text, scope.kind)


@pytest.mark.parametrize("text", ["do not open a new tab", "don't open anything new", "calculator mat kholo"])
def test_negated_open_still_blocks_opening(text):
    scope = derive_action_scope(text)
    for tool in ("open_application", "open_browser_tab", "open_url", "search_web"):
        assert not scope.allows(tool, {})[0], (text, tool)


def test_invalid_address_authorizes_nothing():
    scope = derive_action_scope("Open https://user:pass@example.org")
    for tool in ("open_browser_tab", "open_url", "click_at", "type_text"):
        assert not scope.allows(tool, {})[0], tool


def test_go_to_site_opens_it_once_after_tab_confirmed_missing():
    from ubuntu_sky.desktop_bridge import DesktopBridgeServer
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True,
                      browser_bridge_consent=True, browser_bridge_ready=True, mode=ControlMode.RUNNING)
    ex = DesktopActionExecutor(MagicMock(), None, coordinator=coord, runtime_state=rt)
    from test_concurrent_navigation import snapshot as unlocked_desktop
    ex.router.native_desktop = MagicMock()
    ex.router.native_desktop.snapshot.return_value = unlocked_desktop()
    try:
        scope = derive_action_scope("switch to the YouTube tab", turn_id="t1")
        assert scope.kind == ActionScopeKind.BROWSER_TAB_ONLY
        url = {"url": "https://www.youtube.com/"}
        # Before checking: no duplicate creation.
        assert ex.execute("open_browser_tab", url, token=coord.make_token(turn_id="t1"), scope=scope)["status"] == "denied"
        # browser_query confirms there is no YouTube tab ...
        ex._execute_read_only = lambda *a, **k: {"status": "not_found", "tabs": []}
        ex.execute("browser_query", {"site": "youtube.com"}, token=coord.make_token(turn_id="t1"), scope=scope)
        with __import__("unittest.mock").mock.patch("ubuntu_sky.desktop_tools.open_target",
                                                    return_value={"status": "dispatched", "method": "native_launcher"}) as opener:
            res = ex.execute("open_browser_tab", url, token=coord.make_token(turn_id="t1"), scope=scope)
            assert res["status"] != "denied", res
            opener.assert_called_once()
        # ... but only the requested site, and only in that turn.
        assert ex.execute("open_url", {"url": "https://evil.example/"}, token=coord.make_token(turn_id="t1"),
                          scope=scope)["status"] == "denied"
        scope2 = derive_action_scope("switch to the YouTube tab", turn_id="t2")
        assert ex.execute("open_browser_tab", url, token=coord.make_token(turn_id="t2"), scope=scope2)["status"] == "denied"
    finally:
        ex.close()
