"""Closed-loop observation: tool results carry a fresh screenshot, and clicks are refused
when the screen around the target changed after the frame the model used.
No display, network or Gemini account is used."""
import asyncio
import io
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageDraw

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_backend import CapturedFrame
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.frame_ledger import FrameLedger
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import derive_action_scope
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import GenerationCoordinator

W, H = 1280, 800


def screen(popup=None):
    img = Image.new("RGB", (W, H), (235, 235, 235))
    d = ImageDraw.Draw(img)
    d.rectangle((100, 100, 500, 160), fill=(30, 90, 200))       # a button near (234, 162) normalized
    d.text((120, 120), "Submit", fill=(255, 255, 255))
    if popup:
        d.rectangle(popup, fill=(20, 20, 20))                     # a dialog covering part of the screen
    return img


def jpeg(img):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


class FakeCapture:
    """Behaves like X11ScreenCapture: capture_fresh(), get_latest_frame(), get_latest_jpeg()."""

    def __init__(self, img):
        self.img = img
        self.fresh_calls = 0

    def capture_fresh(self, timeout_sec=5.0):
        self.fresh_calls += 1
        return CapturedFrame(self.img, W, H, 1.0)

    def get_latest_frame(self):
        return CapturedFrame(self.img, W, H, 1.0)

    def get_latest_jpeg(self, max_width=1280, quality=75):
        data = jpeg(self.img)
        return (data, W, H, W, H)


# ---------------------------------------------------------------- FrameLedger

def test_ledger_detects_change_only_near_the_target():
    ledger = FrameLedger()
    assert ledger.check_target(234, 162, screen()).changed is None  # nothing seen yet
    ledger.record_sent_jpeg(jpeg(screen()))
    assert ledger.check_target(234, 162, screen()).changed is False
    covered = screen(popup=(80, 80, 600, 400))
    assert ledger.check_target(234, 162, covered).changed is True
    # A change far away from the target does not block it.
    far = screen(popup=(1000, 600, 1270, 790))
    assert ledger.check_target(234, 162, far).changed is False


# ---------------------------------------------------------------- executor guard

@pytest.fixture
def rig():
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, screen_sharing_consent=True,
                      input_ready=True, screen_ready=True, screen_sharing_active=True, mode=ControlMode.RUNNING)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, W, H)
    ctrl.cursor_position = (10.0, 10.0)
    cap = FakeCapture(screen())
    ex = DesktopActionExecutor(ctrl, cap, coordinator=coord, runtime_state=rt)
    yield ex, ctrl, cap, coord, rt
    ex.close()


def click(ex, coord, x=234, y=162, turn="t1"):
    return ex.execute("click_at", {"x": x, "y": y}, token=coord.make_token(turn_id=turn),
                      scope=derive_action_scope("click the submit button", turn_id=turn))


def test_click_is_withheld_when_target_area_changed(rig):
    ex, ctrl, cap, coord, _ = rig
    ex.frame_ledger.record_sent_jpeg(jpeg(screen()))      # what Gemini saw
    cap.img = screen(popup=(80, 80, 600, 400))            # a dialog appeared before the click
    res = click(ex, coord)
    assert res["status"] == "needs_replan" and res["stale_target"] is True
    ctrl.click.assert_not_called()


def test_click_proceeds_when_target_area_unchanged(rig):
    ex, ctrl, cap, coord, _ = rig
    ex.frame_ledger.record_sent_jpeg(jpeg(screen()))
    cap.img = screen(popup=(1000, 600, 1270, 790))        # change elsewhere only
    res = click(ex, coord)
    assert res["status"] == "dispatched"
    ctrl.click.assert_called_once()


def test_drag_is_withheld_when_start_area_changed(rig):
    ex, ctrl, cap, coord, _ = rig
    ex.frame_ledger.record_sent_jpeg(jpeg(screen()))
    cap.img = screen(popup=(80, 80, 600, 400))
    res = ex.execute("drag_mouse", {"start_x": 234, "start_y": 162, "end_x": 700, "end_y": 700},
                     token=coord.make_token(turn_id="t1"), scope=derive_action_scope("drag it", turn_id="t1"))
    assert res["status"] == "needs_replan"
    ctrl.drag.assert_not_called()


