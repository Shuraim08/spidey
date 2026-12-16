"""Single authoritative runtime capability & authorization registry for SPIDEY."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class CapabilityState(str, Enum):
    CONFIGURED = "configured"
    INITIALIZING = "initializing"
    READY = "ready"
    UNAVAILABLE = "unavailable"
    DENIED = "denied"
    PAUSED = "paused"
    FAILED = "failed"


@dataclass
class CapabilitySnapshot:
    display_backend: str = "x11"
    saved_desktop_consent: bool = True
    saved_screen_consent: bool = True
    active_session: CapabilityState = CapabilityState.PAUSED
    screen_capture: CapabilityState = CapabilityState.PAUSED
    screen_sharing: CapabilityState = CapabilityState.PAUSED
    mouse_input: CapabilityState = CapabilityState.PAUSED
    keyboard_input: CapabilityState = CapabilityState.PAUSED
    clipboard: CapabilityState = CapabilityState.READY
    window_management: CapabilityState = CapabilityState.READY
    workspace_management: CapabilityState = CapabilityState.READY
    browser_metadata: CapabilityState = CapabilityState.UNAVAILABLE
    gemini_connection: CapabilityState = CapabilityState.PAUSED
    microphone: CapabilityState = CapabilityState.PAUSED
    emergency_stop: bool = False
    screen_lock: bool = False
    active_task_id: Optional[str] = None
    user_takeover: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


class CapabilityRegistry:
    """Thread-safe single source of truth shared by App, GeminiLive, Executor, UI, and CLI."""

    def __init__(self, display_backend: str = "x11") -> None:
        self._lock = threading.RLock()
        self._snap = CapabilitySnapshot(display_backend=display_backend)

    def update(self, **kwargs: Any) -> CapabilitySnapshot:
        with self._lock:
            for k, v in kwargs.items():
                if hasattr(self._snap, k):
                    setattr(self._snap, k, v)
            return self.snapshot()

    def snapshot(self) -> CapabilitySnapshot:
        with self._lock:
            return CapabilitySnapshot(**vars(self._snap))

    def to_dict(self) -> Dict[str, Any]:
        s = self.snapshot()
        return {
            "display_backend": s.display_backend,
            "saved_desktop_consent": s.saved_desktop_consent,
            "saved_screen_consent": s.saved_screen_consent,
            "active_session": s.active_session.value,
            "screen_capture": s.screen_capture.value,
            "screen_sharing": s.screen_sharing.value,
            "mouse_input": s.mouse_input.value,
            "keyboard_input": s.keyboard_input.value,
            "clipboard": s.clipboard.value,
            "window_management": s.window_management.value,
            "workspace_management": s.workspace_management.value,
            "browser_metadata": s.browser_metadata.value,
            "gemini_connection": s.gemini_connection.value,
            "microphone": s.microphone.value,
            "emergency_stop": s.emergency_stop,
            "screen_lock": s.screen_lock,
            "active_task_id": s.active_task_id,
            "user_takeover": s.user_takeover,
        }

    def to_prompt_summary(self) -> str:
        s = self.snapshot()
        input_ready = s.mouse_input == CapabilityState.READY and s.keyboard_input == CapabilityState.READY and not s.emergency_stop and not s.screen_lock
        screen_ready = s.screen_sharing == CapabilityState.READY and s.screen_capture == CapabilityState.READY
        win_ready = s.window_management == CapabilityState.READY
        brow_ready = s.browser_metadata == CapabilityState.READY
        return (
            "Active Desktop Runtime:\n"
            f"- Display backend: {s.display_backend}.\n"
            f"- Desktop input (mouse & keyboard): {'authorized and ready' if input_ready else ('paused by emergency stop' if s.emergency_stop else s.mouse_input.value)}.\n"
            f"- Screen sharing: {'enabled and streaming' if screen_ready else 'disabled; do not claim screen visibility'}.\n"
            f"- Window & workspace management: {'ready' if win_ready else s.window_management.value}.\n"
            f"- Chrome tab bridge: {'connected' if brow_ready else 'optional/disconnected (native X11 visual mouse/keyboard & screenshots are fully active)'}.\n"
            f"- Clipboard: {s.clipboard.value}."
        )
