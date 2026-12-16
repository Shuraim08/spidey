"""Authorized Wayland input controller via XDG RemoteDesktop + libei."""

from __future__ import annotations

import ctypes
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

LIB_PATH = Path(__file__).resolve().parent.parent / "native" / "libsky_ei.so"
log = logging.getLogger(__name__)

# Evdev button codes from <linux/input-event-codes.h>
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112

# Common evdev keycodes from <linux/input-event-codes.h>
EVDEV_KEYS: Dict[str, int] = {
    "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "minus": 12, "-": 12,
    "equal": 13, "=": 13,
    "backspace": 14,
    "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22, "i": 23, "o": 24, "p": 25,
    "leftbrace": 26, "[": 26,
    "rightbrace": 27, "]": 27,
    "enter": 28, "return": 28,
    "ctrl": 29, "control": 29, "lctrl": 29, "leftctrl": 29,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35, "j": 36, "k": 37, "l": 38,
    "semicolon": 39, ";": 39,
    "apostrophe": 40, "'": 40,
    "grave": 41, "`": 41,
    "shift": 42, "lshift": 42, "leftshift": 42,
    "backslash": 43, "\\": 43,
    "z": 44, "x": 45, "c": 46, "v": 47, "b": 48, "n": 49, "m": 50,
    "comma": 51, ",": 51,
    "dot": 52, "period": 52, ".": 52,
    "slash": 53, "/": 53,
    "rshift": 54, "rightshift": 54,
    "alt": 56, "lalt": 56, "leftalt": 56,
    "space": 57, " ": 57,
    "capslock": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 87, "f12": 88,
    "rctrl": 97, "rightctrl": 97,
    "ralt": 100, "rightalt": 100, "altgr": 100,
    "home": 102, "up": 103, "pageup": 104, "pgup": 104,
    "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "pgdn": 109,
    "insert": 110, "delete": 111, "del": 111,
    "mute": 113, "volumedown": 114, "volumeup": 115,
    "super": 125, "meta": 125, "win": 125, "cmd": 125, "leftmeta": 125,
    "rightmeta": 126, "menu": 127,
}

# Fallback US QWERTY character -> (evdev_keycode, shift_needed)
US_CHAR_MAP: Dict[str, Tuple[int, bool]] = {
    "\n": (28, False),
    "\t": (15, False),
    " ": (57, False),
    "a": (30, False), "b": (48, False), "c": (46, False), "d": (32, False),
    "e": (18, False), "f": (33, False), "g": (34, False), "h": (35, False),
    "i": (23, False), "j": (36, False), "k": (37, False), "l": (38, False),
    "m": (50, False), "n": (49, False), "o": (24, False), "p": (25, False),
    "q": (16, False), "r": (19, False), "s": (31, False), "t": (20, False),
    "u": (22, False), "v": (47, False), "w": (17, False), "x": (45, False),
    "y": (21, False), "z": (44, False),
    "A": (30, True), "B": (48, True), "C": (46, True), "D": (32, True),
    "E": (18, True), "F": (33, True), "G": (34, True), "H": (35, True),
    "I": (23, True), "J": (36, True), "K": (37, True), "L": (38, True),
    "M": (50, True), "N": (49, True), "O": (24, True), "P": (25, True),
    "Q": (16, True), "R": (19, True), "S": (31, True), "T": (20, True),
    "U": (22, True), "V": (47, True), "W": (17, True), "X": (45, True),
    "Y": (21, True), "Z": (44, True),
    "1": (2, False), "2": (3, False), "3": (4, False), "4": (5, False), "5": (6, False),
    "6": (7, False), "7": (8, False), "8": (9, False), "9": (10, False), "0": (11, False),
    "!": (2, True), "@": (3, True), "#": (4, True), "$": (5, True), "%": (6, True),
    "^": (7, True), "&": (8, True), "*": (9, True), "(": (10, True), ")": (11, True),
    "-": (12, False), "_": (12, True),
    "=": (13, False), "+": (13, True),
    "[": (26, False), "{": (26, True),
    "]": (27, False), "}": (27, True),
    "\\": (43, False), "|": (43, True),
    ";": (39, False), ":": (39, True),
    "'": (40, False), '"': (40, True),
    "`": (41, False), "~": (41, True),
    ",": (51, False), "<": (51, True),
    ".": (52, False), ">": (52, True),
    "/": (53, False), "?": (53, True),
}


