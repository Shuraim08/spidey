#!/usr/bin/env python3
"""Isolated native X11 proof of concept; does not transmit or save screen frames."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6 import QtCore, QtWidgets

from ubuntu_sky.desktop_backend import DisplayBackendKind, detect_display_backend
from ubuntu_sky.x11_backend import X11Connection, X11InputController, X11Monitor, X11ScreenCapture


def wait_until(predicate, app: QtWidgets.QApplication, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 25)
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _qt_monitor(screen) -> X11Monitor:
    geometry = screen.geometry()
    logical = (geometry.x(), geometry.y(), geometry.width(), geometry.height())
    scale = float(screen.devicePixelRatio())
    physical = (
        round(geometry.x() * scale),
        round(geometry.y() * scale),
        round(geometry.width() * scale),
        round(geometry.height() * scale),
    )
    return X11Monitor(screen.name(), logical, physical, scale)


def _clipboard_snapshot(app: QtWidgets.QApplication) -> dict[str, bytes]:
    mime = app.clipboard().mimeData()
    return {str(fmt): bytes(mime.data(fmt)) for fmt in mime.formats()}


def _restore_clipboard(app: QtWidgets.QApplication, snapshot: dict[str, bytes]) -> None:
    mime = QtCore.QMimeData()
    for fmt, data in snapshot.items():
        mime.setData(fmt, QtCore.QByteArray(data))
    app.clipboard().setMimeData(mime)


def run_checks(
    app: QtWidgets.QApplication,
    connection: X11Connection,
    input_ctrl: X11InputController,
    original_active: int,
    original_workspace: int,
    clipboard_snapshot: dict[str, bytes],
) -> tuple[dict[str, object], QtWidgets.QWidget, Optional[subprocess.Popen]]:
    window = QtWidgets.QWidget()
    window.setWindowTitle("SPIDEY X11 Native Proof")
    window.setGeometry(120, 120, 480, 300)
    layout = QtWidgets.QVBoxLayout(window)
    clicked = {"count": 0}
    button = QtWidgets.QPushButton("Native XTest click target")
    button.clicked.connect(lambda: clicked.__setitem__("count", clicked["count"] + 1))
    editor = QtWidgets.QPlainTextEdit()
    editor.setPlaceholderText("Native XTest keyboard target")
    layout.addWidget(button)
    layout.addWidget(editor)
    window.show()
    if not wait_until(lambda: bool(window.winId()), app):
        raise RuntimeError("Test window did not become visible.")
    window_id = int(window.winId())
    screen = window.screen()
    monitor = _qt_monitor(screen)

    metrics: dict[str, object] = {
        "display": connection.display_name,
        "backend": "x11",
        "screen_geometry_logical": list(monitor.logical),
        "screen_geometry_physical": list(monitor.physical),
        "screen_dpr": monitor.scale,
        "active_window_before": original_active,
        "workspace_before": original_workspace,
    }

    qt_started = time.perf_counter()
    pixmap = screen.grabWindow(0)
    metrics["qt_capture_ms"] = round((time.perf_counter() - qt_started) * 1000, 1)
    metrics["qt_capture_size"] = [pixmap.width(), pixmap.height()]
    if pixmap.isNull():
        raise RuntimeError("Qt X11 screen capture returned an empty image.")

    screen_capture = X11ScreenCapture(
        connection.display_name,
        fps=1.0,
        cursor_position=lambda: input_ctrl.cursor_position,
    )
    if screen_capture.get_latest_frame() is not None:
        raise RuntimeError("X11 screen data was captured before sharing was enabled.")
    try:
        screen_capture.capture_fresh(timeout_sec=0.1)
    except PermissionError:
        metrics["capture_off_by_default"] = True
    else:
        raise RuntimeError("On-demand capture bypassed the disabled screen-sharing state.")
    screen_capture.start()
    try:
        capture_wall_start = time.perf_counter()
        capture_cpu_start = time.process_time()
        frame = screen_capture.wait_for_frame(timeout_sec=5.0)
        capture_wall_ms = (time.perf_counter() - capture_wall_start) * 1000
        capture_cpu_ms = (time.process_time() - capture_cpu_start) * 1000
        metrics["x11_capture_ms"] = round(capture_wall_ms, 1)
        metrics["x11_capture_cpu_ms"] = round(capture_cpu_ms, 1)
        metrics["x11_capture_size"] = [frame.width, frame.height]
        metrics["cursor_physical"] = list(connection.pointer())
        fresh = screen_capture.capture_fresh(timeout_sec=5.0)
        metrics["fresh_capture"] = fresh.timestamp > frame.timestamp
        jpeg = screen_capture.get_latest_jpeg(max_width=1280, quality=75)
        if jpeg is None:
            raise RuntimeError("Fresh X11 frame could not be encoded for Gemini.")
        metrics["jpeg_size"] = [jpeg[1], jpeg[2]]
    finally:
        screen_capture.stop()
    if frame.width <= 0 or frame.height <= 0:
        raise RuntimeError("X11 capture returned an empty frame.")

    chrome_id = connection.find_class("Google-chrome") or connection.find_class("google-chrome")
    if not chrome_id:
        raise RuntimeError("No existing Chrome window was found for activation proof.")
    connection.activate_window(chrome_id)
    if not wait_until(lambda: connection.active_window() == chrome_id, app):
        raise RuntimeError("EWMH did not activate the existing Chrome window.")
    metrics["existing_chrome_activation"] = "verified"
    connection.activate_window(window_id)
    if not wait_until(lambda: connection.active_window() == window_id, app):
        raise RuntimeError("EWMH did not activate the proof window.")

    button_pos = button.mapToGlobal(button.rect().center())
    input_ctrl.click(button_pos.x(), button_pos.y(), move_duration=0.0)
    if not wait_until(lambda: clicked["count"] == 1, app):
        raise RuntimeError(
            "Native XTest click did not reach the proof button "
            f"(active={hex(connection.active_window())}, workspace={connection.current_workspace()}, "
            f"target={button_pos.x()},{button_pos.y()}, cursor={input_ctrl.cursor_position})."
        )
    text_pos = editor.mapToGlobal(editor.rect().center())
    input_ctrl.click(text_pos.x(), text_pos.y(), move_duration=0.0)
    if not wait_until(lambda: editor.hasFocus(), app):
        raise RuntimeError("Proof editor did not receive X11 pointer focus.")
    input_ctrl.press_key("x")
    if not wait_until(lambda: editor.toPlainText() == "x", app):
        raise RuntimeError("Native XTest keyboard input did not reach the proof editor.")
    metrics["xtest_click_and_keyboard"] = "verified"

    payload = "SPIDEY X11 clipboard test\nहिंदी पाठ\nاردو متن\nEnd of transfer"
    clipboard = app.clipboard()
    input_ctrl._paste_text = lambda text, cancel: (
        clipboard.setText(text),
        input_ctrl.hotkey(["ctrl", "v"]),
    )
    target: Optional[subprocess.Popen] = None
    with tempfile.TemporaryDirectory(prefix="spidey-x11-poc-") as temp_dir:
        result_path = Path(temp_dir) / "clipboard.txt"
        token = f"SPIDEY-X11-POC-{os.getpid()}"
        env = os.environ.copy()
        env["SPIDEY_X11_POC_TOKEN"] = token
        env["SPIDEY_X11_POC_RESULT"] = str(result_path)
        target_script = Path(__file__).with_name("12_x11_clipboard_target.py")
        target = subprocess.Popen(
            ["/usr/bin/python3", str(target_script)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            target_id = 0
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                app.processEvents(QtCore.QEventLoop.ProcessEventsFlag.AllEvents, 25)
                target_id = connection.find_title(token) or 0
                if target_id:
                    break
                if target.poll() is not None:
                    stderr = target.stderr.read() if target.stderr else ""
                    raise RuntimeError(f"Clipboard target process exited: {stderr}")
                time.sleep(0.01)
            if not target_id:
                raise RuntimeError("Clipboard target window did not start in five seconds.")
            connection.activate_window(target_id)
            if not wait_until(lambda: connection.active_window() == target_id, app):
                raise RuntimeError("EWMH did not focus the separate clipboard target.")
            input_ctrl.type_text(payload, cancel_event=threading.Event())
            if not wait_until(lambda: result_path.exists(), app, timeout=4.0):
                raise RuntimeError("The separate process did not receive the clipboard paste.")
            if result_path.read_text(encoding="utf-8") != payload:
                raise RuntimeError("Cross-process clipboard text did not match exactly.")
            metrics["cross_process_multilingual_clipboard"] = "verified"
        finally:
            target.terminate()
            try:
                target.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                target.kill()
                target.wait(timeout=2.0)
            if target.stderr:
                target.stderr.close()
    if clipboard.text() == payload:
        _restore_clipboard(app, clipboard_snapshot)

    workspace_count = connection.workspace_count()
    if workspace_count < 2:
        raise RuntimeError("At least two existing workspaces are required for the switch proof.")
    next_workspace = (original_workspace + 1) % workspace_count
    connection.switch_workspace(next_workspace)
    if not wait_until(lambda: connection.current_workspace() == next_workspace, app):
        raise RuntimeError("EWMH workspace switch did not verify.")
    connection.switch_workspace(original_workspace)
    if not wait_until(lambda: connection.current_workspace() == original_workspace, app):
        raise RuntimeError("EWMH failed to restore the original workspace.")
    metrics["workspace_switch_restore"] = "verified"
    return metrics, window, target


def run() -> dict[str, object]:
    display_info = detect_display_backend()
    if display_info.kind is not DisplayBackendKind.X11:
        raise RuntimeError("This proof requires a validated X11 session.")
    connection = X11Connection(display_info.display)
    original_active = connection.active_window()
    original_workspace = connection.current_workspace()
    original_cursor: Optional[Tuple[float, float]] = None
    app = QtWidgets.QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    input_ctrl: Optional[X11InputController] = None
    window: Optional[QtWidgets.QWidget] = None
    metrics: dict[str, object] = {}
    try:
        original_screen = app.primaryScreen()
        if original_screen is None:
            raise RuntimeError("Qt did not report an active X11 screen.")
        monitor = _qt_monitor(original_screen)
        clipboard_snapshot = _clipboard_snapshot(app)
        clipboard_text = app.clipboard().text()
        input_ctrl = X11InputController(connection, [monitor])
        original_cursor = input_ctrl.cursor_position
        metrics, window, _target = run_checks(
            app,
            connection,
            input_ctrl,
            original_active,
            original_workspace,
            clipboard_snapshot,
        )
        metrics["clipboard_restored"] = app.clipboard().text() == clipboard_text
        metrics["original_focus_restored"] = bool(original_active)
        return metrics
    finally:
        if input_ctrl is not None:
            if original_cursor is not None:
                try:
                    input_ctrl.move_to_raw(*original_cursor)
                except Exception as exc:
                    print(f"Could not restore the pointer: {exc}", file=sys.stderr)
            input_ctrl.close()
        if original_workspace < connection.workspace_count():
            connection.switch_workspace(original_workspace)
            wait_until(lambda: connection.current_workspace() == original_workspace, app)
        if original_active:
            connection.activate_window(original_active)
            wait_until(lambda: connection.active_window() == original_active, app)
        if window is not None:
            window.close()
        app.closeAllWindows()
        connection.close()


if __name__ == "__main__":
    print(run())
