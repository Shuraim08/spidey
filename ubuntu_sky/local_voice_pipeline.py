"""Experimental lightweight voice/text pipeline: local STT (Vosk/Whisper) -> streaming text LLM -> local TTS."""

from __future__ import annotations

import json
import logging
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ubuntu_sky.ai_providers import (
    BaseAIProvider,
    ProviderUsage,
    gemini_tools_to_openai_tools,
    needs_visual_context,
    strip_internal_reasoning,
)
from ubuntu_sky.audio_dsp import VadFrameResult
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager, TurnIntent
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import SPIDEY_SYSTEM_PROMPT
from ubuntu_sky.intent_router import derive_action_scope
from ubuntu_sky.runtime_state import ControlMode, RuntimeState, SpeechState
from ubuntu_sky.security import ActionScopeKind, GenerationCoordinator
from ubuntu_sky.task_manager import PersistentTaskManager
from ubuntu_sky.wake_word import get_vosk_model_dir, is_vosk_model_installed

log = logging.getLogger("spidey.local_pipeline")


class LocalSpeechRecognizer:
    """Lightweight offline STT using faster-whisper if installed, else offline Vosk."""

    def __init__(self) -> None:
        self._backend = "none"
        self._vosk_model = None
        self._whisper_model = None
        try:
            import faster_whisper  # type: ignore

            self._whisper_model = faster_whisper.WhisperModel("tiny", device="cpu", compute_type="int8")
            self._backend = "faster_whisper"
            return
        except Exception:
            pass

        if is_vosk_model_installed():
            model_dir = get_vosk_model_dir()
            try:
                import vosk

                vosk.SetLogLevel(-1)
                self._vosk_model = vosk.Model(str(model_dir))
                self._backend = "vosk"
            except Exception:
                self._vosk_model = None

    @property
    def backend_name(self) -> str:
        return self._backend

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000) -> str:
        if not pcm_bytes:
            return ""
        if self._backend == "faster_whisper" and self._whisper_model is not None:
            import numpy as np

            audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            segments, _ = self._whisper_model.transcribe(audio, beam_size=1, vad_filter=False)
            return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        if self._backend == "vosk" and self._vosk_model is not None:
            import vosk

            rec = vosk.KaldiRecognizer(self._vosk_model, float(sample_rate))
            rec.AcceptWaveform(pcm_bytes)
            res = json.loads(rec.FinalResult() or "{}")
            return str(res.get("text", "")).strip()
        return ""