@dataclass
class EiRegion:
    x: int
    y: int
    width: int
    height: int
    scale: float
    mapping_id: str


class _DeviceKind(IntEnum):
    KEYBOARD = 1
    POINTER_ABSOLUTE = 2
    POINTER_BUTTON = 3
    POINTER_SCROLL = 4


class _DeviceState(IntEnum):
    INVALID = -1
    DISCONNECTED = 0
    CONNECTING = 1
    ABSENT = 2
    PAUSED = 3
    READY = 4


class _LibEiBinding:
    def __init__(self) -> None:
        lib = ctypes.CDLL(str(LIB_PATH))
        self.lib = lib

        lib.sky_ei_create_from_fd.argtypes = [ctypes.c_int]
        lib.sky_ei_create_from_fd.restype = ctypes.c_void_p

        lib.sky_ei_get_fd.argtypes = [ctypes.c_void_p]
        lib.sky_ei_get_fd.restype = ctypes.c_int

        lib.sky_ei_poll_and_dispatch.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.sky_ei_poll_and_dispatch.restype = ctypes.c_int

        lib.sky_ei_is_ready.argtypes = [ctypes.c_void_p]
        lib.sky_ei_is_ready.restype = ctypes.c_int

        lib.sky_ei_get_device_state.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.sky_ei_get_device_state.restype = ctypes.c_int

        lib.sky_ei_get_region_count.argtypes = [ctypes.c_void_p]
        lib.sky_ei_get_region_count.restype = ctypes.c_int

        lib.sky_ei_get_region.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_double),
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.sky_ei_get_region.restype = ctypes.c_int

        lib.sky_ei_get_keymap_xkb.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        lib.sky_ei_get_keymap_xkb.restype = ctypes.c_char_p

        lib.sky_ei_pointer_move_abs.argtypes = [
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_double,
        ]
        lib.sky_ei_pointer_move_abs.restype = ctypes.c_int

        lib.sky_ei_pointer_move_rel.argtypes = [
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_double,
        ]
        lib.sky_ei_pointer_move_rel.restype = ctypes.c_int

        lib.sky_ei_pointer_button.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_bool,
        ]
        lib.sky_ei_pointer_button.restype = ctypes.c_int

        lib.sky_ei_pointer_scroll_delta.argtypes = [
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_double,
        ]
        lib.sky_ei_pointer_scroll_delta.restype = ctypes.c_int

        lib.sky_ei_pointer_scroll_discrete.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        lib.sky_ei_pointer_scroll_discrete.restype = ctypes.c_int

        lib.sky_ei_pointer_scroll_stop.argtypes = [
            ctypes.c_void_p,
            ctypes.c_bool,
            ctypes.c_bool,
        ]
        lib.sky_ei_pointer_scroll_stop.restype = ctypes.c_int

        lib.sky_ei_keyboard_key.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_bool,
        ]
        lib.sky_ei_keyboard_key.restype = ctypes.c_int

        lib.sky_ei_destroy.argtypes = [ctypes.c_void_p]
        lib.sky_ei_destroy.restype = None


