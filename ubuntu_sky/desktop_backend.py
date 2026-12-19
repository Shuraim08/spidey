"""Backend-neutral desktop interfaces and validated display-server selection."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional, Protocol, Tuple


class DisplayBackendKind(str, Enum):
    X11 = "x11"
    WAYLAND = "wayland"


@dataclass(frozen=True)
class DisplayBackendInfo:
    kind: DisplayBackendKind
    display: str


@dataclass
class CapturedFrame:
    image: Any
    width: int
    height: int
    timestamp: float
    cursor_position: Optional[Tuple[float, float]] = None


class ForegroundChanged(RuntimeError):
    """Yield this foreground action for a fresh observation. Keep the task alive."""


class DesktopInput(Protocol):
    @property
    def logical_bounds(self) -> Tuple[int, int, int, int]: ...

    @property
    def cursor_position(self) -> Tuple[float, float]: ...

    def move_relative(self, dx: float, dy: float) -> None: ...

    def move_smooth(self, x: float, y: float, duration: float = 0.25, steps: int = 24, cancel_event=None) -> bool: ...

    def click(self, x=None, y=None, button: str = "left", clicks: int = 1, move_duration: float = 0.22, cancel_event=None) -> None: ...

    def drag(self, x1: float, y1: float, x2: float, y2: float, button: str = "left", duration: float = 0.35, cancel_event=None) -> None: ...

    def scroll(self, dx: float = 0.0, dy: float = 0.0, x=None, y=None, steps: int = 8, cancel_event=None) -> None: ...

    def type_text(self, text: str, char_delay: float = 0.018, cancel_event=None) -> int: ...

    def press_key(self, key_name: str, hold_sec: float = 0.02) -> None: ...

    def hotkey(self, keys: list[str]) -> None: ...

    @property
    def readiness_snapshot(self) -> dict[str, str]: ...

    def close(self) -> None: ...


class ScreenCapture(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...

    def wait_for_frame(self, timeout_sec: float = 5.0) -> CapturedFrame: ...

    def get_latest_frame(self) -> Optional[CapturedFrame]: ...

    def get_latest_jpeg(self, max_width: int = 1280, quality: int = 75): ...

    def clear_cached_frame(self) -> None: ...


class DesktopWindowManager(Protocol):
    def snapshot(self): ...

    def activate_window(self, handle: str) -> dict[str, Any]: ...

    def switch_workspace(self, number: int) -> dict[str, Any]: ...

    def move_window_to_workspace(self, handle: str, number: int, *, follow: bool = False) -> dict[str, Any]: ...


class DesktopBackend(Protocol):
    info: DisplayBackendInfo
    input_controller: Optional[DesktopInput]
    screen_capture: Optional[ScreenCapture]
    window_manager: Optional[DesktopWindowManager]


def detect_display_backend(env: Optional[dict[str, str]] = None) -> DisplayBackendInfo:
    """Selects X11 or Wayland from XDG_SESSION_TYPE and validates a live display connection."""
    variables = os.environ if env is None else env
    session_type = variables.get("XDG_SESSION_TYPE", "").strip().lower()
    if session_type == DisplayBackendKind.X11.value:
        display = variables.get("DISPLAY", "").strip()
        if not display:
            raise RuntimeError("XDG_SESSION_TYPE is x11 but DISPLAY is unset.")
        from ubuntu_sky.x11_backend import X11Connection

        connection = X11Connection(display)
        connection.close()
        return DisplayBackendInfo(DisplayBackendKind.X11, display)

    if session_type == DisplayBackendKind.WAYLAND.value:
        runtime_dir = variables.get("XDG_RUNTIME_DIR", "").strip()
        wayland_display = variables.get("WAYLAND_DISPLAY", "").strip()
        if not runtime_dir or not wayland_display:
            raise RuntimeError("XDG_SESSION_TYPE is wayland but the Wayland display socket is unavailable.")
        socket_path = wayland_display if os.path.isabs(wayland_display) else os.path.join(runtime_dir, wayland_display)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as display_socket:
                display_socket.settimeout(1.0)
                display_socket.connect(socket_path)
        except OSError as exc:
            raise RuntimeError(f"Could not connect to the active Wayland display socket: {exc}") from exc
        return DisplayBackendInfo(DisplayBackendKind.WAYLAND, socket_path)

    raise RuntimeError(
        f"Unsupported or unset XDG_SESSION_TYPE {session_type!r}; SPIDEY supports validated X11 and Wayland sessions."
    )


PasteText = Callable[[str, Any], None]
