"""XDG Desktop Portal ScreenCast + RemoteDesktop session manager for Wayland."""

from __future__ import annotations

import os
import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJ_PATH = "/org/freedesktop/portal/desktop"
REMOTE_DESKTOP_IFACE = "org.freedesktop.portal.RemoteDesktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
SESSION_IFACE = "org.freedesktop.portal.Session"
REQUEST_IFACE = "org.freedesktop.portal.Request"
log = logging.getLogger(__name__)


@dataclass
class PortalStream:
    node_id: int
    position: Tuple[int, int] = (0, 0)
    size: Tuple[int, int] = (0, 0)
    source_type: int = 1
    mapping_id: str = ""


@dataclass
class PortalGrants:
    session_handle: str
    devices: int = 0
    streams: List[PortalStream] = field(default_factory=list)
    restore_token: str = ""
    pipewire_fd: Optional[int] = None
    eis_fd: Optional[int] = None


class PortalError(RuntimeError):
    """Raised when XDG Desktop Portal rejects, cancels, or fails a request."""


class DesktopPortalSession:
    """Manages an authorized Wayland ScreenCast and/or RemoteDesktop portal session."""

    def __init__(self) -> None:
        self._bus: Gio.DBusConnection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._sender_token = self._bus.get_unique_name()[1:].replace(".", "_")
        self._grants: Optional[PortalGrants] = None
        self._closed = False

    @property
    def grants(self) -> Optional[PortalGrants]:
        return self._grants

    @property
    def is_open(self) -> bool:
        return not self._closed and self._grants is not None

    def _next_token(self, prefix: str) -> str:
        return f"sky_{prefix}_{uuid.uuid4().hex[:12]}"

    def _call_portal_request(
        self,
        interface: str,
        method: str,
        params: GLib.Variant,
        handle_token: str,
        timeout_sec: float = 120.0,
    ) -> Tuple[int, Dict[str, object]]:
        expected_path = f"/org/freedesktop/portal/desktop/request/{self._sender_token}/{handle_token}"
        done = threading.Event()
        outcome: Dict[str, object] = {}

        loop = GLib.MainLoop()

        def on_response(_conn, _sender, _obj_path, _iface, _signal, parameters, _user_data):
            code, results = parameters.unpack()
            outcome["code"] = int(code)
            outcome["results"] = results
            done.set()
            if loop.is_running():
                loop.quit()

        sub_id = self._bus.signal_subscribe(
            PORTAL_BUS_NAME,
            REQUEST_IFACE,
            "Response",
            expected_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
            None,
        )

        # Also handle timeout cleanly
        def on_timeout():
            if not done.is_set():
                outcome["timeout"] = True
                if loop.is_running():
                    loop.quit()
            return False

        timeout_id = GLib.timeout_add(int(timeout_sec * 1000), on_timeout)

        try:
            res = self._bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJ_PATH,
                interface,
                method,
                params,
                GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            )
            returned_path = res.unpack()[0]
            if returned_path != expected_path:
                # Re-subscribe if portal overrode the path (rare)
                self._bus.signal_unsubscribe(sub_id)
                sub_id = self._bus.signal_subscribe(
                    PORTAL_BUS_NAME,
                    REQUEST_IFACE,
                    "Response",
                    returned_path,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    on_response,
                    None,
                )

            if not done.is_set():
                loop.run()
        finally:
            GLib.source_remove(timeout_id)
            self._bus.signal_unsubscribe(sub_id)

        if outcome.get("timeout"):
            raise PortalError(f"Portal request {interface}.{method} timed out after {timeout_sec}s.")

        code = int(outcome.get("code", 2))
        results = outcome.get("results", {})
        if code == 1:
            raise PortalError(f"User cancelled portal consent for {interface}.{method}.")
        if code != 0:
            raise PortalError(f"Portal {interface}.{method} failed with response code {code}: {results}")
        return code, results

    def open(
        self,
        *,
        screencast: bool = True,
        remote_desktop: bool = True,
        device_types: int = 3,  # 1=keyboard, 2=pointer, 4=touch
        cursor_mode: int = 2,   # 2=embedded cursor
        persist_mode: int = 2,  # 2=persistent until revoked
        restore_token: str = "",
        parent_window: str = "",
        timeout_sec: float = 120.0,
    ) -> PortalGrants:
        """Create and authorize the portal session, returning PipeWire + EIS file descriptors."""
        if not screencast and not remote_desktop:
            raise ValueError("At least one of screencast or remote_desktop must be True.")

        if self._grants is not None:
            self.close()

        self._closed = False
        sess_token = self._next_token("sess")
        create_tok = self._next_token("create")

        primary_iface = REMOTE_DESKTOP_IFACE if remote_desktop else SCREENCAST_IFACE
        try:
            _, res = self._call_portal_request(
                primary_iface,
                "CreateSession",
                GLib.Variant(
                    "(a{sv})",
                    (
                        {
                            "handle_token": GLib.Variant("s", create_tok),
                            "session_handle_token": GLib.Variant("s", sess_token),
                        },
                    ),
                ),
                create_tok,
                timeout_sec=timeout_sec,
            )
            session_handle = str(res["session_handle"])
            grants = PortalGrants(session_handle=session_handle)
            self._grants = grants

            if remote_desktop:
                dev_tok = self._next_token("dev")
                dev_opts: Dict[str, GLib.Variant] = {
                    "handle_token": GLib.Variant("s", dev_tok),
                    "types": GLib.Variant("u", device_types),
                    "persist_mode": GLib.Variant("u", persist_mode),
                }
                if restore_token:
                    dev_opts["restore_token"] = GLib.Variant("s", restore_token)
                self._call_portal_request(
                    REMOTE_DESKTOP_IFACE,
                    "SelectDevices",
                    GLib.Variant("(oa{sv})", (session_handle, dev_opts)),
                    dev_tok,
                    timeout_sec=timeout_sec,
                )

            if screencast:
                src_tok = self._next_token("src")
                src_opts: Dict[str, GLib.Variant] = {
                    "handle_token": GLib.Variant("s", src_tok),
                    "types": GLib.Variant("u", 1),  # 1 = MONITOR
                    "multiple": GLib.Variant("b", False),
                    "cursor_mode": GLib.Variant("u", cursor_mode),
                }
                if not remote_desktop:
                    src_opts["persist_mode"] = GLib.Variant("u", persist_mode)
                    if restore_token:
                        src_opts["restore_token"] = GLib.Variant("s", restore_token)
                self._call_portal_request(
                    SCREENCAST_IFACE,
                    "SelectSources",
                    GLib.Variant("(oa{sv})", (session_handle, src_opts)),
                    src_tok,
                    timeout_sec=timeout_sec,
                )

            start_tok = self._next_token("start")
            _, start_res = self._call_portal_request(
                primary_iface,
                "Start",
                GLib.Variant(
                    "(osa{sv})",
                    (session_handle, parent_window, {"handle_token": GLib.Variant("s", start_tok)}),
                ),
                start_tok,
                timeout_sec=timeout_sec,
            )

            for node_id, props in start_res.get("streams", []):
                pos = tuple(props.get("position", (0, 0)))
                size = tuple(props.get("size", (0, 0)))
                grants.streams.append(
                    PortalStream(
                        node_id=int(node_id),
                        position=(int(pos[0]), int(pos[1])),
                        size=(int(size[0]), int(size[1])),
                        source_type=int(props.get("source_type", 1)),
                        mapping_id=str(props.get("mapping_id", "")),
                    )
                )
            grants.devices = int(start_res.get("devices", 0))
            grants.restore_token = str(start_res.get("restore_token", ""))

            if screencast:
                if not grants.streams:
                    raise PortalError("ScreenCast started without any video streams.")
                grants.pipewire_fd = self._open_fd(
                    SCREENCAST_IFACE,
                    "OpenPipeWireRemote",
                    GLib.Variant("(oa{sv})", (session_handle, {})),
                )

            if remote_desktop:
                grants.eis_fd = self._open_fd(
                    REMOTE_DESKTOP_IFACE,
                    "ConnectToEIS",
                    GLib.Variant("(oa{sv})", (session_handle, {})),
                )

            return grants
        except Exception:
            self.close()
            raise

    def _open_fd(self, interface: str, method: str, params: GLib.Variant) -> int:
        res_variant, out_fd_list = self._bus.call_with_unix_fd_list_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJ_PATH,
            interface,
            method,
            params,
            GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            None,
        )
        if out_fd_list is None:
            raise PortalError(f"{interface}.{method} returned no UnixFDList.")
        fd_idx = int(res_variant.unpack()[0])
        borrowed_fd = out_fd_list.get(fd_idx)
        return os.dup(borrowed_fd)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._grants is not None:
            if self._grants.pipewire_fd is not None:
                try:
                    os.close(self._grants.pipewire_fd)
                except OSError:
                    log.exception("Failed to close PipeWire portal file descriptor.")
                self._grants.pipewire_fd = None
            # Note: eis_fd ownership is transferred to libei when passed to sky_ei_create_from_fd.
            # Only close if libei didn't take it yet (caller clears eis_fd upon handoff).
            if self._grants.eis_fd is not None:
                try:
                    os.close(self._grants.eis_fd)
                except OSError:
                    log.exception("Failed to close EIS portal file descriptor.")
                self._grants.eis_fd = None
            try:
                self._bus.call_sync(
                    PORTAL_BUS_NAME,
                    self._grants.session_handle,
                    SESSION_IFACE,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    -1,
                    None,
                )
            except GLib.Error:
                log.exception("Failed to close RemoteDesktop portal session.")
            self._grants = None
