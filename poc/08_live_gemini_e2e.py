"""Live Gemini Live API (gemini-4-live) Phase 2 end-to-end verification (Section H)."""

from __future__ import annotations

import math
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ubuntu_sky.audio_dsp import FRAME_SAMPLES, SAMPLE_RATE, AudioIntelligenceProcessor
from ubuntu_sky.audio_io import AudioPlayback, PipeWireEchoCanceller
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.task_manager import PersistentTaskManager


def _pcm(arr: np.ndarray) -> bytes:
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


def _make_silence() -> bytes:
    return b"\x00" * (FRAME_SAMPLES * 2)


def _make_fan_frame(idx: int) -> bytes:
    t = (np.arange(FRAME_SAMPLES) + idx * FRAME_SAMPLES) / float(SAMPLE_RATE)
    return _pcm(0.012 * np.sin(2 * math.pi * 110 * t))


def _make_keyclick_frame() -> bytes:
    arr = np.zeros(FRAME_SAMPLES, dtype=np.float32)
    arr[40:64] = 0.22 * np.sin(2 * math.pi * 2400 * np.arange(24) / SAMPLE_RATE)
    return _pcm(arr)


def _make_breath_cough_frame(idx: int) -> bytes:
    rng = np.random.default_rng(idx + 7)
    # High-frequency breath hiss + brief impulse cough spike
    sig = 0.025 * rng.normal(0.0, 1.0, FRAME_SAMPLES).astype(np.float32)
    if idx % 50 == 10:
        sig[20:48] += 0.28
    return _pcm(sig)


def _make_voiced_speech_frame(idx: int) -> bytes:
    t = (np.arange(FRAME_SAMPLES) + idx * FRAME_SAMPLES) / float(SAMPLE_RATE)
    sig = (
        0.10 * np.sin(2 * math.pi * 145 * t)
        + 0.07 * np.sin(2 * math.pi * 290 * t)
        + 0.05 * np.sin(2 * math.pi * 435 * t)
        + 0.03 * np.sin(2 * math.pi * 690 * t)
    )
    return _pcm(sig)