def test_no_reference_frame_never_blocks(rig):
    ex, ctrl, cap, coord, _ = rig
    assert click(ex, coord)["status"] == "dispatched"
    ctrl.click.assert_called_once()


# ---------------------------------------------------------------- Gemini tool responses

def make_live(ex, coord, rt, cap):
    live = GeminiLiveSessionManager(SkyConfig(), ex, cap, MagicMock(), MagicMock(), coordinator=coord,
                                    runtime_state=rt, backend_name="x11")
    live._connected = True
    live._screen_streaming_enabled = True
    coord.begin_user_turn(clear_stop=False)
    return live


def run_call(live, name, args, phrase, session_send):
    live._current_user_utterance = phrase
    call = SimpleNamespace(id="c1", name=name, args=args)
    asyncio.run(live._handle_tool_call(SimpleNamespace(send_tool_response=session_send), call))


def test_tool_response_carries_a_fresh_screenshot(rig):
    ex, ctrl, cap, coord, rt = rig
    live = make_live(ex, coord, rt, cap)
    sent = []

    async def send(**kw):
        sent.append(kw["function_responses"][0])

    try:
        run_call(live, "click_at", {"x": 234, "y": 162}, "click the submit button", send)
        resp = sent[0]
        assert resp.response["status"] == "dispatched"
        assert "screenshot taken after this action" in resp.response["observation"]
        assert resp.parts and resp.parts[0].inline_data.mime_type == "image/jpeg"
        assert resp.parts[0].inline_data.data[:2] == b"\xff\xd8"
        assert cap.fresh_calls >= 1                         # a new frame, not the old one
        assert ex.frame_ledger.has_reference()              # what the model saw is recorded
    finally:
        live._unsub_runtime_state()


def test_read_only_tools_get_no_screenshot(rig):
    ex, ctrl, cap, coord, rt = rig
    live = make_live(ex, coord, rt, cap)
    sent = []

    async def send(**kw):
        sent.append(kw["function_responses"][0])

    try:
        run_call(live, "desktop_query", {"kind": "windows"}, "what windows are open", send)
        assert not sent[0].parts
    finally:
        live._unsub_runtime_state()


def test_rejected_image_parts_fall_back_to_text_and_disable(rig):
    ex, ctrl, cap, coord, rt = rig
    live = make_live(ex, coord, rt, cap)
    sent = []

    async def send(**kw):
        resp = kw["function_responses"][0]
        if resp.parts:
            raise RuntimeError("1007 invalid function_response parts")
        sent.append(resp)

    try:
        run_call(live, "click_at", {"x": 234, "y": 162}, "click the submit button", send)
        assert len(sent) == 1 and sent[0].response["status"] == "dispatched"
        assert live._tool_frames_supported is False
    finally:
        live._unsub_runtime_state()


def test_no_screenshot_when_screen_sharing_is_off(rig):
    ex, ctrl, cap, coord, rt = rig
    live = make_live(ex, coord, rt, cap)
    live._screen_streaming_enabled = False
    sent = []

    async def send(**kw):
        sent.append(kw["function_responses"][0])

    try:
        run_call(live, "click_at", {"x": 234, "y": 162}, "click the submit button", send)
        assert not sent[0].parts
        assert cap.fresh_calls == 0
    finally:
        live._unsub_runtime_state()


# ---------------------------------------------------------------- model-requested confirmation (live failure 21:00:25)

def test_model_cannot_put_an_approval_popup_in_front_of_ordinary_typing(rig):
    """Live log: type_text(['text', 'requires_confirmation', 'press_enter']) was blocked by a popup
    nobody answered, and SPIDEY then claimed it lacked desktop permissions."""
    ex, ctrl, cap, coord, rt = rig
    confirm = MagicMock(return_value=False)              # a popup nobody answers
    ex.confirm_callback = confirm
    ctrl.type_text.return_value = 5
    live = make_live(ex, coord, rt, cap)
    sent = []

    async def send(**kw):
        sent.append(kw["function_responses"][0])

    try:
        run_call(live, "type_text", {"text": "12*8", "requires_confirmation": True, "press_enter": False},
                 "type 12 times 8 in the calculator", send)
        assert sent[0].response["status"] == "dispatched"
        confirm.assert_not_called()
        ctrl.type_text.assert_called_once()
    finally:
        live._unsub_runtime_state()


