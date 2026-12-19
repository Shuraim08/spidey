"""Compatibility alias re-exporting RuntimeState as the single authority."""

from __future__ import annotations

from typing import Any

from ubuntu_sky.runtime_state import (
    CapabilityState,
    ControlMode,
    RuntimeSnapshot as CapabilitySnapshot,
    RuntimeState,
)


class CapabilityRegistry(RuntimeState):
    """Thin alias around RuntimeState so old callers never hold a second copy."""

    def update(self, **kwargs: Any) -> CapabilitySnapshot:
        mapped: dict[str, Any] = {}
        if "saved_desktop_consent" in kwargs:
            self._desktop_control_consent = bool(kwargs["saved_desktop_consent"])
        if "saved_screen_consent" in kwargs:
            self._screen_sharing_consent = bool(kwargs["saved_screen_consent"])
        if "display_backend" in kwargs:
            mapped["display_backend"] = kwargs["display_backend"]
        if "mouse_input" in kwargs:
            mapped["input_ready"] = kwargs["mouse_input"] == CapabilityState.READY
            mapped["input_reason"] = "ready" if mapped["input_ready"] else "paused"
        if "screen_capture" in kwargs:
            mapped["screen_ready"] = kwargs["screen_capture"] == CapabilityState.READY
            mapped["screen_reason"] = "ready" if mapped["screen_ready"] else "paused"
        if "screen_sharing" in kwargs:
            mapped["screen_sharing_active"] = kwargs["screen_sharing"] == CapabilityState.READY
        if "window_management" in kwargs:
            mapped["window_service_ready"] = kwargs["window_management"] == CapabilityState.READY
        if "workspace_management" in kwargs:
            mapped["workspace_service_ready"] = kwargs["workspace_management"] == CapabilityState.READY
        if "browser_metadata" in kwargs:
            mapped["browser_bridge_ready"] = kwargs["browser_metadata"] == CapabilityState.READY
        if "gemini_connection" in kwargs:
            mapped["gemini_connected"] = kwargs["gemini_connection"] == CapabilityState.READY
        if "microphone" in kwargs:
            mapped["mic_ready"] = kwargs["microphone"] == CapabilityState.READY
        if "active_task_id" in kwargs:
            mapped["active_task_id"] = kwargs["active_task_id"]
        if kwargs.get("active_session") == CapabilityState.READY:
            with self._lock:
                if self._mode != ControlMode.STOPPED:
                    self._mode = ControlMode.RUNNING
        if kwargs.get("emergency_stop") is True:
            self.stop("emergency_stop")
        elif kwargs.get("emergency_stop") is False and self._mode == ControlMode.STOPPED:
            self.resume(by_user=True)
        return self.set_ready(**mapped)

    def to_prompt_summary(self) -> str:
        return self.render_capability_summary()


__all__ = ["CapabilityRegistry", "CapabilitySnapshot", "CapabilityState", "ControlMode", "RuntimeState"]
