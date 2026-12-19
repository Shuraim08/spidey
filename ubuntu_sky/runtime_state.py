"""Single authoritative runtime state & capability authority for SPIDEY."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

from ubuntu_sky.security import GenerationCoordinator


class ControlMode(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"


class SpeechState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    USER_SPEAKING = "user_speaking"
    THINKING = "thinking"
    SPIDEY_SPEAKING = "spidey_speaking"


class CapabilityState(str, Enum):
    CONFIGURED = "configured"
    INITIALIZING = "initializing"
    READY = "ready"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    PAUSED = "paused"
    FAILED = "failed"


@dataclass(frozen=True)
class RuntimeSnapshot:
    # Persisted user consent (mutated only by UI/CLI user actions)
    desktop_control_consent: bool = True
    screen_sharing_consent: bool = True
    browser_bridge_consent: bool = True

    # Live component readiness
    display_backend: str = "x11"
    input_ready: bool = False
    input_reason: str = "session inactive"
    screen_ready: bool = False
    screen_reason: str = "session inactive"
    screen_sharing_active: bool = False
    clipboard_ready: bool = True
    window_service_ready: bool = False
    workspace_service_ready: bool = False
    browser_bridge_ready: bool = False
    gemini_connected: bool = False
    mic_ready: bool = False
    session_locked: bool = False
    user_takeover: bool = False
    active_task_id: Optional[str] = None

    # Control mode, speech state, & shared coordinator generations
    mode: ControlMode = ControlMode.RUNNING
    speech_state: SpeechState = SpeechState.IDLE
    stop_reason: str = ""
    session_gen: int = 1
    cancel_gen: int = 1

    @property
    def desktop_ready(self) -> bool:
        return bool(
            self.desktop_control_consent
            and self.input_ready
            and not self.session_locked
            and self.mode == ControlMode.RUNNING
        )


def _norm_cap(name: str) -> str:
    n = (name or "").strip().lower()
    aliases = {
        "mouse": "desktop_input",
        "keyboard": "desktop_input",
        "mouse_input": "desktop_input",
        "keyboard_input": "desktop_input",
        "input": "desktop_input",
        "desktop": "desktop_input",
        "desktop_control": "desktop_input",
        "screen": "screen_sharing",
        "screen_cap": "screen_capture",
        "window": "window_management",
        "workspace": "workspace_management",
        "browser": "browser_bridge",
        "browser_metadata": "browser_bridge",
        "gemini": "gemini_connection",
        "mic": "microphone",
    }
    return aliases.get(n, n)


class RuntimeState:
    """Single thread-safe owner of consent, readiness, and control mode."""

    def __init__(
        self,
        display_backend: str = "x11",
        *,
        coordinator: Optional[GenerationCoordinator] = None,
        desktop_control_consent: bool = True,
        screen_sharing_consent: bool = True,
        browser_bridge_consent: bool = True,
        input_ready: bool = False,
        input_reason: str = "session inactive",
        screen_ready: bool = False,
        screen_reason: str = "session inactive",
        screen_sharing_active: bool = False,
        window_service_ready: bool = False,
        workspace_service_ready: bool = False,
        browser_bridge_ready: bool = False,
        gemini_connected: bool = False,
        mic_ready: bool = False,
        session_locked: bool = False,
        mode: Optional[ControlMode] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.coordinator = coordinator or GenerationCoordinator()
        self._subscribers: List[Callable[[RuntimeSnapshot], None]] = []
        self._desktop_control_consent = bool(desktop_control_consent)
        self._screen_sharing_consent = bool(screen_sharing_consent)
        self._browser_bridge_consent = bool(browser_bridge_consent)

        self._display_backend = display_backend
        self._input_ready = bool(input_ready)
        self._input_reason = "ready" if input_ready else input_reason
        self._screen_ready = bool(screen_ready)
        self._screen_reason = "ready" if screen_ready else screen_reason
        self._screen_sharing_active = bool(screen_sharing_active)
        self._clipboard_ready = True
        self._window_service_ready = bool(window_service_ready)
        self._workspace_service_ready = bool(workspace_service_ready)
        self._browser_bridge_ready = bool(browser_bridge_ready)
        self._gemini_connected = bool(gemini_connected)
        self._mic_ready = bool(mic_ready)
        self._session_locked = bool(session_locked)
        self._user_takeover = False
        self._active_task_id: Optional[str] = None
        self._speech_state = SpeechState.IDLE
        if mode is not None:
            self._mode = mode
        else:
            self._mode = ControlMode.STOPPED if self.coordinator.stopped else ControlMode.RUNNING
        self._stop_reason = "" if self._mode != ControlMode.STOPPED else "stopped"

    def subscribe(self, callback: Callable[[RuntimeSnapshot], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def _unsub() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return _unsub

    def _emit_locked(self) -> RuntimeSnapshot:
        snap = self.snapshot()
        subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(snap)
            except Exception:
                pass
        return snap

    def snapshot(self) -> RuntimeSnapshot:
        with self._lock:
            if self.coordinator.stopped and self._mode != ControlMode.STOPPED:
                mode = ControlMode.STOPPED
                reason = self._stop_reason or "stopped"
            else:
                mode = self._mode
                reason = self._stop_reason
            return RuntimeSnapshot(
                desktop_control_consent=self._desktop_control_consent,
                screen_sharing_consent=self._screen_sharing_consent,
                browser_bridge_consent=self._browser_bridge_consent,
                display_backend=self._display_backend,
                input_ready=self._input_ready,
                input_reason=self._input_reason,
                screen_ready=self._screen_ready,
                screen_reason=self._screen_reason,
                screen_sharing_active=self._screen_sharing_active,
                clipboard_ready=self._clipboard_ready,
                window_service_ready=self._window_service_ready,
                workspace_service_ready=self._workspace_service_ready,
                browser_bridge_ready=self._browser_bridge_ready,
                gemini_connected=self._gemini_connected,
                mic_ready=self._mic_ready,
                session_locked=self._session_locked,
                user_takeover=self._user_takeover,
                active_task_id=self._active_task_id,
                # Control mode, speech state, & shared coordinator generations
                mode=mode,
                speech_state=self._speech_state,
                stop_reason=reason,
                session_gen=self.coordinator.session_gen,
                cancel_gen=self.coordinator.cancel_gen,
            )

    def can(self, capability: str) -> Tuple[bool, str]:
        """Authoritative decision check used by Executor, UI, Gemini, and CLI."""
        s = self.snapshot()
        cap = _norm_cap(capability)

        if cap == "browser_bridge":
            if not s.browser_bridge_consent:
                return False, "Browser bridge is disabled by user settings."
            if not s.browser_bridge_ready:
                return False, "Chrome tab bridge is disconnected (optional)."
            return True, "ready"

        if cap == "gemini_connection":
            if s.gemini_connected:
                return True, "ready"
            return False, "Gemini Live is not connected."

        if cap == "microphone":
            if s.mic_ready:
                return True, "ready"
            return False, "Microphone capture is muted or inactive."

        if cap == "screen_capture":
            if not s.screen_ready:
                return False, s.screen_reason or "Screen capture is unavailable."
            return True, "ready"

        if cap == "screen_sharing":
            if not s.screen_sharing_consent:
                return False, "Screen sharing is disabled by user consent."
            if not s.screen_ready or not s.screen_sharing_active:
                return False, s.screen_reason or "Screen sharing is inactive."
            return True, "ready"

        if s.session_locked:
            return False, "Desktop session is locked."

        if cap == "desktop_input":
            if not s.desktop_control_consent:
                return False, "Desktop control is disabled by user consent settings."
            if s.mode == ControlMode.STOPPED:
                return False, s.stop_reason or "Stopped by user."
            if s.mode == ControlMode.PAUSED:
                return False, s.stop_reason or "Paused."
            if not s.input_ready:
                return False, s.input_reason or "The active desktop input controller is not connected."
            if s.user_takeover:
                return False, "Physical user pointer takeover detected."
            return True, "ready"

        if cap in ("window_management", "workspace_management"):
            if not s.desktop_control_consent:
                return False, "Desktop control is disabled by user consent settings."
            if s.mode == ControlMode.STOPPED:
                return False, s.stop_reason or "Stopped by user."
            if s.mode == ControlMode.PAUSED:
                return False, s.stop_reason or "Paused."
            ready = s.window_service_ready if cap == "window_management" else s.workspace_service_ready
            if not ready:
                return False, "Desktop window service unavailable."
            return True, "ready"

        if cap == "clipboard":
            if not s.desktop_control_consent:
                return False, "Desktop control is disabled by user consent settings."
            if s.mode == ControlMode.STOPPED:
                return False, s.stop_reason or "Stopped by user."
            if not s.clipboard_ready:
                return False, "Clipboard service unavailable."
            return True, "ready"

        return False, f"Unknown capability: {capability}"

    def grant(self, capability: str) -> RuntimeSnapshot:
        cap = _norm_cap(capability)
        with self._lock:
            if cap == "desktop_input":
                self._desktop_control_consent = True
                if self._mode == ControlMode.STOPPED and self._stop_reason == "desktop_control_disabled":
                    self.coordinator.clear_stop_explicit()
                    self._mode = ControlMode.RUNNING
                    self._stop_reason = ""
            elif cap in ("screen_sharing", "screen_capture"):
                self._screen_sharing_consent = True
            elif cap == "browser_bridge":
                self._browser_bridge_consent = True
            return self._emit_locked()

    def revoke(self, capability: str) -> RuntimeSnapshot:
        cap = _norm_cap(capability)
        with self._lock:
            if cap == "desktop_input":
                self._desktop_control_consent = False
                self._mode = ControlMode.STOPPED
                self._stop_reason = "desktop_control_disabled"
                self.coordinator.trigger_stop("desktop_control_disabled")
            elif cap in ("screen_sharing", "screen_capture"):
                self._screen_sharing_consent = False
                self._screen_sharing_active = False
            elif cap == "browser_bridge":
                self._browser_bridge_consent = False
            return self._emit_locked()

    def set_ready(self, **kwargs: Any) -> RuntimeSnapshot:
        with self._lock:
            for k, v in kwargs.items():
                attr = f"_{k}"
                if hasattr(self, attr):
                    setattr(self, attr, v)
            return self._emit_locked()

    def stop(self, reason: str = "emergency_stop") -> RuntimeSnapshot:
        with self._lock:
            self._mode = ControlMode.STOPPED
            self._stop_reason = reason
            self.coordinator.trigger_stop(reason)
            return self._emit_locked()

    def pause(self, reason: str = "paused", *, cancel_pending: bool = False) -> RuntimeSnapshot:
        with self._lock:
            if self._mode != ControlMode.STOPPED:
                self._mode = ControlMode.PAUSED
                self._stop_reason = reason
            if cancel_pending:
                self.coordinator.bump_cancel(reason)
            return self._emit_locked()

    def set_speech_state(self, state: SpeechState) -> RuntimeSnapshot:
        """Updates SPEECH state machine independently without mutating TASK ControlMode."""
        with self._lock:
            self._speech_state = state
            return self._emit_locked()

    def on_barge_in(self) -> RuntimeSnapshot:
        """Barge-in flushes audio & moves SPEECH -> LISTENING; never alters TASK ControlMode."""
        with self._lock:
            self._speech_state = SpeechState.LISTENING
            self.coordinator.trigger_barge_in()
            return self._emit_locked()

    def resume(self, *, by_user: bool = True, reason: str = "") -> Tuple[bool, RuntimeSnapshot]:
        with self._lock:
            if self._mode == ControlMode.STOPPED and not by_user:
                return False, self.snapshot()
            self.coordinator.clear_stop_explicit()
            self._mode = ControlMode.RUNNING
            self._stop_reason = reason
            self._user_takeover = False
            return True, self._emit_locked()

    def render_capability_summary(self) -> str:
        s = self.snapshot()
        inp_ok, inp_why = self.can("desktop_input")
        scr_ok, scr_why = self.can("screen_sharing")
        win_ok, win_why = self.can("window_management")
        brow_ok, _brow_why = self.can("browser_bridge")
        clip_ok, clip_why = self.can("clipboard")
        backend_label = "X11" if s.display_backend == "x11" else "Wayland (limited input)"
        return (
            "Active Desktop Runtime:\n"
            f"- Display backend: {backend_label} ({s.display_backend}).\n"
            f"- Desktop input (mouse & keyboard): {'authorized and ready' if inp_ok else inp_why}.\n"
            f"- Screen sharing: {'enabled and streaming' if scr_ok else scr_why}.\n"
            f"- Window & workspace management: {'ready' if win_ok else win_why}.\n"
            f"- Chrome tab bridge: {'connected' if brow_ok else 'optional/disconnected (native X11 visual mouse/keyboard & screenshots remain active)'}.\n"
            f"- Clipboard: {'ready' if clip_ok else clip_why}."
        )

    def to_dict(self) -> Dict[str, Any]:
        s = self.snapshot()
        inp_ok, _ = self.can("desktop_input")
        scr_ok, _ = self.can("screen_sharing")
        win_ok, _ = self.can("window_management")
        brow_ok, _ = self.can("browser_bridge")
        return {
            "display_backend": s.display_backend,
            "backend_label": "X11" if s.display_backend == "x11" else "Wayland (limited input)",
            "mode": s.mode.value,
            "speech_state": s.speech_state.value,
            "stop_reason": s.stop_reason,
            "saved_desktop_consent": s.desktop_control_consent,
            "saved_screen_consent": s.screen_sharing_consent,
            "saved_browser_consent": s.browser_bridge_consent,
            "desktop_ready": s.desktop_ready,
            "desktop_control": inp_ok,
            "screen_sharing": scr_ok,
            "mouse_input": CapabilityState.READY.value if inp_ok else CapabilityState.PAUSED.value,
            "keyboard_input": CapabilityState.READY.value if inp_ok else CapabilityState.PAUSED.value,
            "screen_capture": CapabilityState.READY.value if s.screen_ready else CapabilityState.PAUSED.value,
            "screen_sharing_state": CapabilityState.READY.value if scr_ok else CapabilityState.PAUSED.value,
            "window_management": CapabilityState.READY.value if win_ok else CapabilityState.UNAVAILABLE.value,
            "workspace_management": CapabilityState.READY.value if (win_ok and s.workspace_service_ready) else CapabilityState.UNAVAILABLE.value,
            "browser_metadata": CapabilityState.READY.value if brow_ok else CapabilityState.UNAVAILABLE.value,
            "gemini_connection": CapabilityState.READY.value if s.gemini_connected else CapabilityState.PAUSED.value,
            "microphone": CapabilityState.READY.value if s.mic_ready else CapabilityState.PAUSED.value,
            "clipboard": CapabilityState.READY.value if s.clipboard_ready else CapabilityState.UNAVAILABLE.value,
            "emergency_stop": s.mode == ControlMode.STOPPED,
            "screen_lock": s.session_locked,
            "active_task_id": s.active_task_id,
            "user_takeover": s.user_takeover,
        }
