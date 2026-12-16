from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from PIL import Image

from ubuntu_sky.desktop_backend import DisplayBackendKind, detect_display_backend
from ubuntu_sky.x11_backend import (
    X11InputController,
    X11Monitor,
    X11ScreenCapture,
    X11WindowManager,
)


class FakeX11Connection:
    display_name = ":test"

    def __init__(self) -> None:
        self.pointer_position = (20, 40)
        self.motion_events: list[tuple[int, int]] = []
        self.button_events: list[tuple[int, bool]] = []
        self.key_events: list[tuple[int, bool]] = []

    def pointer(self) -> tuple[int, int]:
        return self.pointer_position

    def fake_motion(self, x: int, y: int) -> None:
        self.pointer_position = (x, y)
        self.motion_events.append((x, y))

    def fake_relative_motion(self, dx: int, dy: int) -> None:
        self.pointer_position = (self.pointer_position[0] + dx, self.pointer_position[1] + dy)

    def fake_button(self, button: int, pressed: bool) -> None:
        self.button_events.append((button, pressed))

    def keysym(self, name: str) -> int:
        return sum(name.encode("utf-8"))

    def keycode(self, keysym: int) -> int:
        return keysym + 100

    def fake_keycode(self, keycode: int, pressed: bool) -> None:
        self.key_events.append((keycode, pressed))


def _input_controller(paste_text=None) -> tuple[X11InputController, FakeX11Connection]:
    connection = FakeX11Connection()
    monitor = X11Monitor(
        "test",
        logical=(0, 0, 400, 300),
        physical=(0, 0, 800, 600),
        scale=2.0,
    )
    return X11InputController(connection, [monitor], paste_text=paste_text), connection


def test_display_detection_uses_session_type_and_validates_x11(monkeypatch) -> None:
    created = []

    class FakeConnection:
        def __init__(self, display: str) -> None:
            created.append(display)

        def close(self) -> None:
            created.append("closed")

    monkeypatch.setattr("ubuntu_sky.x11_backend.X11Connection", FakeConnection)
    info = detect_display_backend({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":77"})
    assert info.kind is DisplayBackendKind.X11
    assert info.display == ":77"
    assert created == [":77", "closed"]
    with pytest.raises(RuntimeError, match="DISPLAY is unset"):
        detect_display_backend({"XDG_SESSION_TYPE": "x11"})


def test_wayland_detection_connects_to_the_declared_socket(tmp_path) -> None:
    socket_path = tmp_path / "wayland-test"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(socket_path))
    server.listen(1)
    accepted = threading.Event()

    def accept_one() -> None:
        connection, _address = server.accept()
        connection.close()
        accepted.set()

    thread = threading.Thread(target=accept_one, daemon=True)
    thread.start()
    info = detect_display_backend(
        {
            "XDG_SESSION_TYPE": "wayland",
            "XDG_RUNTIME_DIR": str(tmp_path),
            "WAYLAND_DISPLAY": str(socket_path),
        }
    )
    thread.join(timeout=1.0)
    server.close()
    assert accepted.is_set()
    assert info.kind is DisplayBackendKind.WAYLAND
    assert info.display == str(socket_path)


