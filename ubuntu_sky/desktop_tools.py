"""Wayland desktop automation tools and safety gate for Gemini Live function calling."""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from google.genai import types

from ubuntu_sky.input_ei import WaylandInputController
from ubuntu_sky.screen_pipewire import PipeWireScreenCapture
from ubuntu_sky.task_manager import PersistentTaskManager

DANGEROUS_TEXT_PATTERNS = [
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f\b", re.IGNORECASE),
    re.compile(r"\bsudo\b", re.IGNORECASE),
    re.compile(r"\bmkfs\b", re.IGNORECASE),
    re.compile(r"\bdd\s+if=", re.IGNORECASE),
    re.compile(r"\b(shutdown|reboot|poweroff)\b", re.IGNORECASE),
    re.compile(r"curl\s+.*\|\s*(sh|bash)", re.IGNORECASE),
]

DANGEROUS_SHORTCUTS = {
    ("ctrl", "alt", "del"),
    ("ctrl", "alt", "delete"),
    ("alt", "f4"),
    ("super", "l"),
    ("ctrl", "q"),
}

APP_ALIASES: Dict[str, List[str]] = {
    "terminal": ["org.gnome.Terminal", "gnome-terminal", "kgx", "xterm"],
    "files": ["org.gnome.Nautilus", "nautilus"],
    "file manager": ["org.gnome.Nautilus", "nautilus"],
    "browser": ["google-chrome", "firefox", "brave-browser", "microsoft-edge"],
    "chrome": ["google-chrome", "chromium"],
    "firefox": ["firefox", "firefox_firefox"],
    "settings": ["org.gnome.Settings", "gnome-control-center"],
    "calculator": ["org.gnome.Calculator", "gnome-calculator"],
    "text editor": ["org.gnome.TextEditor", "gedit"],
    "vs code": ["code"],
    "vscode": ["code"],
    "spotify": ["spotify"],
}


