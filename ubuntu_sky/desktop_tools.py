"""Backend-neutral desktop action executor, typed tool declarations, and verification gates."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from google.genai import types

from ubuntu_sky.action_contract import (
    ActionObservation,
    DesktopAction,
    ExecutionContractRunner,
    TurnLoopGuard,
)
from ubuntu_sky.browser_navigation import NAV_TOOLS, open_target, search_url, web_url
from ubuntu_sky.desktop_backend import DesktopInput, ForegroundChanged, ScreenCapture
from ubuntu_sky.desktop_bridge import DesktopBridgeServer
from ubuntu_sky.desktop_state import resolve_launchable_desktop_id
from ubuntu_sky.frame_ledger import FrameLedger
from ubuntu_sky.x11_backend import paste_chord_for
from ubuntu_sky.intent_router import IntentRouter
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import (
    url_matches_site,
    ActionScope,
    ActionScopeKind,
    ApprovalStore,
    CancelToken,
    GenerationCoordinator,
    MutationQueue,
    payload_digest,
)
from ubuntu_sky.task_manager import PersistentTaskManager

log = logging.getLogger("spidey.tools")

# Keys that commonly send a message or submit a form.
SUBMIT_KEYS = frozenset({"enter", "return", "kp_enter", "keypad_enter"})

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

CREATION_SHORTCUTS = {
    ("ctrl", "n"),
    ("ctrl", "shift", "n"),
    ("ctrl", "t"),
}

SPEED_PROFILES = {
    "deliberate": {"move_dur": 0.42, "click_dur": 0.34, "char_delay": 0.028},
    "balanced": {"move_dur": 0.25, "click_dur": 0.22, "char_delay": 0.018},
    "fast": {"move_dur": 0.10, "click_dur": 0.09, "char_delay": 0.008},
}


def find_desktop_entry(app_query: str) -> Optional[str]:
    """Resolves a strict allowlisted installed .desktop entry (never arbitrary PATH executables)."""
    did = resolve_launchable_desktop_id(app_query)
    if not did:
        return None
    return did[:-8] if did.endswith(".desktop") else did


class DesktopActionExecutor:
    """Executes typed desktop/browser/input operations with strict scope, generation, and approval checks."""

    def __init__(
        self,
        input_ctrl: Optional[DesktopInput],
        screen_cap: Optional[ScreenCapture],
        *,
        task_manager: Optional[PersistentTaskManager] = None,
        bridge: Optional[DesktopBridgeServer] = None,
        router: Optional[IntentRouter] = None,
        coordinator: Optional[GenerationCoordinator] = None,
        approvals: Optional[ApprovalStore] = None,
        mutation_queue: Optional[MutationQueue] = None,
        runtime_state: Optional[RuntimeState] = None,
        allow_desktop_control: Optional[bool] = None,
        allow_browser_bridge: Optional[bool] = None,
        allow_legacy_terminal_tool: bool = False,
        require_confirm_consequential: bool = True,
        max_tool_calls_per_turn: int = 40,
        action_speed: str = "balanced",
        stream_to_logical: Optional[Callable[[float, float], Tuple[float, float]]] = None,
        confirm_callback: Optional[Callable[[str, str], bool]] = None,
        on_action: Optional[Callable[..., None]] = None,
        on_pause_notice: Optional[Callable[[str], None]] = None,
        on_frame_refresh: Optional[Callable[[bytes], None]] = None,
        clipboard_read: Optional[Callable[[], str]] = None,
        is_temporary: Optional[Callable[[], bool]] = None,
        clipboard_write: Optional[Callable[[str], None]] = None,
        screen_bounds: Optional[Tuple[int, int, int, int]] = None,
    ) -> None:
        self.task_manager = task_manager
        self.coordinator = coordinator or GenerationCoordinator()
        self.approvals = approvals or ApprovalStore()
        self.bridge = bridge or DesktopBridgeServer()
        if runtime_state is not None:
            self.runtime_state = runtime_state
        elif router is not None:
            self.runtime_state = router.runtime_state
        else:
            self.runtime_state = RuntimeState(
                coordinator=self.coordinator,
                desktop_control_consent=(True if allow_desktop_control is None else bool(allow_desktop_control)),
                browser_bridge_consent=(True if allow_browser_bridge is None else bool(allow_browser_bridge)),
                input_ready=(input_ctrl is not None),
                screen_ready=(screen_cap is not None),
                window_service_ready=True,
                workspace_service_ready=True,
                mode=(ControlMode.STOPPED if self.coordinator.stopped else ControlMode.RUNNING),
            )
        self.router = router or IntentRouter(
            self.bridge,
            self.coordinator,
            task_manager=task_manager,
            runtime_state=self.runtime_state,
        )
        self.mutation_queue = mutation_queue or MutationQueue(self.coordinator, maxsize=16)

        self._input_ctrl: Optional[DesktopInput] = None
        self._screen_cap: Optional[ScreenCapture] = None
        # What the model last saw; used to refuse clicks on a screen that changed since.
        self.frame_ledger = FrameLedger()
        # When SPIDEY itself last put text on the clipboard (copy or write).
        self._clipboard_set_at: Optional[float] = None
        # Turn in which browser_query confirmed the requested tab does not exist.
        self._tab_missing_turn: Optional[str] = None
        # app name -> (window handle, when SPIDEY opened it)
        self._recent_launch: Dict[str, Tuple[str, float]] = {}
        self.input_ctrl = input_ctrl
        self.screen_cap = screen_cap

        self.allow_legacy_terminal_tool = allow_legacy_terminal_tool
        self.require_confirm_consequential = require_confirm_consequential
        self.action_speed = action_speed if action_speed in SPEED_PROFILES else "balanced"
        self.stream_to_logical = stream_to_logical
        self.confirm_callback = confirm_callback
        self.on_action = on_action
        self.on_pause_notice = on_pause_notice
        self.on_frame_refresh = on_frame_refresh
        self.clipboard_read = clipboard_read
        self.clipboard_write = clipboard_write
        self.screen_bounds = screen_bounds

        self.cancel_event = threading.Event()
        self._exec_lock = threading.Lock()
        self._active_scope: Optional[ActionScope] = None
        self._active_turn_id: str = "turn_0"
        self._local_only = False
        self._input_surface = None
        self._verified_by_turn: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.is_temporary: Callable[[], bool] = is_temporary or (lambda: False)
        self.loop_guard = TurnLoopGuard(max_calls_per_turn=max_tool_calls_per_turn, max_identical_proposals=3)
        self.contract_runner = ExecutionContractRunner(
            runtime_state=self.runtime_state,
            bridge=self.bridge,
            router=self.router,
            screen_cap_provider=lambda: self._screen_cap,
            cancel_event=self.cancel_event,
        )
        self._last_desktop_consent = self.runtime_state.snapshot().desktop_control_consent
        self._unsub_runtime_state = self.runtime_state.subscribe(self._on_runtime_consent_changed)

    def _on_runtime_consent_changed(self, snap: Any) -> None:
        prev = self._last_desktop_consent
        cur = bool(snap.desktop_control_consent)
        self._last_desktop_consent = cur
        if prev and not cur:
            self.mutation_queue.cancel_and_drain("desktop_control_disabled")
            self.approvals.revoke_all()
            if self.input_ctrl is not None and hasattr(self.input_ctrl, "release_all"):
                try:
                    self.input_ctrl.release_all()
                except Exception:
                    log.exception("Could not release held native desktop input on consent revoke.")

    def close(self) -> None:
        if getattr(self, "_unsub_runtime_state", None):
            try:
                self._unsub_runtime_state()
            except Exception:
                pass
            self._unsub_runtime_state = None
        self.mutation_queue.close()

    @property
    def input_ctrl(self) -> Optional[DesktopInput]:
        return self._input_ctrl

    @input_ctrl.setter
    def input_ctrl(self, ctrl: Optional[DesktopInput]) -> None:
        self._input_ctrl = ctrl
        self.runtime_state.set_ready(
            input_ready=(ctrl is not None),
            input_reason="ready" if ctrl is not None else "The active desktop input controller is not connected.",
        )

    @property
    def screen_cap(self) -> Optional[ScreenCapture]:
        return self._screen_cap

    @screen_cap.setter
    def screen_cap(self, cap: Optional[ScreenCapture]) -> None:
        self._screen_cap = cap
        self.runtime_state.set_ready(
            screen_ready=(cap is not None),
            screen_reason="ready" if cap is not None else "Screen capture is inactive.",
        )

    @property
    def allow_desktop_control(self) -> bool:
        return self.runtime_state.snapshot().desktop_control_consent

    @property
    def allow_browser_bridge(self) -> bool:
        return self.runtime_state.snapshot().browser_bridge_consent

    def set_turn_context(self, turn_id: str, scope: Optional[ActionScope]) -> None:
        self._active_turn_id = turn_id
        self._active_scope = scope
        self._input_surface = None

    def set_local_only(self, enabled: bool) -> None:
        self._local_only = bool(enabled)

    def pause(self, reason: str = "paused") -> None:
        """Pauses active execution without entering STOPPED (keeps task progress)."""
        self.runtime_state.pause(reason, cancel_pending=True)
        self.mutation_queue.cancel_and_drain(reason)
        self.approvals.revoke_all()
        if self.input_ctrl is not None and hasattr(self.input_ctrl, "release_all"):
            try:
                self.input_ctrl.release_all()
            except Exception:
                log.exception("Could not release held native desktop input during pause.")
        if self.task_manager is not None:
            try:
                self.task_manager.pause_active_task(reason)
            except Exception:
                pass

    def interrupt(self, reason: str = "interrupted") -> None:
        """Signals immediate cancellation without deleting unfinished tasks."""
        self.cancel_event.set()
        self.runtime_state.stop(reason)
        self.mutation_queue.cancel_and_drain(reason)
        self.approvals.revoke_all()
        if self.input_ctrl is not None and hasattr(self.input_ctrl, "release_all"):
            try:
                self.input_ctrl.release_all()
            except Exception:
                log.exception("Could not release held native desktop input during interruption.")
        if self.task_manager is not None:
            try:
                self.task_manager.pause_active_task(reason)
            except Exception:
                pass

    def clear_interrupt(self) -> None:
        """Explicitly re-arms after stop/pause ONLY when initiated by explicit user command/session start."""
        self.cancel_event.clear()
        self.loop_guard.reset_turn()
        self.runtime_state.resume(by_user=True)
        if self.input_ctrl is not None and hasattr(self.input_ctrl, "clear_cancellation"):
            try:
                self.input_ctrl.clear_cancellation()
            except Exception:
                log.exception("Could not re-arm native input after explicit user activation.")

    def _speed(self) -> Dict[str, float]:
        return SPEED_PROFILES.get(self.action_speed, SPEED_PROFILES["balanced"])

    def _emit_lifecycle(
        self,
        *,
        token: CancelToken,
        task_id: Optional[str],
        step_index: Optional[int],
        kind: str,
        summary: str,
        status: str,
        target_ref: str = "",
        result: Optional[Dict[str, Any]] = None,
        nx: Optional[float] = None,
        ny: Optional[float] = None,
        advance_step: bool = False,
    ) -> None:
        if status == "verified" and task_id and kind not in ("wait", "query", "checkpoint"):
            self._verified_by_turn[(token.turn_id, task_id)] = {"summary": summary, "kind": kind}
            if len(self._verified_by_turn) > 256:
                self._verified_by_turn.pop(next(iter(self._verified_by_turn)))
        if self.task_manager is not None and kind not in ("wait", "query"):
            try:
                self.task_manager.record_action_lifecycle(
                    request_id=token.request_id,
                    task_id=task_id,
                    step_index=step_index,
                    action_name=kind,
                    target_ref=target_ref,
                    status=status,
                    summary=summary,
                    result=result,
                    advance_step=advance_step,
                )
            except Exception as exc:
                log.debug("Failed to record task lifecycle: %s", exc)
        if self.on_action is not None and status in ("verified", "dispatched", "failed", "interrupted", "outcome_unknown", "denied"):
            try:
                self.on_action(kind, summary, nx, ny, status)
            except TypeError:
                try:
                    self.on_action(kind, summary, nx, ny)
                except Exception:
                    pass
            except Exception:
                pass

    def _request_one_use_approval(
        self,
        *,
        token: CancelToken,
        canonical_action: str,
        destination: str,
        payload: Any,
        task_id: Optional[str],
        step_index: Optional[int],
        target_ref: str,
        title: str,
        detail: str,
    ) -> Tuple[bool, Optional[str], str]:
        if token.is_cancelled() or self.cancel_event.is_set():
            return False, None, "interrupted"
        if not self.require_confirm_consequential:
            digest = payload_digest(payload)
            rec = self.approvals.issue(
                canonical_action=canonical_action,
                destination=destination,
                payload_digest_hex=digest,
                task_id=task_id,
                step_index=step_index,
                target_ref=target_ref,
                session_gen=token.session_gen,
                cancel_gen=token.cancel_gen,
            )
            return True, rec.approval_id, "ok"

        if self.confirm_callback is None:
            return False, None, "no_ui_confirmation_handler"

        # Register blocker event so STOP wakes pending confirmation dialogs immediately
        blocker = threading.Event()
        self.coordinator.register_blocker(blocker)
        try:
            approved = bool(self.confirm_callback(title, detail))
        finally:
            self.coordinator.unregister_blocker(blocker)

        if token.is_cancelled() or self.cancel_event.is_set():
            return False, None, "interrupted"
        if not approved:
            return False, None, "denied"

        digest = payload_digest(payload)
        rec = self.approvals.issue(
            canonical_action=canonical_action,
            destination=destination,
            payload_digest_hex=digest,
            task_id=task_id,
            step_index=step_index,
            target_ref=target_ref,
            session_gen=token.session_gen,
            cancel_gen=token.cancel_gen,
        )
        return True, rec.approval_id, "ok"

    def _temporary(self) -> bool:
        try:
            return bool(self.is_temporary())
        except Exception:
            return False

    def _submit_forbidden(self, scope: Optional[ActionScope], task_id: Optional[str]) -> bool:
        if scope is not None and getattr(scope, "no_submit", False):
            return True
        if self.task_manager is not None:
            task = self.task_manager.get_task(task_id) if task_id else self.task_manager.get_active_task()
            if task is not None and task.app_context.get("no_submit"):
                return True
        return False

    def _last_verified_outcome(self, task_id: str, turn_id: str) -> Optional[Dict[str, Any]]:
        if self.task_manager is None:
            return None
        rec = self._verified_by_turn.get((turn_id, task_id))
        return dict(rec) if rec else None

    def _read_clipboard_text(self) -> str:
        if self.clipboard_read is not None:
            return str(self.clipboard_read())
        import os
        if os.environ.get("WAYLAND_DISPLAY"):
            cmd = ["wl-paste", "--no-newline"]
        elif shutil.which("xclip"):
            cmd = ["xclip", "-selection", "clipboard", "-o"]
        else:
            cmd = ["xsel", "--clipboard", "--output"]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=2, check=True).stdout

    def _paste(self, tok: CancelToken, task_id, step_index, scope, characters: Optional[int] = None) -> Dict[str, Any]:
        ctrl = self._require_input(tok)
        target = self._input_surface
        self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="paste", summary="Paste", status="attempted")
        ctrl.hotkey(paste_chord_for(self._focused_wm_class(tok)))
        self._push_fresh_frame()
        # Ctrl+V proves nothing about the destination. Report dispatch only and keep the
        # foreground identity so the caller can verify the pasted text in a fresh frame.
        res = {"status": "dispatched", "pasted": "dispatched",
               "message": "Paste shortcut sent to the confirmed foreground window. Check the destination in a fresh observation before reporting success. Do not press Enter unless the user asked to send."}
        if characters is not None:
            res["characters"] = characters
        if target is not None:
            res["window"] = target[1]
        if self._submit_forbidden(scope, task_id):
            res["no_submit"] = True
        self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="paste", summary="Paste", status="dispatched", result={"message": res["message"]})
        return res

    def _check_unlocked(self, token: CancelToken) -> None:
        native = self.router.native_desktop
        if native is not None:
            try:
                if callable(getattr(type(native), "session_locked", None)):
                    locked = native.session_locked()
                else:
                    locked = native.snapshot().locked
            except Exception as exc:
                raise PermissionError("Unable to verify lock state.") from exc
            if locked is not False:
                raise PermissionError("Desktop locked or lock state unavailable.")
        elif self.bridge.desktop_connected:
            snap, err = self.router._fresh_snapshot(token)
            if snap is None or snap.locked:
                raise PermissionError(err or "Desktop locked.")
        if token.is_cancelled() or self.cancel_event.is_set():
            raise InterruptedError("Desktop input cancelled.")

    def _surface(self, token: CancelToken):
        if self.router.native_desktop is None and not self.bridge.desktop_connected:
            return None
        snap, err = self.router._fresh_snapshot(token)
        if snap is None or snap.locked:
            raise PermissionError(err or "Cannot verify desktop.")
        win = snap.window_by_id(snap.focus) if snap.focus else None
        if win is None:
            raise ForegroundChanged("No confirmed foreground window.")
        browser = any(k in ((win.app_id or "") + " " + win.wm_class).lower()
                      for k in ("chrome", "chromium", "firefox"))
        # Titles are used in-process as a fallback only. Never log the content.
        active_tab = None
        if browser and self.allow_browser_bridge and self.bridge.browser_connected:
            active_tab = self.bridge.browser.focused_tab_key()
        return snap.epoch, win.id, win.has_modal, active_tab, win.title if browser else None

    def _require_input(self, token: CancelToken) -> DesktopInput:
        s = self.runtime_state.snapshot()
        if not s.desktop_control_consent:
            raise PermissionError("Desktop control is disabled by user consent settings.")
        if s.session_locked:
            raise PermissionError("Desktop session is locked.")
        if token.is_cancelled() or self.cancel_event.is_set() or s.mode != ControlMode.RUNNING:
            raise InterruptedError(s.stop_reason or "Action interrupted by stop or superseded generation.")
        ctrl = self.input_ctrl
        if ctrl is None or not s.input_ready:
            raise RuntimeError(s.input_reason or "The active desktop input controller is not connected.")
        before = self._surface(token)
        prior = self._input_surface
        if prior is not None and before != prior:
            raise ForegroundChanged("Foreground changed. Re-observe and reacquire the intended target.")
        if callable(getattr(type(ctrl), "await_quiet", None)):
            ctrl.await_quiet(token)
        self._check_unlocked(token)
        if before is not None and self._surface(token) != before:
            raise ForegroundChanged("Focus changed during user activity. Refresh target.")
        # A changed cursor position between steps is not cancellation or lost consent.
        self._input_surface = before
        return ctrl

    def _focused_wm_class(self, token: CancelToken) -> str:
        try:
            snap = self.router._fresh_snapshot(token)[0]
            win = snap.window_by_id(snap.focus) if snap is not None and snap.focus else None
            return f"{win.wm_class} {win.app_id or ''}" if win is not None else ""
        except Exception:
            return ""

    def _reuse_recent_launch(self, app_name: str, tok: CancelToken) -> Optional[Dict[str, Any]]:
        rec = self._recent_launch.get(app_name.strip().lower())
        if rec is None or time.monotonic() - rec[1] > 30.0:
            return None
        handle = rec[0]
        snap = self.router._fresh_snapshot(tok)[0] if self.router is not None else None
        if snap is None or snap.window_by_id(handle) is None:
            self._recent_launch.pop(app_name.strip().lower(), None)
            return None
        res = self.router.activate_handle_verified(handle, expected_app_id=None, token=tok)
        if res.get("status") not in ("verified", "already_active"):
            return None
        return {**res, "handle": handle, "reused_window": True,
                "message": f"{app_name} was opened a moment ago; focused that window instead of opening another."}

    def _rebind_surface(self, token: CancelToken) -> None:
        """SPIDEY's own key, shortcut or click may legitimately bring up a new window (a Save
        dialog, a menu, a new app). Expect that window next, so only a change made by someone
        else between steps counts as a foreground change."""
        time.sleep(0.3)
        try:
            self._input_surface = self._surface(token)
        except Exception:
            self._input_surface = None

    def _stale_target(self, nx: float, ny: float) -> Optional[Dict[str, Any]]:
        """Refuse a pointer action when the screen around the target changed after the
        frame the model used to choose it. Returns a needs_replan result, or None to proceed."""
        cap = self.screen_cap
        if cap is None or not self.frame_ledger.has_reference():
            return None
        frame = None
        fresh = getattr(cap, "capture_fresh", None)
        try:
            frame = fresh(timeout_sec=0.8) if callable(fresh) else cap.get_latest_frame()
        except Exception:
            try:
                frame = cap.get_latest_frame()
            except Exception:
                frame = None
        image = getattr(frame, "image", None) if frame is not None else None
        check = self.frame_ledger.check_target(nx, ny, image)
        if check.changed is not True:
            return None
        return {
            "status": "needs_replan",
            "stale_target": True,
            "message": (f"The screen around ({nx:.0f}, {ny:.0f}) changed after the frame you used. "
                        "Nothing was clicked. Look at the fresh screenshot and choose the target again."),
            "evidence": {"mean_diff": check.mean_diff, "changed_fraction": check.changed_fraction,
                         "reference_age_s": check.reference_age_s},
        }

    def _norm_to_logical(self, nx: float, ny: float) -> Tuple[float, float]:
        ctrl = self.input_ctrl
        if ctrl is None:
            raise RuntimeError("The active desktop input controller is not connected.")
        rx, ry, rw, rh = ctrl.logical_bounds
        clamped_x = max(0.0, min(1000.0, float(nx)))
        clamped_y = max(0.0, min(1000.0, float(ny)))
        lx = rx + (clamped_x / 1000.0) * rw
        ly = ry + (clamped_y / 1000.0) * rh
        if self.stream_to_logical is not None:
            lx, ly = self.stream_to_logical(clamped_x, clamped_y)
        return (lx, ly)

    def _push_fresh_frame(self) -> None:
        if self.screen_cap is None or self.on_frame_refresh is None:
            return
        time.sleep(0.12)
        jpeg = self.screen_cap.get_latest_jpeg()
        if jpeg is not None:
            self.on_frame_refresh(jpeg[0])

    def _local_verify_screen_state(self, token: CancelToken) -> bool:
        """Locally verifies screen/compositor state instead of trusting model arguments."""
        if token.is_cancelled() or self.cancel_event.is_set():
            return False
        if self.bridge.desktop_connected:
            snap = self.bridge.refresh_snapshot(cancel_token=token)
            if snap is not None and not snap.locked:
                return True
        if self.screen_cap is not None:
            frame = self.screen_cap.get_latest_frame()
            if frame is not None and 0 <= time.monotonic() - getattr(frame, "timestamp", float("-inf")) < 10.0:
                return True
        return False

    def execute_async(
        self,
        name: str,
        args: Optional[Dict[str, Any]],
        *,
        call_id: str = "",
        scope: Optional[ActionScope] = None,
        token: Optional[CancelToken] = None,
    ):
        """Enqueues mutations on the single ordered MutationQueue; runs read-only queries concurrently."""
        tok = token or self.coordinator.make_token(turn_id=self._active_turn_id)
        if name in ("desktop_query", "browser_query", "find_existing_window", "get_desktop_state", "get_screen_info"):
            import concurrent.futures

            fut: concurrent.futures.Future = concurrent.futures.Future()
            if tok.is_cancelled() or self.cancel_event.is_set():
                fut.set_result({"status": "interrupted", "requestId": tok.request_id})
                return fut
            def _run_read() -> None:
                try:
                    res = self.execute(name, args, token=tok, scope=scope)
                except Exception as exc:
                    res = {"status": "failed", "message": str(exc), "requestId": tok.request_id}
                if not fut.done():
                    try:
                        fut.set_result(res)
                    except concurrent.futures.InvalidStateError:
                        pass

            threading.Thread(
                target=_run_read,
                daemon=True,
                name=f"spidey-read-{name}",
            ).start()
            return fut

        return self.mutation_queue.submit(
            call_id=call_id or tok.request_id,
            token=tok,
            fn=lambda t: self.execute(name, args, token=t, scope=scope),
        )

    def execute(
        self,
        name: str,
        args: Optional[Dict[str, Any]],
        *,
        token: Optional[CancelToken] = None,
        scope: Optional[ActionScope] = None,
    ) -> Dict[str, Any]:
        """Dispatches a single tool proposal locally with strict safety gates and split verification."""
        args = dict(args or {})
        tok = token or self.coordinator.make_token(turn_id=self._active_turn_id)

        # 1. Enforce control-off deterministically on every mutation
        is_read_only = name in ("desktop_query", "browser_query", "find_existing_window", "get_desktop_state", "get_screen_info", "read_clipboard", "wait_seconds")
        if not is_read_only and name not in ("task_control", "manage_task") and not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled by user consent settings.", "requestId": tok.request_id}

        # 2. Reject stopped, cancelled, or stale-generation tokens before checking turn scope
        if tok.is_cancelled() or self.cancel_event.is_set():
            return {"status": "interrupted", "message": tok.reason or "Stopped by user.", "requestId": tok.request_id}

        # 3. Enforce immutable per-turn ActionScope
        effective_scope = scope or self._active_scope
        if effective_scope is not None:
            allowed, deny_reason = effective_scope.allows(name, args)
            if (not allowed and effective_scope.kind == ActionScopeKind.BROWSER_TAB_ONLY
                    and name in ("open_browser_tab", "open_url")
                    and self._tab_missing_turn == tok.turn_id
                    and url_matches_site(str(args.get("url", "")), effective_scope.target_site)):
                # "Go to YouTube" when this turn already confirmed there is no YouTube tab:
                # opening it once is what the user asked for, not a duplicate.
                allowed = True
                log.info("Opening %s: no existing tab was found this turn.", effective_scope.target_site)
            if not allowed:
                log.warning(
                    "Scope %s denied tool %s: %s",
                    effective_scope.kind.value,
                    name,
                    deny_reason,
                )
                return {"status": "denied", "message": deny_reason, "requestId": tok.request_id}

        # Bind active task ID & step index upfront (never switch tasks mid-flight implicitly)
        bound_task = self.task_manager.get_active_task() if self.task_manager else None
        task_id = tok.task_id or (bound_task.task_id if bound_task else None)
        step_index = tok.step_index if tok.step_index is not None else (bound_task.current_step_index if bound_task else None)

        # Read-only queries run safely without _exec_lock (and never count toward TurnLoopGuard)
        if name in ("desktop_query", "browser_query", "find_existing_window", "get_desktop_state", "get_screen_info", "read_clipboard"):
            res = self._execute_read_only(name, args, tok)
            if name == "browser_query" and isinstance(res, dict) and res.get("status") == "not_found":
                self._tab_missing_turn = tok.turn_id
            return res

        if not is_read_only and name not in ("task_control", "manage_task"):
            guard_msg = self.loop_guard.record_and_check(tok.turn_id, name, args)
            if guard_msg is not None:
                # Reject this one call only. Pausing all desktop control here left SPIDEY
                # "restricted" until the user happened to say "resume".
                guard_msg = guard_msg.replace(" — say resume to continue.", ". Try a different approach or ask the user.")
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="loop_guard", summary=guard_msg, status="denied")
                if self.on_pause_notice is not None:
                    try:
                        self.on_pause_notice(guard_msg)
                    except Exception:
                        pass
                return {"status": "rejected", "loopGuard": True, "message": guard_msg + " Nothing was done; desktop control is still available.", "requestId": tok.request_id}

        if name in NAV_TOOLS and effective_scope and effective_scope.kind == ActionScopeKind.BROWSER_NAVIGATION:
            # A retry through a different tool must not create a second tab.
            canonical_key = "bound-navigation"
        else:
            canonical_key = f"{name}:{payload_digest(args)}"
        cached = self.mutation_queue.get_cached_outcome(tok.turn_id, canonical_key)
        if cached is not None:
            cached["deduplicated"] = True
            return cached

        with self._exec_lock:
            if tok.is_cancelled() or self.cancel_event.is_set():
                return {"status": "interrupted", "message": "Stopped before lock dispatch.", "requestId": tok.request_id}

            # Recheck after waiting for the serialized mutation slot.
            cached = self.mutation_queue.get_cached_outcome(tok.turn_id, canonical_key)
            if cached is not None:
                return {**cached, "deduplicated": True}
            if name in ("switch_to_application", "focus_window", "switch_window", "switch_to_tab",
                        "return_previous", "switch_workspace", "open_application", "open_new_window"):
                self._input_surface = None
            res = self._execute_locked(name, args, tok, task_id=task_id, step_index=step_index, effective_scope=effective_scope)
            res.setdefault("requestId", tok.request_id)
            if res.get("status") in ("ok", "verified", "already_active", "outcome_unknown") or (
                name in NAV_TOOLS and res.get("status") in ("dispatched", "interrupted")
            ):
                self.mutation_queue.record_cached_outcome(tok.turn_id, canonical_key, res)
            return res

    def _execute_read_only(self, name: str, args: Dict[str, Any], tok: CancelToken) -> Dict[str, Any]:
        if tok.is_cancelled() or self.cancel_event.is_set():
            return {"status": "interrupted", "requestId": tok.request_id}

        if name == "read_clipboard":
            if self.clipboard_read is not None:
                try:
                    return {"status": "ok", "text": self.clipboard_read(), "requestId": tok.request_id}
                except Exception as exc:
                    return {"status": "unavailable", "message": f"Clipboard read failed: {exc}", "requestId": tok.request_id}
            proc = subprocess.run(
                ["wl-paste", "--no-newline"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode != 0:
                return {
                    "status": "unavailable",
                    "message": "System clipboard is unavailable. Use native Ctrl+C and try reading again.",
                    "requestId": tok.request_id,
                }
            return {
                "status": "ok",
                "text": proc.stdout,
                "requestId": tok.request_id,
            }

        if name == "get_screen_info":
            bounds = (
                self.input_ctrl.logical_bounds
                if self.input_ctrl
                else (self.screen_bounds or (0, 0, 0, 0))
            )
            frame = None
            if self.screen_cap is not None:
                capture_fresh = getattr(self.screen_cap, "capture_fresh", None)
                frame = (
                    capture_fresh(timeout_sec=3.0)
                    if callable(capture_fresh)
                    else self.screen_cap.get_latest_frame()
                )
                if frame is not None:
                    self._push_fresh_frame()
            return {
                "status": "ok",
                "logical_bounds": list(bounds),
                "capture_size": [frame.width, frame.height] if frame else None,
                "cursor_position": list(frame.cursor_position) if frame and frame.cursor_position else None,
                "screen_sharing": frame is not None,
                "normalized_coord_system": "0..1000 for both x and y",
                "requestId": tok.request_id,
            }

        if name in ("desktop_query", "find_existing_window", "get_desktop_state"):
            snap, snapshot_error = self.router._fresh_snapshot(tok)
            if snap is None:
                return {"status": "unavailable", "message": snapshot_error or "Desktop service is disconnected.", "requestId": tok.request_id}
            if snap.locked:
                return {"status": "denied", "message": "Desktop is locked.", "requestId": tok.request_id}

            kind = str(args.get("kind", "windows")).lower()
            cursor = max(0, int(args.get("cursor", 0) or 0))
            if kind == "active_workspace":
                return {"status": "verified", "workspace": snap.active_ws_number, "totalWorkspaces": len(snap.workspaces), "dynamic": snap.dynamic_workspaces, "requestId": tok.request_id}
            if kind == "workspaces":
                page = [{"number": w.number, "active": w.active, "windows": w.window_count} for w in snap.workspaces[cursor:cursor + 5]]
                return {"status": "verified", "workspaces": page, "nextCursor": cursor + len(page) if cursor + 5 < len(snap.workspaces) else None, "requestId": tok.request_id}
            if kind == "running_apps":
                apps = [
                    {"app": a.app_id, "state": a.state, "windows": a.window_count, "backgroundOnly": a.background_only}
                    for a in snap.running_apps[cursor:cursor + 5]
                ]
                return {"status": "verified", "runningApps": apps, "requestId": tok.request_id}
            if kind == "focused_window":
                fw = snap.window_by_id(snap.focus) if snap.focus else None
                if not fw:
                    return {"status": "not_found", "focused": None, "requestId": tok.request_id}
                return {"status": "verified", "window": self.bridge.state.redact_window(tok.turn_id, fw), "requestId": tok.request_id}

            # windows / recent / find_existing_window (max 5 redacted items)
            app_f = str(args.get("app", "")).strip()
            ws_f = int(args["workspace"]) if args.get("workspace") is not None else None
            hint_f = str(args.get("title_hint", "")).strip()
            from ubuntu_sky.desktop_state import resolve_window_candidates

            _hint, cands = resolve_window_candidates(snap, app_query=app_f, workspace_number=ws_f, title_hint=hint_f)
            if kind == "recent":
                cands = sorted([w for w in snap.windows if not w.is_modal], key=lambda w: w.recent_rank)
            page_wins = [self.bridge.state.redact_window(tok.turn_id, w) for w in cands[cursor:cursor + 5]]
            return {
                "status": "verified" if page_wins else "not_found",
                "candidates": page_wins,
                "nextCursor": cursor + 5 if cursor + 5 < len(cands) else None,
                "requestId": tok.request_id,
            }

        if name == "browser_query":
            if not self.allow_browser_bridge or not self.bridge.browser_connected:
                # Native X11 visual fallback: inspect open Chrome windows without blocking
                chrome_wins = []
                if self.router is not None:
                    snap = self.router._fresh_snapshot(tok)[0]
                    if snap:
                        chrome_wins = [
                            {"window": w.id, "title": w.title[:80], "workspace": w.ws_number}
                            for w in snap.windows
                            if "chrome" in ((w.app_id or "") + " " + w.wm_class).lower()
                        ]
                return {
                    "status": "visual_fallback" if chrome_wins else "not_found",
                    "chrome_windows": chrome_wins,
                    "message": "Chrome bridge is optional/disconnected; use switch_to_application('chrome'), screenshots, click_at, or switch_to_tab visual fallback.",
                    "requestId": tok.request_id,
                }
            tabs = self.bridge.browser.query_tabs(
                site=str(args.get("site", "")),
                title_hint=str(args.get("title_hint", "")),
                profile_alias=str(args.get("profile_alias", "")),
                limit=5,
            )
            return {
                "status": "verified" if tabs else "not_found",
                "tabs": [
                    {
                        "candidate": t.ref,
                        "site": t.hostname,
                        "title": t.title[:80],
                        "profile": t.profile_alias,
                        "active": t.active,
                        "windowState": t.window_state,
                    }
                    for t in tabs
                ],
                "requestId": tok.request_id,
            }

        return {"status": "error", "message": f"Unknown read query: {name}", "requestId": tok.request_id}

    def _run_browser_navigation_action(
        self,
        name: str,
        args: Dict[str, Any],
        tok: CancelToken,
        *,
        task_id: Optional[str],
        step_index: Optional[int],
        effective_scope: Optional[ActionScope],
    ) -> Dict[str, Any]:
        if effective_scope and effective_scope.kind == ActionScopeKind.BROWSER_NAVIGATION:
            destination = effective_scope.navigation_url
            if destination is None:
                return {"status": "denied", "message": "Missing authorized target."}
        elif name == "search_web":
            destination = search_url(
                str(args.get("engine", "google")).strip().lower(),
                str(args.get("query", "")),
            )
        else:
            destination = str(args.get("url", "")).strip()
            if destination or name != "open_browser_tab":
                destination = web_url(destination)

        def _precondition(obs: ActionObservation) -> Optional[Dict[str, Any]]:
            if self.router.native_desktop is None and not self.bridge.desktop_connected:
                return {"status": "denied", "message": "Cannot verify the desktop lock before opening the address."}
            if obs.snapshot is None or obs.locked is not False:
                return {"status": "denied", "message": "Desktop locked or lock state unavailable."}
            return None

        def _ensure_ready() -> None:
            if not self.allow_desktop_control or tok.is_cancelled() or self.cancel_event.is_set():
                raise InterruptedError("Navigation cancelled before dispatch.")
            if self.router.native_desktop is None and not self.bridge.desktop_connected:
                raise PermissionError("Cannot verify the desktop lock before opening the address.")
            self._check_unlocked(tok)

        def _perform(_obs: ActionObservation) -> Dict[str, Any]:
            return open_target(self.bridge, self.allow_browser_bridge, destination, tok, _ensure_ready)

        def _postcondition(_before: ActionObservation, raw: Dict[str, Any], _after: ActionObservation) -> Dict[str, Any]:
            if tok.is_cancelled() or self.cancel_event.is_set():
                return {"status": "interrupted", "message": "Stopped. Check existing tabs before retrying."}
            if raw.get("method") == "native_launcher" and raw.get("status") == "dispatched":
                self._push_fresh_frame()
            summary = {
                "url_loaded": "Background address loaded",
                "tab_created": "Background tab created",
            }.get(raw.get("effect"), "Browser request")
            self._emit_lifecycle(
                token=tok,
                task_id=task_id,
                step_index=step_index,
                kind="url",
                summary=summary,
                status=raw["status"],
                result=raw,
            )
            return raw

        action = DesktopAction(
            name=name,
            target=destination,
            evidence_kind="browser_navigation",
            idempotent=False,
            requires_input=False,
            precondition=_precondition,
            perform=_perform,
            postcondition=_postcondition,
        )
        return self.contract_runner.run(action, token=tok, scope=effective_scope)

    def _execute_locked(
        self,
        name: str,
        args: Dict[str, Any],
        tok: CancelToken,
        *,
        task_id: Optional[str],
        step_index: Optional[int],
        effective_scope: Optional[ActionScope],
    ) -> Dict[str, Any]:
        sp = self._speed()
        try:
            # --------------------------------------------------------------
            # Safe typed desktop & browser navigation (Phase 3)
            # --------------------------------------------------------------
            if name in ("switch_to_application", "switch_window"):
                if not self.allow_desktop_control:
                    return {"status": "unavailable", "message": "Desktop control is disabled."}
                query = str(args.get("app", args.get("query", ""))).strip()
                ws_num = int(args["workspace"]) if args.get("workspace") is not None else None
                hint = str(args.get("title_hint", "")).strip()
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="switch", summary=f"Switch to {query or 'previous window'}", status="attempted")
                if not query:
                    snap, snapshot_error = self.router._fresh_snapshot(tok)
                    if snap is None:
                        res = {"status": "unavailable", "message": snapshot_error or "Desktop service is unavailable."}
                    elif not snap.previous_window:
                        res = {"status": "not_found", "message": "No previous window recorded."}
                    else:
                        res = self.router.activate_handle_verified(snap.previous_window, expected_app_id=None, token=tok)
                else:
                    res = self.router.switch_to_application(
                        app_query=query,
                        workspace_number=ws_num,
                        title_hint=hint,
                        prefer_previous_within_app=("back" in (effective_scope.trusted_text.lower() if effective_scope else "")),
                        turn_id=tok.turn_id,
                        token=tok,
                    )
                st = res.get("status", "failed")
                life_st = "verified" if st in ("verified", "already_active") else st
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="switch", summary=f"Switch to {query or 'previous window'}", status=life_st, result=res)
                return res

            if name in ("focus_window", "restore_window"):
                if not self.allow_desktop_control:
                    return {"status": "denied", "message": "Desktop control is disabled."}
                cand = str(args.get("candidate", "")).strip()
                handle = self.bridge.state.resolve_candidate_ref(tok.turn_id, cand)
                if not handle:
                    return {"status": "not_found", "message": f"Unknown window candidate {cand!r}."}
                snap = self.bridge.state.get()
                w = snap.window_by_id(handle) if snap else None
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="focus", summary=f"Focus candidate {cand}", status="attempted", target_ref=handle)
                res = self.router.activate_handle_verified(handle, expected_app_id=(w.app_id if w else None), token=tok)
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="focus", summary=f"Focus candidate {cand}", status=("verified" if res.get("status") in ("verified", "already_active") else res.get("status", "failed")), target_ref=handle, result=res)
                return res

            if name == "switch_workspace":
                num = int(args["number"])
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="workspace", summary=f"Switch to workspace {num}", status="attempted")
                res = self.router.switch_workspace(num, token=tok)
                st = res.get("status", "failed")
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="workspace", summary=f"Switch to workspace {num}", status=("verified" if st in ("verified", "already_active") else st), result=res)
                return res

            if name == "create_workspace":
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="create_workspace", summary="Create workspace", status="attempted")
                res = self.router.create_workspace(token=tok)
                st = res.get("status", "failed")
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="create_workspace", summary="Create workspace", status=("verified" if st == "verified" else st), result=res)
                return res

            if name == "move_window_to_workspace":
                cand = str(args.get("candidate", "")).strip()
                num = int(args["number"])
                follow = bool(args.get("follow", False))
                handle = self.bridge.state.resolve_candidate_ref(tok.turn_id, cand) if cand else (self.bridge.state.get().focus if self.bridge.state.get() else None)
                if not handle:
                    return {"status": "not_found", "message": "Target window handle not found."}
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="move_window", summary=f"Move window to workspace {num}", status="attempted", target_ref=handle)
                res = self.router.move_window_to_workspace(handle=handle, number=num, follow=follow, token=tok)
                st = res.get("status", "failed")
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="move_window", summary=f"Move window to workspace {num}", status=("verified" if st == "verified" else st), target_ref=handle, result=res)
                return res

            if name == "return_previous":
                kind = str(args.get("kind", "window")).lower()
                if not self.allow_desktop_control:
                    return {"status": "denied", "message": "Desktop control is disabled."}
                snap, snapshot_error = self.router._fresh_snapshot(tok)
                if snap is None:
                    return {"status": "unavailable", "message": snapshot_error or "Desktop service unavailable."}
                if kind == "workspace":
                    if not snap.previous_ws:
                        return {"status": "not_found", "message": "No previous workspace."}
                    prev = snap.workspace_by_id(snap.previous_ws)
                    return self.router.switch_workspace(prev.number, token=tok) if prev else {"status": "not_found"}
                if kind == "window":
                    if not snap.previous_window:
                        return {"status": "not_found", "message": "No previous window."}
                    return self.router.activate_handle_verified(snap.previous_window, expected_app_id=None, token=tok)
                return {"status": "unsupported", "message": f"Unsupported previous kind {kind!r}."}

            if name in ("open_application", "launch_application"):
                app_name = str(args.get("app", args.get("app_name", ""))).strip()
                if not self.allow_desktop_control:
                    return {"status": "denied", "message": "Desktop control is disabled."}
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="launch", summary=f"Open {app_name}", status="attempted", target_ref=app_name)
                # 0) SPIDEY opened this app moments ago: focus that window instead of a second copy
                # (live test A2: three Calculator windows from three open_application calls).
                reused = self._reuse_recent_launch(app_name, tok)
                if reused is not None:
                    return reused
                # 1) Check if already open first (focus existing window without duplicating)
                res = None
                if self.bridge.desktop_connected or self.router.native_desktop is not None:
                    snap_pre = self.router._fresh_snapshot(tok)[0]
                    if snap_pre is not None:
                        from ubuntu_sky.desktop_state import resolve_window_candidates
                        hint, cands = resolve_window_candidates(snap_pre, app_query=app_name, workspace_number=args.get("workspace"))
                        if cands and hint in ("unique", "already_active", "ambiguous"):
                            res = self.router.activate_handle_verified(cands[0].id, expected_app_id=cands[0].app_id, token=tok)

                # 2) Not open yet: launch once through the desktop entry and verify a new
                # window whose app ID matches. Never type the app name into whatever has focus,
                # never click fixed screen coordinates, never accept an unrelated new window.
                if res is None:
                    if self.bridge.desktop_connected or self.router.native_desktop is not None:
                        res = self.router.open_application(app_name, workspace_number=args.get("workspace"), token=tok)
                    else:
                        target = find_desktop_entry(app_name)
                        if not target:
                            res = {"status": "unsupported", "message": f"Application {app_name!r} is not installed."}
                        else:
                            subprocess.Popen(["gtk-launch", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                            res = {"status": "dispatched", "launched": target, "message": "Launched desktop entry."}
                st = res.get("status", "failed")
                if st in ("verified", "already_active") and res.get("handle"):
                    self._recent_launch[app_name.strip().lower()] = (str(res["handle"]), time.monotonic())
                life_st = "verified" if st in ("verified", "already_active") else ("dispatched" if st == "dispatched" else st)
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="launch", summary=f"Open {app_name}", status=life_st, target_ref=app_name, result=res)
                return res

            if name == "manage_window":
                action = str(args.get("action", "")).strip().lower()
                app_q = str(args.get("app", "")).strip()
                if action not in ("close", "minimize", "maximize"):
                    return {"status": "error", "message": "action must be close, minimize, or maximize."}
                if not self.allow_desktop_control:
                    return {"status": "denied", "message": "Desktop control is disabled."}
                nd = self.router.native_desktop if self.router else None
                if nd is None:
                    return {"status": "unavailable", "message": "Window management requires active desktop backend."}
                snap = self.router._fresh_snapshot(tok)[0]
                if snap is None:
                    return {"status": "unavailable", "message": "Could not inspect windows."}
                handle = snap.focus
                if app_q:
                    from ubuntu_sky.desktop_state import resolve_window_candidates
                    _hint, cands = resolve_window_candidates(snap, app_query=app_q)
                    if cands:
                        handle = cands[0].id
                if not handle:
                    return {"status": "not_found", "message": "No matching window found."}
                fn = getattr(nd, f"{action}_window", None)
                if fn is None:
                    return {"status": "unsupported", "message": f"{action} not supported on current backend."}
                return fn(handle)

            if name == "open_new_window":
                app_name = str(args.get("app", args.get("app_name", ""))).strip()
                ws_num = int(args["workspace"]) if args.get("workspace") is not None else None
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="open_new_window", summary=f"Open new {app_name} window", status="attempted", target_ref=app_name)
                res = self.router.open_new_window(app_name, workspace_number=ws_num, token=tok)
                st = res.get("status", "failed")
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="open_new_window", summary=f"Open new {app_name} window", status=("verified" if st == "verified" else st), target_ref=app_name, result=res)
                return res

            if name == "switch_to_tab":
                cand = str(args.get("candidate", "")).strip()
                site_q = str(args.get("site", "")).strip()
                title_q = str(args.get("title_hint", "")).strip()
                if not self.allow_desktop_control:
                    return {"status": "denied", "message": "Desktop control is disabled."}
                tab = self.bridge.browser.get_tab(cand) if (cand and self.allow_browser_bridge and self.bridge.browser_connected) else None
                if tab is not None:
                    res = self.router.activate_tab(tab, token=tok)
                elif self.allow_browser_bridge and self.bridge.browser_connected and (site_q or title_q):
                    res = self.router.switch_to_tab_by_query(
                        site=site_q,
                        title_hint=title_q,
                        turn_id=tok.turn_id,
                        token=tok,
                    )
                else:
                    res = {"status": "unavailable"}

                # Native X11 visual tab-switching fallback whenever bridge is disconnected or unavailable
                if res.get("status") == "unavailable" and self.router is not None:
                    sw = self.router.switch_to_application(app_query="chrome", turn_id=tok.turn_id, token=tok)
                    if sw.get("status") in ("verified", "already_active"):
                        ctrl = self._require_input(tok)
                        query = title_q or site_q
                        if query:
                            ctrl.hotkey(["ctrl", "shift", "a"])
                            time.sleep(0.35)
                            self._require_input(tok).type_text(query, char_delay=sp["char_delay"], cancel_event=tok)
                            time.sleep(0.28)
                            self._require_input(tok).press_key("enter")
                        else:
                            ctrl.hotkey(["ctrl", "tab"])
                        time.sleep(0.25)
                        self._push_fresh_frame()
                        snap_after = self.router._fresh_snapshot(tok)[0]
                        foc = snap_after.window_by_id(snap_after.focus) if (snap_after and snap_after.focus) else None
                        # A mere post-switch title read does not prove the site or URL.
                        res = {
                            "status": "dispatched" if foc else "outcome_unknown",
                            "method": "native_visual_tab_switch",
                            "message": "Check the intended tab in a fresh observation before claiming success.",
                        }
                    else:
                        res = sw
                st = res.get("status", "failed")
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="switch_tab", summary=f"Switch tab {cand or site_q or title_q}", status=("verified" if st == "verified" else st), target_ref=cand, result=res)
                return res

            if name == "guide":
                if not self.bridge.desktop_connected:
                    return {"status": "unavailable", "message": "GNOME Shell guidance overlay unavailable."}
                action = str(args.get("action", "")).lower()
                geom = dict(args.get("geometry") or {})
                # Convert normalized 0..1000 coords cleanly when normalized coords are supplied
                bounds = self.input_ctrl.logical_bounds if self.input_ctrl else (0, 0, 1920, 1080)
                if "nx" in geom or "ny" in geom:
                    rx, ry, rw, rh = bounds
                    geom["x"] = rx + (max(0.0, min(1000.0, float(geom.get("nx", 500)))) / 1000.0) * rw
                    geom["y"] = ry + (max(0.0, min(1000.0, float(geom.get("ny", 500)))) / 1000.0) * rh
                if "nx2" in geom or "ny2" in geom:
                    rx, ry, rw, rh = bounds
                    geom["x2"] = rx + (max(0.0, min(1000.0, float(geom.get("nx2", 500)))) / 1000.0) * rw
                    geom["y2"] = ry + (max(0.0, min(1000.0, float(geom.get("ny2", 500)))) / 1000.0) * rh
                payload = {
                    "action": action,
                    "shapeId": args.get("shapeId", args.get("anchor", "")),
                    "geometry": geom,
                    "text": str(args.get("text", ""))[:180],
                    "fgColor": str((args.get("style") or {}).get("fg", "#F3ECE1")),
                    "bgColor": str((args.get("style") or {}).get("bg", "rgba(37,35,31,0.90)")),
                    "strokeColor": str((args.get("style") or {}).get("stroke", "#D8C4A5")),
                    "expiryMs": int(args.get("expiry_ms", 15000)),
                    "clearOnFocusChange": True,
                }
                return self.bridge.request_desktop("guide", payload, timeout_sec=1.5, cancel_token=tok)

            # --------------------------------------------------------------
            # Low-level backend input execution
            # --------------------------------------------------------------
            if name == "move_mouse":
                x, y = float(args["x"]), float(args["y"])
                ctrl = self._require_input(tok)
                lx, ly = self._norm_to_logical(x, y)
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="move", summary=f"Move pointer to ({x:.0f}, {y:.0f})", status="attempted", nx=x, ny=y)
                ok = ctrl.move_smooth(lx, ly, duration=sp["move_dur"], cancel_event=tok)
                status = "dispatched" if ok else "interrupted"
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="move", summary=f"Move pointer to ({x:.0f}, {y:.0f})", status=status, nx=x, ny=y, result={"logical": [lx, ly]})
                return {
                    "status": "dispatched" if ok else "interrupted",
                    "logical": [lx, ly],
                    "message": "Pointer movement was dispatched; target state is not verified." if ok else "Pointer movement was interrupted.",
                }

            if name == "click_at":
                x, y = float(args["x"]), float(args["y"])
                button = str(args.get("button", "left")).lower()
                clicks = int(args.get("clicks", 1))
                if args.get("requires_confirmation"):
                    ok_ui, aid, why = self._request_one_use_approval(
                        token=tok,
                        canonical_action="click_at",
                        destination=f"{button}:{clicks}x@({x:.0f},{y:.0f})",
                        payload={"x": x, "y": y, "button": button, "clicks": clicks},
                        task_id=task_id,
                        step_index=step_index,
                        target_ref=f"{x:.0f},{y:.0f}",
                        title="Confirm Desktop Click",
                        detail=f"Allow {button}-click ({clicks}x) at normalized ({x:.0f}, {y:.0f})?",
                    )
                    if not ok_ui:
                        return {"status": "interrupted" if why == "interrupted" else "denied", "message": "Not approved on SPIDEY's confirmation popup (denied or not answered). Desktop control is still allowed; tell the user the popup needs their answer instead of saying permissions are missing."}
                    ok_cons, cons_msg = self.approvals.verify_and_consume(
                        aid or "",
                        canonical_action="click_at",
                        destination=f"{button}:{clicks}x@({x:.0f},{y:.0f})",
                        payload_digest_hex=payload_digest({"x": x, "y": y, "button": button, "clicks": clicks}),
                        task_id=task_id,
                        step_index=step_index,
                        target_ref=f"{x:.0f},{y:.0f}",
                        session_gen=tok.session_gen,
                        cancel_gen=tok.cancel_gen,
                    )
                    if not ok_cons:
                        return {"status": "denied", "message": f"Approval check failed: {cons_msg}"}

                stale = self._stale_target(x, y)
                if stale is not None:
                    self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="click",
                                         summary=f"Click at ({x:.0f}, {y:.0f}) withheld: screen changed",
                                         status="needs_replan", result={"message": stale["message"]}, nx=x, ny=y)
                    return stale
                ctrl = self._require_input(tok)
                lx, ly = self._norm_to_logical(x, y)
                summary = f"{button.title()} click ({clicks}x) at ({x:.0f}, {y:.0f})"
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="click", summary=summary, status="attempted", nx=x, ny=y)
                ctrl.click(lx, ly, button=button, clicks=clicks, move_duration=sp["click_dur"], cancel_event=tok)
                self._push_fresh_frame()
                self._rebind_surface(tok)
                res = {
                    "status": "dispatched",
                    "clicked": [lx, ly],
                    "button": button,
                    "clicks": clicks,
                    "message": "Click was dispatched; target state is not verified.",
                }
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="click", summary=summary, status="dispatched", result=res, nx=x, ny=y)
                return res

            if name == "drag_mouse":
                sx, sy = float(args["start_x"]), float(args["start_y"])
                ex, ey = float(args["end_x"]), float(args["end_y"])
                button = str(args.get("button", "left")).lower()
                stale = self._stale_target(sx, sy)
                if stale is not None:
                    return stale
                ctrl = self._require_input(tok)
                lsx, lsy = self._norm_to_logical(sx, sy)
                lex, ley = self._norm_to_logical(ex, ey)
                summary = f"Drag ({sx:.0f},{sy:.0f}) -> ({ex:.0f},{ey:.0f})"
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="drag", summary=summary, status="attempted", nx=ex, ny=ey)
                ctrl.drag(lsx, lsy, lex, ley, button=button, cancel_event=tok)
                self._push_fresh_frame()
                res = {"status": "dispatched", "message": "Drag was dispatched; target state is not verified."}
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="drag", summary=summary, status="dispatched", result=res, nx=ex, ny=ey)
                return res

            if name == "scroll_at":
                x, y = float(args["x"]), float(args["y"])
                dx = float(args.get("dx", 0.0))
                dy = float(args.get("dy", 0.0))
                ctrl = self._require_input(tok)
                lx, ly = self._norm_to_logical(x, y)
                summary = f"Scroll ({dx:.0f}, {dy:.0f}) at ({x:.0f}, {y:.0f})"
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="scroll", summary=summary, status="attempted", nx=x, ny=y)
                ctrl.scroll(dx=dx, dy=dy, x=lx, y=ly, cancel_event=tok)
                self._push_fresh_frame()
                res = {"status": "dispatched", "message": "Scroll was dispatched; resulting page state is not verified."}
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="scroll", summary=summary, status="dispatched", result=res, nx=x, ny=y)
                return res

            if name == "type_text":
                text = str(args["text"])
                press_enter = bool(args.get("press_enter", False))
                needs_confirm = bool(args.get("requires_confirmation") or any(p.search(text) for p in DANGEROUS_TEXT_PATTERNS))
                if needs_confirm:
                    ok_ui, aid, why = self._request_one_use_approval(
                        token=tok,
                        canonical_action="type_text",
                        destination="focused_input",
                        payload={"text": text, "press_enter": press_enter},
                        task_id=task_id,
                        step_index=step_index,
                        target_ref="focused_input",
                        title="Confirm Text Input",
                        detail=f"Allow typing sensitive text?\n\n{text}",
                    )
                    if not ok_ui:
                        return {"status": "interrupted" if why == "interrupted" else "denied", "message": "Not approved on SPIDEY's confirmation popup (denied or not answered). Desktop control is still allowed; tell the user the popup needs their answer instead of saying permissions are missing."}
                    ok_cons, cons_msg = self.approvals.verify_and_consume(
                        aid or "",
                        canonical_action="type_text",
                        destination="focused_input",
                        payload_digest_hex=payload_digest({"text": text, "press_enter": press_enter}),
                        task_id=task_id,
                        step_index=step_index,
                        target_ref="focused_input",
                        session_gen=tok.session_gen,
                        cancel_gen=tok.cancel_gen,
                    )
                    if not ok_cons:
                        return {"status": "denied", "message": f"Approval invalid: {cons_msg}"}

                enter_withheld = False
                if press_enter and self._submit_forbidden(effective_scope, task_id):
                    press_enter, enter_withheld = False, True
                ctrl = self._require_input(tok)
                # Typed text can be private. Log only its length.
                preview = f"{len(text)} characters"
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="type", summary=f"Type: {preview}", status="attempted")
                typed = ctrl.type_text(text, char_delay=sp["char_delay"], cancel_event=tok)
                if press_enter:
                    if typed != len(text):
                        return {"status": "outcome_unknown", "message": "Incomplete text. Enter withheld."}
                    self._require_input(tok).press_key("enter")
                self._push_fresh_frame()
                self._rebind_surface(tok)
                res = {
                    "status": "dispatched",
                    "characters_typed": typed,
                    "message": "Text input was dispatched; target contents are not verified.",
                }
                if enter_withheld:
                    res["enter_withheld"] = True
                    res["message"] += " Enter was NOT pressed because the user said not to send or submit."
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="type", summary=f"Type: {preview}", status="dispatched", result=res)
                return res

            if name == "press_key":
                key = str(args["key"]).strip().lower()
                if key in SUBMIT_KEYS and self._submit_forbidden(effective_scope, task_id):
                    return {"status": "denied", "message": "The user said not to send or submit. Enter was not pressed."}
                ctrl = self._require_input(tok)
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="key", summary=f"Press key: {key}", status="attempted")
                ctrl.press_key(key)
                self._push_fresh_frame()
                self._rebind_surface(tok)
                res = {"status": "dispatched", "key": key, "message": "Key press was dispatched; target state is not verified."}
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="key", summary=f"Press key: {key}", status="dispatched", result=res)
                return res

            if name == "press_shortcut":
                keys = [str(k).strip().lower() for k in args.get("keys", [])]
                if not keys:
                    return {"status": "error", "message": "keys list cannot be empty."}
                if any(k in SUBMIT_KEYS for k in keys) and self._submit_forbidden(effective_scope, task_id):
                    return {"status": "denied", "message": "The user said not to send or submit. No Enter shortcut was pressed."}
                if tuple(keys) in CREATION_SHORTCUTS and effective_scope and effective_scope.kind in (ActionScopeKind.SWITCH_ONLY, ActionScopeKind.BROWSER_TAB_ONLY):
                    return {"status": "denied", "message": "Shortcut could create a window/tab during a switch-only turn."}
                if tuple(keys) in DANGEROUS_SHORTCUTS or args.get("requires_confirmation"):
                    ok_ui, aid, why = self._request_one_use_approval(
                        token=tok,
                        canonical_action="press_shortcut",
                        destination="+".join(keys),
                        payload={"keys": keys},
                        task_id=task_id,
                        step_index=step_index,
                        target_ref="+".join(keys),
                        title="Confirm Shortcut",
                        detail=f"Allow pressing keyboard shortcut {' + '.join(keys)}?",
                    )
                    if not ok_ui:
                        return {"status": "interrupted" if why == "interrupted" else "denied", "message": "Not approved on SPIDEY's confirmation popup (denied or not answered). Desktop control is still allowed; tell the user the popup needs their answer instead of saying permissions are missing."}
                    ok_cons, cons_msg = self.approvals.verify_and_consume(
                        aid or "",
                        canonical_action="press_shortcut",
                        destination="+".join(keys),
                        payload_digest_hex=payload_digest({"keys": keys}),
                        task_id=task_id,
                        step_index=step_index,
                        target_ref="+".join(keys),
                        session_gen=tok.session_gen,
                        cancel_gen=tok.cancel_gen,
                    )
                    if not ok_cons:
                        return {"status": "denied", "message": f"Approval invalid: {cons_msg}"}

                ctrl = self._require_input(tok)
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="shortcut", summary=f"Shortcut: {' + '.join(keys)}", status="attempted")
                ctrl.hotkey(keys)
                self._push_fresh_frame()
                self._rebind_surface(tok)
                res = {
                    "status": "dispatched",
                    "keys": keys,
                    "message": "Keyboard shortcut was dispatched; resulting UI state is not verified.",
                }
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="shortcut", summary=f"Shortcut: {' + '.join(keys)}", status="dispatched", result=res)
                return res

            if name in NAV_TOOLS:
                return self._run_browser_navigation_action(
                    name,
                    args,
                    tok,
                    task_id=task_id,
                    step_index=step_index,
                    effective_scope=effective_scope,
                )

            if name in ("copy_selected_text", "copy_to_clipboard"):
                ctrl = self._require_input(tok)
                try:
                    before = self._read_clipboard_text()
                except Exception:
                    before = None
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="copy", summary="Copy selection", status="attempted")
                ctrl.hotkey(["ctrl", "c"])
                after = None
                deadline = time.monotonic() + 1.2
                while time.monotonic() < deadline:
                    if tok.is_cancelled() or self.cancel_event.is_set():
                        return {"status": "interrupted", "message": "Copy interrupted."}
                    time.sleep(0.1)
                    try:
                        after = self._read_clipboard_text()
                    except Exception as exc:
                        res = {"status": "outcome_unknown", "message": f"Copy shortcut sent, but the clipboard could not be read: {exc}"}
                        self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="copy", summary="Copy selection", status="outcome_unknown", result={"message": res["message"]})
                        return res
                    if after and (before is None or after != before):
                        break
                # Evidence: the clipboard now holds new, nonempty text. An unchanged clipboard
                # may mean nothing was selected, so it is never reported as a verified copy.
                if after and before is not None and after != before:
                    res = {"status": "verified", "text": after, "characters": len(after),
                           "message": "Clipboard changed to the copied text."}
                    self._clipboard_set_at = time.monotonic()
                    life = "verified"
                elif after and before is None:
                    res = {"status": "outcome_unknown", "text": after, "characters": len(after),
                           "message": "Clipboard has text, but its earlier contents were unknown. Confirm the source selection."}
                    life = "outcome_unknown"
                else:
                    res = {"status": "outcome_unknown", "characters": len(after or ""),
                           "message": "Clipboard did not change. Nothing may have been selected; check the selection before copying again."}
                    life = "outcome_unknown"
                # Never store clipboard text in the task log.
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="copy", summary="Copy selection",
                                     status=life, result={"message": res["message"], "characters": res.get("characters", 0)})
                return res

            if name == "write_clipboard":
                text = str(args.get("text", ""))
                try:
                    if self.clipboard_write is not None:
                        self.clipboard_write(text)
                    else:
                        if os.environ.get("WAYLAND_DISPLAY"):
                            cmd = ["wl-copy"]
                        elif shutil.which("xclip"):
                            cmd = ["xclip", "-selection", "clipboard", "-i"]
                        else:
                            cmd = ["xsel", "--clipboard", "--input"]
                        subprocess.run(
                            cmd,
                            input=text,
                            text=True,
                            capture_output=True,
                            timeout=2,
                            check=True,
                        )
                except Exception as exc:
                    return {"status": "error", "message": f"Could not write to the system clipboard: {exc}"}
                self._clipboard_set_at = time.monotonic()
                if bool(args.get("paste", False)):
                    return self._paste(tok, task_id, step_index, effective_scope, characters=len(text))
                return {"status": "verified", "characters": len(text), "message": "Clipboard written. Nothing pasted."}

            if name == "paste_from_clipboard":
                asked = bool(effective_scope is not None and re.search(
                    r"\b(?:paste|clipboard|copied)\b", effective_scope.trusted_text or "", re.I))
                recent = self._clipboard_set_at is not None and time.monotonic() - self._clipboard_set_at <= 600.0
                if not asked and not recent:
                    # The clipboard holds whatever the user last copied. Never use it as a way
                    # to enter text the model wants to type.
                    return {"status": "denied", "message": (
                        "Nothing pasted: the clipboard holds the user's own content and nothing was copied for "
                        "this task. Use type_text to enter text.")}
                return self._paste(tok, task_id, step_index, effective_scope)

            if name == "wait_seconds":
                secs = max(0.1, min(10.0, float(args.get("seconds", 1.0))))
                end = time.monotonic() + secs
                while time.monotonic() < end:
                    if tok.is_cancelled() or self.cancel_event.is_set():
                        return {"status": "interrupted"}
                    time.sleep(0.05)
                self._push_fresh_frame()
                return {"status": "ok", "waited": secs}

            if name in ("task_control", "manage_task"):
                if self.task_manager is None:
                    return {"status": "error", "message": "Persistent task manager is not configured."}
                action = str(args.get("action", "status")).strip().lower()
                if action == "create":
                    ctx = dict(args.get("app_context") or {})
                    ctx.pop("temporary", None)
                    if effective_scope is not None and getattr(effective_scope, "no_submit", False):
                        ctx["no_submit"] = True
                    rec = self.task_manager.create_task(
                        original_instruction=str(args.get("instruction", args.get("objective", "Desktop task"))),
                        objective=str(args.get("objective", "")),
                        plan=list(args.get("plan") or []),
                        app_context=ctx,
                        status="executing",
                        temporary=self._temporary(),
                    )
                    return {"status": "ok", "task_id": rec.task_id, "objective": rec.objective, "plan": rec.plan}
                if action == "advance_step":
                    # The model's claim is not evidence. A step advances only when this turn
                    # produced a locally verified tool result for the same task.
                    bound = args.get("task_id") or task_id
                    cur = self.task_manager.get_task(bound) if bound else self.task_manager.get_active_task()
                    if not cur:
                        return {"status": "none", "message": "No active task."}
                    evidence = self._last_verified_outcome(cur.task_id, tok.turn_id)
                    rec = self.task_manager.record_action_checkpoint(
                        str(args.get("completed_step", "step completed")),
                        task_id=cur.task_id,
                        verification=(evidence or {}).get("summary", ""),
                        advance_step=evidence is not None,
                        verified=evidence is not None,
                        request_id=tok.request_id,
                    )
                    if evidence is None:
                        return {"status": "outcome_unknown", "task_status": cur.status, "pending_steps": cur.pending_steps,
                                "message": "No verified tool result supports this step. It was not marked complete. Observe and verify first."}
                    return {"status": "ok", "task_status": rec.status, "pending_steps": rec.pending_steps,
                            "evidence": evidence.get("summary", "")}
                if action == "pause":
                    rec = self.task_manager.pause_active_task(str(args.get("reason", "paused_by_user")), task_id=args.get("task_id") or task_id)
                    return {"status": "ok" if rec else "none", "task_status": rec.status if rec else None}
                if action == "resume":
                    # NEVER accept model-supplied screen_verified or fresh_confirmation as authority!
                    cur = self.task_manager.get_task(args["task_id"]) if args.get("task_id") else self.task_manager.get_active_task()
                    if not cur:
                        return {"status": "none", "message": "No active or paused task to resume."}
                    local_screen_ok = self._local_verify_screen_state(tok)
                    if not local_screen_ok:
                        return {
                            "status": "needs_screen_verification",
                            "task_id": cur.task_id,
                            "objective": cur.objective,
                            "message": "Local screen/desktop verifier could not confirm current state yet.",
                        }
                    fresh_conf = False
                    if cur.status == "awaiting_confirmation":
                        ok_ui, aid, why = self._request_one_use_approval(
                            token=tok,
                            canonical_action="resume_protected_task",
                            destination=cur.task_id,
                            payload={"task_id": cur.task_id, "step": cur.current_step_index},
                            task_id=cur.task_id,
                            step_index=cur.current_step_index,
                            target_ref=cur.current_step,
                            title="Confirm Task Resume",
                            detail=f"Resume paused task:\n{cur.objective}\nNext step: {cur.current_step}",
                        )
                        if not ok_ui:
                            return {"status": "awaiting_confirmation" if why != "interrupted" else "interrupted", "task_id": cur.task_id, "message": "Fresh local user confirmation is required to resume."}
                        fresh_conf, _ = self.approvals.verify_and_consume(
                            aid or "",
                            canonical_action="resume_protected_task",
                            destination=cur.task_id,
                            payload_digest_hex=payload_digest({"task_id": cur.task_id, "step": cur.current_step_index}),
                            task_id=cur.task_id,
                            step_index=cur.current_step_index,
                            target_ref=cur.current_step,
                            session_gen=tok.session_gen,
                            cancel_gen=tok.cancel_gen,
                        )
                    return self.task_manager.resume_active_task(
                        task_id=cur.task_id,
                        screen_verified=local_screen_ok,
                        fresh_confirmation=fresh_conf,
                    )
                if action == "complete":
                    rec = self.task_manager.complete_active_task(str(args.get("verification", "")), task_id=args.get("task_id") or task_id)
                    return {"status": "ok" if rec else "none"}
                if action in ("forget", "cancel"):
                    rec = self.task_manager.forget_active_task(task_id=args.get("task_id") or task_id)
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
                if not self.allow_legacy_terminal_tool:
                    return {
                        "status": "unsupported",
                        "message": "General terminal execution is disabled for safety. Use explicit desktop tools or opt-in legacy setting.",
                    }
                cmd = str(args["command"]).strip()
                ok_ui, aid, why = self._request_one_use_approval(
                    token=tok,
                    canonical_action="legacy_terminal",
                    destination="local_shell",
                    payload={"command": cmd},
                    task_id=task_id,
                    step_index=step_index,
                    target_ref="bash",
                    title="Confirm Legacy Terminal Command",
                    detail=f"Opt-in legacy terminal execution requested:\n\n{cmd}",
                )
                if not ok_ui:
                    return {"status": "interrupted" if why == "interrupted" else "denied", "message": "User declined terminal command."}
                ok_cons, _ = self.approvals.verify_and_consume(
                    aid or "",
                    canonical_action="legacy_terminal",
                    destination="local_shell",
                    payload_digest_hex=payload_digest({"command": cmd}),
                    task_id=task_id,
                    step_index=step_index,
                    target_ref="bash",
                    session_gen=tok.session_gen,
                    cancel_gen=tok.cancel_gen,
                )
                if not ok_cons:
                    return {"status": "denied", "message": "Invalid/replayed terminal approval."}
                proc = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True, timeout=15)
                res = {"status": "ok", "returncode": proc.returncode, "stdout": proc.stdout[-1500:], "stderr": proc.stderr[-800:]}
                self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind="command", summary=f"Command: {cmd[:48]}", status="verified", result=res)
                return res

            return {"status": "error", "message": f"Unknown tool: {name}"}
        except ForegroundChanged as exc:
            # Refuse this one action, then bind to whatever is in front now: the model gets a
            # fresh screenshot and its next action is chosen for that window. Keeping the old
            # binding refused every later input in the turn (Save dialog never got its name).
            self._input_surface = None
            self._push_fresh_frame()
            return {"status": "needs_replan", "message": str(exc),
                    "instruction": "Keep the task. Reacquire the intended target. Never replay a blind click or Enter."}
        except InterruptedError as exc:
            self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind=name, summary=f"Interrupted {name}", status="interrupted", result={"message": str(exc)})
            return {"status": "interrupted", "message": str(exc)}
        except PermissionError as exc:
            self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind=name, summary=f"Denied {name}", status="denied", result={"message": str(exc)})
            return {"status": "denied", "message": str(exc)}
        except Exception as exc:
            self._emit_lifecycle(token=tok, task_id=task_id, step_index=step_index, kind=name, summary=f"Failed {name}: {exc}", status="failed", result={"message": str(exc)})
            return {"status": "error", "message": str(exc)}


def build_tool_declarations(non_blocking: bool = True) -> List[types.Tool]:
    """Builds strict semantic Gemini Live FunctionDeclarations (zero general terminal tool exposed)."""
    behavior = types.Behavior.NON_BLOCKING if non_blocking else types.Behavior.BLOCKING

    decls = [
        types.FunctionDeclaration(
            name="desktop_query",
            description="Read-only query of active workspace, open windows, running apps, or recent windows (max 5 redacted candidates per page).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "kind": {"type": "STRING", "description": "active_workspace, workspaces, running_apps, windows, focused_window, or recent."},
                    "app": {"type": "STRING"},
                    "workspace": {"type": "INTEGER"},
                    "cursor": {"type": "INTEGER"},
                },
                "required": ["kind"],
            },
        ),
        types.FunctionDeclaration(
            name="browser_query",
            description="Search permitted Chrome tabs locally by normalized site or title hint (returns bounded safe matches).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "site": {"type": "STRING"},
                    "title_hint": {"type": "STRING"},
                    "profile_alias": {"type": "STRING"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="switch_to_application",
            description="Focus an existing open application window (NEVER launches apps or creates windows).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "app": {"type": "STRING"},
                    "workspace": {"type": "INTEGER"},
                    "title_hint": {"type": "STRING"},
                },
                "required": ["app"],
            },
        ),
        types.FunctionDeclaration(
            name="switch_window",
            description="Compatibility adapter to focus an existing window by app query, or return to previous window when empty.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"query": {"type": "STRING"}}},
        ),
        types.FunctionDeclaration(
            name="focus_window",
            description="Activate a specific existing window candidate reference returned by desktop_query.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"candidate": {"type": "STRING"}}, "required": ["candidate"]},
        ),
        types.FunctionDeclaration(
            name="restore_window",
            description="Unminimize and focus a specific existing window candidate reference.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"candidate": {"type": "STRING"}}, "required": ["candidate"]},
        ),
        types.FunctionDeclaration(
            name="switch_workspace",
            description="Switch to an existing numbered desktop workspace (1-based). Never creates workspaces implicitly.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"number": {"type": "INTEGER"}}, "required": ["number"]},
        ),
        types.FunctionDeclaration(
            name="create_workspace",
            description="Explicitly activate trailing empty workspace or append one new GNOME workspace.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="move_window_to_workspace",
            description="Move an existing window candidate to a numbered workspace (optional follow=true switches focus too).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "candidate": {"type": "STRING"},
                    "number": {"type": "INTEGER"},
                    "follow": {"type": "BOOLEAN"},
                },
                "required": ["candidate", "number"],
            },
        ),
        types.FunctionDeclaration(
            name="return_previous",
            description="Return to the previous window or previous workspace.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"kind": {"type": "STRING", "description": "window or workspace"}}},
        ),
        types.FunctionDeclaration(
            name="open_application",
            description="Focus an existing application first, or launch once only after inventory proves no window exists.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"app": {"type": "STRING"}, "workspace": {"type": "INTEGER"}},
                "required": ["app"],
            },
        ),
        types.FunctionDeclaration(
            name="manage_window",
            description="Close, minimize, or maximize the focused window or a named application window.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "description": "close, minimize, or maximize"},
                    "app": {"type": "STRING", "description": "Optional app name; defaults to focused window"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="launch_application",
            description="Alias of open_application for installed Ubuntu desktop entries.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"app_name": {"type": "STRING"}}, "required": ["app_name"]},
        ),
        types.FunctionDeclaration(
            name="open_new_window",
            description="Explicitly open an additional window for a multi-window application (only when user requested a new window).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"app": {"type": "STRING"}, "workspace": {"type": "INTEGER"}},
                "required": ["app"],
            },
        ),
        types.FunctionDeclaration(
            name="switch_to_tab",
            description="Activate an existing Chrome tab via browser bridge without opening a duplicate URL.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "candidate": {"type": "STRING"},
                    "site": {"type": "STRING"},
                    "title_hint": {"type": "STRING"},
                },
            },
        ),
        types.FunctionDeclaration(
            name="guide",
            description="Show non-clicking GNOME Shell visual guidance overlays (point, circle, arrow, rectangle, draw, note, clear_one, clear_all).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING"},
                    "shapeId": {"type": "STRING"},
                    "geometry": {"type": "OBJECT"},
                    "text": {"type": "STRING"},
                    "expiry_ms": {"type": "INTEGER"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="task_control",
            description="Manage persistent tasks locally (pause, resume, status, cancel). Resume always verifies locally.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"action": {"type": "STRING"}, "task_ref": {"type": "STRING"}},
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="manage_task",
            description="Create, pause, check status, request local resume verification, or complete persistent tasks.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "action": {"type": "STRING", "description": "create, advance_step, pause, resume, status, complete, forget, await_clarification"},
                    "instruction": {"type": "STRING"},
                    "objective": {"type": "STRING"},
                    "plan": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "completed_step": {"type": "STRING"},
                    "verification": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
                "required": ["action"],
            },
        ),
        types.FunctionDeclaration(
            name="move_mouse",
            description="Smoothly move the visible desktop cursor to normalized screen coordinates (0..1000).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"x": {"type": "NUMBER"}, "y": {"type": "NUMBER"}},
                "required": ["x", "y"],
            },
        ),
        types.FunctionDeclaration(
            name="click_at",
            description="Move smoothly and click at normalized coordinates (0..1000).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "x": {"type": "NUMBER"},
                    "y": {"type": "NUMBER"},
                    "button": {"type": "STRING"},
                    "clicks": {"type": "INTEGER"},
                },
                "required": ["x", "y"],
            },
        ),
        types.FunctionDeclaration(
            name="drag_mouse",
            description="Drag smoothly from (start_x, start_y) to (end_x, end_y) in normalized 0..1000 coordinates.",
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
            description="Scroll at normalized coordinates (0..1000).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"x": {"type": "NUMBER"}, "y": {"type": "NUMBER"}, "dx": {"type": "NUMBER"}, "dy": {"type": "NUMBER"}},
                "required": ["x", "y", "dy"],
            },
        ),
        types.FunctionDeclaration(
            name="type_text",
            description="Type preflighted text into the focused window (aborts cleanly if keymap cannot represent characters).",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"text": {"type": "STRING"}, "press_enter": {"type": "BOOLEAN"}},
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="press_key",
            description="Press a single keyboard key such as enter, tab, esc, backspace, delete, up, down, left, right, f5.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"key": {"type": "STRING"}}, "required": ["key"]},
        ),
        types.FunctionDeclaration(
            name="press_shortcut",
            description="Press a keyboard shortcut chord, e.g. ['ctrl', 'c'] or ['ctrl', 'l'].",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"keys": {"type": "ARRAY", "items": {"type": "STRING"}}},
                "required": ["keys"],
            },
        ),
        types.FunctionDeclaration(
            name="open_url",
            description="Open an http:// or https:// URL when no existing tab match is requested.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"url": {"type": "STRING"}}, "required": ["url"]},
        ),
        types.FunctionDeclaration(
            name="open_browser_tab",
            description="Open a new tab, optionally with a full web URL. Prefer this over mouse input. Do not retry unverified creation.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"url": {"type": "STRING"}}},
        ),
        types.FunctionDeclaration(
            name="search_web",
            description="Open a search URL once without keyboard input. Use engine youtube for YouTube searches.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {"type": "STRING"},
                    "engine": {"type": "STRING", "description": "google, bing, duckduckgo, or youtube"},
                },
                "required": ["query"],
            },
        ),
        types.FunctionDeclaration(
            name="read_clipboard",
            description="Read text currently available in the system clipboard for the user's explicit request.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="copy_selected_text",
            description="Copy the currently selected text with Ctrl+C and return the system clipboard text.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="write_clipboard",
            description="Write text to the system clipboard, optionally pasting it immediately.",
            behavior=behavior,
            parameters={
                "type": "OBJECT",
                "properties": {"text": {"type": "STRING"}, "paste": {"type": "BOOLEAN"}},
                "required": ["text"],
            },
        ),
        types.FunctionDeclaration(
            name="paste_from_clipboard",
            description="Paste text that was just copied for this task (or when the user asks to paste) into the focused field. Not a way to enter new text: use type_text for that.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {}},
        ),
        types.FunctionDeclaration(
            name="wait_seconds",
            description="Pause briefly (0.1 to 10 seconds) for UI animations or page loads.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {"seconds": {"type": "NUMBER"}}, "required": ["seconds"]},
        ),
        types.FunctionDeclaration(
            name="get_screen_info",
            description="Refresh screen capture and return display coordinate dimensions.",
            behavior=behavior,
            parameters={"type": "OBJECT", "properties": {}},
        ),
    ]
    return [types.Tool(function_declarations=decls)]