def test_x11_application_import_does_not_load_wayland_control_modules() -> None:
    code = (
        "import sys; import ubuntu_sky.app; "
        "blocked = {'ubuntu_sky.portal', 'ubuntu_sky.input_ei', 'ubuntu_sky.screen_pipewire'}; "
        "loaded = blocked.intersection(sys.modules); "
        "print(','.join(sorted(loaded))); "
        "raise SystemExit(bool(loaded))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "XDG_SESSION_TYPE": "x11"},
        timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout == "\n"


def test_x11_input_scales_clicks_scrolls_shortcuts_and_unicode_text() -> None:
    typed: list[str] = []
    controller, connection = _input_controller(lambda text, _cancel: typed.append(text))

    controller.move_smooth(100, 50, duration=0)
    assert connection.motion_events[-1] == (200, 100)
    controller.click(120, 60, button="right", move_duration=0)
    assert (3, True) in connection.button_events
    assert connection.button_events[-1] == (3, False)
    controller.scroll(dx=-1, dy=1)
    assert (6, True) in connection.button_events
    assert (5, True) in connection.button_events
    controller.hotkey(["ctrl", "shift", "l"])
    pressed_keycodes = [code for code, pressed in connection.key_events if pressed]
    released_keycodes = [code for code, pressed in connection.key_events if not pressed]
    assert pressed_keycodes == released_keycodes[::-1]

    payload = "हिंदी\nاردو"
    assert controller.type_text(payload) == len(payload)
    assert typed == [payload]
    controller.close()


def test_emergency_cancellation_releases_held_buttons_and_keys() -> None:
    controller, connection = _input_controller()
    controller._key_event("ctrl", True)
    controller._button_event(1, True)

    controller.release_all()
    assert connection.key_events[-1][1] is False
    assert connection.button_events[-1] == (1, False)
    with pytest.raises(InterruptedError, match="cancelled"):
        controller.hotkey(["ctrl", "c"])
    controller.clear_cancellation()
    controller.hotkey(["ctrl", "c"])
    controller.close()


def test_x11_capture_is_off_until_enabled_and_returns_fresh_jpeg(monkeypatch) -> None:
    frame = Image.new("RGB", (64, 32), color=(12, 34, 56))
    monkeypatch.setattr("PIL.ImageGrab.grab", lambda **_kwargs: frame.copy())
    capture = X11ScreenCapture(":test", fps=5, cursor_position=lambda: (4.0, 8.0))

    assert capture.get_latest_frame() is None
    with pytest.raises(PermissionError, match="disabled"):
        capture.capture_fresh(timeout_sec=0.01)

    capture.start()
    try:
        first = capture.wait_for_frame(timeout_sec=1.0)
        fresh = capture.capture_fresh(timeout_sec=1.0)
        encoded = capture.get_latest_jpeg(max_width=32, quality=70)
        assert first.width == 64 and first.height == 32
        assert fresh.timestamp > first.timestamp
        assert fresh.cursor_position == (4.0, 8.0)
        assert encoded is not None
        assert encoded[1:3] == (32, 16)
        assert encoded[3:] == (64, 32)
    finally:
        capture.stop()

    assert capture.get_latest_frame() is None


class FakeWindowConnection:
    display_name = ":test"

    def __init__(self) -> None:
        self.active = 100
        self.workspace = 1
        self.window_workspaces = {100: 0, 101: 1}

    def workspace_count(self) -> int:
        return 3

    def current_workspace(self) -> int:
        return self.workspace

    def active_window(self) -> int:
        return self.active

    def client_windows(self) -> list[int]:
        return [100, 101]

    def property32(self, window: int, name: str) -> list[int]:
        if name == "_NET_WM_DESKTOP":
            return [self.window_workspaces[window]]
        return []

    def atom(self, _name: str) -> int:
        return 1

    def window_class(self, window: int) -> tuple[str, str]:
        return ("calculator", "Calculator") if window == 100 else ("chrome", "Google Chrome")

    def window_title(self, window: int) -> str:
        return "Calculator" if window == 100 else "Browser"

    def activate_window(self, window: int) -> None:
        self.workspace = self.window_workspaces[window]
        self.active = window

    def switch_workspace(self, workspace: int) -> None:
        self.workspace = workspace

    def move_window_to_workspace(self, window: int, workspace: int) -> None:
        self.window_workspaces[window] = workspace


def test_x11_window_manager_snapshots_and_verifies_ewmh_actions(monkeypatch) -> None:
    import ubuntu_sky.x11_backend as x11_backend

    connection = FakeWindowConnection()
    manager = X11WindowManager(connection)
    monkeypatch.setattr(manager, "_session_locked", lambda: False)
    monkeypatch.setattr(
        x11_backend,
        "installed_desktop_entries",
        lambda: {
            "org.gnome.Calculator.desktop": (Path("/tmp/calculator.desktop"), "calculator"),
            "google-chrome.desktop": (Path("/tmp/chrome.desktop"), "google chrome"),
        },
    )

    snapshot = manager.snapshot()
    assert snapshot.active_ws_number == 1
    assert snapshot.workspaces[1].active
    assert snapshot.windows[0].id == "100"
    assert snapshot.windows[0].app_id == "org.gnome.Calculator.desktop"
    assert snapshot.windows[0].title == "Calculator"

    assert manager.activate_window("101")["status"] == "verified"
    assert connection.active == 101
    assert manager.switch_workspace(2)["status"] == "verified"
    assert manager.move_window_to_workspace("101", 2)["status"] == "verified"
    assert connection.window_workspaces[101] == 2
    assert manager.switch_workspace(8)["status"] == "not_found"


def test_x11_window_manager_fails_closed_when_session_is_locked(monkeypatch) -> None:
    manager = X11WindowManager(FakeWindowConnection())
    monkeypatch.setattr(manager, "_session_locked", lambda: True)
    assert manager.snapshot().locked
    assert manager.activate_window("100")["status"] == "denied"
    assert manager.switch_workspace(2)["status"] == "denied"


def test_intent_router_uses_ewmh_when_the_shell_bridge_is_offline(monkeypatch) -> None:
    import ubuntu_sky.x11_backend as x11_backend
    from ubuntu_sky.desktop_bridge import DesktopBridgeServer
    from ubuntu_sky.intent_router import IntentRouter
    from ubuntu_sky.security import GenerationCoordinator

    manager = X11WindowManager(FakeWindowConnection())
    monkeypatch.setattr(manager, "_session_locked", lambda: False)
    monkeypatch.setattr(
        x11_backend,
        "installed_desktop_entries",
        lambda: {
            "org.gnome.Calculator.desktop": (Path("/tmp/calculator.desktop"), "calculator"),
            "google-chrome.desktop": (Path("/tmp/chrome.desktop"), "google chrome"),
        },
    )
    router = IntentRouter(
        DesktopBridgeServer(enforce_shell_dbus_pid=False),
        GenerationCoordinator(),
        native_desktop=manager,
    )

    result = router.switch_to_application(app_query="google chrome")
    assert result["status"] == "verified"
    assert result["candidate"]
    snapshot, error = router._fresh_snapshot(None)
    assert error is None
    assert snapshot is not None and snapshot.focus == "101"
    assert router.switch_workspace(2)["status"] == "verified"
