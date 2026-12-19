"""Regression tests for the six residual audit findings: copy (06), paste (07),
launch (15), no-send composer (22), task progress evidence (23), temporary
tasks (24). No display, microphone, network or Gemini account is used."""
import sqlite3
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope, forbids_submit
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.security import GenerationCoordinator
from ubuntu_sky.task_manager import PersistentTaskManager


@pytest.fixture
def rig(tmp_path):
    mem = MemoryStore(tmp_path / "r.db")
    tm = PersistentTaskManager(mem)
    coord = GenerationCoordinator()
    bridge = DesktopBridgeServer()
    router = IntentRouter(bridge, coord, native_desktop=None, allow_desktop_control=True)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.cursor_position = (10.0, 10.0)
    clip = {"v": "old text"}
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, router=router, bridge=bridge,
                               task_manager=tm, allow_desktop_control=True,
                               clipboard_read=lambda: clip["v"],
                               clipboard_write=lambda t: clip.update(v=t))
    yield ex, ctrl, coord, tm, mem, clip
    ex.mutation_queue.close()
    mem.close()


def run(ex, coord, name, args, text, turn="t1"):
    return ex.execute(name, args, token=coord.make_token(turn_id=turn),
                      scope=derive_action_scope(text, turn_id=turn))


def test_copy_verified_only_when_clipboard_changes(rig):
    ex, ctrl, coord, _, _, clip = rig
    # Nothing selected: Ctrl+C leaves the clipboard unchanged.
    res = run(ex, coord, "copy_selected_text", {}, "copy the selected text")
    assert res["status"] == "outcome_unknown"
    assert "text" not in res
    ctrl.hotkey.side_effect = lambda keys: clip.update(v="the generated prompt")
    res = run(ex, coord, "copy_selected_text", {}, "copy the selected text", turn="t2")
    assert res["status"] == "verified" and res["text"] == "the generated prompt"


def test_paste_is_dispatched_never_verified(rig):
    ex, ctrl, coord, *_ = rig
    res = run(ex, coord, "paste_from_clipboard", {}, "paste it")
    assert res["status"] == "dispatched"
    ctrl.hotkey.assert_called_with(["ctrl", "v"])
    res = run(ex, coord, "write_clipboard", {"text": "abc", "paste": True}, "paste abc", turn="t2")
    assert res["status"] == "dispatched"


def test_no_send_withholds_enter_everywhere(rig):
    ex, ctrl, coord, *_ = rig
    text = "Paste the prompt into Antigravity but don't send it"
    assert forbids_submit(text) and derive_action_scope(text).no_submit
    assert forbids_submit("prompt paste karo, send mat karna")
    assert not forbids_submit("paste it and send it")
    ctrl.type_text.return_value = 5
    res = run(ex, coord, "type_text", {"text": "hello", "press_enter": True}, text)
    assert res["status"] == "dispatched" and res["enter_withheld"]
    assert run(ex, coord, "press_key", {"key": "enter"}, text, turn="t2")["status"] == "denied"
    assert run(ex, coord, "press_shortcut", {"keys": ["ctrl", "enter"]}, text, turn="t3")["status"] == "denied"
    ctrl.press_key.assert_not_called()
    ctrl.hotkey.assert_not_called()


def test_no_send_persists_on_the_task_across_turns(rig):
    ex, ctrl, coord, *_ = rig
    created = run(ex, coord, "manage_task", {"action": "create", "objective": "transfer", "plan": ["copy", "paste"]},
                  "copy the prompt to Antigravity, do not submit it")
    assert created["status"] == "ok"
    # A later turn ("continue") has no no-send words, but the task still forbids Enter.
    assert run(ex, coord, "press_key", {"key": "enter"}, "continue", turn="t9")["status"] == "denied"


def test_task_step_needs_local_evidence(rig):
    ex, ctrl, coord, tm, *_ = rig
    task = tm.create_task("move text", "move text", ["copy", "paste"], status="executing")
    res = run(ex, coord, "manage_task", {"action": "advance_step", "task_id": task.task_id,
                                         "completed_step": "copied"}, "continue")
    assert res["status"] == "outcome_unknown"
    assert tm.get_task(task.task_id).completed_steps == []
    # A real verified tool outcome for the same task in the same turn is evidence.
    ex._emit_lifecycle(token=coord.make_token(turn_id="t5"), task_id=task.task_id, step_index=0,
                       kind="copy", summary="Copy selection", status="verified")
    res = run(ex, coord, "manage_task", {"action": "advance_step", "task_id": task.task_id,
                                         "completed_step": "copied"}, "continue", turn="t5")
    assert res["status"] == "ok"
    assert tm.get_task(task.task_id).completed_steps == ["copy"]


def test_temporary_mode_writes_no_tasks_or_outcomes(rig, tmp_path):
    ex, ctrl, coord, tm, mem, _ = rig
    tm.is_temporary = lambda: True
    ex.is_temporary = lambda: True
    run(ex, coord, "manage_task", {"action": "create", "objective": "private", "plan": ["a"]}, "start a task")
    ctrl.type_text.return_value = 6
    run(ex, coord, "type_text", {"text": "secret"}, "type secret", turn="t2")
    rows = mem.connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    outs = mem.connection.execute("SELECT COUNT(*) FROM action_outcomes").fetchone()[0]
    assert rows == 0 and outs == 0


def test_typed_text_is_not_logged(rig):
    ex, ctrl, coord, tm, mem, _ = rig
    ctrl.type_text.return_value = 14
    run(ex, coord, "type_text", {"text": "my password 12"}, "type my password 12")
    logged = " ".join(r[0] for r in mem.connection.execute("SELECT summary FROM action_outcomes"))
    assert "password" not in logged and "14 characters" in logged


def test_launch_never_types_or_clicks_fixed_points(rig):
    ex, ctrl, coord, *_ = rig
    ex.router.native_desktop = MagicMock()
    ex.router.open_application = MagicMock(return_value={"status": "verified", "window": "0x1"})
    ex.router._fresh_snapshot = MagicMock(return_value=(None, "n/a"))
    res = run(ex, coord, "open_application", {"app": "Calculator"}, "open calculator")
    assert res["status"] == "verified"
    ctrl.click.assert_not_called()
    ctrl.type_text.assert_not_called()
    ex.router.open_application.assert_called_once()
