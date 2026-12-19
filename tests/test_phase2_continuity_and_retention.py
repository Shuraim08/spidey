"""Phase 2 tests: 3-min playback stability, cough/backchannel handling, task continuity, 4-layer context, and 15-day retention."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from ubuntu_sky.audio_dsp import FRAME_BYTES, FRAME_SAMPLES, SAMPLE_RATE, AudioIntelligenceProcessor
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager, TurnIntent
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.task_manager import PersistentTaskManager


def _pcm(arr: np.ndarray) -> bytes:
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


def _make_fan_frame(idx: int, amp: float = 0.015) -> bytes:
    t = (np.arange(FRAME_SAMPLES) + idx * FRAME_SAMPLES) / float(SAMPLE_RATE)
    sig = 0.65 * amp * np.sin(2 * math.pi * 110 * t) + 0.25 * amp * np.sin(2 * math.pi * 220 * t)
    return _pcm(sig)


def _make_cough_burst(frames: int = 8) -> list[bytes]:
    rng = np.random.default_rng(7)
    out = []
    for i in range(frames):
        # High-frequency breathy impulse burst
        env = math.exp(-i * 0.45)
        sig = 0.22 * env * rng.normal(0, 1, FRAME_SAMPLES)
        out.append(_pcm(sig))
    return out


def _make_speech_frames(ms: int, amp: float = 0.22, f0: float = 145.0) -> list[bytes]:
    n = ms // 20
    out = []
    for k in range(n):
        t = (np.arange(FRAME_SAMPLES) + k * FRAME_SAMPLES) / float(SAMPLE_RATE)
        env = 0.65 + 0.35 * np.sin(2 * math.pi * 4.5 * t)
        sig = (
            0.35 * np.sin(2 * math.pi * f0 * t)
            + 0.40 * np.sin(2 * math.pi * (f0 * 3.0) * t)
            + 0.30 * np.sin(2 * math.pi * (f0 * 5.0) * t)
            + 0.18 * np.sin(2 * math.pi * (f0 * 8.0) * t)
        )
        out.append(_pcm(amp * env * sig))
    return out


def test_three_minute_continuous_playback_with_noise_and_coughs_zero_false_barge():
    diag_events = []
    proc = AudioIntelligenceProcessor(
        interruption_sensitivity=0.45,
        on_diag=lambda c, d: diag_events.append((c, d)),
    )
    # 3 minutes = 180 seconds = 9000 frames @ 20 ms
    false_confirmations = 0
    cough = _make_cough_burst(8)

    for i in range(9000):
        if 1000 <= i < 1008:
            frame = cough[i - 1000]
        elif 4500 <= i < 4508:
            frame = cough[i - 4500]
        else:
            frame = _make_fan_frame(i, amp=0.016)
        res = proc.process_frame(frame, ai_speaking=True, playback_rms=0.14)
        if res.barge_in_confirmed:
            false_confirmations += 1

    assert false_confirmations == 0


def test_turn_manager_backchannels_incomplete_self_correction_and_multilingual():
    mgr = ConversationTurnManager(base_eot_ms=900, adaptive_eot=True)

    # Short acknowledgements in English, Hindi, Urdu must NOT interrupt
    for ack in ("Hmm", "Okay", "Yes", "Right", "Haan", "Theek hai", "Achha"):
        a = mgr.analyze_utterance(ack, ai_speaking=True, has_active_task=True)
        assert a.intent == TurnIntent.ACKNOWLEDGEMENT
        assert a.is_backchannel is True
        assert a.should_interrupt_playback is False

    # Incomplete / thinking pause extends EOT to 1500-2500 ms
    inc = mgr.analyze_utterance("Open the terminal and...", ai_speaking=False)
    assert inc.intent == TurnIntent.INCOMPLETE
    assert 1500 <= inc.recommended_eot_ms <= 2500

    # Short complete command gets 500-800 ms
    cmd = mgr.analyze_utterance("Open Firefox", ai_speaking=False)
    assert cmd.intent == TurnIntent.SHORT_COMMAND
    assert 500 <= cmd.recommended_eot_ms <= 800

    # Self-correction & task continuity intents (EN / HI / UR)
    corr = mgr.analyze_utterance("Actually, I meant VS Code", ai_speaking=False)
    assert corr.intent == TurnIntent.CORRECTION

    assert mgr.analyze_utterance("Wait a minute", has_active_task=True).intent == TurnIntent.PAUSE_TASK
    assert mgr.analyze_utterance("Where were we?", has_active_task=True).intent == TurnIntent.QUERY_TASK
    assert mgr.analyze_utterance("Resume the previous task", has_active_task=True).intent == TurnIntent.RESUME_TASK
    assert mgr.analyze_utterance("Chalu rakho", has_active_task=True).intent == TurnIntent.RESUME_TASK
    assert mgr.analyze_utterance("Forget that task", has_active_task=True).intent == TurnIntent.FORGET_TASK


def test_tentative_ducking_and_partial_response_continuity_on_barge_in(tmp_path: Path):
    mem = MemoryStore(tmp_path / "barge.db")
    tm = PersistentTaskManager(mem)
    cm = ContextManager(mem, tm)
    conv = ConversationTurnManager()

    cfg = SkyConfig()
    speaker = MagicMock()
    speaker.playback_state.return_value = (True, 0.08)
    ctrl = MagicMock()
    ctrl.logical_bounds = (0, 0, 2304, 1440)
    executor = DesktopActionExecutor(ctrl, None, task_manager=tm)

    proc = AudioIntelligenceProcessor()
    mic = MagicMock()
    mic._processor = proc

    # Create an active task before barge-in
    task = tm.create_task(
        "Open Chrome and search Python docs",
        "Search Python docs in Chrome",
        plan=["Launch Chrome", "Focus address bar", "Search Python docs"],
        status="executing",
    )
    before = tm.record_action_checkpoint("Launched Chrome", advance_step=True)
    assert before is not None and before.current_step_index == 1
    assert before.status == "executing" and not before.needs_reverify
    in_flight = executor.coordinator.make_token(task_id=task.task_id, step_index=1)

    mgr = GeminiLiveSessionManager(
        cfg,
        executor,
        None,
        mic,
        speaker,
        conversation_manager=conv,
        context_manager=cm,
        task_manager=tm,
    )
    mgr._connected = True

    cm.record_assistant_chunk("Sure, I have launched Chrome and next I will focus the address bar")

    # Warm up ambient frame
    for i in range(10):
        mgr.handle_vad_event(proc.process_frame(_make_fan_frame(i, 0.005), ai_speaking=True, playback_rms=0.06))

    # Speech onset interrupts playback. Only a task-control instruction pauses work.
    confirmed = False
    for f in _make_speech_frames(700, amp=0.25):
        res = proc.process_frame(f, ai_speaking=True, playback_rms=0.06)
        mgr.handle_vad_event(res)
        if res.barge_in_confirmed:
            confirmed = True
            break

    assert confirmed
    speaker.set_ducked.assert_any_call(True)
    speaker.flush.assert_called_once()
    assert "launched Chrome" in cm.peek_interrupted_partial()
    assert not in_flight.is_cancelled()
    assert not executor.cancel_event.is_set()
    active = tm.get_active_task()
    assert active is not None
    assert active.task_id == task.task_id
    assert active.status == "executing"
    assert active.needs_reverify is False
    assert active.current_step_index == before.current_step_index
    assert active.completed_steps == before.completed_steps
    assert active.pending_steps == before.pending_steps
    assert active.last_successful_action == before.last_successful_action

    reconn = cm.build_reconnection_context()
    assert "Search Python docs in Chrome" in reconn
    assert "launched Chrome" in reconn
    executor.mutation_queue.close()
    mem.close()


def _check_explicit_voice_control(tmp_path: Path, command: str, *, emergency: bool):
    """Feed a transcript to the live receiver while one action runs and another waits."""
    mem = MemoryStore(tmp_path / "voice-control.db")
    tm = PersistentTaskManager(mem)
    ctrl = MagicMock()
    executor = DesktopActionExecutor(ctrl, None, task_manager=tm)
    speaker = MagicMock()
    speaker.playback_state.return_value = (True, 0.08)
    mgr = GeminiLiveSessionManager(
        SkyConfig(), executor, None, MagicMock(), speaker, task_manager=tm,
    )
    mgr._connected = True
    started = threading.Event()

    def running_step(token):
        started.set()
        return {"status": "interrupted" if token.wait(5) else "timed_out"}

    async def receive():
        yield SimpleNamespace(server_content=SimpleNamespace(
            input_transcription=SimpleNamespace(text=command),
        ))
        # End the simulated stream without calling stop(), which would mask a failure.
        mgr._stop_requested.set()

    try:
        task = tm.create_task("Search the web", "Search the web",
                              plan=["Open browser", "Search"], status="executing")
        tm.record_action_checkpoint("Opened browser", advance_step=True)
        token = executor.coordinator.make_token(task_id=task.task_id, step_index=1)
        running = executor.mutation_queue.submit(call_id="running", token=token, fn=running_step)
        assert started.wait(2)
        waiting = executor.execute_async("press_key", {"key": "enter"}, call_id="waiting")

        asyncio.run(mgr._receive_loop(SimpleNamespace(receive=receive)))

        assert token.is_cancelled()
        assert running.result(timeout=2)["status"] == "interrupted"
        assert waiting.result(timeout=2)["status"] == "interrupted"
        ctrl.press_key.assert_not_called()
        active = tm.get_active_task()
        assert active is not None and active.task_id == task.task_id
        assert active.status == "paused"
        assert active.needs_reverify is True
        assert active.current_step_index == 1
        assert active.completed_steps == ["Open browser"]
        assert active.pending_steps == ["Search"]
        assert executor.coordinator.stopped is emergency
        assert executor.cancel_event.is_set() is emergency
        if emergency:
            ctrl.release_all.assert_called_once()
            speaker.flush.assert_called_once()
            assert executor.coordinator.make_token().is_cancelled()
        else:
            assert active.app_context["pause_reason"] == "paused_by_voice"
    finally:
        executor.mutation_queue.close()
        mem.close()


def test_spoken_pause_preserves_checkpoint_and_requires_reverification(tmp_path: Path):
    _check_explicit_voice_control(tmp_path, "Pause", emergency=False)


def test_spoken_stop_blocks_further_input_and_preserves_checkpoint(tmp_path: Path):
    _check_explicit_voice_control(tmp_path, "Stop", emergency=True)


def test_task_persistence_across_restart_and_confirmation_guard(tmp_path: Path):
    db_file = tmp_path / "tasks.db"
    mem1 = MemoryStore(db_file)
    tm1 = PersistentTaskManager(mem1)
    task = tm1.create_task(
        "Organize files and delete old archive",
        "Organize downloads and confirm archive deletion",
        plan=["Open Files", "Move PDFs", "Delete old archive"],
        status="executing",
    )
    tm1.record_action_checkpoint("Opened Files", advance_step=True)
    tm1.set_status(task.task_id, "awaiting_confirmation")
    mem1.close()

    # Simulate full SPIDEY restart
    mem2 = MemoryStore(db_file)
    tm2 = PersistentTaskManager(mem2)
    recovered = tm2.mark_startup_recovery()
    assert recovered is not None
    assert recovered.completed_steps == ["Open Files"]
    assert recovered.pending_steps == ["Move PDFs", "Delete old archive"]
    assert recovered.needs_reverify is True

    # Must NOT auto-resume consequential action without fresh confirmation
    res_confirm = tm2.resume_active_task(screen_verified=True, fresh_confirmation=False)
    assert res_confirm["status"] == "awaiting_confirmation"

    # Once confirmed and screen verified, resumes cleanly from checkpoint without repeating Open Files
    res_ok = tm2.resume_active_task(screen_verified=True, fresh_confirmation=True)
    assert res_ok["status"] == "resumed"
    assert res_ok["current_step"] == "Move PDFs"
    mem2.close()


def test_fifteen_day_rolling_retention_boundary_fts5_and_storage_stats(tmp_path: Path):
    db_file = tmp_path / "retention.db"
    mem = MemoryStore(db_file)
    tm = PersistentTaskManager(mem)

    now = 1_800_000_000.0
    day = 86400.0

    # Explicit permanent preference (must survive cleanup)
    mem.upsert_fact("pref_theme", "Preference: Always use dark Royal Liquid Glass", category="preference", is_explicit=True, updated_at=now - 30 * day)

    # Unfinished active task (must survive cleanup even if older than 15 days)
    active_task = tm.create_task("Long running project", "Finish setup", plan=["Step 1"], status="paused")

    # Seed conversations aged 16 days (expired), 15 days minus 120s (retained), and 14 days (retained)
    s16 = mem.create_session("Expired 16d session", created_at=now - 16 * day)
    mem.append_message(s16, "user", "Remember that expired_secret_token_xyz is temporary", created_at=now - 16 * day)
    mem.append_message(s16, "spidey", "Noted expired_secret_token_xyz.", created_at=now - 16 * day)
    mem.update_session_summary(s16, "Summary mentioning expired_secret_token_xyz")
    mem.log_task(s16, "click", "Old expired click", "executed", created_at=now - 16 * day)

    s15 = mem.create_session("Boundary 15d minus 2m", created_at=now - (15 * day - 120))
    mem.append_message(s15, "user", "Retained boundary message alpha_keep", created_at=now - (15 * day - 120))

    s14 = mem.create_session("Recent 14d session", created_at=now - 14 * day)
    mem.append_message(s14, "user", "Recent message beta_keep", created_at=now - 14 * day)

    res = mem.run_retention_cleanup(retention_days=15, vacuum=True, now_ts=now)
    assert res["removed_sessions"] == 1
    assert res["removed_messages"] >= 2
    assert res["removed_facts"] >= 1

    # Expired content MUST NOT appear in search, retrieval, or exports
    assert mem.get_session(s16) is None
    assert mem.search_sessions("expired_secret_token_xyz") == []
    assert "expired_secret_token_xyz" not in mem.retrieve_relevant_context("expired_secret_token_xyz")
    exported = mem.export_history("markdown")
    assert "expired_secret_token_xyz" not in exported

    # 14d and <15d sessions + explicit preference + unfinished task MUST remain
    assert mem.get_session(s15) is not None
    assert mem.get_session(s14) is not None
    assert "alpha_keep" in exported
    assert "beta_keep" in exported
    assert any(f.key == "pref_theme" for f in mem.list_facts(explicit_only=True))
    assert tm.get_task(active_task.task_id) is not None

    # Verify measured storage reporting accuracy
    stats = mem.get_storage_stats(retention_days=15, last_cleanup_ts=now, next_cleanup_ts=now + 21600)
    assert stats.session_count == 2
    assert stats.message_count == 2
    wal_p = Path(str(db_file) + "-wal")
    shm_p = Path(str(db_file) + "-shm")
    expected_db = db_file.stat().st_size + (wal_p.stat().st_size if wal_p.exists() else 0) + (shm_p.stat().st_size if shm_p.exists() else 0)
    assert stats.db_bytes == expected_db
    assert stats.oldest_session_ts is not None
    mem.close()


def test_emergency_stop_immediate_independent_of_vad():
    cfg = SkyConfig()
    executor = MagicMock()
    mic = MagicMock()
    speaker = MagicMock()
    mgr = GeminiLiveSessionManager(cfg, executor, None, mic, speaker)
    mgr.emergency_stop()
    executor.interrupt.assert_called_once()
    speaker.flush.assert_called_once()
    assert mgr._suppress_model_audio_until > time.monotonic()
    mgr.resume_after_stop()
    assert mgr._suppress_model_audio_until == 0.0
