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
def test_follow_ups_still_cannot_open_new_things(text):
    scope = derive_action_scope(text)
    if scope.kind == ActionScopeKind.CHAT_ONLY:
        for tool in ("open_application", "open_url", "open_browser_tab", "open_new_window", "search_web"):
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
