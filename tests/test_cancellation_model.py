"""Consolidation Phase 2 tests: single cancellation model (SPEECH vs TASK), disconnect/lock pause, and property fuzzing."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from ubuntu_sky.ai_providers import BaseAIProvider, ProviderCapabilities
from ubuntu_sky.audio_dsp import VadFrameResult
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import DesktopSnapshot
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter
from ubuntu_sky.local_voice_pipeline import LocalVoicePipelineManager
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.runtime_state import ControlMode, RuntimeState, SpeechState
from ubuntu_sky.security import GenerationCoordinator
from ubuntu_sky.task_manager import PersistentTaskManager


def _fake_bridge(locked: bool = False) -> DesktopBridgeServer:
    snap = DesktopSnapshot.from_wire(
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
    bridge = MagicMock(spec=DesktopBridgeServer)
    bridge.desktop_connected = True
    bridge.browser_connected = False
    bridge.refresh_snapshot.return_value = snap
    bridge.state = MagicMock()
    bridge.state.get.return_value = snap
    return bridge


def _fake_ctrl() -> MagicMock:
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 1920, 1080)
    ctrl.cursor_position = (300.0, 300.0)
    return ctrl


class _DummyProvider(BaseAIProvider):
    name = "dummy"

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(vision=False, tools=False, streaming=False)


def test_property_interleavings_single_cancellation_model(tmp_path: Path):
    """Runs 250 randomized interleavings of VAD, barge-in, transcripts, tool calls, disconnect, lock, pause/stop/resume."""
    mem = MemoryStore(tmp_path / "prop.db")
    tm = PersistentTaskManager(mem)
    cm = ContextManager(mem, tm)
    task = tm.create_task("Write note", "Draft steps", plan=["Step 1", "Step 2", "Step 3"], status="executing")
    tm.record_action_checkpoint("Step 1 verified", task_id=task.task_id, advance_step=True)

    coord = GenerationCoordinator()
    rt = RuntimeState(
        "x11",
        coordinator=coord,
        desktop_control_consent=True,
        window_service_ready=True,
        workspace_service_ready=True,
        gemini_connected=True,
    )
    ctrl = _fake_ctrl()
    bridge = _fake_bridge(locked=False)
    router = IntentRouter(bridge, coord, task_manager=tm, runtime_state=rt)
    ex = DesktopActionExecutor(ctrl, None, task_manager=tm, coordinator=coord, bridge=bridge, router=router, runtime_state=rt)

    speaker = MagicMock()
    speaker.playback_state.return_value = (True, 0.09)
    transcripts: list[tuple[str, str]] = []
    live = GeminiLiveSessionManager(
        SkyConfig(),
        ex,
        None,
        MagicMock(),
        speaker,
        coordinator=coord,
        context_manager=cm,
        task_manager=tm,
        runtime_state=rt,
        on_transcript=lambda r, t: transcripts.append((r, t)),
        backend_name="x11",
    )
    live._connected = True

    rng = random.Random(20261219)
    events = [
        "vad_start",
        "vad_barge",
        "vad_end",
        "chat_question",
        "action_text",
        "tool_click",
        "disconnect",
        "reconnect",
        "screen_lock",
        "screen_unlock",
        "user_pause",
        "user_stop",
        "user_resume",
    ]

    try:
        for step in range(250):
            ev = rng.choice(events)
            pre_mode = rt.snapshot().mode
            pre_clicks = ctrl.click.call_count

            if ev == "vad_start":
                live.handle_vad_event(VadFrameResult(b"", 0.05, True, True, False, False, False, 0.004, 0.05))
                assert rt.snapshot().mode == pre_mode
                assert rt.snapshot().speech_state == SpeechState.USER_SPEAKING

            elif ev == "vad_barge":
                live.handle_vad_event(VadFrameResult(b"", 0.12, True, False, False, True, True, 0.004, 0.12))
                # Barge-in flushes audio ONLY; TASK mode NEVER changes
                assert rt.snapshot().mode == pre_mode
                assert rt.snapshot().speech_state == SpeechState.LISTENING
                assert speaker.flush.called

            elif ev == "vad_end":
                live.handle_vad_event(VadFrameResult(b"", 0.001, False, False, True, False, False, 0.004, 0.001))
                assert rt.snapshot().mode == pre_mode
                assert rt.snapshot().speech_state == SpeechState.THINKING

            elif ev == "chat_question":
                live.send_text("What time is it?")
                assert rt.snapshot().mode == pre_mode

            elif ev == "action_text":
                before_n = len(transcripts)
                live.send_text("Press tab now")
                # Must NEVER auto-rearm from STOPPED on action text
                if pre_mode == ControlMode.STOPPED:
                    assert rt.snapshot().mode == ControlMode.STOPPED
                    assert any("say resume to continue" in t.lower() for _, t in transcripts[before_n:])

            elif ev == "tool_click":
                res = ex.execute("click_at", {"x": 450, "y": 450})
                if pre_mode != ControlMode.RUNNING or rt.snapshot().session_locked:
                    assert ctrl.click.call_count == pre_clicks
                    assert res["status"] in ("interrupted", "denied", "error")

            elif ev == "disconnect":
                ex.mutation_queue.cancel_and_drain("disconnected")
                rt.pause("disconnected", cancel_pending=True)
                tm.pause_active_task("disconnected")
                if pre_mode == ControlMode.STOPPED:
                    assert rt.snapshot().mode == ControlMode.STOPPED
                else:
                    assert rt.snapshot().mode == ControlMode.PAUSED

            elif ev == "reconnect":
                # Reconnect restores context cleanly and leaves PAUSED/STOPPED untouched
                live._connected = True
                rt.set_ready(gemini_connected=True)
                sent = []

                class FakeSess:
                    async def send_client_content(self, **kw):
                        sent.append(kw)

                asyncio.run(live._restore_context_on_connect(FakeSess()))
                assert rt.snapshot().mode == pre_mode

            elif ev == "screen_lock":
                rt.set_ready(session_locked=True)
                ex.pause("screen_locked")
                if pre_mode == ControlMode.STOPPED:
                    assert rt.snapshot().mode == ControlMode.STOPPED
                else:
                    assert rt.snapshot().mode == ControlMode.PAUSED

            elif ev == "screen_unlock":
                rt.set_ready(session_locked=False)
                # Unlock never auto-resumes PAUSED or STOPPED
                assert rt.snapshot().mode == pre_mode

            elif ev == "user_pause":
                live.send_text("pause")
                if pre_mode != ControlMode.STOPPED:
                    assert rt.snapshot().mode == ControlMode.PAUSED
                assert tm.get_task(task.task_id).completed_steps == ["Step 1"]

            elif ev == "user_stop":
                live.send_text("stop")
                assert rt.snapshot().mode == ControlMode.STOPPED
                assert ctrl.release_all.called

            elif ev == "user_resume":
                live.send_text("resume")
                assert rt.snapshot().mode == ControlMode.RUNNING

            # Invariant across EVERY step: completed_steps is never lost by pause/stop/disconnect/barge-in
            assert tm.get_task(task.task_id).completed_steps == ["Step 1"]
    finally:
        live._unsub_runtime_state()
        ex.mutation_queue.close()
        mem.close()


def test_local_voice_pipeline_barge_in_flushes_audio_only_and_send_text_never_clears_stop(tmp_path: Path):
    mem = MemoryStore(tmp_path / "lvp.db")
    tm = PersistentTaskManager(mem)
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True)
    ex = MagicMock(spec=DesktopActionExecutor)
    ex.coordinator = coord
    ex.task_manager = tm
    ex.runtime_state = rt
    ex.router = None

    speaker = MagicMock()
    speaker.playback_state.return_value = (True, 0.1)
    transcripts: list[tuple[str, str]] = []
    pipe = LocalVoicePipelineManager(
        SkyConfig(),
        _DummyProvider(),
        ex,
        None,
        MagicMock(),
        speaker,
        coordinator=coord,
        task_manager=tm,
        runtime_state=rt,
        on_transcript=lambda r, t: transcripts.append((r, t)),
    )
    pipe._tts = MagicMock()

    try:
        # 1) Barge-in flushes TTS audio only — never calls executor.interrupt or stops TASK
        pipe.handle_vad_event(VadFrameResult(b"", 0.15, True, True, False, True, True, 0.004, 0.15))
        pipe._tts.stop.assert_called_once()
        ex.interrupt.assert_not_called()
        assert rt.snapshot().mode == ControlMode.RUNNING
        assert rt.snapshot().speech_state == SpeechState.LISTENING

        # 2) Explicit emergency_stop locks STOPPED; non-resume text MUST NOT clear STOP
        pipe.emergency_stop()
        assert rt.snapshot().mode == ControlMode.STOPPED
        pipe.send_text("open chrome")
        ex.clear_interrupt.assert_not_called()
        assert coord.stopped is True
        assert any("say resume to continue" in t.lower() for _, t in transcripts)

        # 3) Explicit "resume" DOES clear STOP
        pipe.send_text("resume")
        ex.clear_interrupt.assert_called_once()
        assert rt.snapshot().mode == ControlMode.RUNNING
    finally:
        mem.close()


def test_network_disconnect_pauses_task_not_stop_and_no_tool_replay(tmp_path: Path):
    mem = MemoryStore(tmp_path / "disc.db")
    tm = PersistentTaskManager(mem)
    cm = ContextManager(mem, tm)
    t = tm.create_task("Switch window", "Switch to notes", plan=["Focus notes"], status="executing")

    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True)
    ctrl = _fake_ctrl()
    ex = DesktopActionExecutor(ctrl, None, task_manager=tm, coordinator=coord, runtime_state=rt)
    mgr = GeminiLiveSessionManager(
        SkyConfig(),
        ex,
        None,
        MagicMock(),
        MagicMock(),
        coordinator=coord,
        context_manager=cm,
        task_manager=tm,
        runtime_state=rt,
        backend_name="x11",
    )
    try:
        # Simulate disconnecting session mid-task (matches _session_supervisor exception handler)
        mgr._admitted_calls[(1, "old_call")] = coord.make_token()
        mgr.mutation_queue.cancel_and_drain("disconnected")
        rt.pause("disconnected", cancel_pending=True)
        tm.pause_active_task("disconnected")

        assert rt.snapshot().mode == ControlMode.PAUSED
        assert coord.stopped is False
        assert tm.get_task(t.task_id).status == "paused"

        # Reconnect restores context & leaves task paused; clears old admitted calls (never replays)
        sent = []

        class FakeSess:
            async def send_client_content(self, **kw):
                sent.append(kw)

        mgr._admitted_calls.clear()
        asyncio.run(mgr._restore_context_on_connect(FakeSess()))
        assert len(sent) == 1
        assert rt.snapshot().mode == ControlMode.PAUSED
        assert tm.get_task(t.task_id).status == "paused"
        assert ctrl.click.call_count == 0
    finally:
        mgr._unsub_runtime_state()
        ex.mutation_queue.close()
        mem.close()


def test_revoke_and_grant_preserve_control_mode_and_cancel_in_flight(tmp_path: Path):
    coord = GenerationCoordinator()
    rt = RuntimeState("x11", coordinator=coord, desktop_control_consent=True, input_ready=True, mode=ControlMode.RUNNING)
    ctrl = _fake_ctrl()
    ex = DesktopActionExecutor(ctrl, None, coordinator=coord, runtime_state=rt)
    try:
        # (a) emergency stop -> revoke -> grant -> still STOPPED until explicit resume
        rt.stop("emergency_stop")
        rt.revoke("desktop_input")
        assert rt.snapshot().mode == ControlMode.STOPPED
        assert rt.snapshot().stop_reason == "emergency_stop"
        rt.grant("desktop_input")
        assert rt.snapshot().mode == ControlMode.STOPPED
        assert coord.stopped is True
        assert rt.can("desktop_input")[0] is False
        ok, snap = rt.resume(by_user=True)
        assert ok is True
        assert snap.mode == ControlMode.RUNNING
        assert rt.can("desktop_input")[0] is True

        # (b) revoke alone -> in-flight token interrupted, held input released, ControlMode unchanged, can() denies
        in_flight = coord.make_token(turn_id="t1")
        rt.revoke("desktop_input")
        assert rt.snapshot().mode == ControlMode.RUNNING
        assert rt.snapshot().stop_reason == ""
        assert in_flight.is_cancelled() is True
        assert ex.execute("click_at", {"x": 500, "y": 500}, token=in_flight)["status"] in ("denied", "interrupted")
        ctrl.release_all.assert_called()
        ok_can, reason = rt.can("desktop_input")
        assert ok_can is False
        assert "disabled" in reason.lower()
    finally:
        ex.mutation_queue.close()