def _build_xkb_char_table(xkb_keymap_text: bytes) -> Dict[int, Tuple[int, bool, bool]]:
    """Builds {keysym: (evdev_keycode, shift, altgr)} from server XKB keymap."""
    table: Dict[int, Tuple[int, bool, bool]] = {}
    try:
        xkb = ctypes.CDLL("libxkbcommon.so.0")
    except OSError:
        return table

    xkb.xkb_context_new.argtypes = [ctypes.c_int]
    xkb.xkb_context_new.restype = ctypes.c_void_p
    xkb.xkb_context_unref.argtypes = [ctypes.c_void_p]
    xkb.xkb_context_unref.restype = None

    xkb.xkb_keymap_new_from_string.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_int,
    ]
    xkb.xkb_keymap_new_from_string.restype = ctypes.c_void_p
    xkb.xkb_keymap_unref.argtypes = [ctypes.c_void_p]
    xkb.xkb_keymap_unref.restype = None

    xkb.xkb_keymap_min_keycode.argtypes = [ctypes.c_void_p]
    xkb.xkb_keymap_min_keycode.restype = ctypes.c_uint32
    xkb.xkb_keymap_max_keycode.argtypes = [ctypes.c_void_p]
    xkb.xkb_keymap_max_keycode.restype = ctypes.c_uint32

    xkb.xkb_keymap_num_levels_for_key.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    xkb.xkb_keymap_num_levels_for_key.restype = ctypes.c_uint32

    xkb.xkb_keymap_key_get_syms_by_level.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_uint32)),
    ]
    xkb.xkb_keymap_key_get_syms_by_level.restype = ctypes.c_int

    ctx = xkb.xkb_context_new(0)
    if not ctx:
        return table
    try:
        km = xkb.xkb_keymap_new_from_string(ctx, xkb_keymap_text, 1, 0)
        if not km:
            return table
        try:
            min_kc = xkb.xkb_keymap_min_keycode(km)
            max_kc = xkb.xkb_keymap_max_keycode(km)
            syms_ptr = ctypes.POINTER(ctypes.c_uint32)()
            for xkb_kc in range(min_kc, max_kc + 1):
                evdev_kc = xkb_kc - 8
                if evdev_kc <= 0:
                    continue
                nlevels = min(4, xkb.xkb_keymap_num_levels_for_key(km, xkb_kc, 0))
                for lvl in range(nlevels):
                    count = xkb.xkb_keymap_key_get_syms_by_level(
                        km, xkb_kc, 0, lvl, ctypes.byref(syms_ptr)
                    )
                    if count == 1:
                        ks = int(syms_ptr[0])
                        if ks not in table:
                            shift = bool(lvl in (1, 3))
                            altgr = bool(lvl in (2, 3))
                            table[ks] = (evdev_kc, shift, altgr)
        finally:
            xkb.xkb_keymap_unref(km)
    finally:
        xkb.xkb_context_unref(ctx)
    return table


def _utf32_to_keysym(ch: str) -> Optional[int]:
    try:
        xkb = ctypes.CDLL("libxkbcommon.so.0")
        xkb.xkb_utf32_to_keysym.argtypes = [ctypes.c_uint32]
        xkb.xkb_utf32_to_keysym.restype = ctypes.c_uint32
        return int(xkb.xkb_utf32_to_keysym(ord(ch)))
    except OSError:
        return None


