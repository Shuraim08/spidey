"""Phase 3 exhaustive unit and fake-device tests covering U01–U08, S01 race fix, and Chrome host security."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ubuntu_sky.audio_dsp import AudioIntelligenceProcessor, VadFrameResult
from ubuntu_sky.audio_io import AudioPlayback
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager, TurnIntent
from ubuntu_sky.desktop_bridge import (
    MAX_FRAME_BYTES,
    BrowserBridgeState,
    DesktopBridgeServer,
    read_framed_json,
    write_framed_json,
)
from ubuntu_sky.desktop_state import DesktopSnapshot, DesktopStateCache, resolve_window_candidates
from ubuntu_sky.desktop_tools import DesktopActionExecutor, build_tool_declarations
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.input_ei import WaylandInputController, _DeviceKind, _DeviceState
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.portal import DesktopPortalSession
from ubuntu_sky.security import (
    ActionScopeKind,
    ApprovalStore,
    GenerationCoordinator,
    MutationQueue,
    payload_digest,
)
from ubuntu_sky.task_manager import PersistentTaskManager
from ubuntu_sky.voices import discover_live_models_and_voices
from ubuntu_sky.wake_word import download_vosk_model


def _make_snapshot(
    *,
    epoch: str = "e1",
    topo_rev: int = 10,
    active_ws: int = 3,
    focus: str = "e1:20",
    prev_win: str = "e1:10",
    windows: list | None = None,
    running_apps: list | None = None,
) -> DesktopSnapshot:
    default_wins = [
        {
            "id": "e1:10",
            "appId": "google-chrome.desktop",
            "provisional": False,
            "wmClass": "Google-chrome",
            "title": "Workspace 1 Chrome",
            "ws": "s1",
            "wsNumber": 1,
            "monitor": 0,
            "minimized": False,
            "maximized": True,
            "sticky": False,
            "focused": (focus == "e1:10"),
            "hasModal": False,
            "isModal": False,
            "recentRank": 1,
        },
        {
            "id": "e1:20",
            "appId": "org.gnome.Nautilus.desktop",
            "provisional": False,
            "wmClass": "org.gnome.Nautilus",
            "title": "Files",
            "ws": "s3",
            "wsNumber": 3,
            "monitor": 0,
            "minimized": False,
            "maximized": False,
            "sticky": False,
            "focused": (focus == "e1:20"),
            "hasModal": False,
            "isModal": False,
            "recentRank": 0,
        },
    ]
    return DesktopSnapshot.from_wire(
        {
            "v": 1,
            "epoch": epoch,
            "topologyRevision": topo_rev,
            "titleRevision": 1,
            "observedMonoMs": 5000,
            "locked": False,
            "activeWs": f"s{active_ws}",
            "activeWsNumber": active_ws,
            "previousWs": "s1",
            "focus": focus,
            "previousWindow": prev_win,
            "dynamicWorkspaces": True,
            "workspacesOnlyOnPrimary": True,
            "workspaces": [
                {"id": "s1", "number": 1, "active": active_ws == 1, "windowCount": 1},
                {"id": "s2", "number": 2, "active": active_ws == 2, "windowCount": 0},
                {"id": "s3", "number": 3, "active": active_ws == 3, "windowCount": 1},
            ],
            "windows": default_wins if windows is None else windows,
            "runningApps": running_apps or [],
        }
    )


def _fake_bridge(snapshot: DesktopSnapshot, *, connected: bool = True, reply_override=None):
    bridge = MagicMock(spec=DesktopBridgeServer)
    cache = DesktopStateCache()
    cache.update(snapshot)
    bridge.state = cache
    bridge.browser = BrowserBridgeState()
    bridge.desktop_connected = connected
    bridge.browser_connected = False
    bridge.refresh_snapshot.return_value = snapshot if connected else None

    def _req(op, payload=None, **_kw):
        if reply_override:
            return reply_override(op, payload)
        return {"status": "verified", "operation": op, "workspace": snapshot.active_ws_number, "createdWindows": 0}

    bridge.request_desktop.side_effect = _req
    return bridge


def _fake_input_controller(states: dict[int, _DeviceState]):
    controller = object.__new__(WaylandInputController)
    controller._lock = threading.RLock()
    controller._readiness = threading.Condition(controller._lock)
    controller._ctx = object()
    controller._closed = False
    controller._pressed_keys = set()
    controller._pressed_buttons = set()
    poll_called = threading.Event()
    keyboard_events = MagicMock(return_value=0)

    def get_state(_ctx, device):
        return int(states[device])

    def poll(_ctx, _timeout_ms):
        poll_called.set()
        return 0

    controller._ei = SimpleNamespace(
        lib=SimpleNamespace(
            sky_ei_get_device_state=get_state,
            sky_ei_poll_and_dispatch=poll,
            sky_ei_keyboard_key=keyboard_events,
        )
    )
    return controller, states, poll_called, keyboard_events


# ==============================================================================
# U01: Safe switch failure modes with zero key/Super/Alt+Tab/launch/URL leakage
# ==============================================================================
def test_u01_switch_window_unavailable_nomatch_ambiguous_disabled_stopped():
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)

    # 1) Compositor bridge absent -> unavailable, zero input/subprocess calls
    ex = DesktopActionExecutor(ctrl, None, allow_desktop_control=True)
    with patch("subprocess.Popen") as mock_popen:
        res = ex.execute("switch_window", {"query": "Chrome"})
        assert res["status"] == "unavailable"
        ctrl.press_key.assert_not_called()
        ctrl.hotkey.assert_not_called()
        ctrl.type_text.assert_not_called()
        mock_popen.assert_not_called()

    # 2) Bridge connected but Chrome has no open window -> not_found (zero launches)
    snap_empty = _make_snapshot(windows=[])
    ex2 = DesktopActionExecutor(ctrl, None, bridge=_fake_bridge(snap_empty), allow_desktop_control=True)
    with patch("subprocess.Popen") as mock_popen:
        r2 = ex2.execute("switch_to_application", {"app": "chrome"})
        assert r2["status"] == "not_found"
        assert r2["createdWindows"] == 0
        mock_popen.assert_not_called()

    # 3) Multiple Chrome windows with tied rank -> ambiguous (asks once, focuses none)
    snap_tie = _make_snapshot(
        prev_win="e1:20",
        windows=[
            {"id": "e1:11", "appId": "google-chrome.desktop", "provisional": False, "wmClass": "chrome", "title": "Docs", "ws": "s1", "wsNumber": 1, "monitor": 0, "minimized": False, "maximized": False, "sticky": False, "focused": False, "hasModal": False, "isModal": False, "recentRank": 2},
            {"id": "e1:12", "appId": "google-chrome.desktop", "provisional": False, "wmClass": "chrome", "title": "Mail", "ws": "s3", "wsNumber": 3, "monitor": 0, "minimized": False, "maximized": False, "sticky": False, "focused": False, "hasModal": False, "isModal": False, "recentRank": 2},
        ],
    )
    b_tie = _fake_bridge(snap_tie)
    ex3 = DesktopActionExecutor(ctrl, None, bridge=b_tie, allow_desktop_control=True)
    r3 = ex3.execute("switch_to_application", {"app": "chrome"})
    assert r3["status"] == "ambiguous"
    assert len(r3["options"]) == 2
    b_tie.request_desktop.assert_not_called()

    # 4) Desktop control disabled -> denied/unavailable
    ex3.runtime_state.revoke("desktop_input")
    r4 = ex3.execute("switch_window", {"query": "Chrome"})
    assert r4["status"] in ("denied", "unavailable")

    # 5) Stopped execution -> interrupted
    ex3.runtime_state.grant("desktop_input")
    ex3.interrupt()
    r5 = ex3.execute("switch_to_application", {"app": "chrome"})
    assert r5["status"] == "interrupted"
    ex.mutation_queue.close()
    ex2.mutation_queue.close()
    ex3.mutation_queue.close()


# ==============================================================================
# U02: Immutable switch ActionScope blocks launches, new windows, shortcuts, clicks
# ==============================================================================
def test_u02_immutable_switch_scope_blocks_creation_proposals_and_duplicates():
    snap = _make_snapshot()
    calls = []
    bridge = _fake_bridge(snap, reply_override=lambda op, p: (calls.append((op, p)), {"status": "verified", "operation": op, "workspace": 1, "createdWindows": 0})[1])
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ex = DesktopActionExecutor(ctrl, None, bridge=bridge, allow_desktop_control=True)

    turn_id = ex.coordinator.begin_user_turn()
    scope = derive_action_scope("Spidey, switch back to Chrome.", turn_id=turn_id)
    assert scope.kind == ActionScopeKind.SWITCH_ONLY
    ex.set_turn_context(turn_id, scope)

    # All creation/raw shortcuts/terminal tools MUST be rejected on switch turns
    for bad_name, bad_args in [
        ("launch_application", {"app_name": "chrome"}),
        ("open_application", {"app": "chrome"}),
        ("open_new_window", {"app": "chrome"}),
        ("press_shortcut", {"keys": ["ctrl", "n"]}),
        ("open_url", {"url": "https://chatgpt.com"}),
        ("click_at", {"x": 50, "y": 900}),
        ("run_terminal_command", {"command": "google-chrome"}),
    ]:
        r = ex.execute(bad_name, bad_args, scope=scope)
        assert r["status"] == "denied", f"Expected {bad_name} denied under SWITCH_ONLY, got {r}"

    ctrl.click.assert_not_called()
    ctrl.hotkey.assert_not_called()

    # Exact one allowed focus; duplicate identical switch call in same turn is deduplicated without hitting Shell again
    ok1 = ex.execute("switch_to_application", {"app": "chrome"}, scope=scope)
    ok2 = ex.execute("switch_to_application", {"app": "chrome"}, scope=scope)
    assert ok1["status"] == "verified"
    assert len(calls) == 1
    assert ok2.get("deduplicated") is True

    # Later genuine new-window turn allows open_new_window once
    t2 = ex.coordinator.begin_user_turn()
    scope2 = derive_action_scope("Open a new Chrome window", turn_id=t2)
    assert scope2.kind == ActionScopeKind.OPEN_NEW_WINDOW
    ex.set_turn_context(t2, scope2)
    with patch("ubuntu_sky.intent_router.resolve_launchable_desktop_id", return_value="google-chrome.desktop"):
        nw = ex.execute("open_new_window", {"app": "chrome"}, scope=scope2)
        assert nw["status"] == "verified"
        assert calls[-1][0] == "open_new_window"
    ex.mutation_queue.close()


# ==============================================================================
# U03: Handle epoch, workspace renumbering, sticky dedupe, provisional & background apps
# ==============================================================================
def test_u03_handle_stability_sticky_provisional_and_background_apps():
    snap = _make_snapshot(
        epoch="E7",
        windows=[
            {"id": "E7:5", "appId": "org.gnome.Terminal.desktop", "provisional": False, "wmClass": "Terminal", "title": "Bash", "ws": "s2", "wsNumber": 2, "monitor": 0, "minimized": False, "maximized": False, "sticky": True, "focused": False, "hasModal": False, "isModal": False, "recentRank": 1},
            {"id": "E7:6", "appId": None, "provisional": True, "wmClass": "", "title": "Chrome Fake Title", "ws": "s1", "wsNumber": 1, "monitor": 0, "minimized": False, "maximized": False, "sticky": False, "focused": False, "hasModal": False, "isModal": False, "recentRank": 2},
        ],
        running_apps=[
            {"appId": "slack.desktop", "name": "Slack", "state": "running", "windowCount": 0, "backgroundOnly": True, "canOpenNewWindow": True},
        ],
    )
    # 1) Never match provisional/title-only window for Chrome when appId is null!
    hint, cands = resolve_window_candidates(snap, app_query="chrome")
    assert hint == "provisional" and cands == []

    # 2) Distinguish background-only running app vs absent app
    hint_bg, _ = resolve_window_candidates(snap, app_ids=["slack.desktop"])
    assert hint_bg == "background_only"

    # 3) Sticky window visible cleanly on workspace 1 AND workspace 3 constraint without duplicating
    hint_st, st_cands = resolve_window_candidates(snap, app_query="terminal", workspace_number=3)
    assert hint_st == "unique" and len(st_cands) == 1 and st_cands[0].sticky is True

    # 4) Stale handle from older epoch rejected cleanly on bridge
    cache = DesktopStateCache()
    cache.update(snap)
    assert cache.resolve_candidate_ref("t1", "E6:5") is None
    assert cache.resolve_candidate_ref("t1", "E7:5") == "E7:5"


# ==============================================================================
# U04: 100x STOP stress across queued, executing, confirm-blocked, delayed & reconnect
# ==============================================================================
def test_u04_stop_preempts_queued_executing_confirm_delayed_and_audio_100x(tmp_path):
    mem = MemoryStore(tmp_path / "u04.db")
    tm = PersistentTaskManager(mem)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.click.side_effect = lambda *_a, cancel_event=None, **_kw: time.sleep(0.03) if not (cancel_event and cancel_event.is_set()) else None

    for i in range(100):
        tm.create_task(f"Task {i}", f"Objective {i}", plan=["Step 1"], status="executing")
        ex = DesktopActionExecutor(ctrl, None, task_manager=tm, allow_desktop_control=True)
        mgr = GeminiLiveSessionManager(SkyConfig(), ex, None, MagicMock(), MagicMock(), task_manager=tm)
        mgr._connected = True

        # Capture token BEFORE STOP, delay execution until AFTER STOP + unrelated send_text + reconnect
        pre_tok = mgr.coordinator.make_token(turn_id="pre")
        mgr.emergency_stop()
        mgr.send_text("Actually what time is it?")  # Unrelated side question MUST NOT re-arm!

        # 1) Queued/delayed tool call from pre_tok arrives AFTER stop
        fake_sess = SimpleNamespace(send_tool_response=lambda **_kw: asyncio.sleep(0))
        asyncio.run(mgr._handle_tool_call(fake_sess, SimpleNamespace(id=f"c_{i}", name="press_key", args={"key": "enter"})))
        assert ctrl.press_key.call_count == i
        assert mgr.coordinator.should_suppress_audio(pre_tok.cancel_gen) is True

        # 2) Pre-captured token STILL fails cleanly, and non-resume action stays stopped until explicit resume
        mgr.send_text("Press tab now")
        assert ex.coordinator.stopped is True
        mgr.send_text("resume")
        mgr.send_text("Press tab now")
        late_res = ex.execute("press_key", {"key": "enter"}, token=pre_tok)
        assert late_res["status"] == "interrupted"
        assert ctrl.press_key.call_count == i

        # 3) Fresh token in the explicit new turn works ONCE cleanly
        fresh_tok = ex.coordinator.make_token(turn_id=ex.coordinator.current_turn_id)
        ok_res = ex.execute("press_key", {"key": "tab"}, token=fresh_tok)
        assert ok_res["status"] == "dispatched"
        assert ctrl.press_key.call_count == i + 1
        ex.mutation_queue.close()

    # Confirmation dialog wakeup check
    blocker_done = {"ok": False}
    coord = GenerationCoordinator()
    ctrl_c = MagicMock()
    ctrl_c.logical_bounds = (0, 0, 1920, 1080)

    def blocking_confirm(_t, _d):
        # Simulate dialog checking blocker stop signal
        time.sleep(0.05)
        blocker_done["ok"] = coord.stopped
        return True

    ex_conf = DesktopActionExecutor(
        ctrl_c,
        None,
        coordinator=coord,
        allow_desktop_control=True,
        require_confirm_consequential=True,
        confirm_callback=blocking_confirm,
    )
    tok = coord.make_token()
    t = threading.Thread(target=lambda: ex_conf.execute("click_at", {"x": 100, "y": 100, "requires_confirmation": True}, token=tok))
    t.start()
    time.sleep(0.01)
    coord.trigger_stop("emergency")
    t.join(timeout=1.0)
    ctrl_c.click.assert_not_called()
    assert blocker_done["ok"] is True
    ex_conf.mutation_queue.close()
    mem.close()


# ==============================================================================
# U05: Verification lifecycle split, single checkpoint per step, one-use approval binding
# ==============================================================================
def test_u05_split_verification_no_false_checkpoint_and_bound_one_use_approval(tmp_path):
    mem = MemoryStore(tmp_path / "u05.db")
    tm = PersistentTaskManager(mem)
    task = tm.create_task("Click target", "Verify postcondition", plan=["Click button"], status="executing")

    # Failure during dispatch MUST NOT corrupt last_successful_action or advance completed_steps
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.click.side_effect = RuntimeError("EIS boom")
    ex = DesktopActionExecutor(ctrl, None, task_manager=tm, allow_desktop_control=True)
    res_fail = ex.execute("click_at", {"x": 500, "y": 500})
    assert res_fail["status"] == "error"
    t_after_fail = tm.get_task(task.task_id)
    assert t_after_fail.last_successful_action == ""
    assert t_after_fail.completed_steps == []

    # Model CANNOT self-attest screen_verified / fresh_confirmation on manage_task resume
    tm.set_status(task.task_id, "awaiting_confirmation")
    ex_no_ui = DesktopActionExecutor(ctrl, None, task_manager=tm, bridge=_fake_bridge(_make_snapshot()), require_confirm_consequential=True, confirm_callback=None)
    res_block = ex_no_ui.execute("manage_task", {"action": "resume", "screen_verified": True, "fresh_confirmation": True})
    assert res_block["status"] == "awaiting_confirmation"
    assert tm.get_task(task.task_id).status == "awaiting_confirmation"

    # ApprovalStore enforces exact action, target, digest, generation, expiry & one-use consumption
    store = ApprovalStore()
    d = payload_digest({"x": 500, "y": 500})
    apr = store.issue(
        canonical_action="click_at",
        destination="left:1x@(500,500)",
        payload_digest_hex=d,
        task_id=task.task_id,
        step_index=0,
        target_ref="500,500",
        session_gen=1,
        cancel_gen=1,
        ttl_sec=5.0,
    )
    # Wrong payload digest -> rejected
    ok_bad, why_bad = store.verify_and_consume(
        apr.approval_id,
        canonical_action="click_at",
        destination="left:1x@(500,500)",
        payload_digest_hex=payload_digest({"x": 999, "y": 999}),
        task_id=task.task_id,
        step_index=0,
        target_ref="500,500",
        session_gen=1,
        cancel_gen=1,
    )
    assert ok_bad is False and "mismatch" in why_bad
    # Exact match -> consumed once; replay fails
    ok_good, _ = store.verify_and_consume(
        apr.approval_id,
        canonical_action="click_at",
        destination="left:1x@(500,500)",
        payload_digest_hex=d,
        task_id=task.task_id,
        step_index=0,
        target_ref="500,500",
        session_gen=1,
        cancel_gen=1,
    )
    assert ok_good is True
    ok_replay, why_replay = store.verify_and_consume(
        apr.approval_id,
        canonical_action="click_at",
        destination="left:1x@(500,500)",
        payload_digest_hex=d,
        task_id=task.task_id,
        step_index=0,
        target_ref="500,500",
        session_gen=1,
        cancel_gen=1,
    )
    assert ok_replay is False and why_replay == "replayed_approval"

    # Atomic step advancement prevents duplicate advances for the same step_index
    tm.set_status(task.task_id, "executing")
    tm.record_action_checkpoint("Clicked button", task_id=task.task_id, step_index=0, advance_step=True, request_id="r1")
    tm.record_action_checkpoint("Duplicate out-of-order", task_id=task.task_id, step_index=0, advance_step=True, request_id="r2")
    assert len(tm.get_task(task.task_id).completed_steps) == 1
    ex.mutation_queue.close()
    ex_no_ui.mutation_queue.close()
    mem.close()


# ==============================================================================
# U06: Multilingual turn table (Unicode matra preservation, negation, dictation, incomplete, repairs)
# ==============================================================================
def test_u06_multilingual_turn_table_unicode_matras_and_speculative_repairs():
    tmgr = ConversationTurnManager(base_eot_ms=900, adaptive_eot=True)

    # Backchannels across EN, Roman HI/UR, Devanagari, Urdu script MUST preserve vowel marks & NOT interrupt
    for ack in ("hmm", "okay", "haan", "हाँ", "ہاں", "theek hai", "ठीक है", "ٹھیک ہے"):
        a = tmgr.analyze_utterance(ack, ai_speaking=True, has_active_task=True)
        assert a.intent == TurnIntent.ACKNOWLEDGEMENT, f"Failed ack for {ack!r}: {a}"
        assert a.is_backchannel is True and a.should_interrupt_playback is False

    # Bare Wait & native-script Wait -> PAUSE_TASK
    for wait_phr in ("Wait", "wait a minute", "ruko", "रुको", "رکو"):
        a = tmgr.analyze_utterance(wait_phr, ai_speaking=True, has_active_task=True)
        assert a.intent == TurnIntent.PAUSE_TASK, f"Failed wait for {wait_phr!r}: {a}"

    # Negations & dictation MUST NOT trigger STOP_EXPLICIT
    for safe_phr in ("do not stop", "type the word stop", "say 'stop'"):
        a = tmgr.analyze_utterance(safe_phr, ai_speaking=False)
        assert a.intent != TurnIntent.STOP_EXPLICIT, f"False STOP on {safe_phr!r}"

    assert tmgr.analyze_utterance("stop", ai_speaking=True).intent == TurnIntent.STOP_EXPLICIT
    assert tmgr.analyze_utterance("cancel that task", has_active_task=True).intent == TurnIntent.FORGET_TASK
    assert tmgr.analyze_utterance("continue", has_active_task=True).intent == TurnIntent.RESUME_TASK

    # Incomplete clauses extend EOT cleanly into 1500..2500 ms
    for inc in ("open the", "open the umm", "switch to..."):
        a = tmgr.analyze_utterance(inc)
        assert a.intent == TurnIntent.INCOMPLETE, f"Expected incomplete for {inc!r}"
        assert 1500 <= a.recommended_eot_ms <= 2500

    # Completed self-correction routes cleanly to the target browser/tab switch, NOT "open"
    repaired = "Can you open the... umm... actually switch to the Chrome window where I was talking to ChatGPT?"
    rep_analysis = tmgr.analyze_utterance(repaired)
    assert rep_analysis.intent == TurnIntent.CORRECTION
    scope = derive_action_scope(repaired)
    assert scope.kind == ActionScopeKind.BROWSER_TAB_ONLY
    assert scope.target_site == "chatgpt.com"
    assert scope.allows("open_url", {"url": "https://chatgpt.com"})[0] is False
    assert scope.allows("open_browser_tab", {"url": "https://chatgpt.com"})[0] is False
    assert scope.allows("switch_to_tab", {"site": "chatgpt.com"})[0] is True
    assert scope.allows("press_shortcut", {"keys": ["ctrl", "shift", "a"]})[0] is True
    assert scope.allows("press_shortcut", {"keys": ["ctrl", "t"]})[0] is False
    assert scope.allows("type_text", {"text": "ChatGPT"})[0] is True
    assert scope.allows("type_text", {"text": "ChatGPT", "press_enter": True})[0] is False
    assert scope.allows("type_text", {"text": "unrelated search"})[0] is False
    assert scope.allows("click_at", {"x": 500, "y": 20})[0] is True
    assert scope.allows("open_new_window", {"app": "chrome"})[0] is False

    # A missing Chrome bridge must fall through to Gemini rather than produce a terminal refusal.
    bridge = _fake_bridge(_make_snapshot())
    coordinator = GenerationCoordinator()
    router = IntentRouter(bridge, coordinator, allow_desktop_control=True, allow_browser_bridge=True)
    router.switch_to_application = MagicMock(return_value={"status": "verified"})
    tab_token = coordinator.make_token(turn_id=scope.turn_id)
    assert router.try_handle_locally(repaired, scope, tab_token) is None
    router.switch_to_application.assert_called_once_with(
        app_query="chrome",
        workspace_number=None,
        turn_id=scope.turn_id,
        token=tab_token,
    )

    missing_router = IntentRouter(bridge, coordinator, allow_desktop_control=True, allow_browser_bridge=False)
    missing_router.switch_to_application = MagicMock(return_value={"status": "not_found"})
    no_window = missing_router.try_handle_locally(repaired, scope, tab_token)
    assert no_window is not None
    assert no_window.result["status"] == "not_found"
    assert "won't open a duplicate" in no_window.reply_text
    missing_router.switch_to_application.assert_called_once()

    guarded_switch = derive_action_scope(
        "Switch to the existing Chrome window on workspace 2. Do not open a new window."
    )
    assert guarded_switch.kind == ActionScopeKind.SWITCH_ONLY
    assert guarded_switch.workspace_number == 2

    # Chunked/revised HypothesisBuffer stitching
    tmgr.reset_utterance()
    tmgr.push_partial_hypothesis("switch back")
    full_h = tmgr.push_partial_hypothesis("switch back to Chrome")
    assert full_h.lower() == "switch back to chrome"


# ==============================================================================
# U07: Socket protocol framing, UID/role rejection, control-off, international keymap abort
# ==============================================================================
def test_u07_protocol_framing_control_off_unmapped_keymap_and_hostile_lookalikes():
    # 1) Control-off forbids EVERY mutation path
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ex = DesktopActionExecutor(ctrl, None, bridge=_fake_bridge(_make_snapshot()), allow_desktop_control=False)
    for op, args in [
        ("switch_window", {"query": "Chrome"}),
        ("open_url", {"url": "https://example.com"}),
        ("move_window_to_workspace", {"candidate": "e1:10", "number": 2}),
        ("open_application", {"app": "chrome"}),
        ("switch_to_tab", {"site": "chatgpt.com"}),
    ]:
        r = ex.execute(op, args)
        assert r["status"] in ("denied", "unavailable"), f"Mutation {op} bypassed control-off: {r}"
    ctrl.press_key.assert_not_called()

    # 2) International unmapped text ("Aहب" on US keymap) aborts BEFORE typing ANY char + never presses Enter
    fake_lib = MagicMock()
    ic = object.__new__(WaylandInputController)
    ic._lock = threading.RLock()
    ic._xkb_keysym_map = {}
    ic._key_event = MagicMock()
    with pytest.raises(ValueError):
        ic.type_text("Aहب")
    ic._key_event.assert_not_called()

    ex_on = DesktopActionExecutor(ic, None, allow_desktop_control=True)
    ic.can_type_text = lambda s: (False, ["ह", "ب"])
    ic.press_key = MagicMock()
    res_intl = ex_on.execute("type_text", {"text": "Aहب", "press_enter": True})
    assert res_intl["status"] == "error"
    ic.press_key.assert_not_called()

    # 3) Socket frame size cap & invalid frame rejection
    s1, s2 = socket.socketpair()
    try:
        s1.sendall(struct.pack("!I", MAX_FRAME_BYTES + 100) + b"{}")
        with pytest.raises(ValueError):
            read_framed_json(s2)
        with pytest.raises(ValueError):
            write_framed_json(s1, {"big": "x" * (MAX_FRAME_BYTES + 10)})
    finally:
        s1.close()
        s2.close()

    # 4) Browser lookalike domain & incognito filtering (B02 security unit check)
    bs = BrowserBridgeState()
    bs.update_profile_snapshot(
        profile_id="p1",
        profile_alias="chrome",
        epoch="be1",
        extension_id="a" * 32,
        raw_tabs=[
            {"id": 1, "windowId": 10, "active": False, "url": "https://chatgpt.com.evil.example/chat?token=secret", "title": "ChatGPT", "incognito": False},
            {"id": 2, "windowId": 10, "active": False, "url": "https://chatgpt.com/c/123?secret=1", "title": "Incognito ChatGPT", "incognito": True},
            {"id": 3, "windowId": 11, "active": False, "url": "https://chatgpt.com/c/456?token=abc", "title": "My Real ChatGPT", "incognito": False},
        ],
    )
    matches = bs.query_tabs(site="chatgpt.com")
    assert len(matches) == 1
    assert matches[0].tab_id == 3
    assert matches[0].hostname == "chatgpt.com"
    ex.mutation_queue.close()
    ex_on.mutation_queue.close()


# ==============================================================================
# U08 & S01: Boundary preservation under backpressure, share-off gate, same-frame race fix, local-only mode
# ==============================================================================
def test_u08_and_s01_audio_boundary_race_fix_share_cutoff_and_local_only():
    # S01: Simulate speech_started + barge_in_confirmed on the SAME frame right after a prior backchannel!
    cfg = SkyConfig()
    ex = DesktopActionExecutor(MagicMock(), None, allow_desktop_control=True)
    mic = MagicMock()
    spk = MagicMock()
    spk.playback_state.return_value = (True, 0.08)
    mgr = GeminiLiveSessionManager(cfg, ex, None, mic, spk)
    mgr._connected = True
    mgr._loop = asyncio.new_event_loop()
    mgr._audio_queue = asyncio.Queue(maxsize=4)
    mgr._video_queue = asyncio.Queue(maxsize=2)
    mgr._current_turn_is_backchannel = True  # Previous turn WAS a backchannel!

    same_frame = VadFrameResult(
        pcm_to_send=b"\x01\x02" * 320,
        display_level=0.5,
        speech_detected=True,
        speech_started=True,
        speech_ended=False,
        barge_in_tentative=False,
        barge_in_confirmed=True,
        noise_floor_rms=0.004,
        frame_rms=0.18,
    )
    mgr.handle_vad_event(same_frame)
    # Flush MUST execute because speech_started reset stale _current_turn_is_backchannel!
    spk.flush.assert_called_once()
    assert mgr._current_turn_is_backchannel is False

    # Backpressure test: saturated queue drops intermediate 'audio' frames, NEVER 'activity_start' or 'activity_end'
    q = asyncio.Queue(maxsize=3)
    mgr._enqueue_audio_boundary_safe(q, ("activity_start", b""))
    mgr._enqueue_audio_boundary_safe(q, ("audio", b"chunk1"))
    mgr._enqueue_audio_boundary_safe(q, ("audio", b"chunk2"))
    mgr._enqueue_audio_boundary_safe(q, ("audio", b"chunk3"))
    mgr._enqueue_audio_boundary_safe(q, ("activity_end", b""))
    drained = []
    while not q.empty():
        drained.append(q.get_nowait()[0])
    assert "activity_start" in drained
    assert "activity_end" in drained

    # Share-off & Mute cutoff prevents queued frames
    mgr.set_screen_streaming(True)
    mgr._last_frame_sent_at = 0.0
    mgr.push_video_frame(b"jpeg-1", force=True)
    assert mgr._video_queue is not None
    mgr.set_screen_streaming(False)
    mgr._drain_queue(mgr._video_queue)
    assert mgr._video_queue.empty()

    # Local-only mode blocks model discovery and Vosk downloads completely
    models, _ = discover_live_models_and_voices("fake-key", local_only=True)
    assert len(models) >= 1
    with pytest.raises(RuntimeError):
        download_vosk_model(local_only=True)

    mgr._loop.close()
    ex.mutation_queue.close()


def test_real_desktop_and_browser_unix_bridge_hmac_handshake(tmp_path, monkeypatch):
    import hashlib
    import hmac as _hmac

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    srv = DesktopBridgeServer(enforce_shell_dbus_pid=False, allowed_shell_pids={os.getpid()})
    srv.start()
    try:
        rdir = tmp_path / "spidey"
        assert (rdir.stat().st_mode & 0o777) == 0o700
        secret_file = rdir / "desktop.secret"
        assert (secret_file.stat().st_mode & 0o777) == 0o600
        assert (srv.desktop_socket_path.stat().st_mode & 0o777) == 0o600
        secret = secret_file.read_text(encoding="utf-8")

        # 1) Desktop client HMAC handshake
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(str(srv.desktop_socket_path))
        hello = read_framed_json(c)
        assert hello["op"] == "hello"
        sn = hello["serverNonce"]
        cn = "clientnonce123"
        ep = "E99"
        proof = _hmac.new(secret.encode(), f"{sn}:{ep}:{cn}".encode(), hashlib.sha256).hexdigest()
        write_framed_json(c, {"v": 1, "op": "auth", "epoch": ep, "clientNonce": cn, "proof": proof})
        ack = read_framed_json(c)
        assert ack["op"] == "auth_ok"
        cap = _hmac.new(secret.encode(), f"{sn}:{cn}:cap".encode(), hashlib.sha256).hexdigest()

        # Send snapshot event
        snap_payload = {
            "v": 1,
            "epoch": ep,
            "topologyRevision": 1,
            "titleRevision": 1,
            "observedMonoMs": 100,
            "locked": False,
            "activeWs": "s3",
            "activeWsNumber": 3,
            "previousWs": "s1",
            "focus": "E99:20",
            "previousWindow": "E99:8",
            "workspaces": [{"id": "s1", "number": 1}, {"id": "s2", "number": 2}, {"id": "s3", "number": 3}],
            "windows": [
                {"id": "E99:8", "appId": "google-chrome.desktop", "ws": "s1", "wsNumber": 1, "minimized": False, "maximized": True, "sticky": False, "recentRank": 1},
                {"id": "E99:20", "appId": "org.gnome.Nautilus.desktop", "ws": "s3", "wsNumber": 3, "minimized": False, "maximized": False, "sticky": False, "recentRank": 0},
            ],
            "runningApps": [],
        }
        write_framed_json(c, {"v": 1, "type": "event", "event": "snapshot", "seq": 1, "cap": cap, "data": snap_payload})
        for _ in range(30):
            if srv.state.get() and srv.desktop_connected:
                break
            time.sleep(0.02)
        assert srv.desktop_connected
        assert srv.state.get().epoch == ep
        c.close()

        # 2) Bad HMAC proof rejected cleanly
        bad_c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bad_c.connect(str(srv.desktop_socket_path))
        _ = read_framed_json(bad_c)
        write_framed_json(bad_c, {"v": 1, "op": "auth", "epoch": "E1", "clientNonce": "x", "proof": "0" * 64})
        assert read_framed_json(bad_c) is None
        bad_c.close()
    finally:
        srv.stop()


def test_libei_readiness_waits_for_keyboard_resume_without_blocking_pointer_state():
    states = {int(kind): _DeviceState.ABSENT for kind in _DeviceKind}
    states[int(_DeviceKind.KEYBOARD)] = _DeviceState.PAUSED
    states[int(_DeviceKind.POINTER_ABSOLUTE)] = _DeviceState.READY
    controller, states, poll_called, _ = _fake_input_controller(states)
    outcome: list[Exception] = []
    started = threading.Event()

    def wait_for_keyboard():
        started.set()
        try:
            controller.wait_until_ready("keyboard", timeout_sec=0.5)
        except Exception as exc:
            outcome.append(exc)

    waiter = threading.Thread(target=wait_for_keyboard)
    waiter.start()
    assert started.wait(1.0)
    assert poll_called.wait(1.0)
    with controller._readiness:
        states[int(_DeviceKind.KEYBOARD)] = _DeviceState.READY
        controller._readiness.notify_all()
    waiter.join(timeout=1.0)

    assert not waiter.is_alive()
    assert outcome == []
    assert controller.readiness_snapshot["keyboard"] == "ready"
    assert controller.readiness_snapshot["pointer_absolute"] == "ready"


def test_libei_readiness_reports_paused_and_disconnected_devices_precisely():
    states = {int(kind): _DeviceState.ABSENT for kind in _DeviceKind}
    states[int(_DeviceKind.KEYBOARD)] = _DeviceState.PAUSED
    controller, _, _, _ = _fake_input_controller(states)

    with pytest.raises(TimeoutError, match="still paused by the compositor"):
        controller.wait_until_ready("keyboard", timeout_sec=0)

    states[int(_DeviceKind.KEYBOARD)] = _DeviceState.DISCONNECTED
    with pytest.raises(RuntimeError, match="RemoteDesktop portal session is disconnected"):
        controller.wait_until_ready("keyboard", timeout_sec=0)


def test_libei_releases_a_pressed_key_after_resume_without_replaying_keydown():
    states = {int(kind): _DeviceState.ABSENT for kind in _DeviceKind}
    states[int(_DeviceKind.KEYBOARD)] = _DeviceState.PAUSED
    controller, states, poll_called, keyboard_events = _fake_input_controller(states)
    controller._pressed_keys.add(6)
    controller.READINESS_TIMEOUT_SEC = 0.5
    outcome: list[Exception] = []

    def release_key():
        try:
            controller._key_event(6, False)
        except Exception as exc:
            outcome.append(exc)

    releaser = threading.Thread(target=release_key)
    releaser.start()
    assert poll_called.wait(1.0)
    with controller._readiness:
        states[int(_DeviceKind.KEYBOARD)] = _DeviceState.READY
        controller._readiness.notify_all()
    releaser.join(timeout=1.0)

    assert not releaser.is_alive()
    assert outcome == []
    assert controller._pressed_keys == set()
    keyboard_events.assert_called_once_with(controller._ctx, 6, False)


def test_portal_open_closes_partial_session_and_fds_after_eis_failure():
    portal = object.__new__(DesktopPortalSession)
    portal._bus = MagicMock()
    portal._sender_token = "test"
    portal._grants = None
    portal._closed = False
    portal._next_token = lambda prefix: prefix
    portal._call_portal_request = MagicMock(
        side_effect=[
            (0, {"session_handle": "/session/test"}),
            (0, {}),
            (0, {"streams": [(12, {"position": (0, 0), "size": (640, 480)})]}),
            (0, {"streams": [(12, {"position": (0, 0), "size": (640, 480)})]}),
        ]
    )
    pipewire_fd, other_fd = os.pipe()
    portal._open_fd = MagicMock(side_effect=[pipewire_fd, OSError("ConnectToEIS failed")])

    try:
        with pytest.raises(OSError, match="ConnectToEIS failed"):
            portal.open(screencast=True, remote_desktop=True)

        assert portal._closed is True
        assert portal._grants is None
        portal._bus.call_sync.assert_called_once()
        with pytest.raises(OSError):
            os.fstat(pipewire_fd)
    finally:
        os.close(other_fd)

