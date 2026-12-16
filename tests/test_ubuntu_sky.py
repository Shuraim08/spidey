"""Automated unit and UI smoke tests for Ubuntu-Sky."""

from __future__ import annotations

import os
import threading
from unittest.mock import MagicMock

import pytest
from PySide6 import QtWidgets

from ubuntu_sky.audio_io import compute_rms_level
from ubuntu_sky.config import DEFAULT_LIVE_MODEL, SkyConfig
from ubuntu_sky.desktop_tools import (
    DesktopActionExecutor,
    build_tool_declarations,
    find_desktop_entry,
)
from ubuntu_sky.input_ei import EVDEV_KEYS, US_CHAR_MAP
from ubuntu_sky.ui import FloatingSkyWindow, SkyUiBridge
from ubuntu_sky.gemini_live import SPIDEY_SYSTEM_PROMPT
from ubuntu_sky.desktop_state import resolve_launchable_desktop_id


def test_default_config_uses_free_tier_gemini_4_live(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    cfg = SkyConfig()
    assert cfg.model == DEFAULT_LIVE_MODEL
    assert cfg.model == "gemini-4-live"
    assert cfg.allow_desktop_control is True
    assert cfg.require_confirm_consequential is True


def test_tool_declarations_non_blocking_valid():
    tools = build_tool_declarations(non_blocking=True)
    assert len(tools) == 1
    names = {d.name for d in tools[0].function_declarations}
    expected = {
        "desktop_query",
        "browser_query",
        "switch_to_application",
        "focus_window",
        "restore_window",
        "switch_workspace",
        "create_workspace",
        "move_window_to_workspace",
        "return_previous",
        "open_application",
        "open_new_window",
        "switch_to_tab",
        "guide",
        "task_control",
        "move_mouse",
        "click_at",
        "drag_mouse",
        "scroll_at",
        "type_text",
        "press_key",
        "press_shortcut",
        "launch_application",
        "switch_window",
        "open_url",
        "open_browser_tab",
        "search_web",
        "read_clipboard",
        "copy_selected_text",
        "write_clipboard",
        "paste_from_clipboard",
        "wait_seconds",
        "get_screen_info",
    }
    assert expected.issubset(names)
    # Phase 3 strict policy: general terminal tool is removed from default model declarations
    assert "run_terminal_command" not in names
    for d in tools[0].function_declarations:
        assert str(d.behavior).endswith("NON_BLOCKING")


def test_system_prompt_restores_general_desktop_control():
    assert "active desktop-operating assistant" in SPIDEY_SYSTEM_PROMPT
    assert "Do not tell the user" in SPIDEY_SYSTEM_PROMPT
    assert "open_application" in SPIDEY_SYSTEM_PROMPT
    assert "open_url" in SPIDEY_SYSTEM_PROMPT


def test_antigravity_is_in_allowlisted_launch_entries():
    resolved = resolve_launchable_desktop_id("Google Antigravity")
    assert resolved in (
        "antigravity_antigravity.desktop",
        "antigravity-ide-snap_antigravity-ide.desktop",
    )


def test_coordinate_normalization_and_clamping():
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2304, 1440)
    ctrl.move_smooth.return_value = True

    ex = DesktopActionExecutor(ctrl, None, allow_desktop_control=True)
    res = ex.execute("move_mouse", {"x": 500, "y": 250})
    assert res["status"] == "ok"
    ctrl.move_smooth.assert_called_once()
    lx, ly = ctrl.move_smooth.call_args[0][:2]
    assert abs(lx - 1152.0) < 0.1
    assert abs(ly - 360.0) < 0.1

    # Out-of-range coordinates clamp safely to [0, 1000]
    res2 = ex.execute("move_mouse", {"x": 1500, "y": -50})
    assert res2["status"] == "ok"
    lx2, ly2 = ctrl.move_smooth.call_args[0][:2]
    assert abs(lx2 - 2304.0) < 0.1
    assert abs(ly2 - 0.0) < 0.1


def test_consequential_confirmation_gate_blocks_when_denied():
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2304, 1440)
    confirm_calls = []

    def deny(title: str, detail: str) -> bool:
        confirm_calls.append((title, detail))
        return False

    ex = DesktopActionExecutor(
        ctrl,
        None,
        allow_desktop_control=True,
        require_confirm_consequential=True,
        confirm_callback=deny,
    )

    # Disabled by default; even opt-in legacy mode denies when user declines confirmation
    res_disabled = ex.execute("run_terminal_command", {"command": "echo hello"})
    assert res_disabled["status"] == "unsupported"
    ex.allow_legacy_terminal_tool = True
    res_cmd = ex.execute("run_terminal_command", {"command": "echo hello"})
    assert res_cmd["status"] == "denied"
    assert len(confirm_calls) == 1

    res_shortcut = ex.execute("press_shortcut", {"keys": ["alt", "f4"]})
    assert res_shortcut["status"] == "denied"
    ctrl.hotkey.assert_not_called()

    res_rm = ex.execute("type_text", {"text": "rm -rf /tmp/foo"})
    assert res_rm["status"] == "denied"
    ctrl.type_text.assert_not_called()


def test_emergency_stop_interrupts_execution():
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2304, 1440)
    ex = DesktopActionExecutor(ctrl, None, allow_desktop_control=True)
    ex.interrupt()
    res = ex.execute("click_at", {"x": 500, "y": 500})
    assert res["status"] == "interrupted"
    ctrl.click.assert_not_called()


def test_find_desktop_entry_terminal_and_files():
    assert find_desktop_entry("terminal") is not None
    assert find_desktop_entry("files") is not None


def test_evdev_key_and_audio_rms():
    assert EVDEV_KEYS["ctrl"] == 29
    assert EVDEV_KEYS["super"] == 125
    assert "a" in US_CHAR_MAP
    silence = b"\x00\x00" * 160
    assert compute_rms_level(silence) == 0.0


def test_floating_window_ui_smoke():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cfg = SkyConfig()
    bridge = SkyUiBridge()
    win = FloatingSkyWindow(cfg, bridge)
    win.show()
    app.processEvents()

    assert win.pill.isVisible()
    assert not win.drawer.isVisible()

    # Expand drawer
    win._toggle_drawer()
    app.processEvents()
    assert win.drawer.isVisible()

    # Status update & feed append via bridge
    bridge.status_changed.emit("live", "Connected (gemini-4-live)")
    bridge.transcript_received.emit("sky", "Ready to help!")
    bridge.action_logged.emit("click", "Left click at (500, 500)")
    app.processEvents()

    assert "Connected" in win.status_lbl.text()
    assert "Ready to help!" in win.feed.toPlainText()
    assert "Left click" in win.action_lbl.text()

    win.close()
