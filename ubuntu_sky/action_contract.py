"""Phase 3 closed-loop execution contract, ordered strategy dispatch, and per-turn loop guard."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

from ubuntu_sky.desktop_state import DesktopSnapshot
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import ActionScope, CancelToken, payload_digest

CONTRACT_RESULT_STATUSES = frozenset(
    {
        "verified",
        "dispatched",
        "outcome_unknown",
        "failed",
        "denied",
        "interrupted",
        "paused",
        "needs_replan",
        "ambiguous",
        "unavailable",
    }
)


@dataclass(frozen=True)
class ActionObservation:
    snapshot: Optional[DesktopSnapshot]
    snapshot_age_sec: Optional[float]
    frame_ts: Optional[float]
    observed_at: float
    focus_id: Optional[str]
    locked: Optional[bool]


@dataclass
class DesktopAction:
    """Declarative action contract executed through ExecutionContractRunner."""

    name: str
    target: str
    evidence_kind: str
    idempotent: bool
    perform: Callable[[ActionObservation], Dict[str, Any]]
    requires_input: bool = False
    require_visual_frame: bool = False
    settle_sec: float = 0.0
    max_snapshot_age_sec: float = 0.5
    precondition: Optional[Callable[[ActionObservation], Optional[Dict[str, Any]]]] = None
    postcondition: Optional[Callable[[ActionObservation, Dict[str, Any], ActionObservation], Dict[str, Any]]] = None


class TurnLoopGuard:
    """Caps per-turn mutating tool calls and identical repeated proposals (P28)."""

    def __init__(self, max_calls_per_turn: int = 40, max_identical_proposals: int = 3) -> None:
        self.max_calls_per_turn = max(1, int(max_calls_per_turn))
        self.max_identical_proposals = max(1, int(max_identical_proposals))
        self._lock = threading.Lock()
        self._turn_calls: Dict[str, int] = {}
        self._identical: Dict[Tuple[str, str], int] = {}

    def reset_turn(self, turn_id: Optional[str] = None) -> None:
        with self._lock:
            if turn_id is None:
                self._turn_calls.clear()
                self._identical.clear()
            else:
                self._turn_calls.pop(turn_id, None)
                for k in [key for key in self._identical if key[0] == turn_id]:
                    self._identical.pop(k, None)

    def record_and_check(self, turn_id: str, name: str, args: Dict[str, Any]) -> Optional[str]:
        sig = f"{name}:{payload_digest(args)}"
        with self._lock:
            if len(self._turn_calls) > 64:
                self._turn_calls.clear()
                self._identical.clear()
            cnt = self._turn_calls.get(turn_id, 0) + 1
            self._turn_calls[turn_id] = cnt
            if cnt > self.max_calls_per_turn:
                return f"Paused after reaching the per-turn step limit ({self.max_calls_per_turn}) — say resume to continue."
            same = self._identical.get((turn_id, sig), 0) + 1
            self._identical[(turn_id, sig)] = same
            if same > self.max_identical_proposals:
                return f"Paused after {same} identical {name!r} calls — say resume to continue."
        return None


class ExecutionContractRunner:
    """Runs DesktopAction through check -> observe -> precondition -> perform -> settle -> observe -> postcondition."""

    def __init__(
        self,
        *,
        runtime_state: RuntimeState,
        bridge: Any,
        router: Any,
        screen_cap_provider: Callable[[], Any],
        cancel_event: threading.Event,
    ) -> None:
        self.runtime_state = runtime_state
        self.bridge = bridge
        self.router = router
        self._screen_cap_provider = screen_cap_provider
        self.cancel_event = cancel_event
        self._last_input_ts: float = 0.0

    def note_input_dispatched(self) -> None:
        self._last_input_ts = time.monotonic()

    def observe(
        self,
        *,
        token: CancelToken,
        require_visual_frame: bool = False,
        max_snapshot_age_sec: float = 0.5,
    ) -> ActionObservation:
        now = time.monotonic()
        snap: Optional[DesktopSnapshot] = None
        if self.bridge.desktop_connected:
            snap = self.bridge.refresh_snapshot(cancel_token=token)
        elif self.router is not None and self.router.native_desktop is not None:
            try:
                snap = self.router.native_desktop.snapshot()
                if snap is not None:
                    self.bridge.state.update(snap)
            except Exception:
                snap = None

        age: Optional[float] = None
        if snap is not None:
            recv = getattr(snap, "received_at_mono", None)
            if isinstance(recv, (int, float)):
                age = max(0.0, now - float(recv))
                if age > max_snapshot_age_sec and self.bridge.desktop_connected:
                    snap = self.bridge.refresh_snapshot(cancel_token=token)
                    recv2 = getattr(snap, "received_at_mono", None) if snap is not None else None
                    age = max(0.0, time.monotonic() - float(recv2)) if isinstance(recv2, (int, float)) else None

        frame_ts: Optional[float] = None
        cap = self._screen_cap_provider()
        if require_visual_frame and cap is not None:
            frame = cap.get_latest_frame()
            frame_ts = getattr(frame, "timestamp", None) if frame is not None else None

        return ActionObservation(
            snapshot=snap,
            snapshot_age_sec=age,
            frame_ts=frame_ts,
            observed_at=now,
            focus_id=snap.focus if snap is not None else None,
            locked=snap.locked if snap is not None else None,
        )

    def _gate(self, action: DesktopAction, token: CancelToken) -> Optional[Dict[str, Any]]:
        s = self.runtime_state.snapshot()
        if action.requires_input:
            ok, reason = self.runtime_state.can("desktop_input")
            if not ok:
                if not s.desktop_control_consent or s.session_locked or s.user_takeover:
                    return {"status": "denied", "message": reason}
                if s.mode != ControlMode.RUNNING:
                    return {"status": "interrupted", "message": reason}
                return {"status": "error", "message": reason}
        else:
            if not s.desktop_control_consent:
                return {"status": "denied", "message": "Desktop control is disabled by user consent settings."}
            if s.session_locked:
                return {"status": "denied", "message": "Desktop session is locked."}
            if token.is_cancelled() or self.cancel_event.is_set() or s.mode != ControlMode.RUNNING:
                return {"status": "interrupted", "message": s.stop_reason or token.reason or "Stopped by user."}
        if token.is_cancelled() or self.cancel_event.is_set():
            return {"status": "interrupted", "message": token.reason or "Cancelled."}
        return None

    def run(self, action: DesktopAction, *, token: CancelToken, scope: Optional[ActionScope] = None) -> Dict[str, Any]:
        gate_err = self._gate(action, token)
        if gate_err is not None:
            return gate_err

        obs_before = self.observe(
            token=token,
            require_visual_frame=action.require_visual_frame,
            max_snapshot_age_sec=action.max_snapshot_age_sec,
        )
        if obs_before.locked is True:
            return {"status": "denied", "message": "Desktop is locked."}

        if action.precondition is not None:
            pre_res = action.precondition(obs_before)
            if pre_res is not None:
                return self._with_evidence(action, pre_res, obs_before, None)

        try:
            raw = action.perform(obs_before)
        except PermissionError as exc:
            return self._with_evidence(action, {"status": "denied", "message": str(exc)}, obs_before, None)
        except InterruptedError as exc:
            out = {"status": "interrupted", "message": str(exc)}
            if not action.idempotent:
                out["noRetry"] = True
            return self._with_evidence(action, out, obs_before, None)
        except Exception as exc:
            return self._with_evidence(action, {"status": "failed", "message": str(exc)}, obs_before, None)

        if action.settle_sec > 0.0 and not (token.is_cancelled() or self.cancel_event.is_set()):
            time.sleep(action.settle_sec)

        obs_after: Optional[ActionObservation] = None
        if action.postcondition is not None:
            obs_after = self.observe(
                token=token,
                require_visual_frame=action.require_visual_frame,
                max_snapshot_age_sec=action.max_snapshot_age_sec,
            )
            final = action.postcondition(obs_before, dict(raw), obs_after)
        else:
            final = dict(raw)

        if not action.idempotent and final.get("status") in ("outcome_unknown", "interrupted"):
            final["noRetry"] = True
        return self._with_evidence(action, final, obs_before, obs_after)

    @staticmethod
    def _with_evidence(
        action: DesktopAction,
        res: Dict[str, Any],
        before: ActionObservation,
        after: Optional[ActionObservation],
    ) -> Dict[str, Any]:
        out = dict(res)
        st = out.get("status", "failed")
        if st not in CONTRACT_RESULT_STATUSES:
            out["status"] = "failed"
        ev = dict(out.get("evidence") or {})
        ev.setdefault("action", action.name)
        ev.setdefault("target", action.target)
        ev.setdefault("kind", action.evidence_kind)
        ev.setdefault("idempotent", action.idempotent)
        if before.focus_id is not None:
            ev.setdefault("beforeFocus", before.focus_id)
        if after is not None and after.focus_id is not None:
            ev.setdefault("afterFocus", after.focus_id)
        if before.snapshot_age_sec is not None:
            ev.setdefault("beforeSnapshotAgeMs", round(before.snapshot_age_sec * 1000.0, 1))
        out["evidence"] = ev
        return out