def find_desktop_entry(app_query: str) -> Optional[str]:
    """Finds a matching .desktop ID (for gtk-launch) or executable on Ubuntu."""
    q = app_query.strip().lower()
    if not q:
        return None

    for alias, candidates in APP_ALIASES.items():
        if q == alias or q in alias:
            for c in candidates:
                if _desktop_exists(c) or shutil.which(c):
                    return c

    search_dirs = [
        Path.home() / ".local/share/applications",
        Path("/usr/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
        Path("/var/lib/flatpak/exports/share/applications"),
        Path.home() / ".local/share/flatpak/exports/share/applications",
    ]
    best_id: Optional[str] = None
    for d in search_dirs:
        if not d.is_dir():
            continue
        for desktop_file in d.glob("*.desktop"):
            stem = desktop_file.stem.lower()
            if q == stem or q in stem:
                return desktop_file.stem
            try:
                cp = configparser.ConfigParser(interpolation=None)
                cp.read(desktop_file, encoding="utf-8")
                if cp.has_section("Desktop Entry"):
                    name = cp.get("Desktop Entry", "Name", fallback="").lower()
                    if q == name:
                        return desktop_file.stem
                    if q in name and best_id is None:
                        best_id = desktop_file.stem
            except Exception:
                continue

    if best_id:
        return best_id
    if shutil.which(q):
        return q
    return None


def _desktop_exists(desktop_id: str) -> bool:
    fname = desktop_id if desktop_id.endswith(".desktop") else f"{desktop_id}.desktop"
    for d in (
        Path.home() / ".local/share/applications",
        Path("/usr/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
        Path("/var/lib/flatpak/exports/share/applications"),
    ):
        if (d / fname).exists():
            return True
    return False


class DesktopActionExecutor:
    """Executes Gemini Live tool calls safely over Wayland libei and PipeWire."""

    def __init__(
        self,
        input_ctrl: Optional[WaylandInputController],
        screen_cap: Optional[PipeWireScreenCapture],
        *,
        task_manager: Optional[PersistentTaskManager] = None,
        allow_desktop_control: bool = True,
        require_confirm_consequential: bool = True,
        confirm_callback: Optional[Callable[[str, str], bool]] = None,
        on_action: Optional[Callable[[str, str, Optional[float], Optional[float]], None]] = None,
        on_frame_refresh: Optional[Callable[[bytes], None]] = None,
    ) -> None:
        self.input_ctrl = input_ctrl
        self.screen_cap = screen_cap
        self.task_manager = task_manager
        self.allow_desktop_control = allow_desktop_control
        self.require_confirm_consequential = require_confirm_consequential
        self.confirm_callback = confirm_callback
        self.on_action = on_action
        self.on_frame_refresh = on_frame_refresh
        self.cancel_event = threading.Event()
        self._exec_lock = threading.Lock()

    def interrupt(self) -> None:
        """Signals immediate cancellation of any ongoing mouse/keyboard/wait action without deleting active task."""
        self.cancel_event.set()
        if self.task_manager is not None:
            try:
                self.task_manager.pause_active_task("interrupted")
            except Exception:
                pass

    def clear_interrupt(self) -> None:
        self.cancel_event.clear()

    def _emit_action(
        self,
        kind: str,
        summary: str,
        nx: Optional[float] = None,
        ny: Optional[float] = None,
    ) -> None:
        if self.task_manager is not None and kind not in ("wait", "task"):
            try:
                self.task_manager.record_action_checkpoint(summary)
            except Exception:
                pass
        if self.on_action is not None:
            try:
                self.on_action(kind, summary, nx, ny)
            except Exception:
                pass

    def _confirm(self, title: str, detail: str) -> bool:
        if self.cancel_event.is_set():
            return False
        if not self.require_confirm_consequential:
            return True
        if self.confirm_callback is None:
            return False
        return bool(self.confirm_callback(title, detail))

    def _require_input(self) -> WaylandInputController:
        if not self.allow_desktop_control:
            raise PermissionError("Desktop control is disabled by user consent settings.")
        if self.input_ctrl is None:
            raise RuntimeError("Wayland EIS input controller is not connected.")
        if self.cancel_event.is_set():
            raise InterruptedError("Action interrupted by user stop.")
        return self.input_ctrl

    def _norm_to_logical(self, nx: float, ny: float) -> Tuple[float, float]:
        ctrl = self._require_input()
        rx, ry, rw, rh = ctrl.logical_bounds
        clamped_x = max(0.0, min(1000.0, float(nx)))
        clamped_y = max(0.0, min(1000.0, float(ny)))
        return (rx + (clamped_x / 1000.0) * rw, ry + (clamped_y / 1000.0) * rh)

    def _push_fresh_frame(self) -> None:
        if self.screen_cap is None or self.on_frame_refresh is None:
            return
        time.sleep(0.15)
        jpeg = self.screen_cap.get_latest_jpeg()
        if jpeg is not None:
            self.on_frame_refresh(jpeg[0])

    def execute(self, name: str, args: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Dispatches a single Gemini function call and returns a JSON-serializable dict."""
        args = dict(args or {})
        if self.cancel_event.is_set():
            return {"status": "interrupted", "message": "Stopped by user."}

        with self._exec_lock:
            try:
                if name == "move_mouse":
                    x, y = float(args["x"]), float(args["y"])
                    ctrl = self._require_input()
                    lx, ly = self._norm_to_logical(x, y)
                    self._emit_action("move", f"Move pointer to ({x:.0f}, {y:.0f})", x, y)
                    ok = ctrl.move_smooth(lx, ly, duration=0.25, cancel_event=self.cancel_event)
                    return {"status": "ok" if ok else "interrupted", "logical": [lx, ly]}

                if name == "click_at":
                    x, y = float(args["x"]), float(args["y"])
                    button = str(args.get("button", "left")).lower()
                    clicks = int(args.get("clicks", 1))
                    if args.get("requires_confirmation"):
                        if not self._confirm(
                            "Confirm Desktop Click",
                            f"Allow {button}-click ({clicks}x) at normalized ({x:.0f}, {y:.0f})?",
                        ):
                            return {"status": "denied", "message": "User denied click confirmation."}
                    ctrl = self._require_input()
                    lx, ly = self._norm_to_logical(x, y)
                    self._emit_action("click", f"{button.title()} click ({clicks}x) at ({x:.0f}, {y:.0f})", x, y)
                    ctrl.click(lx, ly, button=button, clicks=clicks, cancel_event=self.cancel_event)
                    self._push_fresh_frame()
                    return {"status": "ok", "clicked": [lx, ly], "button": button, "clicks": clicks}

                if name == "drag_mouse":
                    sx, sy = float(args["start_x"]), float(args["start_y"])
                    ex, ey = float(args["end_x"]), float(args["end_y"])
                    button = str(args.get("button", "left")).lower()
                    ctrl = self._require_input()
                    lsx, lsy = self._norm_to_logical(sx, sy)
                    lex, ley = self._norm_to_logical(ex, ey)
                    self._emit_action("drag", f"Drag ({sx:.0f},{sy:.0f}) -> ({ex:.0f},{ey:.0f})", ex, ey)
                    ctrl.drag(lsx, lsy, lex, ley, button=button, cancel_event=self.cancel_event)
                    self._push_fresh_frame()
                    return {"status": "ok"}

                if name == "scroll_at":
                    x, y = float(args["x"]), float(args["y"])
                    dx = float(args.get("dx", 0.0))
                    dy = float(args.get("dy", 0.0))
                    ctrl = self._require_input()
                    lx, ly = self._norm_to_logical(x, y)
                    self._emit_action("scroll", f"Scroll ({dx:.0f}, {dy:.0f}) at ({x:.0f}, {y:.0f})", x, y)
                    ctrl.scroll(dx=dx, dy=dy, x=lx, y=ly, cancel_event=self.cancel_event)
                    self._push_fresh_frame()
                    return {"status": "ok"}

                if name == "type_text":
                    text = str(args["text"])
                    press_enter = bool(args.get("press_enter", False))
                    if args.get("requires_confirmation") or any(p.search(text) for p in DANGEROUS_TEXT_PATTERNS):
                        if not self._confirm(
                            "Confirm Text Input",
                            f"Allow typing potentially sensitive/destructive text?\n\n{text}",
                        ):
                            return {"status": "denied", "message": "User denied typing confirmation."}
                    ctrl = self._require_input()
                    preview = text if len(text) <= 40 else text[:37] + "..."
                    self._emit_action("type", f"Type: {preview}")
                    typed = ctrl.type_text(text, cancel_event=self.cancel_event)
                    if press_enter and not self.cancel_event.is_set():
                        ctrl.press_key("enter")
                    self._push_fresh_frame()
                    return {"status": "ok", "characters_typed": typed}

                if name == "press_key":
                    key = str(args["key"]).strip().lower()
                    ctrl = self._require_input()
                    self._emit_action("key", f"Press key: {key}")
                    ctrl.press_key(key)
                    self._push_fresh_frame()
                    return {"status": "ok", "key": key}

                if name == "press_shortcut":
                    keys = [str(k).strip().lower() for k in args.get("keys", [])]
                    if not keys:
                        return {"status": "error", "message": "keys list cannot be empty."}
                    if tuple(keys) in DANGEROUS_SHORTCUTS or args.get("requires_confirmation"):
                        if not self._confirm(
                            "Confirm Shortcut",
                            f"Allow pressing keyboard shortcut {' + '.join(keys)}?",
                        ):
                            return {"status": "denied", "message": "User denied shortcut."}
                    ctrl = self._require_input()
                    self._emit_action("shortcut", f"Shortcut: {' + '.join(keys)}")
                    ctrl.hotkey(keys)
                    self._push_fresh_frame()
                    return {"status": "ok", "keys": keys}

                if name == "launch_application":
                    app_name = str(args["app_name"]).strip()
                    if not self.allow_desktop_control:
                        return {"status": "denied", "message": "Desktop control is disabled."}
                    target = find_desktop_entry(app_name)
                    if not target:
                        return {"status": "error", "message": f"Application {app_name!r} not found."}
                    self._emit_action("launch", f"Launch {app_name}")
                    if _desktop_exists(target):
                        subprocess.Popen(
                            ["gtk-launch", target],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                    else:
                        subprocess.Popen(
                            [target],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                    time.sleep(0.8)
                    self._push_fresh_frame()
                    return {"status": "ok", "launched": target}

                if name == "switch_window":
                    query = str(args.get("query", "")).strip()
                    ctrl = self._require_input()
                    self._emit_action("switch", f"Switch window: {query or 'next'}")
                    if not query:
                        ctrl.hotkey(["alt", "tab"])
                    else:
                        # Native GNOME Wayland window/app switch via Activities search
                        ctrl.press_key("super")
                        time.sleep(0.35)
                        if not self.cancel_event.is_set():
                            ctrl.type_text(query, char_delay=0.015, cancel_event=self.cancel_event)
                            time.sleep(0.25)
                        if not self.cancel_event.is_set():
                            ctrl.press_key("enter")
                    time.sleep(0.45)
                    self._push_fresh_frame()
                    return {"status": "ok", "query": query}

                if name == "open_url":
                    url = str(args["url"]).strip()
                    parsed = urlparse(url)
                    if parsed.scheme not in ("http", "https"):
                        return {"status": "error", "message": "Only http:// and https:// URLs are allowed."}
                    if not self.allow_desktop_control:
                        return {"status": "denied", "message": "Desktop control is disabled."}
                    self._emit_action("url", f"Open URL: {url}")
                    subprocess.Popen(
                        ["xdg-open", url],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    time.sleep(0.8)
                    self._push_fresh_frame()
                    return {"status": "ok", "url": url}

                if name == "wait_seconds":
                    secs = max(0.1, min(10.0, float(args.get("seconds", 1.0))))
                    self._emit_action("wait", f"Wait {secs:.1f}s")
                    end = time.monotonic() + secs
                    while time.monotonic() < end:
                        if self.cancel_event.is_set():
                            return {"status": "interrupted"}
                        time.sleep(0.1)
                    self._push_fresh_frame()
                    return {"status": "ok", "waited": secs}

                if name == "get_screen_info":
                    bounds = self.input_ctrl.logical_bounds if self.input_ctrl else (0, 0, 0, 0)
                    frame = self.screen_cap.get_latest_frame() if self.screen_cap else None
                    self._push_fresh_frame()
                    return {
                        "status": "ok",
                        "logical_bounds": list(bounds),
                        "capture_size": [frame.width, frame.height] if frame else None,
                        "normalized_coord_system": "0..1000 for both x and y",
                    }

                if name == "manage_task":
                    if self.task_manager is None:
                        return {"status": "error", "message": "Persistent task manager is not configured."}
                    action = str(args.get("action", "status")).strip().lower()
                    if action == "create":
                        rec = self.task_manager.create_task(
                            original_instruction=str(args.get("instruction", args.get("objective", "Desktop task"))),
                            objective=str(args.get("objective", "")),
                            plan=list(args.get("plan") or []),
                            app_context=dict(args.get("app_context") or {}),
                            status="executing",
                        )
                        self._emit_action("task", f"Started task: {rec.objective}")
                        return {"status": "ok", "task_id": rec.task_id, "objective": rec.objective, "plan": rec.plan}
                    if action == "advance_step":
                        rec = self.task_manager.record_action_checkpoint(
                            str(args.get("completed_step", "step completed")),
                            verification=str(args.get("verification", "")),
                            advance_step=True,
                        )
                        if not rec:
                            return {"status": "none", "message": "No active task."}
                        return {"status": "ok", "task_status": rec.status, "pending_steps": rec.pending_steps}
                    if action == "pause":
                        rec = self.task_manager.pause_active_task(str(args.get("reason", "paused_by_user")))
                        return {"status": "ok" if rec else "none", "task_status": rec.status if rec else None}
                    if action == "resume":
                        verify = bool(args.get("screen_verified", False))
                        if not verify:
                            self._push_fresh_frame()
                        res = self.task_manager.resume_active_task(
                            screen_verified=verify,
                            fresh_confirmation=bool(args.get("fresh_confirmation", False)),
                        )
                        return res
                    if action == "complete":
                        rec = self.task_manager.complete_active_task(str(args.get("verification", "")))
                        return {"status": "ok" if rec else "none"}
                    if action == "forget":
                        rec = self.task_manager.forget_active_task()
                        return {"status": "ok" if rec else "none", "message": "Active task cancelled."}
                    if action == "await_clarification":
                        cur = self.task_manager.get_active_task()
                        if cur:
                            self.task_manager.set_status(cur.task_id, "awaiting_clarification")
                        return {"status": "ok"}
                    return {
                        "status": "ok",
                        "summary": self.task_manager.format_task_status_for_user(),
                        "checkpoint": self.task_manager.format_task_checkpoint_for_prompt(),
                    }

                if name == "run_terminal_command":
                    cmd = str(args["command"]).strip()
                    if not self._confirm(
                        "Confirm Terminal Command",
                        f"Ubuntu-Sky wants to run a shell command:\n\n{cmd}",
                    ):
                        return {"status": "denied", "message": "User declined terminal command."}
                    self._emit_action("command", f"Run command: {cmd[:48]}")
                    proc = subprocess.run(
                        ["bash", "-lc", cmd],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    return {
                        "status": "ok",
                        "returncode": proc.returncode,
                        "stdout": proc.stdout[-1500:],
                        "stderr": proc.stderr[-800:],
                    }

                return {"status": "error", "message": f"Unknown tool: {name}"}
            except InterruptedError as exc:
                return {"status": "interrupted", "message": str(exc)}
            except Exception as exc:
                return {"status": "error", "message": str(exc)}


def build_tool_declarations(non_blocking: bool = True) -> List[types.Tool]:
    """Builds Gemini Live FunctionDeclarations for Wayland desktop control."""
    behavior = types.Behavior.NON_BLOCKING if non_blocking else types.Behavior.BLOCKING

    decls = [
        types.FunctionDeclaration(
            name="move_mouse",
            description="Smoothly move the visible Wayland cursor to normalized screen coordinates (x, y in 0..1000).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "x": {"type": "NUMBER", "description": "Horizontal coordinate 0 (left) to 1000 (right)."},
                    "y": {"type": "NUMBER", "description": "Vertical coordinate 0 (top) to 1000 (bottom)."},
                },
                "required": ["x", "y"],
            },
        ),
        types.FunctionDeclaration(
            name="click_at",
            description="Smoothly move the cursor to normalized coordinates (x, y in 0..1000) and click.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "x": {"type": "NUMBER", "description": "Horizontal coordinate 0..1000."},
                    "y": {"type": "NUMBER", "description": "Vertical coordinate 0..1000."},
                    "button": {"type": "STRING", "description": "Mouse button: left, right, or middle."},
                    "clicks": {"type": "INTEGER", "description": "Number of clicks (1 or 2)."},
                    "requires_confirmation": {"type": "BOOLEAN", "description": "True for purchases, deletes, or irreversible submits."},
                },
                "required": ["x", "y"],
            },
        ),
        types.FunctionDeclaration(
            name="drag_mouse",
            description="Drag the mouse smoothly from (start_x, start_y) to (end_x, end_y) in normalized 0..1000 coordinates.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "start_x": {"type": "NUMBER"},
                    "start_y": {"type": "NUMBER"},
                    "end_x": {"type": "NUMBER"},
                    "end_y": {"type": "NUMBER"},
                    "button": {"type": "STRING"},
                },
                "required": ["start_x", "start_y", "end_x", "end_y"],
            },
        ),
        types.FunctionDeclaration(
            name="scroll_at",
            description="Move to normalized (x, y in 0..1000) and scroll. Positive dy scrolls down; negative dy scrolls up.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "x": {"type": "NUMBER"},
                    "y": {"type": "NUMBER"},
                    "dx": {"type": "NUMBER", "description": "Horizontal scroll delta in pixels (default 0)."},
                    "dy": {"type": "NUMBER", "description": "Vertical scroll delta in pixels (e.g. 120 down, -120 up)."},
                },
                "required": ["x", "y", "dy"],
            },
        ),
        types.FunctionDeclaration(
            name="type_text",
            description="Type text into the currently focused window via keyboard.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING"},
                    "press_enter": {"type": "BOOLEAN"},
                    "requires_confirmation": {"type": "BOOLEAN"},
                },
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="press_key",
            description="Press a single keyboard key such as enter, tab, esc, backspace, delete, up, down, left, right, super, f5.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"key": {"type": "STRING"}},
                "required": ["key"],
            },
        ),
        types.FunctionDeclaration(
            name="press_shortcut",
            description="Press a keyboard shortcut chord, e.g. ['ctrl', 'c'], ['ctrl', 'l'], ['alt', 'tab'], ['ctrl', 'shift', 't'].",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "requires_confirmation": {"type": "BOOLEAN"},
                },
                "required": ["keys"],
            },
        ),
        types.FunctionDeclaration(
            name="launch_application",
            description="Launch an Ubuntu desktop application by name (e.g. firefox, chrome, terminal, files, settings, calculator, code).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"app_name": {"type": "STRING"}},
                "required": ["app_name"],
            },
        ),
        types.FunctionDeclaration(
            name="switch_window",
            description="Switch to another open application or window by query, or leave empty to Alt+Tab.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"query": {"type": "STRING"}},
            },
        ),
        types.FunctionDeclaration(
            name="open_url",
            description="Open an http:// or https:// URL in the default browser.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"url": {"type": "STRING"}},
                "required": ["url"],
            },
        ),
        types.FunctionDeclaration(
            name="wait_seconds",
            description="Pause briefly (0.1 to 10 seconds) for UI animations or page loads, then capture a fresh screen frame.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"seconds": {"type": "NUMBER"}},
                "required": ["seconds"],
            },
        ),
        types.FunctionDeclaration(
            name="get_screen_info",
            description="Refresh the screen capture and return display coordinate dimensions.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="manage_task",
            description=(
                "Create, track, pause, resume, verify, complete, or forget persistent multi-step desktop tasks. "
                "Call action='create' before multi-step tasks, 'advance_step' after verifying each step, "
                "'resume' with screen_verified=true only after visually checking the refreshed screen, and 'complete' when finished."
            ),
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "description": "One of: create, advance_step, pause, resume, status, complete, forget, await_clarification.",
                    },
                    "instruction": {"type": "STRING"},
                    "objective": {"type": "STRING"},
                    "plan": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "completed_step": {"type": "STRING"},
                    "verification": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                    "screen_verified": {"type": "BOOLEAN"},
                    "fresh_confirmation": {"type": "BOOLEAN"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="run_terminal_command",
            description="Run a bash command when GUI interaction isn't practical. Always requires explicit user confirmation.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"command": {"type": "STRING"}},
                "required": ["command"],
            },
        ),
    ]
    return [types.Tool(function_declarations=decls)]
