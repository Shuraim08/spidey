"""Native X11 input, window-manager messages, and opt-in desktop capture."""

from __future__ import annotations

import ctypes
import ctypes.util
import io
import logging
import math
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence, Tuple

from ubuntu_sky.desktop_backend import CapturedFrame, ForegroundChanged, PasteText
from ubuntu_sky.desktop_state import (
    DesktopSnapshot,
    RunningAppInfo,
    WindowInfo,
    WorkspaceInfo,
    installed_desktop_entries,
)

log = logging.getLogger("spidey.x11")


class _IdleInfo(ctypes.Structure):
    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int),
                ("kind", ctypes.c_int), ("til_or_since", ctypes.c_ulong),
                ("idle", ctypes.c_ulong), ("event_mask", ctypes.c_ulong)]


class _ClientMessageData(ctypes.Union):
    _fields_ = [
        ("b", ctypes.c_char * 20),
        ("s", ctypes.c_short * 10),
        ("l", ctypes.c_long * 5),
    ]


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", _ClientMessageData),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [("xclient", _XClientMessageEvent), ("pad", ctypes.c_long * 24)]


class _XClassHint(ctypes.Structure):
    _fields_ = [("res_name", ctypes.c_void_p), ("res_class", ctypes.c_void_p)]


class X11Connection:
    SUBSTRUCTURE_NOTIFY_MASK = 1 << 19
    SUBSTRUCTURE_REDIRECT_MASK = 1 << 20

    def __init__(self, display_name: Optional[str] = None) -> None:
        x11_path = ctypes.util.find_library("X11")
        xtst_path = ctypes.util.find_library("Xtst")
        if not x11_path or not xtst_path:
            raise RuntimeError("The X11 runtime libraries libX11 and libXtst are required.")
        self.xlib = ctypes.CDLL(x11_path)
        self.xtst = ctypes.CDLL(xtst_path)
        self._configure()
        self.xlib.XInitThreads()
        display_value = display_name or os.environ.get("DISPLAY", "")
        self.display = self.xlib.XOpenDisplay(display_value.encode() if display_value else None)
        if not self.display:
            raise RuntimeError(f"Could not connect to X11 display {display_value!r}.")
        self.display_name = display_value
        self.screen = self.xlib.XDefaultScreen(self.display)
        self.root = self.xlib.XRootWindow(self.display, self.screen)
        self._atoms: dict[str, int] = {}
        self._lock = threading.RLock()

        self._idle_query = None
        try:
            xss = ctypes.CDLL(ctypes.util.find_library("Xss") or "libXss.so.1")
            query = xss.XScreenSaverQueryInfo
            query.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_IdleInfo)]
            query.restype = ctypes.c_int
            self._idle_query = query
        except (AttributeError, OSError):
            pass

    def input_idle_ms(self) -> Optional[int]:
        """Time since X input only. Never read key contents or install hooks."""
        with self._lock:
            if self.display and self._idle_query:
                info = _IdleInfo()
                if self._idle_query(self.display, self.root, ctypes.byref(info)):
                    return int(info.idle)
        return None

    def _configure(self) -> None:
        self.xlib.XInitThreads.argtypes = []
        self.xlib.XInitThreads.restype = ctypes.c_int
        self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.xlib.XOpenDisplay.restype = ctypes.c_void_p
        self.xlib.XDefaultScreen.argtypes = [ctypes.c_void_p]
        self.xlib.XDefaultScreen.restype = ctypes.c_int
        self.xlib.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.xlib.XRootWindow.restype = ctypes.c_ulong
        self.xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        self.xlib.XInternAtom.restype = ctypes.c_ulong
        self.xlib.XGetWindowProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_long,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
        ]
        self.xlib.XGetWindowProperty.restype = ctypes.c_int
        self.xlib.XFree.argtypes = [ctypes.c_void_p]
        self.xlib.XFree.restype = ctypes.c_int
        self.xlib.XGetClassHint.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XClassHint)]
        self.xlib.XGetClassHint.restype = ctypes.c_int
        self.xlib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.POINTER(_XEvent),
        ]
        self.xlib.XSendEvent.restype = ctypes.c_int
        self.xlib.XFlush.argtypes = [ctypes.c_void_p]
        self.xlib.XFlush.restype = ctypes.c_int
        self.xlib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.xlib.XSync.restype = ctypes.c_int
        self.xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self.xlib.XCloseDisplay.restype = ctypes.c_int
        self.xlib.XQueryPointer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        self.xlib.XQueryPointer.restype = ctypes.c_int
        self.xlib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.xlib.XKeysymToKeycode.restype = ctypes.c_uint
        self.xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
        self.xlib.XStringToKeysym.restype = ctypes.c_ulong
        self.xtst.XTestFakeMotionEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong
        ]
        self.xtst.XTestFakeMotionEvent.restype = ctypes.c_int
        self.xtst.XTestFakeRelativeMotionEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong
        ]
        self.xtst.XTestFakeRelativeMotionEvent.restype = ctypes.c_int
        self.xtst.XTestFakeButtonEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong
        ]
        self.xtst.XTestFakeButtonEvent.restype = ctypes.c_int
        self.xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong
        ]
        self.xtst.XTestFakeKeyEvent.restype = ctypes.c_int

    def close(self) -> None:
        with self._lock:
            if self.display:
                self.xlib.XCloseDisplay(self.display)
                self.display = None

    def atom(self, name: str) -> int:
        if name not in self._atoms:
            self._atoms[name] = self.xlib.XInternAtom(self.display, name.encode(), 0)
        return self._atoms[name]

    def property(self, window: int, name: str, length: int = 4096) -> tuple[int, bytes]:
        actual_type = ctypes.c_ulong()
        actual_format = ctypes.c_int()
        nitems = ctypes.c_ulong()
        bytes_after = ctypes.c_ulong()
        data = ctypes.POINTER(ctypes.c_ubyte)()
        with self._lock:
            status = self.xlib.XGetWindowProperty(
                self.display,
                window,
                self.atom(name),
                0,
                length,
                0,
                0,
                ctypes.byref(actual_type),
                ctypes.byref(actual_format),
                ctypes.byref(nitems),
                ctypes.byref(bytes_after),
                ctypes.byref(data),
            )
        if status != 0 or not data:
            return actual_format.value, b""
        try:
            if actual_format.value == 32:
                values = ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))
                raw = b"".join(
                    (int(values[i]) & 0xFFFFFFFF).to_bytes(4, byteorder=os.sys.byteorder)
                    for i in range(nitems.value)
                )
            else:
                raw = ctypes.string_at(data, nitems.value)
            return actual_format.value, raw
        finally:
            self.xlib.XFree(data)

    def property32(self, window: int, name: str) -> list[int]:
        fmt, raw = self.property(window, name)
        if fmt != 32:
            return []
        return [
            int.from_bytes(raw[i : i + 4], byteorder=os.sys.byteorder)
            for i in range(0, len(raw), 4)
        ]

    def text_property(self, window: int, name: str) -> str:
        fmt, raw = self.property(window, name)
        return raw.decode("utf-8", errors="replace") if fmt == 8 else ""

    def window_title(self, window: int) -> str:
        return self.text_property(window, "_NET_WM_NAME") or self.text_property(window, "WM_NAME")

    def window_class(self, window: int) -> tuple[str, str]:
        hint = _XClassHint()
        with self._lock:
            if not self.xlib.XGetClassHint(self.display, window, ctypes.byref(hint)):
                return "", ""
        try:
            name = ctypes.string_at(hint.res_name).decode("utf-8", errors="replace") if hint.res_name else ""
            klass = ctypes.string_at(hint.res_class).decode("utf-8", errors="replace") if hint.res_class else ""
            return name, klass
        finally:
            if hint.res_name:
                self.xlib.XFree(hint.res_name)
            if hint.res_class:
                self.xlib.XFree(hint.res_class)

    def client_windows(self) -> list[int]:
        return self.property32(self.root, "_NET_CLIENT_LIST")

    def active_window(self) -> int:
        return next(iter(self.property32(self.root, "_NET_ACTIVE_WINDOW")), 0)

    def current_workspace(self) -> int:
        return next(iter(self.property32(self.root, "_NET_CURRENT_DESKTOP")), 0)

    def workspace_count(self) -> int:
        return next(iter(self.property32(self.root, "_NET_NUMBER_OF_DESKTOPS")), 0)

    def find_class(self, target: str) -> Optional[int]:
        target_folded = target.casefold()
        for window in self.client_windows():
            name, klass = self.window_class(window)
            if target_folded in (name.casefold(), klass.casefold()):
                return window
        return None

    def find_title(self, target: str) -> Optional[int]:
        for window in self.client_windows():
            if target in self.text_property(window, "_NET_WM_NAME"):
                return window
        return None

    def activate_window(self, window: int) -> None:
        target_workspace = next(iter(self.property32(window, "_NET_WM_DESKTOP")), 0xFFFFFFFF)
        if target_workspace != 0xFFFFFFFF and target_workspace != self.current_workspace():
            self.switch_workspace(target_workspace)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and self.current_workspace() != target_workspace:
                time.sleep(0.01)
            if self.current_workspace() != target_workspace:
                raise TimeoutError("The window's workspace could not be activated.")
        self.send_client_message(window, "_NET_ACTIVE_WINDOW", [2, 0, 0, 0, 0])
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and self.active_window() != window:
            time.sleep(0.01)
        if self.active_window() != window:
            raise RuntimeError("The X11 window manager did not verify window activation.")

    def switch_workspace(self, workspace: int) -> None:
        count = self.workspace_count()
        if workspace < 0 or workspace >= count:
            raise ValueError(f"Workspace index {workspace} is outside 0..{max(0, count - 1)}.")
        self.send_client_message(self.root, "_NET_CURRENT_DESKTOP", [workspace, 0, 0, 0, 0])

    def send_client_message(self, window: int, atom_name: str, values: Sequence[int]) -> None:
        event = _XEvent()
        event.xclient.type = 33
        event.xclient.serial = 0
        event.xclient.send_event = 1
        event.xclient.display = self.display
        event.xclient.window = window
        event.xclient.message_type = self.atom(atom_name)
        event.xclient.format = 32
        for index, value in enumerate(values[:5]):
            event.xclient.data.l[index] = int(value)
        mask = self.SUBSTRUCTURE_NOTIFY_MASK | self.SUBSTRUCTURE_REDIRECT_MASK
        with self._lock:
            if not self.xlib.XSendEvent(self.display, self.root, 0, mask, ctypes.byref(event)):
                raise RuntimeError(f"X11 window manager rejected {atom_name}.")
            self.xlib.XFlush(self.display)

    def move_window_to_workspace(self, window: int, workspace: int) -> None:
        self.send_client_message(window, "_NET_WM_DESKTOP", [workspace, 2, 0, 0, 0])

    def fake_motion(self, x: int, y: int) -> None:
        with self._lock:
            if not self.xtst.XTestFakeMotionEvent(self.display, self.screen, x, y, 0):
                raise RuntimeError("XTest absolute mouse movement failed.")
            self.xlib.XFlush(self.display)

    def fake_relative_motion(self, dx: int, dy: int) -> None:
        with self._lock:
            if not self.xtst.XTestFakeRelativeMotionEvent(self.display, self.screen, dx, dy, 0):
                raise RuntimeError("XTest relative mouse movement failed.")
            self.xlib.XFlush(self.display)

    def fake_button(self, button: int, pressed: bool) -> None:
        with self._lock:
            if not self.xtst.XTestFakeButtonEvent(self.display, button, int(pressed), 0):
                raise RuntimeError(f"XTest mouse button {button} event failed.")
            self.xlib.XFlush(self.display)

    def keysym(self, name: str) -> int:
        value = self.xlib.XStringToKeysym(name.encode())
        if not value:
            raise ValueError(f"Unknown X11 keysym name {name!r}.")
        return int(value)

    def keycode(self, keysym: int) -> int:
        value = self.xlib.XKeysymToKeycode(self.display, keysym)
        if not value:
            raise ValueError(f"No X11 keycode for keysym {keysym:#x}.")
        return int(value)

    def fake_keycode(self, keycode: int, pressed: bool) -> None:
        with self._lock:
            if not self.xtst.XTestFakeKeyEvent(self.display, keycode, int(pressed), 0):
                raise RuntimeError(f"XTest keycode {keycode} event failed.")
            self.xlib.XFlush(self.display)

    def fake_key(self, keysym: int, pressed: bool) -> None:
        self.fake_keycode(self.keycode(keysym), pressed)

    def pointer(self) -> Tuple[int, int]:
        root = ctypes.c_ulong()
        child = ctypes.c_ulong()
        root_x = ctypes.c_int()
        root_y = ctypes.c_int()
        win_x = ctypes.c_int()
        win_y = ctypes.c_int()
        mask = ctypes.c_uint()
        with self._lock:
            if not self.xlib.XQueryPointer(
                self.display,
                self.root,
                ctypes.byref(root),
                ctypes.byref(child),
                ctypes.byref(root_x),
                ctypes.byref(root_y),
                ctypes.byref(win_x),
                ctypes.byref(win_y),
                ctypes.byref(mask),
            ):
                raise RuntimeError("XQueryPointer failed for the active X11 screen.")
        return root_x.value, root_y.value