class WaylandInputController:
    """Thread-safe libei controller for visible mouse movement, clicks, scrolling, and keyboard."""

    READINESS_TIMEOUT_SEC = 1.0
    DISPATCH_TIMEOUT_MS = 50

    READY_CONNECTED = 1 << 0
    READY_PTR_ABS = 1 << 1
    READY_PTR_REL = 1 << 2
    READY_BUTTON = 1 << 3
    READY_SCROLL = 1 << 4
    READY_KBD = 1 << 5
    FLAG_DISCONNECTED = 1 << 6

    def __init__(self, eis_fd: int) -> None:
        try:
            self._ei = _LibEiBinding()
        except (AttributeError, OSError):
            try:
                os.close(int(eis_fd))
            except OSError as exc:
                log.error("Failed to close unclaimed EIS descriptor: %s", exc)
            raise
        self._ctx = self._ei.lib.sky_ei_create_from_fd(int(eis_fd))
        if not self._ctx:
            raise RuntimeError("Failed to initialize libei sender context from EIS fd.")
        self._lock = threading.RLock()
        self._readiness = threading.Condition(self._lock)
        self._running = False
        self._closed = False
        self._dispatch_thread: Optional[threading.Thread] = None
        self._pressed_keys: set[int] = set()
        self._pressed_buttons: set[int] = set()
        self._regions: List[EiRegion] = []
        self._xkb_keysym_map: Dict[int, Tuple[int, bool, bool]] = {}
        self._cursor_x: float = 0.0
        self._cursor_y: float = 0.0
        self._cursor_initialized = False

    def start(self, timeout_sec: float = 5.0) -> int:
        """Negotiates EIS seat/devices and waits until pointer + keyboard devices are resumed."""
        if self._closed:
            raise RuntimeError("Cannot start a closed libei input controller.")
        deadline = time.monotonic() + timeout_sec
        needed = self.READY_CONNECTED | self.READY_PTR_ABS | self.READY_BUTTON | self.READY_KBD
        while time.monotonic() < deadline:
            with self._readiness:
                poll_rc = self._ei.lib.sky_ei_poll_and_dispatch(
                    self._ctx, self.DISPATCH_TIMEOUT_MS
                )
                if poll_rc < 0:
                    state = self._device_state_locked(_DeviceKind.KEYBOARD)
                    if state == _DeviceState.DISCONNECTED:
                        raise self._device_error_locked(_DeviceKind.KEYBOARD, state)
                    raise RuntimeError(f"EIS event dispatch failed: {poll_rc}.")
                mask = self._ei.lib.sky_ei_is_ready(self._ctx)
                if mask & self.FLAG_DISCONNECTED:
                    raise RuntimeError("EIS server disconnected during handshake.")
                if (mask & needed) == needed:
                    self._load_regions_and_keymap_locked()
                    break
        else:
            mask = self._ei.lib.sky_ei_is_ready(self._ctx)
            states = self.readiness_snapshot
            raise TimeoutError(
                "Timed out waiting for EIS input devices to resume "
                f"(keyboard={states['keyboard']}, pointer={states['pointer_absolute']}, "
                f"button={states['pointer_button']}, mask=0x{mask:x})."
            )

        self._running = True
        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop, daemon=True, name="ei-dispatch"
        )
        self._dispatch_thread.start()

        if self._regions and not self._cursor_initialized:
            r0 = self._regions[0]
            self._cursor_x = r0.x + r0.width / 2.0
            self._cursor_y = r0.y + r0.height / 2.0
            self._cursor_initialized = True
        return mask

    def _device_state_locked(self, device: _DeviceKind) -> _DeviceState:
        if self._closed or not self._ctx:
            return _DeviceState.DISCONNECTED
        state = self._ei.lib.sky_ei_get_device_state(self._ctx, int(device))
        try:
            return _DeviceState(state)
        except ValueError:
            return _DeviceState.INVALID

    def _readiness_snapshot_locked(self) -> Tuple[_DeviceState, ...]:
        return tuple(self._device_state_locked(device) for device in _DeviceKind)

    @staticmethod
    def _device_name(device: _DeviceKind) -> str:
        return {
            _DeviceKind.KEYBOARD: "Keyboard",
            _DeviceKind.POINTER_ABSOLUTE: "Absolute pointer",
            _DeviceKind.POINTER_BUTTON: "Pointer button",
            _DeviceKind.POINTER_SCROLL: "Pointer scroll",
        }[device]

    def _device_error_locked(self, device: _DeviceKind, state: _DeviceState) -> RuntimeError:
        name = self._device_name(device)
        if self._closed or not self._ctx:
            return RuntimeError(f"{name} unavailable: the input controller is closed.")
        reasons = {
            _DeviceState.INVALID: "the input controller is invalid",
            _DeviceState.DISCONNECTED: (
                "the EIS connection or RemoteDesktop portal session is disconnected; "
                "reactivate SPIDEY to request a fresh authorized session"
            ),
            _DeviceState.CONNECTING: "the EIS connection has not completed",
            _DeviceState.ABSENT: (
                "the active portal session did not provide this device; "
                "desktop-control permission may need to be granted again"
            ),
            _DeviceState.PAUSED: "the compositor has paused this device",
            _DeviceState.READY: "libei rejected the input event despite the device being ready",
        }
        return RuntimeError(f"{name} unavailable: {reasons[state]}.")

    def _wait_until_ready_locked(
        self,
        device: _DeviceKind,
        timeout_sec: float,
    ) -> None:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        while True:
            if self._closed or not self._ctx:
                raise RuntimeError(
                    f"{self._device_name(device)} unavailable: the input controller is closed."
                )

            poll_rc = self._ei.lib.sky_ei_poll_and_dispatch(self._ctx, 0)
            if poll_rc < 0:
                state = self._device_state_locked(device)
                if state == _DeviceState.DISCONNECTED:
                    raise self._device_error_locked(device, state)
                raise RuntimeError(f"EIS event dispatch failed: {poll_rc}.")

            state = self._device_state_locked(device)
            if state == _DeviceState.READY:
                return
            if state in (_DeviceState.DISCONNECTED, _DeviceState.INVALID):
                raise self._device_error_locked(device, state)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                name = self._device_name(device)
                state_text = {
                    _DeviceState.CONNECTING: "still connecting",
                    _DeviceState.ABSENT: "not announced by the active portal session",
                    _DeviceState.PAUSED: "still paused by the compositor",
                }.get(state, "not ready")
                raise TimeoutError(
                    f"{name} {state_text} after {timeout_sec:.1f}s; no input was sent."
                )
            self._readiness.wait(remaining)

    def wait_until_ready(
        self,
        device: str = "keyboard",
        timeout_sec: float = READINESS_TIMEOUT_SEC,
    ) -> None:
        """Waits for a specific authorized EIS device to be resumed, without replaying actions."""
        device_map = {
            "keyboard": _DeviceKind.KEYBOARD,
            "pointer": _DeviceKind.POINTER_ABSOLUTE,
            "button": _DeviceKind.POINTER_BUTTON,
            "scroll": _DeviceKind.POINTER_SCROLL,
        }
        try:
            kind = device_map[device]
        except KeyError as exc:
            raise ValueError(f"Unknown input device: {device!r}") from exc
        with self._readiness:
            self._wait_until_ready_locked(kind, timeout_sec)

    @property
    def readiness_snapshot(self) -> Dict[str, str]:
        with self._readiness:
            return {
                device.name.lower(): self._device_state_locked(device).name.lower()
                for device in _DeviceKind
            }

    def _load_regions_and_keymap_locked(self) -> None:
        count = self._ei.lib.sky_ei_get_region_count(self._ctx)
        regions: List[EiRegion] = []
        x, y, w, h = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_uint32()
        scale = ctypes.c_double()
        mid_buf = ctypes.create_string_buffer(128)
        for i in range(count):
            rc = self._ei.lib.sky_ei_get_region(
                self._ctx,
                i,
                ctypes.byref(x),
                ctypes.byref(y),
                ctypes.byref(w),
                ctypes.byref(h),
                ctypes.byref(scale),
                mid_buf,
                128,
            )
            if rc == 0:
                regions.append(
                    EiRegion(
                        x=int(x.value),
                        y=int(y.value),
                        width=int(w.value),
                        height=int(h.value),
                        scale=float(scale.value),
                        mapping_id=mid_buf.value.decode("utf-8", errors="ignore"),
                    )
                )
        self._regions = regions

        km_len = ctypes.c_size_t(0)
        km_ptr = self._ei.lib.sky_ei_get_keymap_xkb(self._ctx, ctypes.byref(km_len))
        if km_ptr and km_len.value > 0:
            self._xkb_keysym_map = _build_xkb_char_table(km_ptr)

    def _dispatch_loop(self) -> None:
        while self._running:
            with self._readiness:
                if not self._ctx:
                    break
                previous = self._readiness_snapshot_locked()
                poll_rc = self._ei.lib.sky_ei_poll_and_dispatch(
                    self._ctx, self.DISPATCH_TIMEOUT_MS
                )
                current = self._readiness_snapshot_locked()
                if poll_rc < 0 or current != previous:
                    self._readiness.notify_all()
                if poll_rc < 0:
                    log.error("libei event dispatch failed with code %s.", poll_rc)
                if current != previous:
                    log.info(
                        "libei readiness changed (keyboard=%s, pointer=%s, button=%s, scroll=%s).",
                        current[0].name.lower(),
                        current[1].name.lower(),
                        current[2].name.lower(),
                        current[3].name.lower(),
                    )
                if poll_rc < 0 or any(
                    state == _DeviceState.DISCONNECTED for state in current
                ):
                    self._running = False

    @property
    def regions(self) -> List[EiRegion]:
        return list(self._regions)

    @property
    def logical_bounds(self) -> Tuple[int, int, int, int]:
        if not self._regions:
            return (0, 0, 1920, 1080)
        r = self._regions[0]
        return (r.x, r.y, r.width, r.height)

    @property
    def cursor_position(self) -> Tuple[float, float]:
        return (self._cursor_x, self._cursor_y)

    def _clamp_to_region(self, x: float, y: float) -> Tuple[float, float]:
        if not self._regions:
            return (max(0.0, x), max(0.0, y))
        for r in self._regions:
            if r.x <= x < r.x + r.width and r.y <= y < r.y + r.height:
                return (x, y)
        r0 = self._regions[0]
        cx = min(max(float(r0.x), x), float(r0.x + r0.width - 1))
        cy = min(max(float(r0.y), y), float(r0.y + r0.height - 1))
        return (cx, cy)

    def _dispatch_input_locked(
        self,
        device: _DeviceKind,
        dispatch: Callable[[], int],
    ) -> None:
        poll_rc = self._ei.lib.sky_ei_poll_and_dispatch(self._ctx, 0)
        if poll_rc < 0:
            state = self._device_state_locked(device)
            if state == _DeviceState.DISCONNECTED:
                raise self._device_error_locked(device, state)
            raise RuntimeError(f"EIS event dispatch failed: {poll_rc}.")
        state = self._device_state_locked(device)
        if state != _DeviceState.READY:
            raise self._device_error_locked(device, state)
        rc = dispatch()
        if rc != 0:
            raise self._device_error_locked(device, self._device_state_locked(device))

    def _release_pressed_keys(
        self,
        codes: Sequence[int],
        timeout_sec: float = READINESS_TIMEOUT_SEC,
    ) -> None:
        with self._readiness:
            pending = [code for code in dict.fromkeys(codes) if code in self._pressed_keys]
            if not pending:
                return
            self._wait_until_ready_locked(_DeviceKind.KEYBOARD, timeout_sec)
            failure: Optional[Exception] = None
            for code in reversed(pending):
                try:
                    self._dispatch_input_locked(
                        _DeviceKind.KEYBOARD,
                        lambda key=code: self._ei.lib.sky_ei_keyboard_key(
                            self._ctx, key, False
                        ),
                    )
                    self._pressed_keys.discard(code)
                except (RuntimeError, TimeoutError) as exc:
                    failure = failure or exc
            if failure is not None:
                raise RuntimeError(
                    f"Could not release one or more pressed keyboard keys: {failure}"
                ) from failure

    def _pointer_button_event(self, button_code: int, pressed: bool) -> None:
        if pressed:
            with self._readiness:
                self._dispatch_input_locked(
                    _DeviceKind.POINTER_BUTTON,
                    lambda: self._ei.lib.sky_ei_pointer_button(
                        self._ctx, button_code, True
                    ),
                )
                self._pressed_buttons.add(button_code)
            return

        with self._readiness:
            if button_code not in self._pressed_buttons:
                return
            self._wait_until_ready_locked(
                _DeviceKind.POINTER_BUTTON, self.READINESS_TIMEOUT_SEC
            )
            self._dispatch_input_locked(
                _DeviceKind.POINTER_BUTTON,
                lambda: self._ei.lib.sky_ei_pointer_button(
                    self._ctx, button_code, False
                ),
            )
            self._pressed_buttons.discard(button_code)

    def move_to_raw(
        self,
        x: float,
        y: float,
        *,
        readiness_timeout_sec: float = READINESS_TIMEOUT_SEC,
    ) -> None:
        tx, ty = self._clamp_to_region(x, y)
        with self._readiness:
            self._wait_until_ready_locked(
                _DeviceKind.POINTER_ABSOLUTE, readiness_timeout_sec
            )
            self._dispatch_input_locked(
                _DeviceKind.POINTER_ABSOLUTE,
                lambda: self._ei.lib.sky_ei_pointer_move_abs(self._ctx, tx, ty),
            )
            self._cursor_x = tx
            self._cursor_y = ty
            self._cursor_initialized = True

    def move_smooth(
        self,
        x: float,
        y: float,
        duration: float = 0.25,
        steps: int = 24,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        """Moves the cursor smoothly and visibly using an ease-in-out cubic curve."""
        self.wait_until_ready("pointer")
        tx, ty = self._clamp_to_region(x, y)
        sx, sy = self._cursor_x, self._cursor_y
        if not self._cursor_initialized:
            self.move_to_raw(tx, ty, readiness_timeout_sec=0.0)
            return True

        dist = math.hypot(tx - sx, ty - sy)
        if dist < 2.0 or duration <= 0.0 or steps <= 1:
            self.move_to_raw(tx, ty, readiness_timeout_sec=0.0)
            return True

        step_delay = duration / float(steps)
        for i in range(1, steps + 1):
            if cancel_event is not None and cancel_event.is_set():
                return False
            t = i / float(steps)
            # Cubic ease-in-out
            ease = 4 * t * t * t if t < 0.5 else 1 - pow(-2 * t + 2, 3) / 2.0
            nx = sx + (tx - sx) * ease
            ny = sy + (ty - sy) * ease
            self.move_to_raw(nx, ny, readiness_timeout_sec=0.0)
            time.sleep(step_delay)
        return True

    def move_normalized(
        self,
        nx: float,
        ny: float,
        duration: float = 0.25,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[float, float]:
        """Moves pointer using 0..1000 normalized screen coordinates."""
        rx, ry, rw, rh = self.logical_bounds
        px = rx + (max(0.0, min(1000.0, nx)) / 1000.0) * rw
        py = ry + (max(0.0, min(1000.0, ny)) / 1000.0) * rh
        self.move_smooth(px, py, duration=duration, cancel_event=cancel_event)
        return (px, py)

    def click(
        self,
        x: Optional[float] = None,
        y: Optional[float] = None,
        button: str = "left",
        clicks: int = 1,
        move_duration: float = 0.22,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if x is not None and y is not None:
            ok = self.move_smooth(x, y, duration=move_duration, cancel_event=cancel_event)
            if not ok:
                return
            time.sleep(0.03)

        btn_map = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}
        code = btn_map.get(button.lower(), BTN_LEFT)

        self.wait_until_ready("button")
        for i in range(max(1, clicks)):
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Click cancelled.")
            self._pointer_button_event(code, True)
            try:
                time.sleep(0.04)
            finally:
                self._pointer_button_event(code, False)
            if i + 1 < clicks:
                time.sleep(0.08)

    def drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        duration: float = 0.35,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if not self.move_smooth(x1, y1, duration=0.2, cancel_event=cancel_event):
            return
        btn_map = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}
        code = btn_map.get(button.lower(), BTN_LEFT)
        self.wait_until_ready("button")
        self._pointer_button_event(code, True)
        try:
            time.sleep(0.05)
            self.move_smooth(x2, y2, duration=duration, steps=30, cancel_event=cancel_event)
            time.sleep(0.04)
        finally:
            self._pointer_button_event(code, False)

    def scroll(
        self,
        dx: float = 0.0,
        dy: float = 0.0,
        x: Optional[float] = None,
        y: Optional[float] = None,
        steps: int = 8,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        if x is not None and y is not None:
            if not self.move_smooth(x, y, duration=0.18, cancel_event=cancel_event):
                return
        self.wait_until_ready("scroll")
        step_dx = dx / float(max(1, steps))
        step_dy = dy / float(max(1, steps))
        for _ in range(max(1, steps)):
            if cancel_event is not None and cancel_event.is_set():
                break
            with self._readiness:
                self._dispatch_input_locked(
                    _DeviceKind.POINTER_SCROLL,
                    lambda: self._ei.lib.sky_ei_pointer_scroll_delta(
                        self._ctx, step_dx, step_dy
                    ),
                )
            time.sleep(0.018)
        with self._readiness:
            self._dispatch_input_locked(
                _DeviceKind.POINTER_SCROLL,
                lambda: self._ei.lib.sky_ei_pointer_scroll_stop(
                    self._ctx, dx != 0.0, dy != 0.0
                ),
            )

    def _key_event(self, evdev_code: int, pressed: bool) -> None:
        with self._readiness:
            if not pressed:
                self._release_pressed_keys((evdev_code,))
                return
            self._dispatch_input_locked(
                _DeviceKind.KEYBOARD,
                lambda: self._ei.lib.sky_ei_keyboard_key(
                    self._ctx, evdev_code, True
                ),
            )
            self._pressed_keys.add(evdev_code)

    def _resolve_char(self, ch: str) -> Optional[Tuple[int, bool, bool]]:
        if ch == "\n":
            return (28, False, False)
        if ch == "\t":
            return (15, False, False)
        if self._xkb_keysym_map:
            ks = _utf32_to_keysym(ch)
            if ks is not None and ks in self._xkb_keysym_map:
                return self._xkb_keysym_map[ks]
        if ch in US_CHAR_MAP:
            kc, shift = US_CHAR_MAP[ch]
            return (kc, shift, False)
        return None

    def can_type_text(self, text: str) -> Tuple[bool, List[str]]:
        """Preflights every character against the active XKB/US keymap before sending any keystrokes."""
        missing: List[str] = []
        for ch in text:
            if self._resolve_char(ch) is None:
                if ch not in missing:
                    missing.append(ch)
        return (len(missing) == 0), missing

    def type_text(
        self,
        text: str,
        char_delay: float = 0.018,
        cancel_event: Optional[threading.Event] = None,
    ) -> int:
        """Preflights and types text via libei evdev key events. Aborts before any typing if unmapped."""
        ok, missing = self.can_type_text(text)
        if not ok:
            raise ValueError(
                f"Cannot type text cleanly: unmapped characters {missing!r} for active keyboard layout."
            )
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Typing cancelled before start.")
        self.wait_until_ready("keyboard")
        typed = 0
        for ch in text:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Typing interrupted mid-string.")
            mapping = self._resolve_char(ch)
            if mapping is None:
                raise ValueError(f"Unmapped character {ch!r}")
            kc, shift, altgr = mapping
            key_down = False
            shift_down = False
            altgr_down = False
            try:
                if shift:
                    self._key_event(EVDEV_KEYS["leftshift"], True)
                    shift_down = True
                    time.sleep(0.008)
                if altgr:
                    self._key_event(EVDEV_KEYS["rightalt"], True)
                    altgr_down = True
                    time.sleep(0.008)
                self._key_event(kc, True)
                key_down = True
                time.sleep(0.012)
                self._key_event(kc, False)
                key_down = False
                typed += 1
            finally:
                pressed_for_char: List[int] = []
                if shift_down:
                    pressed_for_char.append(EVDEV_KEYS["leftshift"])
                if altgr_down:
                    pressed_for_char.append(EVDEV_KEYS["rightalt"])
                if key_down:
                    pressed_for_char.append(kc)
                self._release_pressed_keys(pressed_for_char)
            if char_delay > 0:
                time.sleep(char_delay)
        return typed

    def press_key(self, key_name: str, hold_sec: float = 0.02) -> None:
        code = EVDEV_KEYS.get(key_name.strip().lower())
        if code is None:
            raise ValueError(f"Unknown key name: {key_name!r}")
        self.wait_until_ready("keyboard")
        self._key_event(code, True)
        try:
            time.sleep(hold_sec)
        finally:
            self._release_pressed_keys((code,))

    def hotkey(self, keys: Sequence[str]) -> None:
        """Presses a chord such as ['ctrl', 'c'] or ['super']."""
        codes: List[int] = []
        for k in keys:
            code = EVDEV_KEYS.get(k.strip().lower())
            if code is None:
                raise ValueError(f"Unknown key name in shortcut: {k!r}")
            codes.append(code)
        self.wait_until_ready("keyboard")
        pressed: List[int] = []
        try:
            for c in codes:
                self._key_event(c, True)
                pressed.append(c)
                time.sleep(0.015)
            time.sleep(0.03)
        finally:
            self._release_pressed_keys(pressed)

    def close(self) -> None:
        with self._readiness:
            if self._closed:
                return
            pressed_keys = tuple(self._pressed_keys)
            pressed_buttons = tuple(self._pressed_buttons)

        if pressed_keys:
            try:
                self._release_pressed_keys(pressed_keys)
            except (RuntimeError, TimeoutError) as exc:
                log.error("Could not release keyboard state before closing libei: %s", exc)
        for button_code in pressed_buttons:
            try:
                self._pointer_button_event(button_code, False)
            except (RuntimeError, TimeoutError) as exc:
                log.error("Could not release pointer button before closing libei: %s", exc)

        with self._readiness:
            self._closed = True
            self._running = False
            self._readiness.notify_all()
        if self._dispatch_thread and self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=1.0)
        with self._readiness:
            if self._ctx:
                self._ei.lib.sky_ei_destroy(self._ctx)
                self._ctx = None