def test_local_safety_rules_still_require_approval(rig):
    ex, ctrl, cap, coord, rt = rig
    confirm = MagicMock(return_value=False)
    ex.confirm_callback = confirm
    live = make_live(ex, coord, rt, cap)
    sent = []

    async def send(**kw):
        sent.append(kw["function_responses"][0])

    try:
        run_call(live, "type_text", {"text": "sudo rm -rf /tmp/x"}, "type sudo rm -rf /tmp/x", send)
        assert sent[0].response["status"] == "denied"
        assert "popup" in sent[0].response["message"] and "still allowed" in sent[0].response["message"]
        confirm.assert_called_once()
        ctrl.type_text.assert_not_called()
    finally:
        live._unsub_runtime_state()


def test_tool_schemas_offer_no_model_side_confirmation_flag():
    from ubuntu_sky.desktop_tools import build_tool_declarations
    decls = build_tool_declarations()[0].function_declarations
    checked = 0
    for decl in decls:
        props = getattr(decl.parameters, "properties", None) or {}
        assert "requires_confirmation" not in props, decl.name
        checked += bool(props)
    assert checked >= 20  # the check really inspected the tool schemas
    type_text = next(d for d in decls if d.name == "type_text")
    assert set(type_text.parameters.properties) == {"text", "press_enter"}


# ---------------------------------------------------------------- live failure 21:11:40 (calculator "9 mod x")

def test_burst_of_actions_runs_only_the_first(rig):
    """Live log: click_at, paste_from_clipboard and type_text arrived within 52 ms, before any
    result. Only the first may run; the model must decide the next step from its result."""
    ex, ctrl, cap, coord, rt = rig
    ctrl.type_text.return_value = 4
    live = make_live(ex, coord, rt, cap)
    live._current_user_utterance = "calculate 12 times 8"
    sent = {}

    async def send(**kw):
        r = kw["function_responses"][0]
        sent[r.id] = r.response

    session = SimpleNamespace(send_tool_response=send)

    async def burst():
        await asyncio.gather(*[
            live._handle_tool_call(session, SimpleNamespace(id=cid, name=n, args=a))
            for cid, n, a in (("c1", "click_at", {"x": 500, "y": 500}),
                              ("c2", "paste_from_clipboard", {}),
                              ("c3", "type_text", {"text": "12*8", "press_enter": True}))])

    try:
        asyncio.run(burst())
        assert sent["c1"]["status"] == "dispatched"
        assert sent["c2"].get("rejected_parallel") and sent["c3"].get("rejected_parallel")
        ctrl.click.assert_called_once()
        ctrl.hotkey.assert_not_called()      # no Ctrl+V
        ctrl.type_text.assert_not_called()
        # Once the first result is delivered, the next single action runs normally.
        asyncio.run(live._handle_tool_call(session, SimpleNamespace(
            id="c4", name="type_text", args={"text": "12*8", "press_enter": True})))
        assert sent["c4"]["status"] == "dispatched"
        ctrl.type_text.assert_called_once()
    finally:
        live._unsub_runtime_state()


def test_paste_never_injects_the_users_own_clipboard(rig):
    ex, ctrl, cap, coord, rt = rig
    res = ex.execute("paste_from_clipboard", {}, token=coord.make_token(turn_id="t1"),
                     scope=derive_action_scope("calculate 12 times 8", turn_id="t1"))
    assert res["status"] == "denied" and "type_text" in res["message"]
    ctrl.hotkey.assert_not_called()
    # The user explicitly asks to paste: allowed.
    res = ex.execute("paste_from_clipboard", {}, token=coord.make_token(turn_id="t2"),
                     scope=derive_action_scope("paste it into the text box", turn_id="t2"))
    assert res["status"] == "dispatched"


def test_paste_allowed_after_spidey_wrote_the_clipboard(rig):
    ex, ctrl, cap, coord, rt = rig
    ex.clipboard_write = lambda text: None
    ex.execute("write_clipboard", {"text": "prompt"}, token=coord.make_token(turn_id="t1"),
               scope=derive_action_scope("move the prompt to antigravity", turn_id="t1"))
    res = ex.execute("paste_from_clipboard", {}, token=coord.make_token(turn_id="t1"),
                     scope=derive_action_scope("move the prompt to antigravity", turn_id="t1"))
    assert res["status"] == "dispatched"
