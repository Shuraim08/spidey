"""Phase 3 security, execution generation, one-use approval, mutation queue, and action-scope primitives."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import queue
import re
import secrets
import shutil
import socket
import stat
import struct
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


def resolve_x_runtime_dir() -> Path:
    """Returns XDG_RUNTIME_DIR or a UID-owned restricted fallback."""
    raw = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if raw:
        return Path(raw)
    return Path(f"/tmp/spidey-runtime-{os.getuid()}")


def ensure_private_runtime_dir(name: str = "spidey") -> Path:
    """Creates and verifies a non-symlinked, UID-owned 0700 directory inside XDG_RUNTIME_DIR."""
    base = resolve_x_runtime_dir()
    base.mkdir(parents=True, exist_ok=True)
    if base.is_symlink():
        raise PermissionError(f"Runtime base path must not be a symlink: {base}")
    target = base / name
    if target.is_symlink():
        raise PermissionError(f"Private runtime directory must not be a symlink: {target}")
    if target.exists():
        st = target.lstat()
        if not stat.S_ISDIR(st.st_mode):
            raise PermissionError(f"Expected directory at {target}")
        if st.st_uid != os.getuid():
            raise PermissionError(f"Runtime directory {target} is not owned by UID {os.getuid()}")
        os.chmod(target, 0o700)
    else:
        target.mkdir(mode=0o700, parents=False, exist_ok=False)
        os.chmod(target, 0o700)
    return target


def verify_peer_credentials(conn: socket.socket) -> Tuple[int, int]:
    """Reads SO_PEERCRED (pid, uid) and enforces same-UID peer identity."""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _gid = struct.unpack("3i", raw)
    if uid != os.getuid():
        raise PermissionError(f"Rejected peer UID {uid} (expected {os.getuid()})")
    return int(pid), int(uid)


def get_gnome_shell_owner_pid(timeout_sec: float = 1.5) -> Tuple[Optional[str], Optional[int]]:
    """Queries session D-Bus org.freedesktop.DBus for org.gnome.Shell unique owner name and PID."""
    try:
        from gi.repository import Gio, GLib  # type: ignore

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        owner_res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetNameOwner",
            GLib.Variant("(s)", ("org.gnome.Shell",)),
            GLib.VariantType("(s)"),
            Gio.DBusCallFlags.NONE,
            int(timeout_sec * 1000),
            None,
        )
        unique_name = str(owner_res.unpack()[0])
        pid_res = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (unique_name,)),
            GLib.VariantType("(u)"),
            Gio.DBusCallFlags.NONE,
            int(timeout_sec * 1000),
            None,
        )
        pid = int(pid_res.unpack()[0])
        return unique_name, pid
    except Exception:
        return None, None


def payload_digest(payload: Any) -> str:
    """Computes a canonical SHA-256 hex digest for approval binding."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class CancelToken:
    """Cooperative cancellation token bound to exact session/cancel generations and deadline."""

    def __init__(
        self,
        coordinator: "GenerationCoordinator",
        *,
        session_gen: int,
        cancel_gen: int,
        turn_id: str,
        request_id: str,
        task_id: Optional[str] = None,
        step_index: Optional[int] = None,
        deadline: float = 0.0,
    ) -> None:
        self._coord = coordinator
        self.session_gen = session_gen
        self.cancel_gen = cancel_gen
        self.turn_id = turn_id
        self.request_id = request_id
        self.task_id = task_id
        self.step_index = step_index
        self.deadline = deadline
        self._local_event = threading.Event()
        self.reason: str = ""

    def cancel(self, reason: str = "cancelled") -> None:
        if not self.reason:
            self.reason = reason
        self._local_event.set()

    def is_cancelled(self) -> bool:
        if self._local_event.is_set():
            return True
        if self._coord.is_stale(self.session_gen, self.cancel_gen):
            if not self.reason:
                self.reason = "superseded_by_stop_or_disconnect"
            return True
        if self.deadline > 0.0 and time.monotonic() > self.deadline:
            if not self.reason:
                self.reason = "deadline_exceeded"
            return True
        return False

    # Compatibility with threading.Event loops in WaylandInputController / waits
    def is_set(self) -> bool:
        return self.is_cancelled()

    def wait(self, timeout: Optional[float] = None) -> bool:
        if self.is_cancelled():
            return True
        end = None if timeout is None else (time.monotonic() + timeout)
        while True:
            if self.is_cancelled():
                return True
            step = 0.02
            if end is not None:
                rem = end - time.monotonic()
                if rem <= 0:
                    return self.is_cancelled()
                step = min(step, rem)
            self._local_event.wait(step)


