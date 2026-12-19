"""Regression tests for compound browser-page interaction scopes and Gemini capability prompts."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import derive_action_scope
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator


@pytest.mark.parametrize(
    "phrase",
    [
        "paste the prompt into the claude conversation",
        "go to the Claude tab and paste it",
        "claude wale tab me paste karo",
        "What others you are restricted from? Just type that in the Claude's prompting position. And paste that in to him.",
        "Okay, now as we are on the portfolio. Can you switch to the dark mode?",
        "go to the ChatGPT tab and click the send button",
        "switch to the claude conversation and write a summary",
        "claude tab pe scroll karo",
    ],
)
def test_compound_browser_interaction_allows_switching_and_input(phrase: str):
    scope = derive_action_scope(phrase)
    assert scope.kind == ActionScopeKind.FULL_ASSISTANT
    assert scope.allows("switch_to_tab", {"site": "claude.ai"})[0] is True
    assert scope.allows("click_at", {"x": 500, "y": 500})[0] is True
    assert scope.allows("type_text", {"text": "hello"})[0] is True
    assert scope.allows("paste_text", {"text": "hello"})[0] is True
    assert scope.allows("scroll_at", {"x": 500, "y": 500, "dy": -3})[0] is True


@pytest.mark.parametrize(
    "phrase",
    [
        "switch back to Claude",
        "go to the Claude tab",
        "return to my ChatGPT conversation",
    ],
)
def test_pure_tab_switch_remains_browser_tab_only(phrase: str):
    scope = derive_action_scope(phrase)
    assert scope.kind == ActionScopeKind.BROWSER_TAB_ONLY


def test_system_prompt_and_capability_summary_allow_web_page_interaction():
    coord = GenerationCoordinator()
    rt = RuntimeState(
        "x11",
        coordinator=coord,
        desktop_control_consent=True,
        screen_sharing_consent=True,
        browser_bridge_consent=True,
        input_ready=True,
        screen_ready=True,
        screen_sharing_active=True,
        window_service_ready=True,
        workspace_service_ready=True,
        browser_bridge_ready=False,
        mode=ControlMode.RUNNING,
    )
    ex = DesktopActionExecutor(MagicMock(), MagicMock(), coordinator=coord, runtime_state=rt)
    live = GeminiLiveSessionManager(
        SkyConfig(),
        ex,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        coordinator=coord,
        runtime_state=rt,
        backend_name="x11",
    )
    try:
        summary = rt.render_capability_summary()
        full_prompt = live._build_system_instruction()

        assert "native mouse, keyboard, pasting, clicking inside web pages, and screenshots remain fully available" in summary
        assert "authorized and ready" in summary
        assert "Clicking, typing, pasting, and scrolling inside web pages and web apps ARE fully supported" in full_prompt
        assert "Never say you cannot interact with web page elements, buttons, toggles, or browser forms" in full_prompt

        # Must NOT contain the old blanket unscoped sentence forbidding Chrome focus/click/type
        assert "Open a URL, new tab or search in a single tool call. Use open_browser_tab, open_url or search_web(engine=\"youtube\", query=...) directly. Do not first focus Chrome, click, type, or simulate keyboard shortcuts." not in full_prompt
        for line in full_prompt.splitlines():
            if "never focus Chrome, click, type" in line or "Do not first focus Chrome, click, type" in line:
                assert "opening a NEW URL, blank tab, or web search" in line

        # When screen sharing is off while desktop input is ready, tell Gemini to ask for screen sharing (not claim inability)
        rt.revoke("screen_sharing")
        summary_no_screen = rt.render_capability_summary()
        assert "turn on screen sharing" in summary_no_screen
        assert "Desktop input (mouse & keyboard): authorized and ready." in summary_no_screen
    finally:
        live._unsub_runtime_state()
        ex.close()
