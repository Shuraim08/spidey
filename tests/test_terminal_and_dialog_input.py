"""Live report 19 Dec 22:48: typing into a terminal printed ^M and ran nothing; in a Save dialog
the file name was never typed. No display or real input is used."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from test_concurrent_navigation import snapshot as base_snapshot
from ubuntu_sky.app import SpideyApp
from ubuntu_sky.desktop_state import WindowInfo
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.intent_router import derive_action_scope
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import GenerationCoordinator
from ubuntu_sky.x11_backend import paste_chord_for


@pytest.mark.parametrize("wm_class", ["gnome-terminal-server Gnome-terminal", "kgx org.gnome.Console",
                                      "kitty kitty", "Alacritty", "konsole", "ptyxis org.gnome.Ptyxis"])
def test_terminals_paste_with_ctrl_shift_v(wm_class):
    assert paste_chord_for(wm_class) == ["ctrl", "shift", "v"]


@pytest.mark.parametrize("wm_class", ["gedit Gedit", "google-chrome Google-chrome", "code Code", ""])
def test_other_apps_paste_with_ctrl_v(wm_class):
    assert paste_chord_for(wm_class) == ["ctrl", "v"]


def test_typing_into_a_terminal_uses_the_terminal_paste_shortcut():
    clip = {"v": "old"}
    broker = SimpleNamespace(snapshot=lambda: {"text": b"old"}, write_text=lambda t: clip.update(v=t),
                             read_text=lambda: clip["v"], restore=lambda snap: clip.update(v="old"))
    stub = SimpleNamespace(clipboard_broker=broker, input_ctrl=MagicMock(),
                           _focused_window_class=lambda: "gnome-terminal-server Gnome-terminal")
    SpideyApp._paste_x11_text(stub, "cd /tmp", None)
    stub.input_ctrl.hotkey.assert_called_once_with(["ctrl", "shift", "v"])
    assert clip["v"] == "old"                                  # user's clipboard restored


def window(wid, wm_class, title, focused, modal=False):
    return WindowInfo(id=wid, app_id=f"{wm_class.lower()}.desktop", provisional=False, wm_class=wm_class,
                      title=title, ws="ws0", ws_number=0, monitor=0, minimized=False, maximized=False,
                      sticky=False, focused=focused, has_modal=modal, is_modal=False, transient_parent=None,
                      recent_rank=0)


@pytest.fixture
def desk():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True,
                      mode=ControlMode.RUNNING)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.type_text.side_effect = lambda text, **kw: len(text)
    editor = window("200", "Gedit", "Untitled - gedit", True)
    dialog = window("300", "Gedit", "Save As", True)
    state = {"snap": replace(base_snapshot(), focus="200", windows=[editor])}
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, runtime_state=rt)
    ex.router.native_desktop = MagicMock()
    ex.router.native_desktop.snapshot.side_effect = lambda: state["snap"]
    ex.router._fresh_snapshot = lambda tok: (state["snap"], "")
    yield ex, ctrl, coord, state, editor, dialog
    ex.close()


def run(ex, coord, name, args, text="save it as spidey_c_program.c"):
    return ex.execute(name, args, token=coord.make_token(turn_id="t1"), scope=derive_action_scope(text, turn_id="t1"))


def test_save_dialog_opened_by_spidey_accepts_the_file_name(desk):
    ex, ctrl, coord, state, editor, dialog = desk
    assert run(ex, coord, "type_text", {"text": "int main(){}"})["status"] == "dispatched"

    def open_dialog(keys):
        state["snap"] = replace(state["snap"], focus="300", windows=[replace(editor, focused=False), dialog])
    ctrl.hotkey.side_effect = open_dialog
    assert run(ex, coord, "press_shortcut", {"keys": ["ctrl", "shift", "s"]})["status"] == "dispatched"
    # SPIDEY itself opened the dialog, so typing the name must work right away.
    res = run(ex, coord, "type_text", {"text": "spidey_c_program.c", "press_enter": True})
    assert res["status"] == "dispatched", res
    assert ctrl.type_text.call_args.args[0] == "spidey_c_program.c"
    ctrl.press_key.assert_called_with("enter")


def test_a_window_change_by_someone_else_blocks_once_then_recovers(desk):
    ex, ctrl, coord, state, editor, dialog = desk
    assert run(ex, coord, "type_text", {"text": "first"})["status"] == "dispatched"
    state["snap"] = replace(state["snap"], focus="300", windows=[replace(editor, focused=False), dialog])
    assert run(ex, coord, "type_text", {"text": "second"})["status"] == "needs_replan"   # not typed blindly
    assert ctrl.type_text.call_count == 1
    # The model has seen the fresh screenshot and asks again: it is no longer stuck.
    assert run(ex, coord, "type_text", {"text": "second"})["status"] == "dispatched"
    assert ctrl.type_text.call_count == 2