class GenerationCoordinator:
    """Monotonic generation, stop propagation, and late-output gatekeeper."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._session_gen = 1
        self._cancel_gen = 1
        self._sharing_gen = 1
        self._turn_seq = 0
        self._req_seq = 0
        self._current_turn_id = "turn_0"
        self._stopped = False
        self._suppress_audio_through_cancel_gen = 0
        self._blockers: set[threading.Event] = set()

    @property
    def session_gen(self) -> int:
        with self._lock:
            return self._session_gen

    @property
    def cancel_gen(self) -> int:
        with self._lock:
            return self._cancel_gen

    @property
    def sharing_gen(self) -> int:
        with self._lock:
            return self._sharing_gen

    @property
    def current_turn_id(self) -> str:
        with self._lock:
            return self._current_turn_id

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    def snapshot_generations(self) -> Tuple[int, int, str]:
        with self._lock:
            return self._session_gen, self._cancel_gen, self._current_turn_id

    def is_stale(self, session_gen: int, cancel_gen: int) -> bool:
        with self._lock:
            return self._stopped or session_gen != self._session_gen or cancel_gen != self._cancel_gen

    def bump_session(self, reason: str = "session_reset") -> int:
        with self._lock:
            self._session_gen += 1
            self._cancel_gen += 1
            self._suppress_audio_through_cancel_gen = self._cancel_gen
            self._stopped = False
            self._wake_blockers_locked()
            return self._session_gen

    def bump_sharing(self) -> int:
        with self._lock:
            self._sharing_gen += 1
            return self._sharing_gen

    def begin_user_turn(self, *, clear_stop: bool = True) -> str:
        """Starts a new explicit user turn; only explicit user turns re-arm execution after stop."""
        with self._lock:
            self._turn_seq += 1
            self._current_turn_id = f"turn_{self._turn_seq}"
            if clear_stop and self._stopped:
                self._stopped = False
                self._cancel_gen += 1
            return self._current_turn_id

    def next_request_id(self) -> str:
        with self._lock:
            self._req_seq += 1
            return f"req_{self._req_seq}"

    def make_token(
        self,
        *,
        task_id: Optional[str] = None,
        step_index: Optional[int] = None,
        turn_id: Optional[str] = None,
        timeout_sec: float = 30.0,
    ) -> CancelToken:
        with self._lock:
            self._req_seq += 1
            req_id = f"req_{self._req_seq}"
            deadline = (time.monotonic() + timeout_sec) if timeout_sec > 0 else 0.0
            tok = CancelToken(
                self,
                session_gen=self._session_gen,
                cancel_gen=self._cancel_gen,
                turn_id=turn_id or self._current_turn_id,
                request_id=req_id,
                task_id=task_id,
                step_index=step_index,
                deadline=deadline,
            )
            if self._stopped:
                tok.cancel("stop_active")
            return tok

    def trigger_stop(self, reason: str = "emergency_stop") -> int:
        """Immediately advances cancel_gen, suppresses in-flight audio, and wakes all blockers."""
        with self._lock:
            self._cancel_gen += 1
            self._suppress_audio_through_cancel_gen = self._cancel_gen
            self._stopped = True
            self._wake_blockers_locked()
            return self._cancel_gen

    def trigger_barge_in(self) -> int:
        """Suppresses stale AI audio on voice barge-in without cancelling active desktop tasks."""
        with self._lock:
            self._suppress_audio_through_cancel_gen = max(self._suppress_audio_through_cancel_gen, self._cancel_gen)
            return self._cancel_gen

    def bump_cancel(self, reason: str = "paused") -> int:
        """Cancels in-flight tokens and wakes blockers on pause/disconnect without entering STOPPED."""
        with self._lock:
            self._cancel_gen += 1
            self._suppress_audio_through_cancel_gen = self._cancel_gen
            self._wake_blockers_locked()
            return self._cancel_gen

    def clear_stop_explicit(self) -> int:
        """Called only when resuming explicitly or starting a new session/turn."""
        with self._lock:
            self._stopped = False
            self._cancel_gen += 1
            return self._cancel_gen

    def should_suppress_audio(self, packet_cancel_gen: int) -> bool:
        with self._lock:
            return self._stopped or packet_cancel_gen <= self._suppress_audio_through_cancel_gen

    def clear_audio_suppression_for_new_turn(self) -> None:
        with self._lock:
            if not self._stopped:
                # Only allow audio emitted strictly on future generation
                self._suppress_audio_through_cancel_gen = min(
                    self._suppress_audio_through_cancel_gen, self._cancel_gen - 1
                )

    def register_blocker(self, ev: threading.Event) -> None:
        with self._lock:
            self._blockers.add(ev)
            if self._stopped:
                ev.set()

    def unregister_blocker(self, ev: threading.Event) -> None:
        with self._lock:
            self._blockers.discard(ev)

    def _wake_blockers_locked(self) -> None:
        for ev in list(self._blockers):
            ev.set()


@dataclass
class OneUseApproval:
    approval_id: str
    canonical_action: str
    destination: str
    payload_digest: str
    task_id: Optional[str]
    step_index: Optional[int]
    target_ref: str
    session_gen: int
    cancel_gen: int
    expires_at: float
    consumed: bool = False


class ApprovalStore:
    """Issues and atomically consumes local one-use approvals bound to action, target, digest, and generation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: Dict[str, OneUseApproval] = {}

    def issue(
        self,
        *,
        canonical_action: str,
        destination: str,
        payload_digest_hex: str,
        task_id: Optional[str],
        step_index: Optional[int],
        target_ref: str,
        session_gen: int,
        cancel_gen: int,
        ttl_sec: float = 90.0,
    ) -> OneUseApproval:
        now = time.monotonic()
        rec = OneUseApproval(
            approval_id=f"apr_{secrets.token_urlsafe(12)}",
            canonical_action=canonical_action,
            destination=destination,
            payload_digest=payload_digest_hex,
            task_id=task_id,
            step_index=step_index,
            target_ref=target_ref,
            session_gen=session_gen,
            cancel_gen=cancel_gen,
            expires_at=now + ttl_sec,
        )
        with self._lock:
            # Prune expired
            expired = [k for k, v in self._tokens.items() if v.expires_at < now or v.consumed]
            for k in expired[:64]:
                self._tokens.pop(k, None)
            self._tokens[rec.approval_id] = rec
        return rec

    def verify_and_consume(
        self,
        approval_id: str,
        *,
        canonical_action: str,
        destination: str,
        payload_digest_hex: str,
        task_id: Optional[str],
        step_index: Optional[int],
        target_ref: str,
        session_gen: int,
        cancel_gen: int,
    ) -> Tuple[bool, str]:
        if not approval_id:
            return False, "missing_approval"
        now = time.monotonic()
        with self._lock:
            rec = self._tokens.get(approval_id)
            if rec is None:
                return False, "unknown_approval"
            if rec.consumed:
                return False, "replayed_approval"
            if now > rec.expires_at:
                self._tokens.pop(approval_id, None)
                return False, "expired_approval"
            if rec.session_gen != session_gen or rec.cancel_gen != cancel_gen:
                return False, "stale_generation_approval"
            if (
                rec.canonical_action != canonical_action
                or rec.destination != destination
                or rec.payload_digest != payload_digest_hex
                or rec.task_id != task_id
                or rec.step_index != step_index
                or rec.target_ref != target_ref
            ):
                return False, "mismatched_approval_binding"
            rec.consumed = True
            return True, "ok"

    def revoke_all(self) -> None:
        with self._lock:
            for rec in self._tokens.values():
                rec.consumed = True
            self._tokens.clear()


