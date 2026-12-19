"""SPIDEY application controller: authenticated local bridges, local-first intent router, portals, AEC, memory, and UI."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Optional, Tuple

from PySide6 import QtCore, QtGui, QtNetwork, QtWidgets

from ubuntu_sky.audio_dsp import AudioIntelligenceProcessor
from ubuntu_sky.audio_io import (
    AudioPlayback,
    MicrophoneCapture,
    PipeWireEchoCanceller,
)
from ubuntu_sky.capabilities import CapabilityRegistry, CapabilityState
from ubuntu_sky.config import APP_DIR, SkyConfig, get_log_path
from ubuntu_sky.context_manager import ContextManager
from ubuntu_sky.conversation_manager import ConversationTurnManager
from ubuntu_sky.desktop_backend import (
    DesktopInput,
    DisplayBackendInfo,
    DisplayBackendKind,
    ScreenCapture,
    detect_display_backend,
)
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import DesktopSnapshot, DesktopStateCache
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.intent_router import IntentRouter, derive_action_scope
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import (
    ActionScopeKind,
    ApprovalStore,
    GenerationCoordinator,
    MutationQueue,
    ensure_private_runtime_dir,
    verify_peer_credentials,
)
from ubuntu_sky.sound_fx import SoundEffectsPlayer
from ubuntu_sky.task_manager import PersistentTaskManager
from ubuntu_sky.theme import GnomeThemeWatcher, resolve_palette
from ubuntu_sky.ui import ConsentDialog, FloatingSkyWindow, SettingsDialog, SkyUiBridge
from ubuntu_sky.wake_word import LocalWakeWordDetector

if TYPE_CHECKING:
    from ubuntu_sky.input_ei import WaylandInputController
    from ubuntu_sky.portal import DesktopPortalSession, PortalGrants, PortalStream
    from ubuntu_sky.x11_backend import X11Connection, X11InputController, X11Monitor, X11ScreenCapture, X11WindowManager

LEGACY_IPC_SOCKET_NAME = "spidey-ubuntu-assistant-ipc"
EXTENSION_UUID = "spidey@local"


def get_control_socket_path() -> Path:
    return ensure_private_runtime_dir("spidey") / "control.sock"


def get_state_file_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir) / "spidey-state.json"
    return Path(f"/tmp/spidey-state-{os.getuid()}.json")


class QtClipboardBroker(QtCore.QObject):
    """Marshals X11 clipboard operations onto the GUI thread."""

    requested = QtCore.Signal(str, object, object)

    def __init__(self, parent: QtCore.QObject) -> None:
        super().__init__(parent)
        self.requested.connect(self._handle_request)

    def _invoke(self, operation: str, payload: object = None) -> object:
        if QtCore.QThread.currentThread() == self.thread():
            return self._perform(operation, payload)
        done = threading.Event()
        result: dict[str, object] = {}
        self.requested.emit(operation, payload, (done, result))
        if not done.wait(timeout=5.0):
            raise TimeoutError(f"X11 clipboard {operation} did not complete on the GUI thread.")
        if "error" in result:
            error = result["error"]
            raise RuntimeError(f"X11 clipboard {operation} failed: {error}") from error
        return result.get("value")

    def _perform(self, operation: str, payload: object) -> object:
        clipboard = QtWidgets.QApplication.clipboard()
        if operation == "read":
            return clipboard.text()
        if operation == "write":
            clipboard.setText(str(payload))
            if clipboard.text() != str(payload):
                raise RuntimeError("Clipboard contents did not match the requested text.")
            return None
        if operation == "snapshot":
            mime = clipboard.mimeData()
            return {str(fmt): bytes(mime.data(fmt)) for fmt in mime.formats()}
        if operation == "restore":
            mime = QtCore.QMimeData()
            for fmt, data in dict(payload or {}).items():
                mime.setData(fmt, QtCore.QByteArray(data))
            clipboard.setMimeData(mime)
            return None
        raise ValueError(f"Unsupported clipboard operation {operation!r}.")

    @QtCore.Slot(str, object, object)
    def _handle_request(self, operation: str, payload: object, state: object) -> None:
        done, result = state
        try:
            result["value"] = self._perform(operation, payload)
        except Exception as exc:
            result["error"] = exc
        finally:
            done.set()

    def read_text(self) -> str:
        return str(self._invoke("read"))

    def write_text(self, text: str) -> None:
        self._invoke("write", text)

    def snapshot(self) -> dict[str, bytes]:
        value = self._invoke("snapshot")
        return dict(value or {})

    def restore(self, snapshot: dict[str, bytes]) -> None:
        self._invoke("restore", snapshot)


def is_gnome_extension_enabled(uuid: str = EXTENSION_UUID) -> bool:
    """Checks if the native SPIDEY GNOME Shell extension is enabled to prevent duplicate tray icons."""
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
    if "gnome" not in desktop:
        return False
    if shutil.which("gnome-extensions"):
        try:
            res = subprocess.run(
                ["gnome-extensions", "info", uuid],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if res.returncode == 0 and ("Enabled: Yes" in res.stdout or "State: ACTIVE" in res.stdout or "State: ENABLED" in res.stdout):
                return True
        except Exception:
            pass
    if shutil.which("gsettings"):
        try:
            res = subprocess.run(
                ["gsettings", "get", "org.gnome.shell", "enabled-extensions"],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if res.returncode == 0 and uuid in res.stdout:
                return True
        except Exception:
            pass
    return False


def _setup_logging() -> logging.Logger:
    log_path = get_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("spidey")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        handler = RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(handler)
    return logger


def _bind_stream_to_region(
    grants: PortalGrants,
    input_ctrl: Optional[WaylandInputController],
) -> Tuple[Optional[PortalStream], Optional[Callable[[float, float], Tuple[float, float]]]]:
    """Selects portal stream and builds a validated normalized->logical mapper bound to matching EIS region."""
    if not grants.streams:
        return None, None

    stream = grants.streams[0]
    if input_ctrl is None or not input_ctrl.regions:
        return stream, None

    region = None
    if stream.mapping_id:
        for r in input_ctrl.regions:
            if r.mapping_id == stream.mapping_id:
                region = r
                break
    if region is None:
        sx, sy = stream.position
        for r in input_ctrl.regions:
            if r.x <= sx < r.x + r.width and r.y <= sy < r.y + r.height:
                region = r
                break
    if region is None:
        if len(input_ctrl.regions) == 1:
            region = input_ctrl.regions[0]
        else:
            from ubuntu_sky.portal import PortalError

            raise PortalError("Cannot map selected ScreenCast stream uniquely to an EIS display region.")

    rx, ry, rw, rh = region.x, region.y, region.width, region.height

    def _map_norm(nx: float, ny: float) -> Tuple[float, float]:
        cx = max(0.0, min(1000.0, float(nx)))
        cy = max(0.0, min(1000.0, float(ny)))
        px = min(float(rx + max(0, rw - 1)), max(float(rx), rx + (cx / 1000.0) * rw))
        py = min(float(ry + max(0, rh - 1)), max(float(ry), ry + (cy / 1000.0) * rh))
        return (px, py)

    return stream, _map_norm


class SpideyApp(QtCore.QObject):
    """Coordinates local desktop/browser bridges, dormant wake-word, portals, AEC audio, memory, Gemini Live, and UI."""

    def __init__(
        self,
        qt_app: QtWidgets.QApplication,
        display_info: Optional[DisplayBackendInfo] = None,
    ) -> None:
        super().__init__()
        self.qt_app = qt_app
        self.display_info = display_info or detect_display_backend()
        self.x11_connection: Optional[X11Connection] = None
        self.x11_window_manager: Optional[X11WindowManager] = None
        if self.display_info.kind is DisplayBackendKind.X11:
            from ubuntu_sky.x11_backend import X11Connection, X11WindowManager

            self.x11_connection = X11Connection(self.display_info.display)
            self.x11_window_manager = X11WindowManager(self.x11_connection)
        self.clipboard_broker = (
            QtClipboardBroker(self)
            if self.display_info.kind is DisplayBackendKind.X11
            else None
        )
        self.log = _setup_logging()
        self.cfg = SkyConfig.load()
        self.memory = MemoryStore()
        self.task_manager = PersistentTaskManager(self.memory)
        self.task_manager.is_temporary = lambda: bool(self.cfg.temporary_mode)
        self.context_manager = ContextManager(self.memory, self.task_manager)
        self.conversation_manager = ConversationTurnManager(
            base_eot_ms=self.cfg.end_of_speech_delay_ms,
            adaptive_eot=self.cfg.adaptive_eot_enabled,
        )

        # Shared Phase 3/Consolidation security, execution generation, approval, and single runtime state authority
        self.coordinator = GenerationCoordinator()
        self.runtime_state = RuntimeState(
            self.display_info.kind.value,
            coordinator=self.coordinator,
            desktop_control_consent=bool(self.cfg.allow_desktop_control),
            screen_sharing_consent=bool(self.cfg.screen_stream_on_start),
            browser_bridge_consent=bool(self.cfg.allow_browser_bridge),
            window_service_ready=bool(self.x11_window_manager is not None),
            workspace_service_ready=bool(self.x11_window_manager is not None),
            mode=ControlMode.RUNNING,
        )
        self.capabilities = self.runtime_state
        self.approvals = ApprovalStore()
        self.mutation_queue = MutationQueue(self.coordinator, maxsize=16)
        self.desktop_state = DesktopStateCache()
        self.desktop_bridge = DesktopBridgeServer(
            state_cache=self.desktop_state,
            on_snapshot=self._on_desktop_snapshot,
            on_connection_changed=self._on_bridge_connection_changed,
        )
        try:
            self.desktop_bridge.start()
        except Exception as exc:
            self.log.warning("Desktop bridge startup error: %s", exc)

        self.router = IntentRouter(
            self.desktop_bridge,
            self.coordinator,
            task_manager=self.task_manager,
            native_desktop=self.x11_window_manager,
            runtime_state=self.runtime_state,
        )

        # Startup 15-day rolling retention cleanup & unfinished task checkpoint recovery
        cleanup_res = self.memory.run_retention_cleanup(retention_days=self.cfg.retention_days, vacuum=True)
        self.cfg.last_cleanup_ts = time.time()
        self.cfg.save()
        if any(cleanup_res.values()):
            self.log.info("Startup retention cleanup: %s", cleanup_res)

        self._recovered_task = self.task_manager.mark_startup_recovery()
        self.current_session_id: Optional[int] = (
            None if self.cfg.temporary_mode else self.memory.create_session("New Conversation")
        )
        self._current_state = "local_only" if self.cfg.local_only_mode else "dormant"
        self._state_file = get_state_file_path()
        self._last_locked = False
        self._pending_first_texts: list[str] = []

        self.bridge = SkyUiBridge()
        run_cmd = f'"{APP_DIR / "run.sh"}" --activate'
        self.window = FloatingSkyWindow(self.cfg, self.bridge, memory=self.memory, run_cmd=run_cmd)
        self.window.apply_motion_prefs()

        self.aec = PipeWireEchoCanceller()
        self.dsp = AudioIntelligenceProcessor(
            mic_sensitivity=self.cfg.mic_sensitivity,
            noise_suppression=self.cfg.noise_suppression,
            interruption_sensitivity=self.cfg.interruption_sensitivity,
            end_of_speech_delay_ms=self.cfg.end_of_speech_delay_ms,
            pre_roll_ms=self.cfg.pre_roll_ms,
            on_diag=self.conversation_manager.diagnostics.record,
        )
        self.wake_detector = LocalWakeWordDetector(
            sensitivity=self.cfg.wake_word_sensitivity,
            on_wake=lambda: self.bridge.wake_detected.emit(),
        )
        self.wake_detector.load()

        # Always keep a local executor available for typed navigation/guidance/STOP without Live
        self.executor: Optional[DesktopActionExecutor] = self._make_executor(input_ctrl=None, screen_cap=None)

        self.portal: Optional[DesktopPortalSession] = None
        self.screen_cap: Optional[ScreenCapture] = None
        self.input_ctrl: Optional[DesktopInput] = None
        self.mic: Optional[MicrophoneCapture] = None
        self.dormant_mic: Optional[MicrophoneCapture] = None
        self.speaker: Optional[AudioPlayback] = None
        self.sfx = SoundEffectsPlayer(
            enabled=self.cfg.sfx_enabled,
            volume=self.cfg.sfx_volume,
        )
        self.live: Optional[GeminiLiveSessionManager] = None

        self._preview_timer = QtCore.QTimer(self)
        self._preview_timer.timeout.connect(self._refresh_preview)

        self._inactivity_timer = QtCore.QTimer(self)
        self._inactivity_timer.setInterval(5000)
        self._inactivity_timer.timeout.connect(self._check_inactivity)

        self._retention_timer = QtCore.QTimer(self)
        self._retention_timer.setInterval(6 * 3600 * 1000)
        self._retention_timer.timeout.connect(self._run_periodic_retention)
        self._retention_timer.start()

        self._pip_debounce = QtCore.QTimer(self)
        self._pip_debounce.setSingleShot(True)
        self._pip_debounce.setInterval(380)
        self._pip_debounce.timeout.connect(self._auto_switch_pip)

        self._theme_watcher = GnomeThemeWatcher(self._on_gnome_theme_changed)
        self._theme_watcher.start()

        self._ipc_server = QtNetwork.QLocalServer(self)
        self._setup_ipc()
        self._setup_tray()

        self.window.connect_requested.connect(self.start_session)
        self.window.disconnect_requested.connect(self.sleep_session)
        self.window.mic_toggled.connect(self._on_mic_toggled)
        self.window.screen_toggled.connect(self._on_screen_toggled)
        self.window.control_toggled.connect(self._on_control_toggled)
        self.window.stop_requested.connect(self._on_emergency_stop)
        self.window.text_submitted.connect(self._on_text_submitted)
        self.window.settings_updated.connect(self._on_settings_updated)
        self.window.new_conversation_requested.connect(self._on_new_conversation)
        self.window.session_selected.connect(self._on_load_session)
        self.window.session_deleted.connect(self._on_delete_session)

        self.bridge.wake_detected.connect(self._on_wake_triggered)
        self.bridge.transcript_received.connect(self._persist_transcript)
        self.bridge.status_changed.connect(self._on_bridge_status_for_panel)
        self.qt_app.applicationStateChanged.connect(self._on_app_state_changed)
        self.qt_app.aboutToQuit.connect(self.shutdown)

        self._write_state_file(running=True)

    def _make_executor(
        self,
        *,
        input_ctrl: Optional[DesktopInput],
        screen_cap: Optional[ScreenCapture],
        stream_to_logical: Optional[Callable[[float, float], Tuple[float, float]]] = None,
    ) -> DesktopActionExecutor:
        return DesktopActionExecutor(
            input_ctrl,
            screen_cap,
            task_manager=self.task_manager,
            bridge=self.desktop_bridge,
            router=self.router,
            coordinator=self.coordinator,
            approvals=self.approvals,
            mutation_queue=self.mutation_queue,
            runtime_state=self.runtime_state,
            allow_legacy_terminal_tool=self.cfg.allow_legacy_terminal_tool,
            require_confirm_consequential=self.cfg.require_confirm_consequential,
            max_tool_calls_per_turn=self.cfg.max_tool_calls_per_turn,
            action_speed=self.cfg.action_speed,
            stream_to_logical=stream_to_logical,
            confirm_callback=self._confirm_from_worker,
            on_action=self._on_tool_action,
            on_pause_notice=lambda msg: self.bridge.transcript_received.emit("spidey", msg),
            clipboard_read=self.clipboard_broker.read_text if self.clipboard_broker else None,
            is_temporary=lambda: bool(self.cfg.temporary_mode),
            clipboard_write=self.clipboard_broker.write_text if self.clipboard_broker else None,
            screen_bounds=self._logical_screen_bounds(),
        )

    def _logical_screen_bounds(self) -> Tuple[int, int, int, int]:
        screens = self.qt_app.screens()
        if not screens:
            return (0, 0, 0, 0)
        geometries = [screen.geometry() for screen in screens]
        left = min(rect.x() for rect in geometries)
        top = min(rect.y() for rect in geometries)
        right = max(rect.x() + rect.width() for rect in geometries)
        bottom = max(rect.y() + rect.height() for rect in geometries)
        return left, top, right - left, bottom - top

    def _x11_monitor_layout(self) -> list[X11Monitor]:
        from ubuntu_sky.x11_backend import X11Monitor

        monitors = []
        for screen in self.qt_app.screens():
            geometry = screen.geometry()
            scale = float(screen.devicePixelRatio())
            logical = (geometry.x(), geometry.y(), geometry.width(), geometry.height())
            physical = (
                round(geometry.x() * scale),
                round(geometry.y() * scale),
                round(geometry.width() * scale),
                round(geometry.height() * scale),
            )
            monitors.append(X11Monitor(screen.name(), logical, physical, scale))
        if not monitors:
            raise RuntimeError("Qt reports no active X11 monitor geometry.")
        return monitors

    def _new_x11_input(self) -> X11InputController:
        if self.x11_connection is None:
            raise RuntimeError("The X11 display connection is unavailable.")
        from ubuntu_sky.x11_backend import X11InputController

        return X11InputController(
            self.x11_connection,
            self._x11_monitor_layout(),
            paste_text=self._paste_x11_text,
        )

    def _new_x11_screen_capture(self) -> X11ScreenCapture:
        if self.x11_connection is None:
            raise RuntimeError("The X11 display connection is unavailable.")
        from ubuntu_sky.x11_backend import X11ScreenCapture

        return X11ScreenCapture(
            self.x11_connection.display_name,
            fps=self.cfg.screen_fps,
            cursor_position=lambda: tuple(
                float(value) for value in self.x11_connection.pointer()
            ),
        )

    def _focused_window_class(self) -> str:
        try:
            conn = self.x11_connection
            win = conn.active_window() if conn is not None else 0
            return " ".join(conn.window_class(win)) if win else ""
        except Exception:
            return ""

    def _paste_x11_text(self, text: str, cancel_event: Any) -> None:
        from ubuntu_sky.x11_backend import paste_chord_for

        if self.clipboard_broker is None or self.input_ctrl is None:
            raise RuntimeError("X11 clipboard typing is unavailable without an active input controller.")
        snapshot = self.clipboard_broker.snapshot()
        try:
            self.clipboard_broker.write_text(text)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Text input cancelled before paste.")
            # Terminals treat Ctrl+V as "insert next key literally" (Enter then shows as ^M);
            # they paste with Ctrl+Shift+V.
            self.input_ctrl.hotkey(paste_chord_for(self._focused_window_class()))
            deadline = time.monotonic() + 0.75
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise InterruptedError("Text input cancelled during clipboard paste.")
                time.sleep(0.025)
        finally:
            if self.clipboard_broker.read_text() == text:
                self.clipboard_broker.restore(snapshot)

    def _on_bridge_connection_changed(self, desktop_connected: bool, browser_connected: bool) -> None:
        win_ready = bool(desktop_connected or self.x11_window_manager is not None)
        self.runtime_state.set_ready(
            window_service_ready=win_ready,
            workspace_service_ready=win_ready,
            browser_bridge_ready=bool(browser_connected),
        )

    def _on_desktop_snapshot(self, snap: DesktopSnapshot) -> None:
        self.runtime_state.set_ready(session_locked=bool(snap.locked))
        if snap.locked and not self._last_locked:
            self._last_locked = True
            # Screen lock -> PAUSED (not STOPPED); unlock ends this pause below.
            if self.executor:
                self.executor.pause("screen_locked")
            else:
                self.runtime_state.pause("screen_locked", cancel_pending=True)
                self.mutation_queue.cancel_and_drain("screen_locked")
                self.approvals.revoke_all()
                if self.task_manager:
                    self.task_manager.pause_active_task("screen_locked")
        elif not snap.locked and self._last_locked:
            self._last_locked = False
            # The lock paused control; unlocking ends that pause (a STOP stays a STOP).
            # The interrupted task itself stays paused until the user says continue.
            cur = self.runtime_state.snapshot()
            if cur.mode == ControlMode.PAUSED and cur.stop_reason == "screen_locked":
                self.runtime_state.resume(by_user=False, reason="unlocked")

    def _sync_capabilities(self, running: bool = True) -> None:
        active_task = self.task_manager.get_active_task() if self.task_manager else None
        win_ready = bool(self.desktop_bridge.desktop_connected or self.x11_window_manager is not None)
        self.runtime_state.set_ready(
            display_backend=self.display_info.kind.value,
            input_ready=bool(self.input_ctrl is not None),
            input_reason="ready" if self.input_ctrl is not None else "session inactive",
            screen_ready=bool(self.screen_cap is not None),
            screen_reason="ready" if self.screen_cap is not None else "session inactive",
            screen_sharing_active=bool(self.screen_cap is not None and self.window.screen_btn.isChecked()),
            window_service_ready=win_ready,
            workspace_service_ready=win_ready,
            browser_bridge_ready=bool(self.desktop_bridge.browser_connected),
            gemini_connected=bool(running and self.live is not None and self.live.is_connected),
            mic_ready=bool(running and self.mic is not None and self.window.mic_btn.isChecked()),
            active_task_id=active_task.task_id if active_task else None,
        )

    def _write_state_file(self, running: bool = True) -> None:
        self._sync_capabilities(running=running)
        caps = self.runtime_state.to_dict()
        payload = {
            "running": running,
            "pid": os.getpid() if running else None,
            "state": self._current_state if running else "offline",
            "mic_muted": not self.window.mic_btn.isChecked() if running else False,
            "mode": self.window._mode if running else "pill",
            "model": self.cfg.model,
            "local_only": self.cfg.local_only_mode,
            "display_backend": caps["display_backend"],
            "backend_label": caps["backend_label"],
            "desktop_ready": caps["desktop_ready"],
            "desktop_control": caps["desktop_control"],
            "screen_sharing": caps["screen_sharing"],
            "capabilities": caps,
            "ts": time.time(),
        }
        try:
            self.window.update_capability_strip(payload["capabilities"])
            t = self.task_manager.get_active_task() if self.task_manager else None
            if t and t.status in ("executing", "paused", "awaiting_confirmation", "planning"):
                done_n = len(t.completed_steps or [])
                tot_n = max(len(t.plan or []), done_n + len(t.pending_steps or []), 1)
                self.window.update_task_banner(f"Active Task ({t.status} · {done_n}/{tot_n}): {t.objective}")
            else:
                self.window.update_task_banner("")
        except Exception:
            pass
        tmp = self._state_file.with_suffix(".tmp")
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._state_file)
        except Exception:
            pass

    @QtCore.Slot(str, str)
    def _on_bridge_status_for_panel(self, state: str, _msg: str) -> None:
        self._current_state = state
        self._write_state_file(running=True)

    def _setup_ipc(self) -> None:
        sock_path = get_control_socket_path()
        if sock_path.is_symlink():
            raise PermissionError(f"Refusing symlinked control socket: {sock_path}")
        if sock_path.exists():
            # Never remove a live owned instance's socket blindly
            probe = _try_signal_existing_instance("status")
            if probe is not None:
                return
            try:
                st = sock_path.lstat()
                if st.st_uid != os.getuid():
                    raise PermissionError(f"Refusing control socket owned by UID {st.st_uid}")
                sock_path.unlink()
            except FileNotFoundError:
                pass

        self._ipc_server.setSocketOptions(QtNetwork.QLocalServer.SocketOption.UserAccessOption)
        if self._ipc_server.listen(str(sock_path)):
            try:
                os.chmod(sock_path, 0o600)
            except OSError:
                pass
            self._ipc_server.newConnection.connect(self._handle_ipc_connection)

    def _handle_ipc_connection(self) -> None:
        conn = self._ipc_server.nextPendingConnection()
        if not conn:
            return

        def _read() -> None:
            raw = bytes(conn.readAll()).decode("utf-8", errors="ignore").strip()
            reply = self._dispatch_ipc_command(raw)
            try:
                conn.write((reply + "\n").encode("utf-8"))
                conn.flush()
                conn.waitForBytesWritten(150)
            except Exception:
                pass
            conn.close()

        conn.readyRead.connect(_read)

    def _dispatch_ipc_command(self, cmd: str) -> str:
        raw = cmd.strip()
        lower = raw.lower()
        if lower in ("status", "ping"):
            self._sync_capabilities(running=True)
            caps = self.runtime_state.to_dict()
            return json.dumps(
                {
                    "running": True,
                    "pid": os.getpid(),
                    "state": self._current_state,
                    "mic_muted": not self.window.mic_btn.isChecked(),
                    "mode": self.window._mode,
                    "model": self.cfg.model,
                    "local_only": self.cfg.local_only_mode,
                    "display_backend": caps["display_backend"],
                    "backend_label": caps["backend_label"],
                    "desktop_ready": caps["desktop_ready"],
                    "desktop_control": caps["desktop_control"],
                    "screen_sharing": caps["screen_sharing"],
                    "desktop_bridge": self.desktop_bridge.desktop_connected,
                    "browser_bridge": self.desktop_bridge.browser_connected,
                    "capabilities": caps,
                }
            )
        if lower.startswith("local:"):
            # Plain direct local desktop command (works offline without Gemini/mic/capture)
            query = raw.split(":", 1)[1].strip()
            if self.runtime_state.snapshot().mode == ControlMode.STOPPED:
                return json.dumps({"status": "stopped", "message": "I'm stopped — say resume to continue."})
            turn_id = self.coordinator.begin_user_turn(clear_stop=False)
            scope = derive_action_scope(query, turn_id=turn_id)
            tok = self.coordinator.make_token(turn_id=turn_id, timeout_sec=3.0)
            out = self.router.try_handle_locally(query, scope, tok)
            if out and out.handled_locally:
                return json.dumps(out.result)
            return json.dumps({"status": "unsupported", "message": "Command requires conversational execution."})
        if lower in ("open", "restore", "show"):
            self.window.showNormal()
            self.window.set_interface_mode("pill")
            self.window.raise_()
            self.window.activateWindow()
            return "ok:opened"
        if lower == "toggle":
            if self.window.isVisible() and not self.window.isMinimized():
                self.window.showMinimized()
                return "ok:minimized"
            self.window.showNormal()
            self.window.set_interface_mode("pill")
            self.window.raise_()
            self.window.activateWindow()
            return "ok:opened"
        if lower in ("activate", "start_voice", "voice", "wake"):
            self.window.showNormal()
            self.window.set_interface_mode("pill")
            self.window.raise_()
            if self.live is None and not self.cfg.local_only_mode:
                QtCore.QTimer.singleShot(50, self.start_session)
            return "ok:voice"
        if lower in ("mute", "toggle_mute"):
            self.window.mic_btn.toggle()
            return f"ok:muted={not self.window.mic_btn.isChecked()}"
        if lower in ("stop", "stop_task"):
            self._on_emergency_stop()
            return "ok:stopped"
        if lower in ("resume", "resume_task"):
            if self.live is not None and hasattr(self.live, "resume_after_stop"):
                self.live.resume_after_stop()
            elif self.executor is not None:
                self.executor.clear_interrupt()
            else:
                self.runtime_state.resume(by_user=True)
            return "ok:resumed"
        if lower == "history":
            self.window.showNormal()
            self.window.open_history_drawer()
            self.window.raise_()
            self.window.activateWindow()
            return "ok:history"
        if lower == "settings":
            self.window.showNormal()
            self.window.raise_()
            QtCore.QTimer.singleShot(50, self.window.open_settings_dialog)
            return "ok:settings"
        if lower == "quit":
            QtCore.QTimer.singleShot(30, self.qt_app.quit)
            return "ok:quitting"
        return f"error:unknown_command:{lower}"

    def _setup_tray(self) -> None:
        self.tray: Optional[QtWidgets.QSystemTrayIcon] = None
        if is_gnome_extension_enabled():
            return
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon_path = APP_DIR / "assets" / "spidey-icon.svg"
        icon = QtGui.QIcon(str(icon_path)) if icon_path.exists() else self.qt_app.windowIcon()
        tray = QtWidgets.QSystemTrayIcon(icon, self)
        tray.setToolTip("SPIDEY · Ubuntu Wayland Assistant")
        menu = QtWidgets.QMenu()
        menu.addAction("Open SPIDEY", lambda: self._dispatch_ipc_command("open"))
        menu.addAction("Start voice conversation", lambda: self._dispatch_ipc_command("start_voice"))
        menu.addAction("Mute microphone", lambda: self._dispatch_ipc_command("toggle_mute"))
        menu.addAction("Stop current task", lambda: self._dispatch_ipc_command("stop_task"))
        menu.addAction("Conversation history", lambda: self._dispatch_ipc_command("history"))
        menu.addAction("Settings", lambda: self._dispatch_ipc_command("settings"))
        menu.addSeparator()
        menu.addAction("Quit SPIDEY", self.qt_app.quit)
        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: self._dispatch_ipc_command("open")
            if reason == QtWidgets.QSystemTrayIcon.ActivationReason.Trigger
            else None
        )
        tray.show()
        self.tray = tray

    def show(self) -> None:
        self.window.show()
        self.window.append_feed(
            "system",
            "SPIDEY ready on Ubuntu 24.04 GNOME Wayland. Say 'Spidey', press Ctrl+Alt+Space, or click Wake.",
        )
        if self._recovered_task is not None:
            self.window.append_feed(
                "system",
                f"Unfinished task checkpoint restored ({self._recovered_task.status}): {self._recovered_task.objective}. Say 'Continue' or 'Where were we?' to resume.",
            )
        self._start_dormant_listener()

    def _start_dormant_listener(self) -> None:
        if self.live is not None or self.cfg.local_only_mode:
            if self.cfg.local_only_mode:
                self.bridge.status_changed.emit("local_only", "Local-only · Offline")
            return
        if not self.cfg.wake_word_enabled or not self.wake_detector.is_available:
            self.bridge.status_changed.emit("dormant", "Dormant · Click Wake")
            return
        if self.dormant_mic is not None:
            return
        self.wake_detector.set_sensitivity(self.cfg.wake_word_sensitivity)
        self.wake_detector.set_enabled(self.window.mic_btn.isChecked())
        self.dormant_mic = MicrophoneCapture(
            device=self.cfg.mic_device or None,
            on_audio=self._on_dormant_pcm,
        )
        try:
            self.dormant_mic.set_muted(not self.window.mic_btn.isChecked())
            self.dormant_mic.start()
            self.bridge.status_changed.emit("dormant", "Dormant · Say 'Spidey'")
        except Exception as exc:
            self.log.warning("Dormant wake listener failed: %s", exc)
            self.dormant_mic = None
            self.bridge.status_changed.emit("dormant", "Dormant · Click Wake")

    def _stop_dormant_listener(self) -> None:
        self.wake_detector.set_enabled(False)
        if self.dormant_mic is not None:
            self.dormant_mic.stop()
            self.dormant_mic = None

    def _on_dormant_pcm(self, pcm_bytes: bytes, level: float) -> None:
        self.bridge.mic_level_changed.emit(level * 0.4)
        if pcm_bytes and self.cfg.wake_word_enabled:
            self.wake_detector.process_pcm(pcm_bytes)

    @QtCore.Slot()
    def _on_wake_triggered(self) -> None:
        if self.live is None and not self.cfg.local_only_mode:
            self.log.info("Local 'Spidey' wake word detected.")
            for core in (self.window.orb, self.window.pip_core, self.window.mini_core):
                core.trigger_activation_emphasis()
            self.start_session()

    def _on_gnome_theme_changed(self, _is_dark: bool) -> None:
        if self.cfg.theme_mode == "auto":
            QtCore.QTimer.singleShot(
                0, lambda: self.window.apply_palette(resolve_palette("auto"))
            )

    def _on_app_state_changed(self, state: QtCore.Qt.ApplicationState) -> None:
        if not self.cfg.pip_auto_switch:
            return
        if state == QtCore.Qt.ApplicationState.ApplicationInactive:
            self._pip_debounce.start()
        elif state == QtCore.Qt.ApplicationState.ApplicationActive:
            self._pip_debounce.stop()

    def _auto_switch_pip(self) -> None:
        if (
            self.cfg.pip_auto_switch
            and self.live is not None
            and self.window._mode == "pill"
            and QtWidgets.QApplication.activeModalWidget() is None
        ):
            self.window.set_interface_mode("pip", save=False)
            self._write_state_file(running=True)

    def _confirm_from_worker(self, title: str, detail: str) -> bool:
        self.sfx.play("permission")
        done = threading.Event()
        self.coordinator.register_blocker(done)
        result_box = {"approved": False}
        try:
            self.bridge.confirm_requested.emit(title, detail, result_box, done)
            done.wait(timeout=120.0)
        finally:
            self.coordinator.unregister_blocker(done)
        if self.coordinator.stopped:
            return False
        return bool(result_box.get("approved", False))

    @QtCore.Slot()
    def start_session(self) -> None:
        if self.live is not None:
            return
        if self.cfg.local_only_mode:
            self.window.append_feed("system", "Local-only mode is active; cloud Gemini Live session will not start.")
            return

        if not self.cfg.resolved_api_key():
            dlg = SettingsDialog(
                self.cfg,
                self.memory,
                self.bridge,
                self.window._palette,
                f'"{APP_DIR / "run.sh"}" --activate',
                self.window,
            )
            dlg.exec()
            if not self.cfg.resolved_api_key():
                self.bridge.error_received.emit("Gemini API key required before waking SPIDEY.")
                return

        needs_consent = (
            self.display_info.kind is DisplayBackendKind.WAYLAND
            and not self.cfg.portal_restore_token
        ) or (
            self.display_info.kind is DisplayBackendKind.X11
            and not self.cfg.x11_control_consent
        )
        if needs_consent:
            consent = ConsentDialog(
                self.cfg,
                self.window._palette,
                self.window,
                backend_name=self.display_info.kind.value,
            )
            if consent.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                self.bridge.status_changed.emit("dormant", "Consent cancelled")
                return
            self.cfg.allow_desktop_control = consent.chk_control.isChecked()
            self.cfg.require_confirm_consequential = consent.chk_confirm.isChecked()
            if self.display_info.kind is DisplayBackendKind.X11:
                self.cfg.x11_control_consent = consent.chk_control.isChecked()
            self.cfg.save()
            if self.cfg.allow_desktop_control:
                self.runtime_state.grant("desktop_input")
            else:
                self.runtime_state.revoke("desktop_input")
            self.window.ctrl_btn.setChecked(self.cfg.allow_desktop_control)

        self._stop_dormant_listener()
        self.runtime_state.resume(by_user=True)
        self.bridge.status_changed.emit("connecting", "Preparing session...")
        self.qt_app.processEvents()

        want_screencast = bool(self.window.screen_btn.isChecked())
        want_control = bool(self.cfg.allow_desktop_control)
        portal: Optional[DesktopPortalSession] = None
        screen_cap: Optional[ScreenCapture] = None
        input_ctrl: Optional[DesktopInput] = None
        stream_mapper: Optional[Callable[[float, float], Tuple[float, float]]] = None

        try:
            if self.display_info.kind is DisplayBackendKind.X11:
                if want_control:
                    input_ctrl = self._new_x11_input()
                    self.input_ctrl = input_ctrl
                    self.runtime_state.set_ready(input_ready=True, input_reason="ready")
                else:
                    self.runtime_state.set_ready(input_ready=False, input_reason="Desktop control disabled")
                if want_screencast:
                    screen_cap = self._new_x11_screen_capture()
                    self.screen_cap = screen_cap
                    screen_cap.start()
                    screen_cap.wait_for_frame(timeout_sec=5.0)
                    self.runtime_state.set_ready(screen_ready=True, screen_sharing_active=True, screen_reason="ready")
                else:
                    self.runtime_state.set_ready(screen_ready=False, screen_sharing_active=False, screen_reason="disabled")
            else:
                from ubuntu_sky.input_ei import WaylandInputController
                from ubuntu_sky.portal import DesktopPortalSession
                from ubuntu_sky.screen_pipewire import PipeWireScreenCapture

                if want_screencast or want_control:
                    portal = DesktopPortalSession()
                    self.portal = portal
                    grants = portal.open(
                        screencast=want_screencast,
                        remote_desktop=want_control,
                        restore_token=self.cfg.portal_restore_token,
                        timeout_sec=90.0,
                    )
                    if grants.restore_token:
                        self.cfg.portal_restore_token = grants.restore_token
                        self.cfg.save()

                    if want_control and grants.eis_fd is not None:
                        eis_fd = grants.eis_fd
                        grants.eis_fd = None
                        input_ctrl = WaylandInputController(eis_fd)
                        self.input_ctrl = input_ctrl
                        input_ctrl.start(timeout_sec=5.0)
                        self.runtime_state.set_ready(input_ready=True, input_reason="ready")
                    else:
                        self.runtime_state.set_ready(
                            input_ready=False,
                            input_reason="RemoteDesktop grant unavailable" if want_control else "Desktop control disabled",
                        )

                    if want_screencast and grants.pipewire_fd is not None:
                        stream, stream_mapper = _bind_stream_to_region(grants, input_ctrl)
                        if stream is not None:
                            screen_cap = PipeWireScreenCapture(grants.pipewire_fd, stream.node_id)
                            self.screen_cap = screen_cap
                            screen_cap.start()
                            screen_cap.wait_for_frame(timeout_sec=5.0)
                            self.runtime_state.set_ready(screen_ready=True, screen_sharing_active=True, screen_reason="ready")
                        else:
                            self.runtime_state.set_ready(screen_ready=False, screen_sharing_active=False, screen_reason="ScreenCast returned no stream")

            aec_active = False
            if self.cfg.echo_cancellation:
                aec_active = self.aec.start(
                    source_master=self.cfg.mic_device,
                    sink_master=self.cfg.speaker_device,
                    noise_suppression=self.cfg.noise_suppression,
                )
            mic_dev = self.aec.source_name if aec_active else (self.cfg.mic_device or None)
            spk_dev = self.aec.sink_name if aec_active else (self.cfg.speaker_device or None)

            speaker = AudioPlayback(
                device=spk_dev,
                on_level=lambda lvl: self.bridge.spk_level_changed.emit(lvl),
                on_underrun=lambda detail: self.conversation_manager.diagnostics.record("playback_buffer_underrun", detail),
            )
            speaker.start()
            self.sfx.speaker = speaker
            self.sfx.enabled = self.cfg.sfx_enabled
            self.sfx.volume = self.cfg.sfx_volume
            self.sfx.play("activation")
            for core in (self.window.orb, self.window.pip_core, self.window.mini_core):
                core.trigger_activation_emphasis()

            self.dsp.update_settings(
                mic_sensitivity=self.cfg.mic_sensitivity,
                noise_suppression=self.cfg.noise_suppression,
                interruption_sensitivity=self.cfg.interruption_sensitivity,
                end_of_speech_delay_ms=self.cfg.end_of_speech_delay_ms,
                pre_roll_ms=self.cfg.pre_roll_ms,
            )
            self.dsp.reset()

            executor = self._make_executor(
                input_ctrl=input_ctrl,
                screen_cap=screen_cap,
                stream_to_logical=stream_mapper,
            )

            mic = MicrophoneCapture(
                device=mic_dev,
                processor=self.dsp,
                playback_state_provider=speaker.playback_state,
                on_audio=lambda b, l: self._on_active_mic_level(b, l),
                on_vad_event=lambda r: self.live.handle_vad_event(r) if self.live else None,
            )

            provider = None
            if (self.cfg.ai_provider or "gemini").lower() != "gemini":
                from ubuntu_sky.ai_providers import create_provider
                from ubuntu_sky.local_voice_pipeline import LocalVoicePipelineManager

                provider = create_provider(self.cfg)
                if provider is not None and (self.cfg.ai_provider == "ollama" or self.cfg.resolved_provider_api_key()):
                    live = LocalVoicePipelineManager(
                        self.cfg,
                        provider,
                        executor,
                        screen_cap,
                        mic,
                        speaker,
                        coordinator=self.coordinator,
                        conversation_manager=self.conversation_manager,
                        context_manager=self.context_manager,
                        task_manager=self.task_manager,
                        runtime_state=self.runtime_state,
                        backend_name=self.display_info.kind.value,
                        on_status=lambda st, msg: self.bridge.status_changed.emit(st, msg),
                        on_transcript=lambda r, t: self.bridge.transcript_received.emit(r, t),
                        on_mic_level=lambda l: self.bridge.mic_level_changed.emit(l),
                        on_spk_level=lambda l: self.bridge.spk_level_changed.emit(l),
                        on_speech_state=lambda s: self.bridge.speech_state_changed.emit(s),
                        on_error=self._on_live_error,
                    )
                else:
                    self.log.warning("Provider %s missing credentials; falling back to Gemini Live.", self.cfg.ai_provider)
                    provider = None

            if provider is None:
                live = GeminiLiveSessionManager(
                self.cfg,
                executor,
                screen_cap,
                mic,
                speaker,
                coordinator=self.coordinator,
                conversation_manager=self.conversation_manager,
                context_manager=self.context_manager,
                task_manager=self.task_manager,
                memory_context_provider=self.memory.retrieve_relevant_context,
                runtime_state=self.runtime_state,
                on_status=lambda st, msg: self.bridge.status_changed.emit(st, msg),
                on_transcript=lambda r, t: self.bridge.transcript_received.emit(r, t),
                on_mic_level=lambda l: self.bridge.mic_level_changed.emit(l),
                on_spk_level=lambda l: self.bridge.spk_level_changed.emit(l),
                on_speech_state=lambda s: self.bridge.speech_state_changed.emit(s),
                on_error=self._on_live_error,
                backend_name=self.display_info.kind.value,
                on_budget_alert=lambda mins: QtCore.QTimer.singleShot(
                    0,
                    lambda: self.window.append_feed(
                        "system",
                        f"Session budget notice: active Live session reached {mins:.1f} min.",
                    ),
                ),
            )

            self.portal = portal
            self.screen_cap = screen_cap
            self.input_ctrl = input_ctrl
            self.speaker = speaker
            self.executor = executor
            self.mic = mic
            self.live = live

            mic.set_muted(not self.window.mic_btn.isChecked())
            mic.start()
            live.set_mic_muted(not self.window.mic_btn.isChecked())
            live.set_screen_streaming(want_screencast and screen_cap is not None)
            self._sync_capabilities(running=True)
            live.start()
            if want_screencast and screen_cap is not None:
                self._preview_timer.start(1000)
            self._inactivity_timer.start()
            self.sfx.play("connected")
            input_state = input_ctrl.readiness_snapshot if input_ctrl else "disabled"
            self.log.info(
                "SPIDEY active session started (AEC=%s, model=%s, screen=%s, input=%s).",
                aec_active,
                self.cfg.model,
                want_screencast,
                input_state,
            )

            # Flush any queued initial typed requests that arrived while session was initializing
            if self._pending_first_texts:
                pending = list(self._pending_first_texts)
                self._pending_first_texts.clear()
                for txt in pending:
                    QtCore.QTimer.singleShot(250, lambda t=txt: self.live.send_text(t) if self.live else None)

        except Exception as exc:
            self.sfx.play("error")
            self.log.exception("SPIDEY startup failed")
            self.bridge.error_received.emit(f"Startup failed: {exc}")
            self.sleep_session(play_chime=False)

    def _on_active_mic_level(self, _pcm: bytes, level: float) -> None:
        self.bridge.mic_level_changed.emit(level)

    def _on_tool_action(
        self,
        kind: str,
        summary: str,
        _x: Optional[float],
        _y: Optional[float],
        status: str = "verified",
    ) -> None:
        self.bridge.action_logged.emit(kind, f"{summary} ({status})")
        self.memory.log_task(
            self.current_session_id,
            kind,
            summary,
            status,
            temporary=self.cfg.temporary_mode,
        )

    def _on_live_error(self, message: str) -> None:
        self.log.error("Gemini Live error: %s", message)
        self.sfx.play("error")
        self.bridge.error_received.emit(message)

    @QtCore.Slot(str, str)
    def _persist_transcript(self, role: str, text: str) -> None:
        if self.cfg.temporary_mode:
            return
        if self.current_session_id is None:
            self.current_session_id = self.memory.create_session("New Conversation")
        self.memory.append_message(self.current_session_id, role, text, temporary=False)
        summary = self.context_manager.get_rolling_summary()
        if summary:
            self.memory.update_session_summary(self.current_session_id, summary)
        self.bridge.history_dirty.emit()

    def _run_periodic_retention(self) -> None:
        active_audio = bool(self.live is not None and (self.speaker and self.speaker.playback_state()[0]))
        res = self.memory.run_retention_cleanup(
            retention_days=self.cfg.retention_days,
            vacuum=(not active_audio),
        )
        self.cfg.last_cleanup_ts = time.time()
        self.cfg.save()
        if any(res.values()):
            self.log.info("Periodic retention cleanup: %s", res)
            self.bridge.history_dirty.emit()

    def _check_inactivity(self) -> None:
        if self.live is None:
            return
        timeout = max(20, int(self.cfg.inactivity_timeout_sec))
        idle_for = time.monotonic() - self.live.last_user_activity_at
        if idle_for >= timeout and not self.speaker.playback_state()[0]:
            self.log.info("Inactivity timeout (%ds); entering dormant sleep mode.", timeout)
            self.window.append_feed("system", "Entering dormant mode due to inactivity.")
            self.sleep_session(play_chime=True)

    @QtCore.Slot()
    def _refresh_preview(self) -> None:
        if self.screen_cap is None or not self.window.screen_btn.isChecked():
            return
        jpeg = self.screen_cap.get_latest_jpeg(max_width=400, quality=65)
        if jpeg is not None:
            self.bridge.preview_updated.emit(jpeg[0])

    @QtCore.Slot(bool)
    def _on_mic_toggled(self, enabled: bool) -> None:
        if self.mic is not None:
            self.mic.set_muted(not enabled)
        if self.live is not None:
            self.live.set_mic_muted(not enabled)
        if self.dormant_mic is not None:
            self.dormant_mic.set_muted(not enabled)
            self.wake_detector.set_enabled(enabled and self.cfg.wake_word_enabled)
        self._write_state_file(running=True)

    @QtCore.Slot(bool)
    def _on_screen_toggled(self, enabled: bool) -> None:
        self.cfg.screen_stream_on_start = bool(enabled)
        self.cfg.save()
        if enabled:
            self.runtime_state.grant("screen_sharing")
        else:
            self.runtime_state.revoke("screen_sharing")
        if self.live is not None:
            self.live.set_screen_streaming(enabled)
        if not enabled:
            self._preview_timer.stop()
            self.coordinator.bump_sharing()
            if self.screen_cap is not None:
                self.screen_cap.stop()
                self.screen_cap = None
            if self.executor is not None:
                self.executor.screen_cap = None
            self.runtime_state.set_ready(screen_ready=False, screen_sharing_active=False, screen_reason="disabled")
        else:
            if self.live is not None and self.screen_cap is None:
                try:
                    if self.display_info.kind is DisplayBackendKind.X11:
                        screen_cap = self._new_x11_screen_capture()
                        screen_cap.start()
                        screen_cap.wait_for_frame(timeout_sec=5.0)
                        self.screen_cap = screen_cap
                        mapper = None
                    elif self.portal and self.portal.grants and self.portal.grants.pipewire_fd is not None:
                        from ubuntu_sky.screen_pipewire import PipeWireScreenCapture

                        stream, mapper = _bind_stream_to_region(self.portal.grants, self.input_ctrl)
                        if stream is None:
                            raise RuntimeError("The Wayland ScreenCast portal returned no screen stream.")
                        screen_cap = PipeWireScreenCapture(self.portal.grants.pipewire_fd, stream.node_id)
                        screen_cap.start()
                        screen_cap.wait_for_frame(timeout_sec=5.0)
                        self.screen_cap = screen_cap
                    else:
                        raise RuntimeError("The active backend has no authorized screen-capture source.")
                    if self.executor:
                        self.executor.screen_cap = self.screen_cap
                        self.executor.stream_to_logical = mapper
                    self.live.screen_cap = self.screen_cap
                    self.live.set_screen_streaming(True)
                    self.runtime_state.set_ready(screen_ready=True, screen_sharing_active=True, screen_reason="ready")
                    self._preview_timer.start(1000)
                except Exception as exc:
                    self.log.exception("Could not enable screen sharing.")
                    self.runtime_state.revoke("screen_sharing")
                    self.runtime_state.set_ready(screen_ready=False, screen_sharing_active=False, screen_reason=str(exc))
                    self.bridge.error_received.emit(f"Screen sharing could not start: {exc}")
                    if self.live:
                        self.live.set_screen_streaming(False)
                    self.window.screen_btn.setChecked(False)
        self._write_state_file(running=True)

    @QtCore.Slot(bool)
    def _on_control_toggled(self, enabled: bool) -> None:
        self.cfg.allow_desktop_control = bool(enabled)
        if self.display_info.kind is DisplayBackendKind.X11 and enabled:
            self.cfg.x11_control_consent = True
        self.cfg.save()
        if enabled:
            self.runtime_state.grant("desktop_input")
        else:
            self.runtime_state.revoke("desktop_input")
            self.mutation_queue.cancel_and_drain("desktop_control_disabled")
            self.approvals.revoke_all()
        if self.display_info.kind is not DisplayBackendKind.X11 or self.live is None:
            self._write_state_file(running=True)
            return
        if enabled and self.input_ctrl is None:
            try:
                input_ctrl = self._new_x11_input()
                self.input_ctrl = input_ctrl
                if self.executor is not None:
                    self.executor.input_ctrl = input_ctrl
                    self.executor.clear_interrupt()
                else:
                    self.runtime_state.set_ready(input_ready=True, input_reason="ready")
            except Exception as exc:
                self.log.exception("Could not enable X11 desktop input.")
                self.cfg.allow_desktop_control = False
                self.runtime_state.revoke("desktop_input")
                self.runtime_state.set_ready(input_ready=False, input_reason=str(exc))
                self.bridge.error_received.emit(f"Desktop control could not start: {exc}")
                self.window.ctrl_btn.setChecked(False)
        elif not enabled and self.input_ctrl is not None:
            self.input_ctrl.close()
            self.input_ctrl = None
            if self.executor is not None:
                self.executor.input_ctrl = None
            self.runtime_state.set_ready(input_ready=False, input_reason="Desktop control disabled")
        self._write_state_file(running=True)

    @QtCore.Slot()
    def _on_emergency_stop(self) -> None:
        if self.desktop_bridge.desktop_connected:
            threading.Thread(
                target=lambda: self.desktop_bridge.request_desktop("guide", {"action": "clear_all"}, timeout_sec=0.5),
                daemon=True,
            ).start()
        if self.live is not None:
            self.live.emergency_stop()
        elif self.executor is not None:
            self.executor.interrupt("emergency_stop")
        if self.speaker is not None:
            self.speaker.flush()

    @QtCore.Slot(str)
    def _on_text_submitted(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        turn_id = self.coordinator.begin_user_turn(clear_stop=False)
        scope = derive_action_scope(clean, turn_id=turn_id)

        if re.fullmatch(r"(?:(?:hey\s+)?spidey[,\s]+)?(?:please\s+)?(?:resume|continue)[.!]?", clean, re.I):
            # Typed resume is an explicit user action, with or without a live session
            # (live test D2: it used to be refused with "say resume to continue").
            if self.live is not None:
                self.live.resume_after_stop()
            else:
                self.runtime_state.resume(by_user=True)
                if self.executor is not None:
                    self.executor.clear_interrupt()
            self.window.append_feed("spidey", "Resumed.")
            if self.live is None:
                return
            self.live.send_text(clean)       # let SPIDEY continue the interrupted task
            return

        if (
            self.runtime_state.snapshot().mode == ControlMode.STOPPED
            and scope.kind not in (ActionScopeKind.STOP_ONLY, ActionScopeKind.LOCAL_QUERY, ActionScopeKind.CHAT_ONLY)
        ):
            self.window.append_feed("spidey", "I'm stopped — say resume to continue.")
            return

        # Route deterministic local desktop/browser/query/stop commands BEFORE starting Gemini/portals/mic!
        if scope.kind in (
            ActionScopeKind.STOP_ONLY,
            ActionScopeKind.LOCAL_QUERY,
            ActionScopeKind.SWITCH_ONLY,
            ActionScopeKind.BROWSER_TAB_ONLY,
            ActionScopeKind.WORKSPACE_NAV,
            ActionScopeKind.CREATE_WORKSPACE,
            ActionScopeKind.OPEN_APP,
            ActionScopeKind.OPEN_NEW_WINDOW,
        ):
            tok = self.coordinator.make_token(turn_id=turn_id, timeout_sec=4.0)
            outcome = self.router.try_handle_locally(clean, scope, tok)
            if outcome and outcome.handled_locally:
                if outcome.reply_text and not outcome.silent:
                    self.window.append_feed("spidey", outcome.reply_text)
                if not self.cfg.temporary_mode:
                    if self.current_session_id is None:
                        self.current_session_id = self.memory.create_session("New Conversation")
                    self.memory.append_message(self.current_session_id, "user", clean, temporary=False)
                    if outcome.reply_text:
                        self.memory.append_message(self.current_session_id, "spidey", outcome.reply_text, temporary=False)
                return

        if self.cfg.local_only_mode:
            self.window.append_feed(
                "spidey",
                "Local-only mode is enabled: I can switch windows, workspaces, and paired tabs offline. Turn off Local-only mode in Settings to chat with Gemini.",
            )
            return

        if self.live is None:
            self._pending_first_texts.append(clean)
            self.start_session()
            return
        self.live.send_text(clean)

    @QtCore.Slot()
    def _on_new_conversation(self) -> None:
        self.window.feed.clear()
        if not self.cfg.temporary_mode:
            self.current_session_id = self.memory.create_session("New Conversation")
            self.bridge.history_dirty.emit()
        self.window.append_feed("system", "Started a fresh conversation.")

    @QtCore.Slot(int)
    def _on_load_session(self, session_id: int) -> None:
        self.current_session_id = session_id
        self.window.feed.clear()
        for msg in self.memory.get_session_messages(session_id):
            self.window.append_feed(msg.role, msg.content)

    @QtCore.Slot(int)
    def _on_delete_session(self, session_id: int) -> None:
        self.memory.delete_session(session_id)
        if self.current_session_id == session_id:
            self.current_session_id = None if self.cfg.temporary_mode else self.memory.create_session()
            self.window.feed.clear()

    @QtCore.Slot()
    def _on_settings_updated(self) -> None:
        self.dsp.update_settings(
            mic_sensitivity=self.cfg.mic_sensitivity,
            noise_suppression=self.cfg.noise_suppression,
            interruption_sensitivity=self.cfg.interruption_sensitivity,
            end_of_speech_delay_ms=self.cfg.end_of_speech_delay_ms,
            pre_roll_ms=self.cfg.pre_roll_ms,
        )
        self.conversation_manager.update_settings(
            base_eot_ms=self.cfg.end_of_speech_delay_ms,
            adaptive_eot=self.cfg.adaptive_eot_enabled,
        )
        self.sfx.enabled = self.cfg.sfx_enabled
        self.sfx.volume = self.cfg.sfx_volume
        self.wake_detector.set_sensitivity(self.cfg.wake_word_sensitivity)
        self._on_control_toggled(self.cfg.allow_desktop_control)
        if self.cfg.allow_browser_bridge:
            self.runtime_state.grant("browser_bridge")
        else:
            self.runtime_state.revoke("browser_bridge")
        if self.executor is not None:
            self.executor.require_confirm_consequential = self.cfg.require_confirm_consequential
            self.executor.action_speed = self.cfg.action_speed
            self.executor.set_local_only(self.cfg.local_only_mode)

        if self.cfg.local_only_mode:
            self._stop_dormant_listener()
            if self.live is not None:
                self.sleep_session(play_chime=False)
            self.bridge.status_changed.emit("local_only", "Local-only · Offline")
        elif self.live is None:
            self._stop_dormant_listener()
            self._start_dormant_listener()
        self._write_state_file(running=True)

    @QtCore.Slot()
    def sleep_session(self, play_chime: bool = True) -> None:
        self._preview_timer.stop()
        self._inactivity_timer.stop()
        self.runtime_state.pause("sleep_session", cancel_pending=True)
        self.mutation_queue.cancel_and_drain("sleep_session")
        self.approvals.revoke_all()
        if play_chime and self.speaker is not None:
            self.sfx.play("sleep")
            time.sleep(0.28)
        if self.live is not None:
            self.live.stop()
            self.live = None
        if self.mic is not None:
            self.mic.stop()
            self.mic = None
        if self.speaker is not None:
            self.speaker.stop()
            self.speaker = None
        self.sfx.speaker = None
        self.aec.stop()
        if self.screen_cap is not None:
            self.screen_cap.stop()
            self.screen_cap = None
        if self.input_ctrl is not None:
            self.input_ctrl.close()
            self.input_ctrl = None
        if self.portal is not None:
            self.portal.close()
            self.portal = None
        self.runtime_state.set_ready(
            input_ready=False,
            input_reason="session inactive",
            screen_ready=False,
            screen_reason="session inactive",
            screen_sharing_active=False,
            gemini_connected=False,
            mic_ready=False,
        )
        if self.executor is not None and getattr(self.executor, "_unsub_runtime_state", None):
            try:
                self.executor._unsub_runtime_state()
                self.executor._unsub_runtime_state = None
            except Exception:
                pass
        self.executor = self._make_executor(input_ctrl=None, screen_cap=None)
        self._start_dormant_listener()

    @QtCore.Slot()
    def shutdown(self) -> None:
        self._retention_timer.stop()
        self._theme_watcher.stop()
        self._stop_dormant_listener()
        self.sleep_session(play_chime=False)
        self.desktop_bridge.stop()
        if self.x11_connection is not None:
            self.x11_connection.close()
            self.x11_connection = None
        self.mutation_queue.close()
        self._current_state = "offline"
        self._write_state_file(running=False)
        self.memory.close()
        if self._ipc_server.isListening():
            self._ipc_server.close()
        try:
            sock_p = get_control_socket_path()
            if sock_p.exists():
                sock_p.unlink()
        except OSError:
            pass


def _try_signal_existing_instance(cmd: str) -> Optional[str]:
    candidates = []
    try:
        candidates.append(str(get_control_socket_path()))
    except Exception:
        pass
    candidates.append(LEGACY_IPC_SOCKET_NAME)

    for target in candidates:
        sock = QtNetwork.QLocalSocket()
        sock.connectToServer(target)
        if sock.waitForConnected(250):
            sock.write(cmd.encode("utf-8"))
            sock.flush()
            sock.waitForBytesWritten(250)
            if sock.waitForReadyRead(400):
                resp = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip()
            else:
                resp = "ok"
            sock.disconnectFromServer()
            return resp
    return None


def main() -> int:
    args = [a.lower() for a in sys.argv[1:]]
    ipc_cmd = "open"
    post_launch_cmd: Optional[str] = None
    if "--toggle" in args:
        ipc_cmd = "toggle"
        post_launch_cmd = "open"
    elif "--activate" in args or "--voice" in args:
        ipc_cmd = "start_voice"
        post_launch_cmd = "start_voice"
    elif "--history" in args:
        ipc_cmd = "history"
        post_launch_cmd = "history"
    elif "--settings" in args:
        ipc_cmd = "settings"
        post_launch_cmd = "settings"
    elif "--mute" in args:
        ipc_cmd = "toggle_mute"
        post_launch_cmd = "toggle_mute"
    elif "--stop" in args:
        ipc_cmd = "stop_task"
    elif "--quit" in args:
        ipc_cmd = "quit"

    try:
        display_info = detect_display_backend()
    except RuntimeError as exc:
        print(f"SPIDEY could not connect to the active display server: {exc}", file=sys.stderr)
        return 1
    if display_info.kind is DisplayBackendKind.X11:
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    qt_app = QtWidgets.QApplication(sys.argv)
    qt_app.setApplicationName("SPIDEY")
    qt_app.setDesktopFileName("spidey")

    resp = _try_signal_existing_instance(ipc_cmd)
    if resp is not None:
        return 0
    if ipc_cmd in ("quit", "stop_task"):
        return 0

    icon_path = APP_DIR / "assets" / "spidey-icon.svg"
    if icon_path.exists():
        qt_app.setWindowIcon(QtGui.QIcon(str(icon_path)))

    controller = SpideyApp(qt_app, display_info=display_info)
    controller.show()
    if post_launch_cmd:
        QtCore.QTimer.singleShot(180, lambda: controller._dispatch_ipc_command(post_launch_cmd))
    return qt_app.exec()


UbuntuSkyApp = SpideyApp


if __name__ == "__main__":
    raise SystemExit(main())
