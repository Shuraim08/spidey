#!/usr/bin/env python3
"""Phase 4.1 acceptance verification: continuity, false-barge-in resistance, routing, and live X11 + Gemini Live."""

from __future__ import annotations

import math
import os
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6 import QtCore, QtWidgets

from ubuntu_sky.audio_dsp import AudioIntelligenceProcessor
from ubuntu_sky.audio_io import AudioPlayback
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import resolve_launchable_desktop_id
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.security import ActionScope, ActionScopeKind, GenerationCoordinator, MutationQueue
from ubuntu_sky.task_manager import PersistentTaskManager
from ubuntu_sky.x11_backend import (
    X11Connection,
    X11InputController,
    X11Monitor,
    X11ScreenCapture,
    X11WindowManager,
)


def _pcm_sine(freq: float, amp: float, n_samples: int = 320, sr: int = 16000) -> bytes:
    return struct.pack(
        f"<{n_samples}h",
        *[int(max(-1.0, min(1.0, amp * math.sin(2.0 * math.pi * freq * i / sr))) * 32767) for i in range(n_samples)],
    )


def _wait_until(pred, timeout_s: float = 15.0, step_s: float = 0.05):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step_s)
    return None


def main() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    qt_app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)

    td = tempfile.mkdtemp(prefix="spidey_p41_")
    mem = MemoryStore(Path(td) / "memory.db")
    tm = PersistentTaskManager(mem)
    cm = ContextManager(mem, tm)

    # 1. Context continuity & streaming user turn deduplication
    cm.update_active_user_turn("Open")
    cm.update_active_user_turn("Open Calculator")
    cm.update_active_user_turn("Open Calculator and compute 125 * 48")
    cm.record_assistant_chunk("Done, that equals 6000.")
    cm.finalize_assistant_turn(interrupted=False)
    assert len(cm._working) == 2, f"Expected 2 turns, got {len(cm._working)}"
    aug = cm.build_turn_augmentation("do the same")
    assert "[Recent Conversation Context]" in aug and "125 * 48" in aug, f"Missing continuity in: {aug}"
    sys_blk = cm.build_system_context_block()
    assert "Recent Conversation:" in sys_blk, "System block missing recent conversation"

    # 2. Unrestricted intent scope & dynamic app discovery
    for phrase in ("do the same", "continue", "calculate 125 * 48", "that one"):
        sc = derive_action_scope(phrase)
        assert sc.kind != ActionScopeKind.CHAT_ONLY, f"{phrase!r} fell back to CHAT_ONLY"
    assert resolve_launchable_desktop_id("Google Antigravity") is not None
    assert resolve_launchable_desktop_id("Calculator") is not None
    print("01_continuity_and_routing: PASS", flush=True)

    # 3. False interruption resistance + genuine barge-in
    dsp = AudioIntelligenceProcessor(mic_sensitivity=0.5, noise_suppression=True, interruption_sensitivity=0.5)
    silence = b"\x00\x00" * 320
    fan = _pcm_sine(140.0, 0.008)
    click = _pcm_sine(2400.0, 0.25)
    false_tentative = 0
    false_confirmed = 0
    for i in range(60):
        frame = click if i in (10, 35) else (fan if i % 2 == 0 else silence)
        r = dsp.process_frame(frame, ai_speaking=True, playback_rms=0.05)
        false_tentative += int(r.barge_in_tentative)
        false_confirmed += int(r.barge_in_confirmed)
    assert false_tentative == 0 and false_confirmed == 0, f"False barge-ins: tent={false_tentative}, conf={false_confirmed}"

    # Sustained voiced speech (~500 ms = 25 frames)
    dsp._vad_barge = MagicMock()
    dsp._vad_barge.is_speech.return_value = True
    voiced = _pcm_sine(650.0, 0.30)
    confirmed = False
    for _ in range(25):
        r = dsp.process_frame(voiced, ai_speaking=True, playback_rms=0.03)
        if r.barge_in_confirmed:
            confirmed = True
            break
    assert confirmed, "Genuine sustained speech did not confirm barge-in"
    print("02_false_barge_in_resistance: PASS", flush=True)

    # 4. Visible X11 cursor movement & bridge-disconnected check
    conn = X11Connection(os.environ.get("DISPLAY", ":0"))
    wm = X11WindowManager(conn)
    screens = qt_app.screens()
    monitors = [
        X11Monitor(
            s.name(),
            (s.geometry().x(), s.geometry().y(), s.geometry().width(), s.geometry().height()),
            (s.geometry().x(), s.geometry().y(), s.geometry().width(), s.geometry().height()),
            float(s.devicePixelRatio() or 1.0),
        )
        for s in screens
    ]
    inp = X11InputController(conn, monitors)
    cap = X11ScreenCapture(conn)
    bridge = DesktopBridgeServer()
    conv = ConversationTurnManager()
    coord = GenerationCoordinator()
    mq = MutationQueue(coord)
    router = IntentRouter(bridge, coord, native_desktop=wm, allow_desktop_control=True)
    executor = DesktopActionExecutor(
        inp, cap, coordinator=coord, mutation_queue=mq, router=router, bridge=bridge, task_manager=tm
    )
    executor.allow_desktop_control = True
    executor.allow_browser_bridge = False

    orig_pos = inp.cursor_position
    tok = coord.make_token(turn_id="p41_vis", timeout_sec=8.0)
    mv = executor.execute("move_mouse", {"x": 450, "y": 450}, token=tok, scope=ActionScope(ActionScopeKind.FULL_ASSISTANT, "move"))
    assert mv.get("status") == "dispatched", mv
    inp.move_smooth(orig_pos[0], orig_pos[1], duration=0.1)

    ag = executor.execute("open_application", {"app": "Google Antigravity"}, token=coord.make_token(turn_id="p41_ag", timeout_sec=8.0), scope=ActionScope(ActionScopeKind.OPEN_APP, "open antigravity", target_app="antigravity"))
    assert ag.get("status") in ("verified", "already_active") and ag.get("createdWindows", 0) == 0, ag
    print("03_x11_visible_cursor_and_switch: PASS", flush=True)

    # 5. Live Gemini Live multi-turn continuity & reconnect
    cfg = SkyConfig.load()
    if cfg.resolved_api_key():
        cfg.local_only_mode = False
        cfg.use_client_vad_control = True
        spk = AudioPlayback()
        spk.start()
        mic = MagicMock()
        mic._processor = AudioIntelligenceProcessor(mic_sensitivity=cfg.mic_sensitivity, noise_suppression=True)
        turn_done = threading.Event()
        transcripts = []
        errors = []

        live1 = GeminiLiveSessionManager(
            cfg, executor, cap, mic, spk,
            coordinator=coord, conversation_manager=conv, context_manager=cm, task_manager=tm,
            backend_name="x11",
            on_transcript=lambda r, t: transcripts.append((r, t)),
            on_turn_complete=turn_done.set,
            on_error=lambda e: errors.append(str(e)),
        )
        live1.start()
        assert _wait_until(lambda: live1.is_connected, timeout_s=15.0), f"Live1 connect failed: {errors}"

        turn_done.clear(); transcripts.clear()
        live1.send_text("Remember the exact code word SPIDEY-41. Confirm in four words or fewer.")
        assert _wait_until(lambda: turn_done.is_set() and any(r == "spidey" and t.strip() for r, t in transcripts), timeout_s=25.0)
        reply1 = " ".join(t for r, t in transcripts if r == "spidey")

        turn_done.clear(); transcripts.clear()
        live1.send_text("Repeat that code word.")
        assert _wait_until(lambda: turn_done.is_set() and any(r == "spidey" and t.strip() for r, t in transcripts), timeout_s=25.0)
        reply2 = " ".join(t for r, t in transcripts if r == "spidey")
        live1.stop()

        # Reconnect fresh manager sharing same ContextManager
        live2 = GeminiLiveSessionManager(
            cfg, executor, cap, mic, spk,
            coordinator=coord, conversation_manager=conv, context_manager=cm, task_manager=tm,
            backend_name="x11",
            on_transcript=lambda r, t: transcripts.append((r, t)),
            on_turn_complete=turn_done.set,
            on_error=lambda e: errors.append(str(e)),
        )
        live2.start()
        assert _wait_until(lambda: live2.is_connected, timeout_s=15.0), f"Live2 connect failed: {errors}"
        turn_done.clear(); transcripts.clear()
        live2.send_text("What code word did we just discuss before reconnecting?")
        assert _wait_until(lambda: turn_done.is_set() and any(r == "spidey" and t.strip() for r, t in transcripts), timeout_s=25.0)
        reply3 = " ".join(t for r, t in transcripts if r == "spidey")
        live2.stop()
        spk.stop()
        print("04_live_gemini_continuity:", {"reply1": reply1, "reply2": reply2, "reply3": reply3, "errors": errors}, flush=True)
        assert "41" in reply3 or "spidey" in reply3.lower(), f"Lost context after reconnect: {reply3}"
    else:
        print("04_live_gemini_continuity: SKIPPED (no API key)", flush=True)

    inp.close()
    cap.stop()
    conn.close()
    mem.close()
    print("ALL_PHASE4_1_ACCEPTANCE_PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