@dataclass
class _QueuedMutation:
    call_id: str
    token: CancelToken
    fn: Callable[[CancelToken], Dict[str, Any]]
    future: concurrent.futures.Future


class MutationQueue:
    """Ordered bounded queue for desktop/browser mutations with call cancellation, STOP drain, and outcome cache."""

    def __init__(self, coordinator: GenerationCoordinator, maxsize: int = 16) -> None:
        self._coord = coordinator
        self._maxsize = maxsize
        self._queue: queue.Queue[Optional[_QueuedMutation]] = queue.Queue(maxsize=maxsize)
        self._lock = threading.RLock()
        self._inflight: Dict[str, _QueuedMutation] = {}
        self._turn_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._turn_cache_order: List[Tuple[str, str]] = []
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True, name="spidey-mutation-queue")
        self._worker.start()

    def get_cached_outcome(self, turn_id: str, canonical_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cached = self._turn_cache.get((turn_id, canonical_key))
            return dict(cached) if cached is not None else None

    def record_cached_outcome(self, turn_id: str, canonical_key: str, result: Dict[str, Any]) -> None:
        with self._lock:
            k = (turn_id, canonical_key)
            self._turn_cache[k] = dict(result)
            self._turn_cache_order.append(k)
            if len(self._turn_cache_order) > 128:
                old = self._turn_cache_order.pop(0)
                self._turn_cache.pop(old, None)

    def submit(
        self,
        *,
        call_id: str,
        token: CancelToken,
        fn: Callable[[CancelToken], Dict[str, Any]],
    ) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        if self._closed or token.is_cancelled():
            fut.set_result({"status": "interrupted", "message": token.reason or "Interrupted before enqueue."})
            return fut
        item = _QueuedMutation(call_id=call_id or token.request_id, token=token, fn=fn, future=fut)
        with self._lock:
            if self._closed or token.is_cancelled():
                fut.set_result({"status": "interrupted", "message": token.reason or "Interrupted."})
                return fut
            self._inflight[item.call_id] = item
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                self._inflight.pop(item.call_id, None)
                fut.set_result({"status": "unavailable", "message": "Mutation queue full; retry after active actions settle."})
                return fut
        return fut

    def cancel_call(self, call_id: str, reason: str = "tool_call_cancelled") -> bool:
        with self._lock:
            item = self._inflight.get(call_id)
            if item is None:
                return False
            item.token.cancel(reason)
            return True

    def cancel_and_drain(self, reason: str = "stopped") -> int:
        count = 0
        with self._lock:
            for item in list(self._inflight.values()):
                item.token.cancel(reason)
                count += 1
            while True:
                try:
                    queued = self._queue.get_nowait()
                except queue.Empty:
                    break
                if queued is None:
                    self._queue.put(None)
                    break
                queued.token.cancel(reason)
                if not queued.future.done():
                    queued.future.set_result({"status": "interrupted", "message": reason})
                self._inflight.pop(queued.call_id, None)
                self._queue.task_done()
        return count

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            try:
                if item.token.is_cancelled():
                    res: Dict[str, Any] = {
                        "status": "interrupted",
                        "message": item.token.reason or "Stopped before dispatch.",
                        "requestId": item.token.request_id,
                    }
                else:
                    res = item.fn(item.token)
            except InterruptedError as exc:
                res = {"status": "interrupted", "message": str(exc), "requestId": item.token.request_id}
            except Exception as exc:
                res = {"status": "error", "message": str(exc), "requestId": item.token.request_id}
            finally:
                with self._lock:
                    self._inflight.pop(item.call_id, None)
                if not item.future.done():
                    item.future.set_result(res)
                self._queue.task_done()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel_and_drain("shutdown")
        with self._queue.mutex:
            pass
        try:
            self._queue.put(None, timeout=0.5)
        except queue.Full:
            pass
        self._worker.join(timeout=1.5)


class ActionScopeKind(str, Enum):
    SWITCH_ONLY = "switch_only"
    BROWSER_TAB_ONLY = "browser_tab_only"
    BROWSER_NAVIGATION = "browser_navigation"
    WORKSPACE_NAV = "workspace_nav"
    CREATE_WORKSPACE = "create_workspace"
    OPEN_APP = "open_app"
    OPEN_NEW_WINDOW = "open_new_window"
    GUIDE_ONLY = "guide_only"
    LOCAL_QUERY = "local_query"
    TASK_CONTROL = "task_control"
    STOP_ONLY = "stop_only"
    CHAT_ONLY = "chat_only"
    FULL_ASSISTANT = "full_assistant"


READ_ONLY_TOOLS = frozenset({
    "desktop_query",
    "browser_query",
    "find_existing_window",
    "get_desktop_state",
    "get_screen_info",
    "read_clipboard",
})

CREATION_TOOLS = frozenset({
    "open_application",
    "open_new_window",
    "launch_application",
    "open_url",
    "create_workspace",
})

LOW_LEVEL_INPUT_TOOLS = frozenset({
    "move_mouse",
    "click_at",
    "drag_mouse",
    "scroll_at",
    "type_text",
    "press_key",
    "press_shortcut",
})

SWITCH_TOOLS = frozenset({
    "switch_to_application",
    "switch_window",
    "focus_window",
    "restore_window",
    "return_previous",
})



_UNFINISHED_TAIL_RE = re.compile(
    r"(?:\b(?:can|could|would|will) you|\band|\bthe|\ba|\ban|\bfor|\binto|\blet me|"
    r"\bi want(?: to)?|\baur|\bki|\bko|\bmein)\s*[.,!?]*$",
    re.IGNORECASE,
)


_NEGATED_CREATION_RE = re.compile(
    r"\b(?:do not|don't|dont|never|without|no need to)\b[^.]*\b(?:open|opening|create|launch|new)\b"
    r"|\b(?:mat|nahi|nahin)\s+(?:kholo|kholna|open)\b|\b(?:kholo|open)\s+(?:mat|nahi|nahin)\b",
    re.IGNORECASE,
)


def url_matches_site(url: str, site: str) -> bool:
    """True when url points at the requested site (e.g. https://www.youtube.com/... for youtube.com)."""
    from urllib.parse import urlsplit
    site = (site or "").lower().strip().removeprefix("www.")
    try:
        host = (urlsplit(url or "").hostname or "").lower().removeprefix("www.")
    except ValueError:
        return False
    return bool(site and host and (host == site or host.endswith("." + site)))


# "kar rahe the", "gaye the", "kiya tha": Hindi/Urdu past tense ending in the/tha/thi.
_HINDI_AUX_BEFORE_THE = frozenset({
    "rahe", "raha", "rahi", "kar", "karte", "kiye", "kiya", "gaye", "gaya", "gayi", "hue", "hua",
    "diye", "diya", "liye", "liya", "sakte", "sakta", "chuke", "chuka", "jaate", "aate", "the", "tha",
    "baithe", "khade", "dekh", "sun", "bol", "padh", "likh",
})


def _looks_unfinished(text: str) -> bool:
    """A speech fragment cut off mid-instruction ("hey can you", "open the")."""
    clean = re.sub(r"^\s*(?:hey|ok|okay)?\s*spidey[,\s]*", "", text or "", flags=re.I).strip()
    if len(clean.split()) == 0:
        return True
    words = re.findall(r"[\w']+", clean.lower())
    if len(words) >= 2 and words[-1] in ("the", "thi", "tha") and words[-2] in _HINDI_AUX_BEFORE_THE:
        return False
    return bool(_UNFINISHED_TAIL_RE.search(clean))

@dataclass(frozen=True)
class ActionScope:
    kind: ActionScopeKind
    trusted_text: str
    target_app: str = ""
    target_site: str = ""
    workspace_number: Optional[int] = None
    turn_id: str = ""
    navigation_url: Optional[str] = None
    # The user said not to send, submit or press Enter for this instruction.
    no_submit: bool = False

    def allows(self, tool_name: str, args: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        args = args or {}
        if self.kind == ActionScopeKind.STOP_ONLY:
            return (tool_name == "task_control" and args.get("action") in ("pause", "cancel", "status")), "Stop-only scope forbids desktop actions."

        if tool_name == "run_terminal_command":
            return False, "General terminal execution is disabled for model proposals."

        if self.kind == ActionScopeKind.BROWSER_NAVIGATION:
            # The executor always uses the locally bound URL, never model-supplied replacements.
            from ubuntu_sky.browser_navigation import NAV_TOOLS
            if tool_name in NAV_TOOLS or tool_name in ("desktop_query", "get_screen_info", "wait_seconds"):
                return True, "ok"
            return False, "Use only the bound navigation. Never type in or submit the user's current tab."

        if tool_name == "read_clipboard" and self.kind in (
            ActionScopeKind.CHAT_ONLY, ActionScopeKind.LOCAL_QUERY, ActionScopeKind.TASK_CONTROL
        ):
            return False, "No clipboard authorization."

        if tool_name in READ_ONLY_TOOLS:
            return True, "ok"

        if self.kind == ActionScopeKind.LOCAL_QUERY:
            return False, "Query-only turn cannot mutate desktop state."

        if (self.kind != ActionScopeKind.BROWSER_NAVIGATION
                and (tool_name in CREATION_TOOLS or tool_name in ("open_browser_tab", "search_web"))
                and _NEGATED_CREATION_RE.search(self.trusted_text or "")):
            return False, "The user said not to open anything new."

        if self.kind == ActionScopeKind.FULL_ASSISTANT and _looks_unfinished(self.trusted_text):
            return False, "Wait for the user to finish the instruction."

        if self.kind == ActionScopeKind.CHAT_ONLY:
            # Natural follow-ups ("yes do it", "try again", "type it there") carry no action
            # keyword but continue the user's request. With desktop control granted they may
            # act. Only an unfinished fragment ("hey can you ...") may not authorize input.
            if _looks_unfinished(self.trusted_text):
                return False, "Wait for the user to finish the instruction."
            # Follow-ups may act inside what is already open. Opening apps, windows, tabs or
            # addresses needs an explicit "open ..." instruction, which has its own checks.
            # Opening apps and web pages is ordinary help even when the sentence pattern did not
            # recognise the request ("launch ...", "start ...", "kholo"). Only an explicit
            # "don't open / no new tab" forbids it. New windows and workspaces stay explicit.
            if tool_name in ("open_new_window", "create_workspace"):
                return False, "A new window or workspace needs an explicit request from the user."
            return True, "ok"
        if self.kind == ActionScopeKind.TASK_CONTROL:
            if re.match(r"^(?:resume|continue)\b", self.trusted_text, re.I):
                return True, "ok"
            return (tool_name in ("task_control", "manage_task") and
                    args.get("action") in ("pause", "cancel", "status", "forget")), "Task control only."

        if self.kind == ActionScopeKind.GUIDE_ONLY:
            if tool_name == "guide":
                return True, "ok"
            return False, "Guidance ('show me'/'guide') turn cannot click, type, launch, or mutate UI."

        if self.kind == ActionScopeKind.SWITCH_ONLY:
            if tool_name in SWITCH_TOOLS or tool_name in ("wait_seconds", "get_screen_info"):
                return True, "ok"
            return False, f"Switch-only scope forbids {tool_name!r} (no launch, new window, URL, shortcut, or raw input)."

        if self.kind == ActionScopeKind.BROWSER_TAB_ONLY:
            if tool_name in SWITCH_TOOLS or tool_name == "switch_to_tab":
                return True, "ok"
            if tool_name in ("get_screen_info", "wait_seconds", "move_mouse", "click_at", "scroll_at"):
                return True, "ok"
            if tool_name == "press_shortcut":
                keys = tuple(str(key).strip().lower() for key in args.get("keys", []))
                safe_tab_shortcuts = {
                    ("ctrl", "shift", "a"),
                    ("ctrl", "tab"),
                    ("ctrl", "shift", "tab"),
                    ("alt", "tab"),
                    ("alt", "shift", "tab"),
                }
                safe_tab_shortcuts.update(("ctrl", str(number)) for number in range(1, 10))
                return (keys in safe_tab_shortcuts, "ok" if keys in safe_tab_shortcuts else "Tab-switch scope permits only tab-navigation shortcuts.")
            if tool_name == "press_key":
                key = str(args.get("key", "")).strip().lower()
                allowed_keys = {"enter", "esc", "escape", "up", "down", "left", "right", "tab"}
                return (key in allowed_keys, "ok" if key in allowed_keys else "Tab-switch scope permits only tab-search navigation keys.")
            if tool_name == "type_text":
                text = str(args.get("text", "")).strip().lower()
                if args.get("press_enter") or not text or len(text) > 120:
                    return False, "Tab-switch scope permits only a short tab-search query without submission."
                allowed_terms = set(re.findall(r"[a-z0-9]+", self.trusted_text.lower()))
                allowed_terms.update(re.findall(r"[a-z0-9]+", self.target_site.lower()))
                allowed_terms.update(re.findall(r"[a-z0-9]+", self.target_app.lower()))
                typed_terms = set(re.findall(r"[a-z0-9]+", text))
                if typed_terms and typed_terms.issubset(allowed_terms):
                    return True, "ok"
                return False, "Tab-search text must be derived from the user's requested target."
            return False, f"Browser tab switch scope forbids {tool_name!r} (cannot open URL or duplicate Chrome window)."

        if self.kind == ActionScopeKind.WORKSPACE_NAV:
            if tool_name in ("switch_workspace", "move_window_to_workspace", "return_previous", "focus_window", "restore_window"):
                return True, "ok"
            return False, f"Workspace navigation scope forbids {tool_name!r}."

        if self.kind == ActionScopeKind.CREATE_WORKSPACE:
            if tool_name in ("create_workspace", "switch_workspace"):
                return True, "ok"
            return False, f"Create-workspace scope forbids {tool_name!r}."

        if self.kind == ActionScopeKind.OPEN_APP:
            if tool_name == "open_new_window":
                return False, "Open-application turn lacks explicit new-window intent."
            if tool_name == "run_terminal_command":
                return False, "General terminal execution is disabled for model proposals."
            return True, "ok"

        if self.kind == ActionScopeKind.OPEN_NEW_WINDOW:
            # "Open a new editor window and type a note": the new window is explicit, and the
            # rest of the sentence is ordinary input inside it.
            if tool_name == "run_terminal_command":
                return False, "General terminal execution is disabled for model proposals."
            return True, "ok"

        # FULL_ASSISTANT allows semantic tools + verified input tools, never raw terminal
        return True, "ok"