@dataclass(frozen=True)
class X11Monitor:
    name: str
    logical: Tuple[int, int, int, int]
    physical: Tuple[int, int, int, int]
    scale: float


class X11WindowManager:
    """EWMH window/workspace fallback used when the GNOME Shell bridge is unavailable."""

    def __init__(self, connection: X11Connection) -> None:
        self.connection = connection
        self._previous_window: Optional[int] = None
        self._previous_workspace: Optional[int] = None
        self._last_window: Optional[int] = None
        self._last_workspace: Optional[int] = None

    @staticmethod
    def _normalized(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", value.casefold())

    def session_locked(self) -> bool:
        return self._session_locked()

    def _session_locked(self) -> bool:
        try:
            result = subprocess.run(
                [
                    "gdbus", "call", "--session", "--dest", "org.gnome.ScreenSaver",
                    "--object-path", "/org/gnome/ScreenSaver",
                    "--method", "org.gnome.ScreenSaver.GetActive",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Could not verify GNOME screen-lock state; native window control is disabled.") from exc
        value = result.stdout.strip()
        if value == "(true,)":
            return True
        if value == "(false,)":
            return False
        raise RuntimeError("GNOME returned an unrecognized screen-lock state; native window control is disabled.")

    def _application_id(self, window: int, entries: dict) -> Optional[str]:
        resource_name, resource_class = self.connection.window_class(window)
        candidates = {
            self._normalized(resource_name),
            self._normalized(resource_class),
        } - {""}
        for desktop_id, (_path, display_name) in entries.items():
            stem = desktop_id[:-8] if desktop_id.endswith(".desktop") else desktop_id
            if self._normalized(stem) in candidates or self._normalized(display_name) in candidates:
                return desktop_id
        return None

    def snapshot(self) -> DesktopSnapshot:
        locked = self._session_locked()
        desktop_count = max(1, self.connection.workspace_count())
        active_workspace = self.connection.current_workspace()
        active_window = self.connection.active_window()
        if self._last_window is not None and self._last_window != active_window:
            self._previous_window = self._last_window
        if self._last_workspace is not None and self._last_workspace != active_workspace:
            self._previous_workspace = self._last_workspace
        self._last_window = active_window
        self._last_workspace = active_workspace

        entries = installed_desktop_entries()
        windows: list[WindowInfo] = []
        app_counts: dict[str, int] = {}
        client_windows = self.connection.client_windows()
        ordered_windows = list(reversed(client_windows))
        if active_window in ordered_windows:
            ordered_windows.remove(active_window)
            ordered_windows.insert(0, active_window)
        for rank, window in enumerate(ordered_windows):
            desktop = next(iter(self.connection.property32(window, "_NET_WM_DESKTOP")), 0)
            sticky = desktop == 0xFFFFFFFF
            workspace = active_workspace if sticky else min(desktop, desktop_count - 1)
            state_atoms = self.connection.property32(window, "_NET_WM_STATE")
            minimized = self.connection.atom("_NET_WM_STATE_HIDDEN") in state_atoms
            maximized = (
                self.connection.atom("_NET_WM_STATE_MAXIMIZED_VERT") in state_atoms
                and self.connection.atom("_NET_WM_STATE_MAXIMIZED_HORZ") in state_atoms
            )
            window_class = self.connection.window_class(window)[1]
            app_id = self._application_id(window, entries)
            if app_id:
                app_counts[app_id] = app_counts.get(app_id, 0) + 1
            windows.append(
                WindowInfo(
                    id=str(window),
                    app_id=app_id,
                    provisional=app_id is None,
                    wm_class=window_class,
                    title=self.connection.window_title(window),
                    ws=str(workspace),
                    ws_number=workspace,
                    monitor=0,
                    minimized=minimized,
                    maximized=maximized,
                    sticky=sticky,
                    focused=window == active_window,
                    has_modal=False,
                    is_modal=False,
                    transient_parent=None,
                    recent_rank=rank,
                )
            )

        workspaces = [
            WorkspaceInfo(
                id=str(number),
                number=number,
                active=number == active_workspace,
                window_count=sum(window.ws_number == number and not window.sticky for window in windows),
            )
            for number in range(desktop_count)
        ]
        running_apps = [
            RunningAppInfo(
                app_id=app_id,
                name=entries.get(app_id, (None, app_id))[1],
                state="running",
                window_count=count,
                background_only=False,
                can_open_new_window=False,
            )
            for app_id, count in app_counts.items()
        ]
        return DesktopSnapshot(
            v=1,
            epoch=f"x11:{self.connection.display_name}",
            topology_revision=desktop_count,
            title_revision=0,
            observed_mono_ms=int(time.monotonic() * 1000),
            locked=locked,
            active_ws=str(active_workspace),
            active_ws_number=active_workspace,
            previous_ws=str(self._previous_workspace) if self._previous_workspace is not None else None,
            focus=str(active_window) if active_window else None,
            previous_window=str(self._previous_window) if self._previous_window is not None else None,
            dynamic_workspaces=False,
            workspaces_only_on_primary=False,
            workspaces=workspaces,
            windows=windows,
            running_apps=running_apps,
        )

    def activate_window(self, handle: str) -> dict[str, Any]:
        if self._session_locked():
            return {"status": "denied", "message": "Desktop is locked."}
        try:
            window = int(handle, 10)
        except ValueError:
            return {"status": "not_found", "message": "The X11 window reference is invalid."}
        if window not in self.connection.client_windows():
            return {"status": "not_found", "message": "The X11 window no longer exists."}
        current = self.connection.active_window()
        if current == window:
            return {"status": "already_active", "operation": "switch", "createdWindows": 0}
        if current:
            self._previous_window = current
        self.connection.activate_window(window)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if self.connection.active_window() == window:
                return {
                    "status": "verified",
                    "operation": "switch",
                    "workspace": self.connection.current_workspace(),
                    "createdWindows": 0,
                }
            time.sleep(0.015)
        return {
            "status": "timeout",
            "operation": "switch",
            "message": "X11 window activation was dispatched, but active focus was not verified.",
            "createdWindows": 0,
        }

    def switch_workspace(self, number: int) -> dict[str, Any]:
        if self._session_locked():
            return {"status": "denied", "message": "Desktop is locked."}
        current = self.connection.current_workspace()
        if number == current:
            return {"status": "already_active", "workspace": current}
        if number < 0 or number >= self.connection.workspace_count():
            return {"status": "not_found", "message": f"Workspace {number} does not exist."}
        self._previous_workspace = current
        self.connection.switch_workspace(number)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if self.connection.current_workspace() == number:
                return {"status": "verified", "workspace": number}
            time.sleep(0.01)
        return {"status": "outcome_unknown", "message": "Workspace switch was dispatched but not verified."}

    def window_geometry(self, handle: str) -> Optional[tuple[int, int, int, int]]:
        """Returns (x, y, width, height) in root X11 coordinates for a live window handle."""
        try:
            out = subprocess.check_output(["xwininfo", "-id", str(int(handle))], text=True, timeout=1.5)
            vals: dict[str, int] = {}
            for line in out.splitlines():
                line = line.strip()
                for key in ("Absolute upper-left X:", "Absolute upper-left Y:", "Width:", "Height:"):
                    if line.startswith(key):
                        vals[key] = int(line.split(":", 1)[1].strip())
            if len(vals) == 4:
                return (
                    vals["Absolute upper-left X:"],
                    vals["Absolute upper-left Y:"],
                    vals["Width:"],
                    vals["Height:"],
                )
        except Exception:
            pass
        return None

    def close_window(self, handle: str) -> dict[str, Any]:
        window = int(handle)
        self.connection.send_client_message(window, "_NET_CLOSE_WINDOW", [0, 1])
        return {"status": "dispatched", "window": handle, "operation": "close"}

    def minimize_window(self, handle: str) -> dict[str, Any]:
        window = int(handle)
        self.connection.send_client_message(window, "WM_CHANGE_STATE", [3])  # IconicState = 3
        return {"status": "dispatched", "window": handle, "operation": "minimize"}

    def maximize_window(self, handle: str) -> dict[str, Any]:
        window = int(handle)
        horz = self.connection.atom("_NET_WM_STATE_MAXIMIZED_HORZ")
        vert = self.connection.atom("_NET_WM_STATE_MAXIMIZED_VERT")
        self.connection.send_client_message(window, "_NET_WM_STATE", [1, horz, vert, 1, 0])
        return {"status": "dispatched", "window": handle, "operation": "maximize"}

    def move_window_to_workspace(self, handle: str, number: int, *, follow: bool = False) -> dict[str, Any]:
        if self._session_locked():
            return {"status": "denied", "message": "Desktop is locked."}
        try:
            window = int(handle, 10)
        except ValueError:
            return {"status": "not_found", "message": "The X11 window reference is invalid."}
        if window not in self.connection.client_windows():
            return {"status": "not_found", "message": "The X11 window no longer exists."}
        if number < 0 or number >= self.connection.workspace_count():
            return {"status": "not_found", "message": f"Workspace {number} does not exist."}
        self.connection.move_window_to_workspace(window, number)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            actual = next(iter(self.connection.property32(window, "_NET_WM_DESKTOP")), 0)
            if actual == number:
                if follow:
                    return self.switch_workspace(number)
                return {"status": "verified", "workspace": number}
            time.sleep(0.01)
        return {"status": "outcome_unknown", "message": "Window move was dispatched but not verified."}


TERMINAL_WM_CLASSES = (
    "gnome-terminal", "org.gnome.terminal", "kgx", "org.gnome.console", "ptyxis", "org.gnome.ptyxis",
    "tilix", "terminator", "kitty", "alacritty", "konsole", "xfce4-terminal", "wezterm", "foot",
    "mate-terminal", "lxterminal", "qterminal", "terminology", "guake", "tilda", "blackbox",
)


def paste_chord_for(wm_class: str) -> list[str]:
    """Keyboard shortcut that pastes the clipboard in the focused window."""
    cls = (wm_class or "").lower()
    if any(name in cls for name in TERMINAL_WM_CLASSES):
        return ["ctrl", "shift", "v"]
    return ["ctrl", "v"]


class X11InputController:
    _BUTTONS = {"left": 1, "middle": 2, "right": 3}
    _KEY_ALIASES = {
        "esc": "Escape",
        "escape": "Escape",
        "enter": "Return",
        "return": "Return",
        "ctrl": "Control_L",
        "control": "Control_L",
        "shift": "Shift_L",
        "alt": "Alt_L",
        "super": "Super_L",
        "meta": "Super_L",
        "win": "Super_L",
        "space": "space",
        "backspace": "BackSpace",
        "delete": "Delete",
        "del": "Delete",
        "tab": "Tab",
        "left": "Left",
        "right": "Right",
        "up": "Up",
        "down": "Down",
        "pageup": "Page_Up",
        "pagedown": "Page_Down",
        "home": "Home",
        "end": "End",
        "insert": "Insert",
        "capslock": "Caps_Lock",
    }

    def __init__(
        self,
        connection: X11Connection,
        monitors: Sequence[X11Monitor],
        *,
        paste_text: Optional[PasteText] = None,
    ) -> None:
        self.connection = connection
        self.monitors = tuple(monitors)
        if not self.monitors:
            raise ValueError("At least one monitor geometry is required for X11 input.")
        self._paste_text = paste_text
        self._lock = threading.RLock()
        self._pressed_keys: set[int] = set()
        self._pressed_buttons: set[int] = set()
        self._closed = False
        self._cancelled = threading.Event()
        self._cursor_x, self._cursor_y = self._physical_to_logical(*connection.pointer())
        self._logical_bounds = self._union_bounds("logical")

    def _union_bounds(self, coordinate: str) -> Tuple[int, int, int, int]:
        rects = [getattr(monitor, coordinate) for monitor in self.monitors]
        left = min(rect[0] for rect in rects)
        top = min(rect[1] for rect in rects)
        right = max(rect[0] + rect[2] for rect in rects)
        bottom = max(rect[1] + rect[3] for rect in rects)
        return left, top, right - left, bottom - top

    @property
    def logical_bounds(self) -> Tuple[int, int, int, int]:
        return self._logical_bounds

    @property
    def cursor_position(self) -> Tuple[float, float]:
        physical = self.connection.pointer()
        self._cursor_x, self._cursor_y = self._physical_to_logical(*physical)
        return self._cursor_x, self._cursor_y

    @property
    def readiness_snapshot(self) -> dict[str, str]:
        return {"backend": "x11", "display": self.connection.display_name, "input": "ready"}

    def _logical_to_physical(self, x: float, y: float) -> Tuple[int, int]:
        monitor = next(
            (
                screen
                for screen in self.monitors
                if screen.logical[0] <= x < screen.logical[0] + screen.logical[2]
                and screen.logical[1] <= y < screen.logical[1] + screen.logical[3]
            ),
            self.monitors[0],
        )
        lx, ly, _lw, _lh = monitor.logical
        px, py, _pw, _ph = monitor.physical
        return (
            round(px + (x - lx) * monitor.scale),
            round(py + (y - ly) * monitor.scale),
        )

    def _physical_to_logical(self, x: int, y: int) -> Tuple[float, float]:
        monitor = next(
            (
                screen
                for screen in self.monitors
                if screen.physical[0] <= x < screen.physical[0] + screen.physical[2]
                and screen.physical[1] <= y < screen.physical[1] + screen.physical[3]
            ),
            self.monitors[0],
        )
        lx, ly, _lw, _lh = monitor.logical
        px, py, _pw, _ph = monitor.physical
        return (
            lx + (x - px) / monitor.scale,
            ly + (y - py) / monitor.scale,
        )

    @staticmethod
    def _is_cancelled(cancel_event: Any) -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("X11 input controller is closed.")

    def await_quiet(self, token, seconds: float = 1.8) -> None:
        # Wait for a small gap in activity. Background work never needs this.
        read = getattr(self.connection, "input_idle_ms", None)
        if not callable(read):
            return
        deadline = time.monotonic() + seconds
        while True:
            if token.is_cancelled() or self._cancelled.is_set():
                raise InterruptedError("Input cancelled.")
            idle = read()
            if not isinstance(idle, int) or idle >= 240:
                return
            if time.monotonic() >= deadline:
                raise ForegroundChanged("Input still active. Keep the task and refresh its foreground target.")
            token.wait(0.04)

    def move_to_raw(self, x: float, y: float) -> None:
        self._ensure_open()
        physical_x, physical_y = self._logical_to_physical(x, y)
        self.connection.fake_motion(physical_x, physical_y)
        self._cursor_x, self._cursor_y = self._physical_to_logical(physical_x, physical_y)

    def move_relative(self, dx: float, dy: float) -> None:
        self._ensure_open()
        monitor = next(
            (
                screen
                for screen in self.monitors
                if screen.logical[0] <= self._cursor_x < screen.logical[0] + screen.logical[2]
                and screen.logical[1] <= self._cursor_y < screen.logical[1] + screen.logical[3]
            ),
            self.monitors[0],
        )
        self.connection.fake_relative_motion(
            round(dx * monitor.scale),
            round(dy * monitor.scale),
        )
        self._cursor_x, self._cursor_y = self.cursor_position

    def move_smooth(
        self,
        x: float,
        y: float,
        duration: float = 0.25,
        steps: int = 24,
        cancel_event: Any = None,
    ) -> bool:
        self._ensure_open()
        sx, sy = self.cursor_position
        dist = math.hypot(x - sx, y - sy)
        if duration <= 0 or dist < 2:
            if self._is_cancelled(cancel_event) or self._cancelled.is_set():
                return False
            self.move_to_raw(x, y)
            return True
        # Distance-scaled human-like duration (250-600 ms) and smooth step count
        eff_duration = max(duration, min(0.58, max(0.24, dist / 2400.0)))
        count = max(16, min(42, int(dist / 35) + 12))
        step_delay = max(0.0, eff_duration / count)
        for index in range(1, count + 1):
            if self._is_cancelled(cancel_event) or self._cancelled.is_set():
                # This move was superseded. Only emergency release_all latches STOP.
                # drag() releases its button in finally.
                return False
            if index > 1:
                px, py = self._cursor_x, self._cursor_y
                ax, ay = self.cursor_position
                if math.hypot(px - ax, py - ay) > 10:
                    raise ForegroundChanged("Pointer moved during animation. Re-observe before acting.")
            progress = index / count
            eased = 4 * progress**3 if progress < 0.5 else 1 - ((-2 * progress + 2) ** 3) / 2
            self.move_to_raw(sx + (x - sx) * eased, sy + (y - sy) * eased)
            if step_delay:
                time.sleep(step_delay)
        return True

    def _button(self, name: str) -> int:
        try:
            return self._BUTTONS[name.strip().lower()]
        except KeyError as exc:
            raise ValueError(f"Unsupported X11 mouse button {name!r}.") from exc

    def _button_event(self, button: int, pressed: bool) -> None:
        with self._lock:
            self._ensure_open()
            if pressed:
                if self._cancelled.is_set():
                    raise InterruptedError("Button cancelled.")
                self.connection.fake_button(button, True)
                self._pressed_buttons.add(button)
            elif button in self._pressed_buttons:
                self.connection.fake_button(button, False)
                self._pressed_buttons.discard(button)

    def click(
        self,
        x: Optional[float] = None,
        y: Optional[float] = None,
        button: str = "left",
        clicks: int = 1,
        move_duration: float = 0.22,
        cancel_event: Any = None,
    ) -> None:
        if (x is None) != (y is None):
            raise ValueError("Both x and y are required when moving before a click.")
        if x is not None and y is not None:
            if not self.move_smooth(x, y, duration=move_duration, cancel_event=cancel_event):
                raise InterruptedError("Click was cancelled before dispatch.")
            time.sleep(0.05)
            ax, ay = self.cursor_position
            if math.hypot(ax - x, ay - y) > 6:
                raise ForegroundChanged("Pointer moved before click. Refresh target.")
        code = self._button(button)
        for index in range(max(1, int(clicks))):
            if self._is_cancelled(cancel_event) or self._cancelled.is_set():
                raise InterruptedError("Click was cancelled.")
            self._button_event(code, True)
            try:
                time.sleep(0.045)
            finally:
                self._button_event(code, False)
            if index + 1 < clicks:
                time.sleep(0.08)

    def drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        duration: float = 0.35,
        cancel_event: Any = None,
    ) -> None:
        if not self.move_smooth(x1, y1, duration=0.2, cancel_event=cancel_event):
            raise InterruptedError("Drag was cancelled before button press.")
        code = self._button(button)
        self._button_event(code, True)
        try:
            if self._is_cancelled(cancel_event):
                raise InterruptedError("Drag was cancelled.")
            if not self.move_smooth(x2, y2, duration=duration, steps=30, cancel_event=cancel_event):
                raise InterruptedError("Drag was cancelled while moving.")
        finally:
            self._button_event(code, False)

    def scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: Optional[float] = None,
        y: Optional[float] = None,
        steps: int = 8,
        cancel_event: Any = None,
    ) -> None:
        if (x is None) != (y is None):
            raise ValueError("Both x and y are required when moving before scroll.")
        if x is not None and y is not None:
            if not self.move_smooth(x, y, duration=0.18, cancel_event=cancel_event):
                raise InterruptedError("Scroll was cancelled before dispatch.")
        if not dx and not dy:
            return
        for amount, negative_button, positive_button in ((dx, 6, 7), (dy, 4, 5)):
            if amount == 0:
                continue
            units = max(1, round(abs(amount) / 120)) if abs(amount) > 10 else max(1, round(abs(amount)))
            button = negative_button if amount < 0 else positive_button
            for _ in range(units):
                if self._is_cancelled(cancel_event) or self._cancelled.is_set():
                    raise InterruptedError("Scroll was cancelled.")
                self._button_event(button, True)
                self._button_event(button, False)
                time.sleep(0.015)

    def _keysym_name(self, key: str) -> str:
        clean = key.strip().lower()
        return self._KEY_ALIASES.get(clean, key if key.startswith("F") else key.title())

    def _key_event(self, key: str, pressed: bool) -> int:
        name = self._keysym_name(key)
        keysym = self.connection.keysym(name)
        keycode = self.connection.keycode(keysym)
        with self._lock:
            self._ensure_open()
            if pressed:
                if self._cancelled.is_set():
                    raise InterruptedError("Key cancelled.")
                self.connection.fake_keycode(keycode, True)
                self._pressed_keys.add(keycode)
            elif keycode in self._pressed_keys:
                self.connection.fake_keycode(keycode, False)
                self._pressed_keys.discard(keycode)
        return keycode

    def press_key(self, key_name: str, hold_sec: float = 0.02) -> None:
        keycode = self._key_event(key_name, True)
        try:
            time.sleep(max(0.0, hold_sec))
        finally:
            with self._lock:
                if keycode in self._pressed_keys:
                    self.connection.fake_keycode(keycode, False)
                    self._pressed_keys.discard(keycode)

    def hotkey(self, keys: Sequence[str]) -> None:
        if not keys:
            raise ValueError("At least one key is required for a shortcut.")
        pressed: list[int] = []
        try:
            for key in keys:
                if self._cancelled.is_set():
                    raise InterruptedError("Shortcut was cancelled.")
                pressed.append(self._key_event(key, True))
                time.sleep(0.012)
            time.sleep(0.025)
        finally:
            with self._lock:
                for keycode in reversed(pressed):
                    if keycode in self._pressed_keys:
                        self.connection.fake_keycode(keycode, False)
                        self._pressed_keys.discard(keycode)

    def type_text(self, text: str, char_delay: float = 0.018, cancel_event: Any = None) -> int:
        if not text:
            return 0
        if self._is_cancelled(cancel_event) or self._cancelled.is_set():
            raise InterruptedError("Text input cancelled before clipboard paste.")
        if self._paste_text is None:
            raise RuntimeError("Unicode-safe X11 typing requires the approved desktop clipboard bridge.")
        self._paste_text(text, cancel_event)
        return len(text)

    def release_all(self) -> None:
        with self._lock:
            for keycode in tuple(self._pressed_keys):
                self.connection.fake_keycode(keycode, False)
                self._pressed_keys.discard(keycode)
            for button in tuple(self._pressed_buttons):
                self.connection.fake_button(button, False)
                self._pressed_buttons.discard(button)
            self._cancelled.set()

    def clear_cancellation(self) -> None:
        self._cancelled.clear()

    def close(self) -> None:
        if self._closed:
            return
        self.release_all()
        self._closed = True


class X11ScreenCapture:
    """Captures the X11 root screen only while explicitly started by screen-sharing consent."""

    def __init__(
        self,
        display: str,
        *,
        fps: float = 1.0,
        cursor_position: Optional[Callable[[], Tuple[float, float]]] = None,
    ) -> None:
        self.display = display
        self.fps = min(30.0, max(0.1, float(fps)))
        self._cursor_position = cursor_position
        self._lock = threading.RLock()
        self._latest_frame: Optional[CapturedFrame] = None
        self._jpeg_cache: Optional[Tuple[float, int, int, Tuple[bytes, int, int, int, int]]] = None
        self._frame_event = threading.Event()
        self._capture_request = threading.Event()
        self._running = False
        self._error: Optional[Exception] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._error = None
            self._running = True
            self._thread = threading.Thread(target=self._capture_loop, daemon=True, name="spidey-x11-screen")
            self._thread.start()

    def _capture_once(self) -> CapturedFrame:
        from PIL import ImageGrab

        image = ImageGrab.grab(xdisplay=self.display)
        if image.width <= 0 or image.height <= 0:
            raise RuntimeError("X11 screen capture returned an empty image.")
        cursor = self._cursor_position() if self._cursor_position else None
        return CapturedFrame(image, image.width, image.height, time.monotonic(), cursor)

    def _capture_loop(self) -> None:
        interval = 1.0 / self.fps
        next_capture = time.monotonic()
        while True:
            with self._lock:
                if not self._running:
                    return
            wait = max(0.0, next_capture - time.monotonic())
            self._capture_request.wait(wait)
            self._capture_request.clear()
            with self._lock:
                if not self._running:
                    return
            try:
                frame = self._capture_once()
            except Exception as exc:
                with self._lock:
                    self._error = exc
                self._frame_event.set()
                log.exception("X11 screen capture failed.")
                return
            with self._lock:
                if not self._running:
                    return
                self._latest_frame = frame
                self._jpeg_cache = None
            self._frame_event.set()
            next_capture = max(next_capture + interval, time.monotonic())

    def wait_for_frame(self, timeout_sec: float = 5.0) -> CapturedFrame:
        deadline = time.monotonic() + timeout_sec
        while True:
            with self._lock:
                if self._error:
                    raise RuntimeError(f"X11 screen capture failed: {self._error}") from self._error
                frame = self._latest_frame
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for an X11 screen frame.")
            self._frame_event.wait(min(remaining, 0.25))
            self._frame_event.clear()

    def capture_fresh(self, timeout_sec: float = 5.0) -> CapturedFrame:
        with self._lock:
            if not self._running:
                raise PermissionError("Screen sharing is disabled; X11 capture is not active.")
            previous = self._latest_frame.timestamp if self._latest_frame else 0.0
        self._capture_request.set()
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            with self._lock:
                if self._error:
                    raise RuntimeError(f"X11 screen capture failed: {self._error}") from self._error
                frame = self._latest_frame
            if frame is not None and frame.timestamp > previous:
                return frame
            self._frame_event.wait(min(0.1, max(0.0, deadline - time.monotonic())))
            self._frame_event.clear()
        raise TimeoutError("Timed out waiting for a fresh X11 screen frame.")

    def get_latest_frame(self) -> Optional[CapturedFrame]:
        with self._lock:
            return self._latest_frame if self._running else None

    def clear_cached_frame(self) -> None:
        with self._lock:
            self._latest_frame = None
            self._jpeg_cache = None

    def get_latest_jpeg(
        self,
        max_width: int = 1280,
        quality: int = 75,
    ) -> Optional[Tuple[bytes, int, int, int, int]]:
        from PIL import Image

        with self._lock:
            frame = self._latest_frame if self._running else None
            cache = self._jpeg_cache
        if frame is None:
            return None
        if cache is not None and cache[0] == frame.timestamp and cache[1] == max_width and cache[2] == quality:
            return cache[3]
        image = frame.image
        orig_width, orig_height = frame.width, frame.height
        if max_width > 0 and orig_width > max_width:
            scale = max_width / float(orig_width)
            image = image.resize(
                (max_width, max(1, round(orig_height * scale))),
                Image.Resampling.BILINEAR,
            )
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=False)
        result = (buffer.getvalue(), image.width, image.height, orig_width, orig_height)
        with self._lock:
            if self._latest_frame is frame:
                self._jpeg_cache = (frame.timestamp, max_width, quality, result)
        return result

    @property
    def last_error(self) -> Optional[str]:
        with self._lock:
            return str(self._error) if self._error else None

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                self.clear_cached_frame()
                return
            self._running = False
            thread = self._thread
            self._thread = None
            self._capture_request.set()
            self._frame_event.set()
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self.clear_cached_frame()
