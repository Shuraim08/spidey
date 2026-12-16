#!/usr/bin/env python3
"""Quota-conscious Phase 3 live Gemini (gemini-4-live) & local-only verification (L01, P04)."""

from __future__ import annotations

import math
import statistics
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
from ubuntu_sky.gemini_live import GeminiLiveSessionManager, probe_sdk_live_support
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.security import GenerationCoordinator
from ubuntu_sky.task_manager import PersistentTaskManager


def _pcm(arr: np.ndarray) -> bytes:
    return (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


def _silence() -> bytes:
    return b"\x00" * (FRAME_SAMPLES * 2)


def _fan_frame(idx: int) -> bytes:
    t = (np.arange(FRAME_SAMPLES) + idx * FRAME_SAMPLES) / float(SAMPLE_RATE)
    return _pcm(0.012 * np.sin(2 * math.pi * 110 * t))


def _voiced_frame(idx: int) -> bytes:
    t = (np.arange(FRAME_SAMPLES) + idx * FRAME_SAMPLES) / float(SAMPLE_RATE)
    return _pcm(
        0.10 * np.sin(2 * math.pi * 145 * t)
        + 0.07 * np.sin(2 * math.pi * 290 * t)
        + 0.05 * np.sin(2 * math.pi * 435 * t)
        + 0.03 * np.sin(2 * math.pi * 690 * t)
    )


def main() -> int:
    print("[L01] SDK probe:", probe_sdk_live_support(), flush=True)
    cfg = SkyConfig.load()
    if not cfg.resolved_api_key():
        print("[L01] BLOCKED: No GEMINI_API_KEY configured.", flush=True)
        return 2

    # 1) P04 local_only_mode zero-cloud gate
    with tempfile.TemporaryDirectory(prefix="spidey_l01_") as td:
        mem = MemoryStore(Path(td) / "mem.db")
        tm = PersistentTaskManager(mem)
        cm = ContextManager(mem, tm)
        conv = ConversationTurnManager(base_eot_ms=900, adaptive_eot=True)
        coord = GenerationCoordinator()
        ctrl = MagicMock()
        ctrl.logical_bounds = (0, 0, 1920, 1080)
        ex = DesktopActionExecutor(ctrl, None, task_manager=tm, allow_desktop_control=False)
        spk = AudioPlayback()
        mic = MagicMock()

        cfg_local = SkyConfig.load()
        cfg_local.local_only_mode = True
        local_err = []
        mgr_local = GeminiLiveSessionManager(
            cfg_local, ex, None, mic, spk,
            conversation_manager=conv, context_manager=cm, task_manager=tm,
            coordinator=coord, on_error=local_err.append,
        )
        mgr_local.start()
        time.sleep(0.5)
        assert not mgr_local.is_connected, "local_only_mode must NEVER connect to Gemini"
        mgr_local.stop()
        print("[P04] local_only_mode prevented cloud connection: PASS", flush=True)

        # 2) Live gemini-4-live verification (4 concise turns, quota-friendly)
        cfg.local_only_mode = False
        cfg.use_client_vad_control = True
        dsp = AudioIntelligenceProcessor(
            mic_sensitivity=cfg.mic_sensitivity,
            noise_suppression=True,
            interruption_sensitivity=0.45,
            end_of_speech_delay_ms=900,
            on_diag=conv.diagnostics.record,
        )
        mic._processor = dsp
        aec = PipeWireEchoCanceller()
        aec_ok = aec.start(noise_suppression=True)
        spk_live = AudioPlayback(device=aec.sink_name if aec_ok else None, on_underrun=lambda m: conv.diagnostics.record("playback_buffer_underrun", m))
        spk_live.start()

        turn_done = threading.Event()
        transcripts: list[tuple[str, str]] = []
        errors: list[str] = []
        t_box = {"prompt": None, "first_audio": None, "chunks": 0}
        orig_write = spk_live.write

        def tracked_write(pcm: bytes) -> None:
            if t_box["first_audio"] is None and t_box["prompt"] is not None:
                t_box["first_audio"] = time.monotonic()
            t_box["chunks"] += 1
            orig_write(pcm)

        spk_live.write = tracked_write  # type: ignore[method-assign]

        mgr = GeminiLiveSessionManager(
            cfg, ex, None, mic, spk_live,
            conversation_manager=conv, context_manager=cm, task_manager=tm,
            coordinator=coord,
            on_transcript=lambda r, txt: transcripts.append((r, txt)),
            on_turn_complete=turn_done.set,
            on_error=lambda e: errors.append(str(e)),
        )

        try:
            mgr.start()
            deadline = time.monotonic() + 15.0
            while not mgr.is_connected and time.monotonic() < deadline:
                time.sleep(0.1)
            if not mgr.is_connected:
                print(f"[L01] FAIL/BLOCKED: Did not connect within 15s; errors={errors}", flush=True)
                return 1
            print(f"[L01] Connected to {cfg.model} (aec={aec_ok}, client_vad={cfg.use_client_vad_control})", flush=True)

            # Turn A: Short uninterrupted EN turn with synthetic fan noise
            ttfas = []
            turn_done.clear(); transcripts.clear(); t_box["first_audio"] = None; t_box["chunks"] = 0
            t_box["prompt"] = time.monotonic()
            mgr.send_text("In two calm sentences, explain why Wayland isolates windows. Do not ask me a question.")
            idx = 0
            end = time.monotonic() + 25.0
            while not turn_done.is_set() and time.monotonic() < end:
                res = dsp.process_frame(_fan_frame(idx), ai_speaking=(t_box["first_audio"] is not None), playback_rms=0.08 if t_box["first_audio"] else 0.0)
                mgr.handle_vad_event(res)
                idx += 1
                time.sleep(0.02)
            assert turn_done.is_set(), f"Turn A timed out; errors={errors}"
            ttfa_a = (t_box["first_audio"] - t_box["prompt"]) * 1000.0 if t_box["first_audio"] else -1.0
            if ttfa_a > 0:
                ttfas.append(ttfa_a)
            text_a = " ".join(t for r, t in transcripts if r == "spidey")
            fb_a = conv.diagnostics.counts().get("client_vad_interruption", 0)
            print(f"[L01] Turn A (EN + fan noise): TTFA={ttfa_a:.0f}ms chunks={t_box['chunks']} false_barge={fb_a} reply={text_a[:120]!r}", flush=True)
            assert fb_a == 0

            # Turn B: Hindi/Urdu/EN code-switching concise reply
            turn_done.clear(); transcripts.clear(); t_box["first_audio"] = None; t_box["chunks"] = 0
            t_box["prompt"] = time.monotonic()
            mgr.send_text("Yaad rakhna, sirf ek chhota jawab do: barah aur aath kitne hote hain? Speak naturally in Hindi/Urdu mix.")
            assert turn_done.wait(timeout=20.0), f"Turn B timed out; errors={errors}"
            ttfa_b = (t_box["first_audio"] - t_box["prompt"]) * 1000.0 if t_box["first_audio"] else -1.0
            if ttfa_b > 0:
                ttfas.append(ttfa_b)
            text_b = " ".join(t for r, t in transcripts if r == "spidey")
            print(f"[L01] Turn B (HI/UR/EN code-switch): TTFA={ttfa_b:.0f}ms chunks={t_box['chunks']} reply={text_b[:120]!r}", flush=True)

            # Turn C: Genuine sustained speech barge-in during playback
            turn_done.clear(); transcripts.clear(); t_box["first_audio"] = None; t_box["chunks"] = 0
            t_box["prompt"] = time.monotonic()
            mgr.send_text("Slowly count from one to twenty out loud in full sentences.")
            w_end = time.monotonic() + 15.0
            while t_box["first_audio"] is None and time.monotonic() < w_end:
                time.sleep(0.05)
            time.sleep(0.8)
            confirmed = False
            flushed = False
            for vi in range(30):
                res = dsp.process_frame(_voiced_frame(vi), ai_speaking=True, playback_rms=0.09)
                mgr.handle_vad_event(res)
                if res.barge_in_confirmed:
                    confirmed = True
                    flushed = (spk_live.playback_state()[0] is False)
                time.sleep(0.02)
            for _ in range(55):
                res = dsp.process_frame(_silence(), ai_speaking=False, playback_rms=0.0)
                mgr.handle_vad_event(res)
                if res.speech_ended:
                    break
                time.sleep(0.02)
            print(f"[L01] Turn C (synthetic sustained barge-in): confirmed={confirmed} flushed={flushed}", flush=True)
            assert confirmed and flushed

            # Turn D: Immediate live emergency STOP during playback
            time.sleep(0.6)
            turn_done.clear(); t_box["first_audio"] = None; t_box["chunks"] = 0
            t_box["prompt"] = time.monotonic()
            mgr.send_text("Read a calm 6-sentence summary of how PipeWire handles audio routing.")
            w_end = time.monotonic() + 15.0
            while t_box["first_audio"] is None and time.monotonic() < w_end:
                time.sleep(0.05)
            time.sleep(0.5)
            stop_t0 = time.perf_counter_ns()
            mgr.emergency_stop()
            stop_ms = (time.perf_counter_ns() - stop_t0) / 1e6
            stopped_ok = (spk_live.playback_state()[0] is False)
            print(f"[L01] Turn D (live emergency_stop): flush_ms={stop_ms:.2f} stopped_ok={stopped_ok}", flush=True)
            assert stopped_ok

            print(f"[L01] TTFA_SUMMARY: p50={statistics.median(ttfas):.0f}ms samples={[round(x) for x in ttfas]}", flush=True)
            print(f"[L01] DIAGNOSTICS: {conv.diagnostics.counts()}", flush=True)
            print(f"[L01] ERRORS: {errors}", flush=True)
            print("[L01] PASS", flush=True)
            return 0
        finally:
            mgr.stop()
            spk_live.stop()
            aec.stop()
            mem.close()


if __name__ == "__main__":
    raise SystemExit(main())