class LocalTTSSpeaker:
    """Non-blocking local TTS via spd-say or espeak-ng, interruptible on STOP or barge-in."""

    def __init__(self, speaker_playback: Any = None) -> None:
        self._speaker = speaker_playback
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._cmd = "spd-say" if shutil.which("spd-say") else ("espeak-ng" if shutil.which("espeak-ng") else "")

    def speak(self, text: str) -> None:
        clean = " ".join((text or "").split())
        if not clean or not self._cmd:
            return
        self.stop()
        est_sec = max(0.6, min(18.0, len(clean) / 14.0))
        if self._speaker is not None:
            try:
                self._speaker.mark_external_playback(est_sec, rms=0.10)
            except Exception:
                pass
        args = [self._cmd, "--wait", clean] if self._cmd == "spd-say" else [self._cmd, clean]
        with self._lock:
            try:
                self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                self._proc = None

    def stop(self) -> None:
        with self._lock:
            p = self._proc
            self._proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
        if self._cmd == "spd-say":
            try:
                subprocess.run(["spd-say", "--cancel"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0)
            except Exception:
                pass


class LocalVoicePipelineManager:
    """Drop-in session manager for non-Gemini providers: local STT -> streaming LLM -> local TTS."""

    def __init__(
        self,
        config: SkyConfig,
        provider: BaseAIProvider,
        executor: DesktopActionExecutor,
        screen_cap: Any,
        mic: Any,
        speaker: Any,
        *,
        coordinator: Optional[GenerationCoordinator] = None,
        conversation_manager: Optional[ConversationTurnManager] = None,
        context_manager: Optional[ContextManager] = None,
        task_manager: Optional[PersistentTaskManager] = None,
        runtime_state: Optional[RuntimeState] = None,
        backend_name: str = "x11",
        on_status: Optional[Callable[[str, str], None]] = None,
        on_transcript: Optional[Callable[[str, str], None]] = None,
        on_mic_level: Optional[Callable[[float], None]] = None,
        on_spk_level: Optional[Callable[[float], None]] = None,
        on_speech_state: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        on_turn_complete: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.executor = executor
        self.screen_cap = screen_cap
        self.mic = mic
        self.speaker = speaker
        self.coordinator = coordinator or executor.coordinator
        self.conversation_manager = conversation_manager or ConversationTurnManager()
        self.context_manager = context_manager
        self.task_manager = task_manager or executor.task_manager
        self.runtime_state: RuntimeState = (
            runtime_state
            or getattr(executor, "runtime_state", None)
            or RuntimeState(backend_name, coordinator=self.coordinator)
        )
        self.backend_name = backend_name

        self.on_status = on_status
        self.on_transcript = on_transcript
        self.on_mic_level = on_mic_level
        self.on_spk_level = on_spk_level
        self.on_speech_state = on_speech_state
        self.on_error = on_error
        self.on_turn_complete = on_turn_complete

        self._stop_event = threading.Event()
        self._cancel_turn = threading.Event()
        self._queue: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=16)
        self._thread: Optional[threading.Thread] = None
        self._connected = False
        self._mic_muted = False
        self._screen_streaming_enabled = False
        self._last_user_activity_at = time.monotonic()
        self._session_started_mono: Optional[float] = None
        self._pcm_buf = bytearray()
        self._stt = LocalSpeechRecognizer()
        self._tts = LocalTTSSpeaker(speaker)
        self._tools_openai = gemini_tools_to_openai_tools()
        self.last_usage: Optional[ProviderUsage] = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def last_user_activity_at(self) -> float:
        return self._last_user_activity_at

    @property
    def session_duration_seconds(self) -> float:
        return (time.monotonic() - self._session_started_mono) if self._session_started_mono else 0.0

    def set_screen_streaming(self, enabled: bool) -> None:
        self._screen_streaming_enabled = bool(enabled)

    def set_mic_muted(self, muted: bool) -> None:
        self._mic_muted = bool(muted)
        if self._mic_muted:
            self._pcm_buf.clear()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._cancel_turn.clear()
        self.coordinator.bump_session("local_pipeline_start")
        self.runtime_state.resume(by_user=True)
        self.runtime_state.set_speech_state(SpeechState.LISTENING)
        self.executor.clear_interrupt()
        self._connected = True
        self._session_started_mono = time.monotonic()
        self._thread = threading.Thread(target=self._worker_loop, daemon=True, name="spidey-local-pipeline")
        self._thread.start()
        if self.on_status:
            self.on_status("idle", f"Ready ({self.provider.name})")

    def stop(self) -> None:
        self._stop_event.set()
        self._cancel_turn.set()
        self._tts.stop()
        self._connected = False
        try:
            self._queue.put_nowait({"type": "stop"})
        except queue.Full:
            pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def emergency_stop(self) -> None:
        self._cancel_turn.set()
        self._tts.stop()
        self.runtime_state.stop("user_emergency_stop")
        self.runtime_state.set_speech_state(SpeechState.LISTENING if self._connected else SpeechState.IDLE)
        self.executor.interrupt("user_emergency_stop")
        if self.on_status:
            self.on_status("paused", "Emergency stop")

    def pause_execution(self, reason: str = "paused_by_user") -> None:
        self._cancel_turn.set()
        self._tts.stop()
        self.runtime_state.pause(reason, cancel_pending=True)
        if hasattr(self.executor, "pause"):
            self.executor.pause(reason)
        if self.task_manager is not None:
            self.task_manager.pause_active_task(reason)
        if self.on_status:
            self.on_status("paused", "Paused")

    def resume_after_stop(self) -> None:
        self._cancel_turn.clear()
        self.runtime_state.resume(by_user=True)
        self.executor.clear_interrupt()
        if self.on_status:
            self.on_status("idle", f"Ready ({self.provider.name})")

    def send_text(self, text: str) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        self._last_user_activity_at = time.monotonic()
        analysis = self.conversation_manager.analyze_utterance(
            clean,
            ai_speaking=self.speaker.playback_state()[0],
            has_active_task=bool(self.task_manager and self.task_manager.get_active_task()),
        )
        if analysis.intent == TurnIntent.STOP_EXPLICIT:
            self.emergency_stop()
            return
        if analysis.intent == TurnIntent.PAUSE_TASK:
            self.pause_execution("paused_by_user")
            return
        if analysis.intent == TurnIntent.RESUME_TASK:
            self.resume_after_stop()
        elif (self.runtime_state.snapshot().mode == ControlMode.STOPPED) or self.coordinator.stopped:
            scope = derive_action_scope(clean)
            if scope.kind not in (ActionScopeKind.STOP_ONLY, ActionScopeKind.LOCAL_QUERY, ActionScopeKind.CHAT_ONLY):
                if self.on_transcript:
                    self.on_transcript("spidey", "I'm stopped — say resume to continue.")
                return
        self._cancel_turn.clear()
        try:
            self._queue.put_nowait({"type": "text", "text": clean})
        except queue.Full:
            pass

    def handle_vad_event(self, res: VadFrameResult) -> None:
        if self.on_speech_state:
            self.on_speech_state(res.speech_detected)
        if res.speech_detected or res.speech_started:
            self._last_user_activity_at = time.monotonic()
        if res.speech_started:
            self.runtime_state.set_speech_state(SpeechState.USER_SPEAKING)
        if res.barge_in_confirmed:
            # Speech barge-in flushes playback audio only; never calls executor.interrupt().
            self._cancel_turn.set()
            self._tts.stop()
            self.runtime_state.on_barge_in()
        if res.speech_ended:
            self.runtime_state.set_speech_state(SpeechState.THINKING)
        if self._mic_muted:
            return
        if res.pcm_to_send:
            self._pcm_buf.extend(res.pcm_to_send)
        if res.speech_ended and self._pcm_buf:
            pcm = bytes(self._pcm_buf)
            self._pcm_buf.clear()
            try:
                self._queue.put_nowait({"type": "audio", "pcm": pcm})
            except queue.Full:
                pass

    def push_mic_pcm(self, _pcm_bytes: bytes, level: float) -> None:
        if self.on_mic_level:
            self.on_mic_level(level)

    def push_video_frame(self, _jpeg_bytes: bytes, force: bool = False) -> None:
        # Screenshots are grabbed strictly on-demand to minimize token usage
        return

    def _build_messages(self, user_text: str) -> List[Dict[str, Any]]:
        sys_prompt = SPIDEY_SYSTEM_PROMPT + f"\n\nActive Desktop Runtime:\n- Display backend: {self.backend_name}.\n- Provider: {self.provider.name}.\n"
        if self.context_manager is not None:
            blk = self.context_manager.build_system_context_block()
            if blk:
                sys_prompt += f"\n{blk}\n"
        augmented = self.context_manager.build_turn_augmentation(user_text) if self.context_manager else user_text
        return [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": augmented},
        ]

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.3)
            except queue.Empty:
                continue
            if item.get("type") == "stop":
                break
            if item.get("type") == "audio":
                text = self._stt.transcribe_pcm16(item["pcm"])
                if not text:
                    continue
                if self.on_transcript:
                    self.on_transcript("user", text)
            else:
                text = item.get("text", "")
            if text:
                self._process_user_text(text)

    def _process_user_text(self, text: str) -> None:
        self._cancel_turn.clear()
        turn_id = self.coordinator.begin_user_turn(clear_stop=False)
        scope = derive_action_scope(text, turn_id=turn_id)
        self.executor.set_turn_context(turn_id, scope)

        analysis = self.conversation_manager.analyze_utterance(
            text, ai_speaking=False, has_active_task=bool(self.task_manager and self.task_manager.get_active_task())
        )
        if analysis.intent == TurnIntent.STOP_EXPLICIT:
            self.emergency_stop()
            return
        if analysis.intent == TurnIntent.PAUSE_TASK:
            self.pause_execution("paused_by_user")
            return
        if analysis.intent == TurnIntent.RESUME_TASK:
            self.resume_after_stop()
        elif (self.runtime_state.snapshot().mode == ControlMode.STOPPED) or self.coordinator.stopped:
            if scope.kind not in (ActionScopeKind.STOP_ONLY, ActionScopeKind.LOCAL_QUERY, ActionScopeKind.CHAT_ONLY):
                if self.on_transcript:
                    self.on_transcript("spidey", "I'm stopped — say resume to continue.")
                return

        if self.context_manager is not None:
            self.context_manager.record_user_turn(text)

        # 1) Local deterministic fast-path (0 LLM tokens!)
        tok = self.coordinator.make_token(turn_id=turn_id)
        if self.executor.router is not None:
            local_res = self.executor.router.try_handle_locally(text, scope, tok)
            if local_res is not None and local_res.handled_locally:
                reply = local_res.reply_text or "Done."
                if self.context_manager is not None:
                    self.context_manager.record_assistant_chunk(reply)
                    self.context_manager.finalize_assistant_turn(interrupted=False)
                if self.on_transcript:
                    self.on_transcript("spidey", reply)
                if self.config.experimental_local_voice_pipeline:
                    self._tts.speak(reply)
                if self.on_turn_complete:
                    self.on_turn_complete()
                return

        # 2) On-demand screenshot only when visual understanding is required
        image_jpeg: Optional[bytes] = None
        caps = self.provider.capabilities()
        if caps.vision and self.screen_cap is not None and self._screen_streaming_enabled:
            if (not self.config.send_screenshots_on_demand_only) or needs_visual_context(text, True):
                try:
                    image_jpeg = self.screen_cap.grab_jpeg(
                        max_width=self.config.max_frame_width,
                        quality=self.config.jpeg_quality,
                    )
                except Exception:
                    image_jpeg = None

        if self.on_status:
            self.on_status("thinking", f"Thinking ({self.provider.name})...")

        messages = self._build_messages(text)
        complex_task = len(text.split()) >= 14 or any(
            kw in text.lower() for kw in ("and then", "after that", "multi-step", "copy", "paste", "transfer", "compare", "plan")
        )
        final_text = ""
        for _ in range(6):
            if self._cancel_turn.is_set() or self._stop_event.is_set():
                break
            res = self.provider.stream_chat(
                messages,
                tools=self._tools_openai if caps.tool_calling else None,
                image_jpeg=image_jpeg,
                cancel_event=self._cancel_turn,
                temperature=0.2,
                top_p=0.95,
                max_tokens=2048,
                parallel_tool_calls=False,
                enable_thinking=complex_task,
            )
            image_jpeg = None  # Attach screenshot only on first round unless needed
            self.last_usage = res.usage
            if res.error:
                if self.on_error:
                    self.on_error(f"{self.provider.name}: {res.error}")
                if self.on_status:
                    self.on_status("error", "Provider error")
                return

            if res.text:
                final_text = strip_internal_reasoning(res.text)
            if not res.tool_calls:
                break

            # Execute sequentially and verify each desktop action before returning result to next round
            assistant_msg: Dict[str, Any] = {"role": "assistant", "content": final_text or ""}
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                }
                for tc in res.tool_calls
            ]
            messages.append(assistant_msg)
            for tc in res.tool_calls:
                if self._cancel_turn.is_set() or self._stop_event.is_set():
                    break
                t_tok = self.coordinator.make_token(turn_id=turn_id)
                tool_out = self.executor.execute(tc.name, tc.arguments, token=t_tok, scope=scope)
                if tool_out.get("status") == "dispatched":
                    time.sleep(0.15)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(tool_out),
                    }
                )

        if final_text:
            if self.context_manager is not None:
                self.context_manager.record_assistant_chunk(final_text)
                self.context_manager.finalize_assistant_turn(interrupted=False)
            if self.on_transcript:
                self.on_transcript("spidey", final_text)
            if self.config.experimental_local_voice_pipeline:
                if self.on_status:
                    self.on_status("speaking", "SPIDEY speaking")
                self._tts.speak(final_text)

        if self.on_status and not self._stop_event.is_set():
            self.on_status("idle", "Ready")
        if self.on_turn_complete:
            self.on_turn_complete()
