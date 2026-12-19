"""Authenticated local Unix IPC bridge to GNOME Shell DesktopService and Chrome Native Messaging host."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from ubuntu_sky.desktop_state import DesktopSnapshot, DesktopStateCache
from ubuntu_sky.security import (
    CancelToken,
    ensure_private_runtime_dir,
    get_gnome_shell_owner_pid,
    verify_peer_credentials,
)

log = logging.getLogger("spidey.bridge")

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 65536


def _write_secret_file(path: Path, secret: str) -> None:
    if path.is_symlink():
        path.unlink()
    tmp = path.with_suffix(".tmp")
    if tmp.is_symlink():
        tmp.unlink()
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, secret.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _recv_exact(conn: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def read_framed_json(conn: socket.socket) -> Optional[Dict[str, Any]]:
    hdr = _recv_exact(conn, 4)
    if hdr is None:
        return None
    (length,) = struct.unpack("!I", hdr)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Rejected oversized or empty frame: {length}")
    body = _recv_exact(conn, length)
    if body is None:
        return None
    parsed = json.loads(body.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Protocol frame must be a JSON object")
    return parsed


def write_framed_json(conn: socket.socket, obj: Dict[str, Any]) -> None:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise ValueError(f"Outgoing frame exceeds 64 KiB cap ({len(raw)} bytes)")
    conn.sendall(struct.pack("!I", len(raw)) + raw)


@dataclass
class BrowserTabInfo:
    profile_id: str
    profile_alias: str
    epoch: str
    window_id: int
    tab_id: int
    active: bool
    window_focused: bool
    window_state: str  # normal | minimized | maximized | fullscreen
    hostname: str
    title: str
    discarded: bool = False
    incognito: bool = False
    last_active_ts: float = 0.0

    @property
    def ref(self) -> str:
        return f"tab:{self.profile_id}:{self.window_id}:{self.tab_id}"


class BrowserBridgeState:
    """Tracks connected paired Chrome/Chromium MV3 profiles and verified window pairings."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tabs: Dict[str, BrowserTabInfo] = {}
        self._profiles: Dict[str, Dict[str, Any]] = {}  # profile_id -> metadata
        # (profile_alias, chrome_window_id) -> verified GNOME Meta.Window handle
        self._verified_window_map: Dict[Tuple[str, int], str] = {}

    def update_profile_snapshot(
        self,
        *,
        profile_id: str,
        profile_alias: str,
        epoch: str,
        extension_id: str,
        raw_tabs: List[Dict[str, Any]],
        background_navigation: bool = False,
    ) -> None:
        now = time.time()
        with self._lock:
            self._profiles[profile_id] = {
                "profile_alias": profile_alias,
                "epoch": epoch,
                "extension_id": extension_id,
                "updated_at": now,
                "background_navigation": background_navigation,
            }
            # Replace all tabs for this profile cleanly on resnapshot
            for k in [k for k, v in self._tabs.items() if v.profile_id == profile_id]:
                self._tabs.pop(k, None)
            for t in raw_tabs[:250]:
                if t.get("incognito"):
                    continue  # Never index incognito tabs
                url = str(t.get("url", ""))
                parsed = urlparse(url) if url else None
                host = (parsed.hostname or "").lower() if parsed and parsed.scheme in ("http", "https") else ""
                if not host:
                    host = str(t.get("hostname", "")).lower()
                wid = int(t.get("windowId", -1))
                tid = int(t.get("id", -1))
                if wid < 0 or tid < 0:
                    continue
                tab = BrowserTabInfo(
                    profile_id=profile_id,
                    profile_alias=profile_alias,
                    epoch=epoch,
                    window_id=wid,
                    tab_id=tid,
                    active=bool(t.get("active", False)),
                    window_focused=bool(t.get("windowFocused", False)),
                    window_state=str(t.get("windowState", "normal")).lower(),
                    hostname=host,
                    title=str(t.get("title", ""))[:180],
                    discarded=bool(t.get("discarded", False)),
                    incognito=False,
                    last_active_ts=float(t.get("lastActiveTs", now)),
                )
                self._tabs[tab.ref] = tab

    def clear_profile(self, profile_id: str) -> None:
        with self._lock:
            self._profiles.pop(profile_id, None)
            for k in [k for k, v in self._tabs.items() if v.profile_id == profile_id]:
                self._tabs.pop(k, None)
            for k in list(self._verified_window_map.keys()):
                if k[0] == profile_id:
                    self._verified_window_map.pop(k, None)

    def bind_verified_gnome_window(self, profile_id: str, chrome_window_id: int, gnome_handle: str) -> None:
        with self._lock:
            self._verified_window_map[(profile_id, chrome_window_id)] = gnome_handle

    def get_verified_gnome_window(self, profile_id: str, chrome_window_id: int) -> Optional[str]:
        with self._lock:
            return self._verified_window_map.get((profile_id, chrome_window_id))

    def prune_stale_gnome_handles(self, live_handles: Set[str]) -> None:
        with self._lock:
            for k in [k for k, h in self._verified_window_map.items() if h not in live_handles]:
                self._verified_window_map.pop(k, None)

    def reconcile_focus_pairing(self, profile_id: str, snap: Optional[DesktopSnapshot]) -> None:
        """Pairs a focused Chrome window with the concurrently focused GNOME Chrome Meta.Window (never guesses)."""
        if snap is None or snap.locked:
            return
        with self._lock:
            prof_tabs = [t for t in self._tabs.values() if t.profile_id == profile_id]
            if not prof_tabs:
                return
            focused_wids = {t.window_id for t in prof_tabs if t.window_focused}
            all_wids = {t.window_id for t in prof_tabs}
            chrome_wins = [
                w for w in snap.windows
                if not w.is_modal and ("chrome" in (w.app_id or "").lower() or "chromium" in (w.app_id or "").lower())
            ]
            # 1) Focused Chrome window matching focused GNOME Chrome window
            if len(focused_wids) == 1 and snap.focus:
                fw = snap.window_by_id(snap.focus)
                if fw and ("chrome" in (fw.app_id or "").lower() or "chromium" in (fw.app_id or "").lower()):
                    wid = next(iter(focused_wids))
                    self._verified_window_map[(profile_id, wid)] = fw.id
                    return
            # 2) Exactly one Chrome window open on both sides
            if len(all_wids) == 1 and len(chrome_wins) == 1:
                wid = next(iter(all_wids))
                self._verified_window_map[(profile_id, wid)] = chrome_wins[0].id

    def focused_tab_key(self):
        with self._lock:
            keys = [t.ref for t in self._tabs.values() if t.active and t.window_focused]
            return keys[0] if len(keys) == 1 else None

    def navigation_target(self):
        """Use only an unambiguous regular Chrome window with a compatible worker."""
        with self._lock:
            windows = {(t.profile_id, t.window_id, t.epoch) for t in self._tabs.values()}
            focused = {(t.profile_id, t.window_id, t.epoch) for t in self._tabs.values()
                       if t.window_focused}
            if not windows:
                return None
            choices = focused or windows
            if len(choices) != 1:
                # Several Chrome windows and none in front (e.g. the request was typed in SPIDEY's
                # own window): use the window whose tab was used most recently. The new tab opens
                # in the background either way, so the user's current tab is never touched.
                latest = max((t for t in self._tabs.values()
                              if (t.profile_id, t.window_id, t.epoch) in choices),
                             key=lambda t: (t.last_active_ts, t.window_id))
                choices = {(latest.profile_id, latest.window_id, latest.epoch)}
            target = next(iter(choices))
            if not self._profiles.get(target[0], {}).get("background_navigation"):
                return None
            return target

    def has_connected_profile(self) -> bool:
        with self._lock:
            return len(self._profiles) > 0

    def query_tabs(
        self,
        *,
        site: str = "",
        title_hint: str = "",
        profile_alias: str = "",
        limit: int = 5,
    ) -> List[BrowserTabInfo]:
        s_clean = site.strip().lower()
        t_clean = title_hint.strip().lower()
        p_clean = profile_alias.strip().lower()
        with self._lock:
            matches: List[BrowserTabInfo] = []
            for tab in self._tabs.values():
                if p_clean and tab.profile_alias.lower() != p_clean:
                    continue
                if s_clean:
                    # Strict normalized hostname check to block lookalike subdomains/paths
                    expected_hosts = {s_clean, f"www.{s_clean}"} if "." in s_clean else {f"{s_clean}.com", f"www.{s_clean}.com"}
                    if tab.hostname not in expected_hosts:
                        continue
                if t_clean:
                    if t_clean not in tab.title.lower() and t_clean not in tab.hostname:
                        continue
                matches.append(tab)
            matches.sort(key=lambda t: (0 if t.active else 1, -t.last_active_ts))
            return matches[:limit]

    def get_tab(self, ref: str) -> Optional[BrowserTabInfo]:
        with self._lock:
            return self._tabs.get(ref)