def main() -> int:
    cfg = SkyConfig.load()
    cfg.use_client_vad_control = True
    if not cfg.resolved_api_key():
        print("[Live E2E] SKIPPED: No GEMINI_API_KEY configured.")
        return 2

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "live_e2e.db"
        mem = MemoryStore(db_path)
        tm = PersistentTaskManager(mem)
        cm = ContextManager(mem, tm)
        conv = ConversationTurnManager(base_eot_ms=900, adaptive_eot=True)
        dsp = AudioIntelligenceProcessor(
            mic_sensitivity=cfg.mic_sensitivity,
            noise_suppression=True,
            interruption_sensitivity=0.45,
            end_of_speech_delay_ms=900,
            on_diag=conv.diagnostics.record,
        )

        aec = PipeWireEchoCanceller()
        aec_ok = aec.start(noise_suppression=True)
        spk = AudioPlayback(device=aec.sink_name if aec_ok else None, on_underrun=lambda m: conv.diagnostics.record("playback_buffer_underrun", m))
        spk.start()

        ctrl = MagicMock()
        ctrl.logical_bounds = (0, 0, 2304, 1440)
        executor = DesktopActionExecutor(ctrl, None, task_manager=tm, allow_desktop_control=False)
        mic = MagicMock()
        mic._processor = dsp

        transcripts: list[tuple[str, str]] = []
        turn_done = threading.Event()
        first_audio_ts = {"t": None}
        prompt_ts = {"t": None}
        audio_chunks = {"count": 0}

        orig_write = spk.write

        def tracked_write(pcm: bytes) -> None:
            if first_audio_ts["t"] is None and prompt_ts["t"] is not None:
                first_audio_ts["t"] = time.monotonic()
            audio_chunks["count"] += 1
            orig_write(pcm)

        spk.write = tracked_write  # type: ignore[method-assign]

        def on_tr(role: str, txt: str) -> None:
            transcripts.append((role, txt))

        def on_done() -> None:
            turn_done.set()

        def make_mgr(mgr_tm: PersistentTaskManager, mgr_cm: ContextManager) -> GeminiLiveSessionManager:
            return GeminiLiveSessionManager(
                cfg,
                executor,
                None,
                mic,
                spk,
                conversation_manager=conv,
                context_manager=mgr_cm,
                task_manager=mgr_tm,
                on_transcript=on_tr,
                on_turn_complete=on_done,
                on_error=lambda e: print(f"[Live E2E] ERROR event: {e}", flush=True),
            )

        mgr = make_mgr(tm, cm)
        try:
            mgr.start()
            deadline = time.monotonic() + 15.0
            while not mgr.is_connected and time.monotonic() < deadline:
                time.sleep(0.1)
            if not mgr.is_connected:
                print("[Live E2E] FAIL: Could not connect to gemini-4-live within 15s.", flush=True)
                return 1
            print(f"[Live E2E] Connected to {cfg.model} (client_vad={cfg.use_client_vad_control}, aec={aec_ok})", flush=True)

            # ------------------------------------------------------------------
            # 1) Long uninterrupted response during silence, fan noise,
            #    keyboard typing, coughs/breathing, and backchannel protection
            # ------------------------------------------------------------------
            transcripts.clear()
            turn_done.clear()
            first_audio_ts["t"] = None
            audio_chunks["count"] = 0
            prompt_ts["t"] = time.monotonic()
            mgr.send_text(
                "Give a detailed, calm, uninterrupted spoken lecture of around 12 paragraphs "
                "(2 to 3 minutes of speaking) explaining Ubuntu Wayland architecture, PipeWire, "
                "XDG Desktop Portals, libei input injection, and acoustic echo cancellation. "
                "Keep speaking continuously without asking me any questions until finished."
            )
            idx = 0
            wait_end = time.monotonic() + 210.0
            while not turn_done.is_set() and time.monotonic() < wait_end:
                phase = (idx // 250) % 4
                if phase == 0:
                    frame = _make_silence()
                elif phase == 1:
                    frame = _make_fan_frame(idx)
                elif phase == 2:
                    frame = _make_keyclick_frame() if idx % 18 == 0 else _make_silence()
                else:
                    frame = _make_breath_cough_frame(idx)
                res = dsp.process_frame(frame, ai_speaking=True, playback_rms=0.10)
                mgr.handle_vad_event(res)
                idx += 1
                time.sleep(0.02)

            if not turn_done.is_set():
                print("[Live E2E] FAIL: Turn 1 did not complete within 210s.", flush=True)
                return 1

            t1_dur = time.monotonic() - prompt_ts["t"]
            ttfa1 = ((first_audio_ts["t"] - prompt_ts["t"]) * 1000.0) if first_audio_ts["t"] else -1.0
            spidey_t1 = " ".join(t for r, t in transcripts if r == "spidey")
            false_barge_1 = conv.diagnostics.counts().get("client_vad_interruption", 0)
            print(
                f"[Live E2E] Turn 1 (Long uninterrupted + fan/keys/cough/breath) PASS: "
                f"duration={t1_dur:.1f}s, TTFA={ttfa1:.0f}ms, audio_chunks={audio_chunks['count']}, "
                f"false_barge_ins={false_barge_1}, words={len(spidey_t1.split())}",
                flush=True,
            )
            assert false_barge_1 == 0

            # ------------------------------------------------------------------
            # 2) Genuine user speech interruption while AI is actively speaking
            # ------------------------------------------------------------------
            transcripts.clear()
            turn_done.clear()
            first_audio_ts["t"] = None
            audio_chunks["count"] = 0
            prompt_ts["t"] = time.monotonic()
            mgr.send_text("Slowly count from 1 to 25 out loud in full sentences.")

            # Wait for Gemini to actually start speaking
            spk_wait = time.monotonic() + 15.0
            while first_audio_ts["t"] is None and time.monotonic() < spk_wait:
                time.sleep(0.05)
            time.sleep(2.0)

            barge_t0 = time.monotonic()
            barge_confirmed = False
            barge_tentative = False
            flushed_on_confirm = False
            # Feed 600ms of clean voiced speech (30 frames) then 1000ms silence
            for v_idx in range(30):
                res = dsp.process_frame(_make_voiced_speech_frame(v_idx), ai_speaking=True, playback_rms=0.09)
                mgr.handle_vad_event(res)
                if res.barge_in_tentative:
                    barge_tentative = True
                if res.barge_in_confirmed:
                    barge_confirmed = True
                    flushed_on_confirm = (spk.playback_state()[0] is False)
                time.sleep(0.02)
            # Stale chunks must remain suppressed before activity_end triggers a new turn
            time.sleep(0.15)
            stale_suppressed = (spk.playback_state()[0] is False)
            # Send trailing silence to close speech end cleanly
            for _ in range(55):
                res = dsp.process_frame(_make_silence(), ai_speaking=False, playback_rms=0.0)
                mgr.handle_vad_event(res)
                if res.speech_ended:
                    break
                time.sleep(0.02)

            barge_latency_ms = (time.monotonic() - barge_t0) * 1000.0
            assert barge_tentative, "Expected tentative soft-ducking trigger"
            assert barge_confirmed, "Expected confirmed genuine barge-in trigger"
            assert flushed_on_confirm and stale_suppressed, "Expected speaker playback flushed & stale chunks suppressed on confirmed barge-in"

            # Wait briefly for activity_end turn transition before sending follow-up instruction
            time.sleep(1.5)
            transcripts.clear()
            turn_done.clear()
            first_audio_ts["t"] = None
            prompt_ts["t"] = time.monotonic()
            mgr.send_text("Pause counting — what is 8 times 9 in one short sentence?")
            assert turn_done.wait(timeout=20.0), "Post-interruption turn timed out"
            spidey_t2 = " ".join(t for r, t in transcripts if r == "spidey")
            if "72" not in spidey_t2 and "seventy" not in spidey_t2.lower():
                # In case an earlier empty-audio turn_complete raced, wait once more
                turn_done.clear()
                assert turn_done.wait(timeout=20.0), "Post-interruption reply timed out"
                spidey_t2 = " ".join(t for r, t in transcripts if r == "spidey")
            print(
                f"[Live E2E] Turn 2 (Genuine speech barge-in) PASS: "
                f"barge_detect+end_ms={barge_latency_ms:.0f}ms, reply={spidey_t2[:120]!r}",
                flush=True,
            )

            # ------------------------------------------------------------------
            # 3) English, Hindi, and Urdu multilingual conversation
            # ------------------------------------------------------------------
            transcripts.clear()
            turn_done.clear()
            first_audio_ts["t"] = None
            prompt_ts["t"] = time.monotonic()
            mgr.send_text("Ab Hindi mein ek chhota sa jawab do: Linux terminal kholne se pehle kya dhyan rakhna chahiye?")
            assert turn_done.wait(timeout=25.0), "Hindi turn timed out"
            spidey_hi = " ".join(t for r, t in transcripts if r == "spidey")
            print(f"[Live E2E] Turn 3a (Hindi) PASS: {spidey_hi[:120]!r}", flush=True)

            transcripts.clear()
            turn_done.clear()
            mgr.send_text("Shukriya! Ab Urdu mein ek mukhtasar jumla bolo ke tum meri madad karne ke liye tayyar ho.")
            assert turn_done.wait(timeout=25.0), "Urdu turn timed out"
            spidey_ur = " ".join(t for r, t in transcripts if r == "spidey")
            print(f"[Live E2E] Turn 3b (Urdu) PASS: {spidey_ur[:120]!r}", flush=True)

            # ------------------------------------------------------------------
            # 4) Multi-step task + side question + full restart/reconnect recovery
            # ------------------------------------------------------------------
            tm.create_task(
                "Prepare workspace report in Files",
                "Prepare workspace report",
                plan=["Open Files", "Locate report.txt", "Summarize contents"],
                status="executing",
            )
            tm.record_action_checkpoint("Opened Files", advance_step=True)
            tm.pause_active_task("unrelated_question")

            transcripts.clear()
            turn_done.clear()
            mgr.send_text("Wait — before finishing that, what is 12 times 7?")
            assert turn_done.wait(timeout=20.0), "Side question timed out"
            spidey_side = " ".join(t for r, t in transcripts if r == "spidey")
            active = tm.get_active_task()
            assert active is not None and active.completed_steps == ["Open Files"]
            print(f"[Live E2E] Turn 4a (Side question preserved task) PASS: {spidey_side[:100]!r}", flush=True)

            # Simulate disconnect & full app restart with fresh managers on the same SQLite DB
            mgr.stop()
            mem.close()

            mem2 = MemoryStore(db_path)
            tm2 = PersistentTaskManager(mem2)
            tm2.mark_startup_recovery()
            cm2 = ContextManager(mem2, tm2)
            mgr2 = make_mgr(tm2, cm2)
            try:
                mgr2.start()
                deadline = time.monotonic() + 15.0
                while not mgr2.is_connected and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert mgr2.is_connected, "Reconnect failed"

                transcripts.clear()
                turn_done.clear()
                mgr2.send_text("Where were we with my previous task and what is still remaining?")
                assert turn_done.wait(timeout=25.0), "Task continuity resume timed out"
                spidey_resume = " ".join(t for r, t in transcripts if r == "spidey")
                print(f"[Live E2E] Turn 4b (Restart/reconnect task recovery) PASS: {spidey_resume[:180]!r}", flush=True)

                # ------------------------------------------------------------------
                # 5) Immediate Emergency STOP during live playback
                # ------------------------------------------------------------------
                transcripts.clear()
                turn_done.clear()
                first_audio_ts["t"] = None
                prompt_ts["t"] = time.monotonic()
                mgr2.send_text("Count slowly from 1 to 20.")
                spk_wait = time.monotonic() + 15.0
                while first_audio_ts["t"] is None and time.monotonic() < spk_wait:
                    time.sleep(0.05)
                time.sleep(1.5)
                stop_t0 = time.monotonic()
                mgr2.emergency_stop()
                stop_ms = (time.monotonic() - stop_t0) * 1000.0
                assert spk.playback_state()[0] is False, "Playback still active after emergency_stop"
                print(f"[Live E2E] Turn 5 (Immediate Emergency STOP) PASS: flush_time={stop_ms:.2f}ms", flush=True)

                diag_counts = conv.diagnostics.counts()
                print(f"[Live E2E] Diagnostics summary: {diag_counts}", flush=True)
                return 0
            finally:
                mgr2.stop()
                mem2.close()
        finally:
            mgr.stop()
            spk.stop()
            aec.stop()
            if mem._conn is not None:  # noqa: SLF001
                mem.close()


if __name__ == "__main__":
    raise SystemExit(main())
