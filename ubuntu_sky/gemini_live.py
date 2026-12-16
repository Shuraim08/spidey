"""Gemini Live API client for real-time voice, vision streaming, and desktop control."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from typing import Any, Callable, Dict, Optional

from google import genai
from google.genai import types

from ubuntu_sky.audio_io import AudioPlayback, MicrophoneCapture
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_tools import DesktopActionExecutor, build_tool_declarations
from ubuntu_sky.screen_pipewire import PipeWireScreenCapture

SYSTEM_PROMPT = """You are Ubuntu-Sky, a fast, helpful, conversational AI desktop companion running natively on Ubuntu 24.04 GNOME Wayland.
You can see the user's screen continuously and hear/speak with them in real time.

When the user asks you to perform desktop tasks:
- Use your desktop tools cleanly and autonomously step by step, verifying each step visually from the incoming screen frames.
- All screen coordinates (x, y) MUST be normalized integers/numbers from 0 to 1000, where (0, 0) is top-left and (1000, 1000) is bottom-right.
- Be concise and natural in spoken responses—narrate major steps briefly rather than reading raw coordinates aloud.
- Always set requires_confirmation=true on click_at, type_text, or press_shortcut if the action sends an email/message, deletes files, submits payments, changes system settings destructively, or executes risky commands.
- If the user interrupts or tells you to stop, halt desktop actions immediately and acknowledge calmly.
"""


class GeminiLiveSessionManager:
    """Manages the asynchronous Gemini Live WebSocket session on a background thread."""

    def __init__(
        self,
        config: SkyConfig,
        executor: DesktopActionExecutor,
        screen_cap: Optional[PipeWireScreenCapture],
        mic: MicrophoneCapture,
        speaker: AudioPlayback,
        *,
        on_status: Optional[Callable[[str, str], None]] = None,
        on_transcript: Optional[Callable[[str, str], None]] = None,
        on_mic_level: Optional[Callable[[float], None]] = None,
        on_spk_level: Optional[Callable[[float], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.executor = executor
        self.screen_cap = screen_cap
        self.mic = mic
        self.speaker = speaker

        self.on_status = on_status
        self.on_transcript = on_transcript
        self.on_mic_level = on_mic_level
        self.on_spk_level = on_spk_level
        self.on_error = on_error

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_requested = threading.Event()
        self._audio_queue: Optional[asyncio.Queue[bytes]] = None
        self._video_queue: Optional[asyncio.Queue[bytes]] = None
        self._text_queue: Optional[asyncio.Queue[str]] = None
        self._session: Any = None
        self._resumption_handle: Optional[str] = None
        self._screen_streaming_enabled = True
        self._connected = False

        # Wire executor's immediate post-action frame push into live video queue
        self.executor.on_frame_refresh = self.push_video_frame

    @property
    def is_connected(self) -> bool:
        return self._connected

    def set_screen_streaming(self, enabled: bool) -> None:
        self._screen_streaming_enabled = enabled

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        api_key = self.config.resolved_api_key()
        if not api_key:
            raise ValueError("Missing GEMINI_API_KEY. Set it in Settings or environment.")

        self._stop_requested.clear()
        self.executor.clear_interrupt()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="gemini-live")
        self._thread.start()

    def stop(self) -> None:
        self._stop_requested.set()
        self.executor.interrupt()
        self.speaker.flush()
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._cancel_loop_tasks)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._connected = False

    def emergency_stop(self) -> None:
        """Halts active tool execution and flushes audio playback without tearing down UI."""
        self.executor.interrupt()
        self.speaker.flush()
        self._emit_status("paused", "Emergency stop triggered")

    def resume_after_stop(self) -> None:
        self.executor.clear_interrupt()
        if self._connected:
            self._emit_status("live", f"Connected ({self.config.model})")

    def send_text(self, text: str) -> None:
        clean = text.strip()
        if not clean or not self._loop or not self._text_queue:
            return
        self.executor.clear_interrupt()
        self._loop.call_soon_threadsafe(self._enqueue_drop_oldest, self._text_queue, clean)

    def push_mic_pcm(self, pcm_bytes: bytes, level: float) -> None:
        if self.on_mic_level is not None:
            self.on_mic_level(level)
        if not pcm_bytes or self._stop_requested.is_set() or not self._connected:
            return
        if self._loop and self._audio_queue:
            self._loop.call_soon_threadsafe(self._enqueue_drop_oldest, self._audio_queue, pcm_bytes)

    def push_video_frame(self, jpeg_bytes: bytes) -> None:
        if self._stop_requested.is_set() or not self._connected or not self._screen_streaming_enabled:
            return
        if self._loop and self._video_queue:
            self._loop.call_soon_threadsafe(self._enqueue_drop_oldest, self._video_queue, jpeg_bytes)

    @staticmethod
    def _enqueue_drop_oldest(q: asyncio.Queue, item: Any) -> None:
        if q.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(item)

    def _cancel_loop_tasks(self) -> None:
        if not self._loop:
            return
        for task in asyncio.all_tasks(self._loop):
            task.cancel()

    def _emit_status(self, state: str, message: str) -> None:
        if self.on_status is not None:
            self.on_status(state, message)

    def _emit_transcript(self, speaker_role: str, text: str) -> None:
        if self.on_transcript is not None and text:
            self.on_transcript(speaker_role, text)

    def _emit_error(self, message: str) -> None:
        if self.on_error is not None:
            self.on_error(message)

    def _build_live_config(self) -> types.LiveConnectConfig:
        thinking_lvl = self.config.thinking_level.lower()
        # Gemini 4 Live supports minimal (default) or low/medium/high
        thinking_cfg = None
        if thinking_lvl in ("low", "medium", "high"):
            thinking_cfg = types.ThinkingConfig(thinking_level=thinking_lvl)

        proactivity_cfg = None
        if self.config.proactive_video:
            proactivity_cfg = types.ProactivityConfig(proactive_video=True)

        resumption_cfg = types.SessionResumptionConfig(
            handle=self._resumption_handle if self._resumption_handle else None,
        )

        # NON_BLOCKING works in both minimal and low/medium/high thinking modes
        tools = build_tool_declarations(non_blocking=True)

        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.config.voice_name or "Puck"
                    )
                )
            ),
            system_instruction=types.Content(parts=[types.Part(text=SYSTEM_PROMPT)]),
            tools=tools,
            thinking_config=thinking_cfg,
            proactivity=proactivity_cfg,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            ),
            session_resumption=resumption_cfg,
        )

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._session_supervisor())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._emit_error(str(exc))
            self._emit_status("error", f"Live error: {exc}")
        finally:
            self._connected = False
            with contextlib.suppress(Exception):
                loop.close()
            self._loop = None

    async def _session_supervisor(self) -> None:
        api_key = self.config.resolved_api_key()
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

        backoff = 1.0
        while not self._stop_requested.is_set():
            self._audio_queue = asyncio.Queue(maxsize=32)
            self._video_queue = asyncio.Queue(maxsize=2)
            self._text_queue = asyncio.Queue(maxsize=16)

            model = self.config.model
            self._emit_status("connecting", f"Connecting to {model}...")
            try:
                live_cfg = self._build_live_config()
                async with client.aio.live.connect(model=model, config=live_cfg) as session:
                    self._session = session
                    self._connected = True
                    backoff = 1.0
                    self._emit_status("live", f"Connected ({model})")

                    tasks = [
                        asyncio.create_task(self._send_audio_loop(session)),
                        asyncio.create_task(self._send_video_loop(session)),
                        asyncio.create_task(self._send_text_loop(session)),
                        asyncio.create_task(self._capture_screen_loop()),
                        asyncio.create_task(self._receive_loop(session)),
                    ]
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    for t in pending:
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await t
                    for t in done:
                        exc = t.exception()
                        if exc and not isinstance(exc, asyncio.CancelledError):
                            raise exc
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._connected = False
                if self._stop_requested.is_set():
                    break
                msg = str(exc)
                self._emit_error(msg)
                self._emit_status("reconnecting", f"Reconnecting ({backoff:.0f}s)...")
                await asyncio.sleep(backoff)
                backoff = min(15.0, backoff * 2.0)
            finally:
                self._connected = False
                self._session = None

        self._emit_status("idle", "Disconnected")

    async def _send_audio_loop(self, session: Any) -> None:
        assert self._audio_queue is not None
        while not self._stop_requested.is_set():
            chunk = await self._audio_queue.get()
            await session.send_realtime_input(
                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
            )

    async def _send_video_loop(self, session: Any) -> None:
        assert self._video_queue is not None
        while not self._stop_requested.is_set():
            jpeg_bytes = await self._video_queue.get()
            await session.send_realtime_input(
                video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
            )

    async def _send_text_loop(self, session: Any) -> None:
        assert self._text_queue is not None
        while not self._stop_requested.is_set():
            text = await self._text_queue.get()
            await session.send_realtime_input(text=text)

    async def _capture_screen_loop(self) -> None:
        while not self._stop_requested.is_set():
            interval = 1.0 / max(0.2, min(4.0, float(self.config.screen_fps)))
            if self.screen_cap is not None and self._screen_streaming_enabled:
                jpeg = self.screen_cap.get_latest_jpeg(
                    max_width=self.config.max_frame_width,
                    quality=self.config.jpeg_quality,
                )
                if jpeg is not None:
                    self.push_video_frame(jpeg[0])
            await asyncio.sleep(interval)

    async def _receive_loop(self, session: Any) -> None:
        while not self._stop_requested.is_set():
            async for response in session.receive():
                if self._stop_requested.is_set():
                    return

                if getattr(response, "session_resumption_update", None):
                    upd = response.session_resumption_update
                    if getattr(upd, "resumable", False) and getattr(upd, "new_handle", None):
                        self._resumption_handle = upd.new_handle

                if getattr(response, "go_away", None):
                    self._emit_status("reconnecting", "Refreshing Live session...")
                    return

                sc = getattr(response, "server_content", None)
                if sc is not None:
                    if getattr(sc, "interrupted", False) is True:
                        self.speaker.flush()
                        self.executor.interrupt()

                    if getattr(sc, "model_turn", None) and sc.model_turn.parts:
                        for part in sc.model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                self.speaker.write(inline.data)

                    in_tr = getattr(sc, "input_transcription", None)
                    if in_tr and getattr(in_tr, "text", None):
                        self._emit_transcript("user", in_tr.text)

                    out_tr = getattr(sc, "output_transcription", None)
                    if out_tr and getattr(out_tr, "text", None):
                        self._emit_transcript("sky", out_tr.text)

                tc = getattr(response, "tool_call", None)
                if tc and getattr(tc, "function_calls", None):
                    # Run tool calls concurrently off the asyncio receive loop so audio/barge-in stays responsive
                    for call in tc.function_calls:
                        asyncio.create_task(self._handle_tool_call(session, call))

    async def _handle_tool_call(self, session: Any, call: Any) -> None:
        self.executor.clear_interrupt()
        result: Dict[str, Any] = await asyncio.to_thread(
            self.executor.execute,
            call.name,
            dict(call.args or {}),
        )
        fn_resp = types.FunctionResponse(
            id=call.id,
            name=call.name,
            response=result,
        )
        with contextlib.suppress(Exception):
            await session.send_tool_response(function_responses=[fn_resp])