class DesktopBridgeServer:
    """Manages authenticated Unix sockets desktop.sock & browser.sock inside UID-owned 0700 runtime dir."""

    def __init__(
        self,
        state_cache: Optional[DesktopStateCache] = None,
        browser_state: Optional[BrowserBridgeState] = None,
        *,
        allowed_shell_pids: Optional[Set[int]] = None,
        enforce_shell_dbus_pid: bool = True,
        pairing_callback: Optional[Callable[[int, int], bool]] = None,
        on_snapshot: Optional[Callable[[DesktopSnapshot], None]] = None,
        on_connection_changed: Optional[Callable[[bool, bool], None]] = None,
    ) -> None:
        self.state = state_cache or DesktopStateCache()
        self.browser = browser_state or BrowserBridgeState()
        self._allowed_shell_pids = allowed_shell_pids
        self._enforce_shell_dbus_pid = enforce_shell_dbus_pid
        self._pairing_callback = pairing_callback
        self._on_snapshot = on_snapshot
        self._on_connection_changed = on_connection_changed

        self._lock = threading.RLock()
        self._running = False
        self._runtime_dir: Optional[Path] = None
        self._desktop_secret = secrets.token_urlsafe(32)
        self._browser_secret = secrets.token_urlsafe(32)

        self._desk_srv: Optional[socket.socket] = None
        self._desk_conn: Optional[socket.socket] = None
        self._desk_pid: Optional[int] = None
        self._desk_shell_owner: Optional[str] = None
        self._desk_cap: str = ""
        self._desk_seq = 0
        self._desk_write_lock = threading.Lock()
        self._pending_desk: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}

        self._brow_srv: Optional[socket.socket] = None
        self._brow_conns: Dict[str, socket.socket] = {}  # profile_id -> socket
        self._brow_write_lock = threading.Lock()
        self._pending_brow: Dict[str, Tuple[threading.Event, Dict[str, Any]]] = {}

        self._paired_pids: Set[int] = set()
        self._threads: List[threading.Thread] = []

    @property
    def desktop_connected(self) -> bool:
        with self._lock:
            return self._desk_conn is not None and bool(self._desk_cap)

    @property
    def browser_connected(self) -> bool:
        return self.browser.has_connected_profile()

    @property
    def desktop_socket_path(self) -> Optional[Path]:
        return (self._runtime_dir / "desktop.sock") if self._runtime_dir else None

    @property
    def browser_socket_path(self) -> Optional[Path]:
        return (self._runtime_dir / "browser.sock") if self._runtime_dir else None

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._runtime_dir = ensure_private_runtime_dir("spidey")
            _write_secret_file(self._runtime_dir / "desktop.secret", self._desktop_secret)
            _write_secret_file(self._runtime_dir / "browser.secret", self._browser_secret)

            desk_path = self._runtime_dir / "desktop.sock"
            brow_path = self._runtime_dir / "browser.sock"
            for p in (desk_path, brow_path):
                if p.exists() or p.is_symlink():
                    p.unlink()

            self._desk_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._desk_srv.bind(str(desk_path))
            os.chmod(desk_path, 0o600)
            self._desk_srv.listen(4)
            self._desk_srv.settimeout(0.5)

            self._brow_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._brow_srv.bind(str(brow_path))
            os.chmod(brow_path, 0o600)
            self._brow_srv.listen(8)
            self._brow_srv.settimeout(0.5)

            self._running = True
            t1 = threading.Thread(target=self._accept_desktop_loop, daemon=True, name="spidey-desk-srv")
            t2 = threading.Thread(target=self._accept_browser_loop, daemon=True, name="spidey-brow-srv")
            self._threads = [t1, t2]
            t1.start()
            t2.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._revoke_desktop_locked("bridge_stopped")
            for c in list(self._brow_conns.values()):
                try:
                    c.close()
                except Exception:
                    pass
            self._brow_conns.clear()
            for srv in (self._desk_srv, self._brow_srv):
                if srv is not None:
                    try:
                        srv.close()
                    except Exception:
                        pass
            self._desk_srv = None
            self._brow_srv = None

        for t in self._threads:
            t.join(timeout=1.5)
        self._threads = []

        if self._runtime_dir:
            for name in ("desktop.sock", "browser.sock", "desktop.secret", "browser.secret"):
                p = self._runtime_dir / name
                try:
                    if p.exists() or p.is_symlink():
                        p.unlink()
                except OSError:
                    pass

    def _notify_connection_changed(self) -> None:
        if self._on_connection_changed is not None:
            try:
                self._on_connection_changed(self.desktop_connected, self.browser_connected)
            except Exception:
                pass

    def _revoke_desktop_locked(self, reason: str) -> None:
        self._desk_cap = ""
        self._desk_pid = None
        if self._desk_conn is not None:
            try:
                self._desk_conn.close()
            except Exception:
                pass
            self._desk_conn = None
        for _rid, (ev, box) in list(self._pending_desk.items()):
            box.setdefault("result", {"status": "unavailable", "message": reason})
            ev.set()
        self._pending_desk.clear()

    def revoke_desktop_on_lock_or_owner_change(self, reason: str = "revoked") -> None:
        with self._lock:
            self._revoke_desktop_locked(reason)
        self._notify_connection_changed()

    def _verify_desktop_peer(self, pid: int, uid: int) -> bool:
        if uid != os.getuid():
            return False
        if self._allowed_shell_pids is not None:
            return pid in self._allowed_shell_pids
        if not self._enforce_shell_dbus_pid:
            return True
        owner, owner_pid = get_gnome_shell_owner_pid(timeout_sec=1.0)
        if owner_pid is None or owner_pid != pid:
            log.warning("Rejected desktop socket peer PID %d (org.gnome.Shell owner PID=%s)", pid, owner_pid)
            return False
        self._desk_shell_owner = owner
        if pid not in self._paired_pids:
            if self._pairing_callback is not None and not self._pairing_callback(pid, uid):
                return False
            self._paired_pids.add(pid)
        return True

    def _revalidate_shell_owner_if_needed(self) -> bool:
        with self._lock:
            if not self._desk_conn or self._desk_pid is None:
                return False
            if self._allowed_shell_pids is not None or not self._enforce_shell_dbus_pid:
                return True
            owner, owner_pid = get_gnome_shell_owner_pid(timeout_sec=0.8)
            if owner_pid != self._desk_pid or (self._desk_shell_owner and owner != self._desk_shell_owner):
                self._revoke_desktop_locked("gnome_shell_owner_changed")
                return False
            return True

    def _accept_desktop_loop(self) -> None:
        while self._running and self._desk_srv is not None:
            try:
                conn, _ = self._desk_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_desktop_client, args=(conn,), daemon=True, name="spidey-desk-peer"
            ).start()

    def _handle_desktop_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            pid, uid = verify_peer_credentials(conn)
            if not self._verify_desktop_peer(pid, uid):
                conn.close()
                return

            server_nonce = secrets.token_hex(16)
            write_framed_json(
                conn,
                {
                    "v": PROTOCOL_VERSION,
                    "op": "hello",
                    "serverNonce": server_nonce,
                    "serverPid": os.getpid(),
                },
            )
            auth = read_framed_json(conn)
            if not auth or auth.get("op") != "auth" or auth.get("v") != PROTOCOL_VERSION:
                conn.close()
                return
            epoch = str(auth.get("epoch", ""))
            client_nonce = str(auth.get("clientNonce", ""))
            proof = str(auth.get("proof", ""))
            expected_proof = hmac.new(
                self._desktop_secret.encode("utf-8"),
                f"{server_nonce}:{epoch}:{client_nonce}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(proof, expected_proof):
                log.warning("Desktop extension failed HMAC handshake.")
                conn.close()
                return

            server_proof = hmac.new(
                self._desktop_secret.encode("utf-8"),
                f"{client_nonce}:{server_nonce}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            cap = hmac.new(
                self._desktop_secret.encode("utf-8"),
                f"{server_nonce}:{client_nonce}:cap".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

            write_framed_json(conn, {"v": PROTOCOL_VERSION, "op": "auth_ok", "serverProof": server_proof, "paired": True})
            conn.settimeout(None)

            with self._lock:
                self._revoke_desktop_locked("replaced_by_new_shell_connection")
                self._desk_conn = conn
                self._desk_pid = pid
                self._desk_cap = cap
                self._desk_seq = 0
            self._notify_connection_changed()

            last_peer_seq = 0
            while self._running:
                msg = read_framed_json(conn)
                if msg is None:
                    break
                if msg.get("v") != PROTOCOL_VERSION:
                    continue
                mtype = msg.get("type")
                if mtype == "event":
                    seq = int(msg.get("seq", 0))
                    if seq <= last_peer_seq or not hmac.compare_digest(str(msg.get("cap", "")), cap):
                        continue
                    last_peer_seq = seq
                    if msg.get("event") == "snapshot" and isinstance(msg.get("data"), dict):
                        snap = DesktopSnapshot.from_wire(msg["data"])
                        self.state.update(snap)
                        self.browser.prune_stale_gnome_handles({w.id for w in snap.windows})
                        if self._on_snapshot is not None:
                            try:
                                self._on_snapshot(snap)
                            except Exception:
                                pass
                elif mtype == "reply":
                    rid = str(msg.get("requestId", ""))
                    with self._lock:
                        waiter = self._pending_desk.pop(rid, None)
                    if waiter is not None:
                        ev, box = waiter
                        box["result"] = msg.get("result") or {"status": "error"}
                        ev.set()
        except Exception as exc:
            log.debug("Desktop peer ended: %s", exc)
        finally:
            changed = False
            with self._lock:
                if self._desk_conn is conn:
                    self._revoke_desktop_locked("desktop_disconnected")
                    changed = True
                else:
                    try:
                        conn.close()
                    except Exception:
                        pass
            if changed:
                self._notify_connection_changed()

    def request_desktop(
        self,
        op: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout_sec: float = 2.0,
        cancel_token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        """Sends an authenticated, sequenced request to GNOME Shell DesktopService and awaits verified result."""
        if cancel_token is not None and cancel_token.is_cancelled():
            return {"status": "interrupted", "message": cancel_token.reason or "Interrupted before desktop request."}
        if not self.desktop_connected:
            return {"status": "unavailable", "message": "GNOME Shell desktop service is not connected."}
        if not self._revalidate_shell_owner_if_needed():
            return {"status": "unavailable", "message": "GNOME Shell owner verification failed."}

        snap = self.state.get()
        if snap and snap.locked and op != "snapshot":
            return {"status": "denied", "message": "Desktop is locked."}

        req_id = f"dr_{secrets.token_hex(6)}"
        ev = threading.Event()
        box: Dict[str, Any] = {}

        with self._lock:
            conn = self._desk_conn
            cap = self._desk_cap
            if not conn or not cap:
                return {"status": "unavailable", "message": "GNOME Shell desktop service disconnected."}
            self._desk_seq += 1
            seq = self._desk_seq
            self._pending_desk[req_id] = (ev, box)

        msg = dict(payload or {})
        msg.update(
            {
                "v": PROTOCOL_VERSION,
                "op": op,
                "requestId": req_id,
                "seq": seq,
                "cap": cap,
                "deadlineMs": int(timeout_sec * 1000),
            }
        )
        try:
            with self._desk_write_lock:
                write_framed_json(conn, msg)
        except Exception as exc:
            with self._lock:
                self._pending_desk.pop(req_id, None)
            return {"status": "unavailable", "message": f"Desktop send failed: {exc}"}

        deadline = time.monotonic() + timeout_sec
        while not ev.is_set():
            if cancel_token is not None and cancel_token.is_cancelled():
                with self._lock:
                    self._pending_desk.pop(req_id, None)
                return {"status": "interrupted", "message": cancel_token.reason or "Cancelled."}
            rem = deadline - time.monotonic()
            if rem <= 0:
                with self._lock:
                    self._pending_desk.pop(req_id, None)
                return {"status": "timeout", "message": f"Desktop request {op!r} timed out.", "requestId": req_id}
            ev.wait(min(0.05, rem))

        res = box.get("result") or {"status": "outcome_unknown"}
        if res.get("status") == "verified" and op == "snapshot" and isinstance(res.get("snapshot"), dict):
            self.state.update(DesktopSnapshot.from_wire(res["snapshot"]))
        return res

    def refresh_snapshot(self, *, cancel_token: Optional[CancelToken] = None) -> Optional[DesktopSnapshot]:
        res = self.request_desktop("snapshot", timeout_sec=1.5, cancel_token=cancel_token)
        if res.get("status") == "verified" and isinstance(res.get("snapshot"), dict):
            snap = DesktopSnapshot.from_wire(res["snapshot"])
            self.state.update(snap)
            return snap
        return self.state.get()

    # ------------------------------------------------------------------
    # Browser Native Messaging Host Bridge ($XDG_RUNTIME_DIR/spidey/browser.sock)
    # ------------------------------------------------------------------
    def _accept_browser_loop(self) -> None:
        while self._running and self._brow_srv is not None:
            try:
                conn, _ = self._brow_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_browser_client, args=(conn,), daemon=True, name="spidey-brow-peer"
            ).start()

    def _handle_browser_client(self, conn: socket.socket) -> None:
        profile_id = ""
        try:
            conn.settimeout(None)
            _pid, uid = verify_peer_credentials(conn)
            if uid != os.getuid():
                conn.close()
                return
            try:
                write_framed_json(conn, {"v": PROTOCOL_VERSION, "op": "snapshot", "requestId": "bridge_init_snap"})
            except Exception:
                pass

            while self._running:
                msg = read_framed_json(conn)
                if msg is None:
                    break
                if msg.get("v") != PROTOCOL_VERSION:
                    continue
                op = msg.get("op")
                if op == "hello":
                    profile_id = str(msg.get("profileId", "")).strip()[:64] or f"prof_{_pid}"
                    profile_alias = str(msg.get("profileAlias", "default")).strip()[:40]
                    ext_id = str(msg.get("extensionId", "")).strip()[:64]
                    if not ext_id:
                        break
                    with self._lock:
                        self._brow_conns[profile_id] = conn
                    write_framed_json(conn, {"v": PROTOCOL_VERSION, "op": "hello_ok", "paired": True})
                    self._notify_connection_changed()
                elif op == "tabs_snapshot":
                    newly_registered = False
                    if not profile_id:
                        ext_id = str(msg.get("extensionId", "")).strip()[:64]
                        if not ext_id:
                            break
                        profile_id = str(msg.get("profileId", "")).strip()[:64] or f"prof_{_pid}"
                        with self._lock:
                            self._brow_conns[profile_id] = conn
                            newly_registered = True
                    self.browser.update_profile_snapshot(
                        profile_id=profile_id,
                        profile_alias=str(msg.get("profileAlias", "default")),
                        epoch=str(msg.get("epoch", "")),
                        extension_id=str(msg.get("extensionId", "")),
                        raw_tabs=list(msg.get("tabs") or []),
                        background_navigation=msg.get("backgroundNavigation") is True,
                    )
                    self.browser.reconcile_focus_pairing(profile_id, self.state.get())
                    if newly_registered:
                        self._notify_connection_changed()
                elif op == "reply":
                    rid = str(msg.get("requestId", ""))
                    with self._lock:
                        waiter = self._pending_brow.pop(rid, None)
                    if waiter is not None:
                        ev, box = waiter
                        box["result"] = msg.get("result") or {"status": "error"}
                        ev.set()
        except Exception as exc:
            log.debug("Browser host connection ended: %s", exc)
        finally:
            brow_removed = False
            if profile_id:
                self.browser.clear_profile(profile_id)
                with self._lock:
                    if self._brow_conns.get(profile_id) is conn:
                        self._brow_conns.pop(profile_id, None)
                        brow_removed = True
            if brow_removed:
                self._notify_connection_changed()
            try:
                conn.close()
            except Exception:
                pass

    def request_browser(
        self,
        profile_id: str,
        op: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        timeout_sec: float = 2.0,
        cancel_token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        if cancel_token is not None and cancel_token.is_cancelled():
            return {"status": "interrupted", "message": "Interrupted."}
        with self._lock:
            conn = self._brow_conns.get(profile_id)
        if conn is None:
            return {"status": "unavailable", "message": "Chrome tab bridge is not connected for this profile."}

        req_id = f"br_{secrets.token_hex(6)}"
        ev = threading.Event()
        box: Dict[str, Any] = {}
        with self._lock:
            self._pending_brow[req_id] = (ev, box)

        msg = dict(payload or {})
        msg.update({"v": PROTOCOL_VERSION, "op": op, "requestId": req_id})
        try:
            with self._brow_write_lock:
                if cancel_token is not None and cancel_token.is_cancelled():
                    with self._lock:
                        self._pending_brow.pop(req_id, None)
                    return {"status": "interrupted"}
                write_framed_json(conn, msg)
        except Exception as exc:
            with self._lock:
                self._pending_brow.pop(req_id, None)
            return {"status": "unavailable", "message": f"Browser bridge write failed: {exc}"}

        deadline = time.monotonic() + timeout_sec
        while not ev.is_set():
            if cancel_token is not None and cancel_token.is_cancelled():
                with self._lock:
                    self._pending_brow.pop(req_id, None)
                return {"status": "interrupted"}
            rem = deadline - time.monotonic()
            if rem <= 0:
                with self._lock:
                    self._pending_brow.pop(req_id, None)
                return {"status": "timeout", "message": f"Browser request {op!r} timed out."}
            ev.wait(min(0.05, rem))
        return box.get("result") or {"status": "outcome_unknown"}
