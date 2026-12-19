"""Persistent multi-step task manager independent of Gemini WebSocket sessions."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ubuntu_sky.memory_db import MemoryStore

VALID_TASK_STATES = {
    "pending",
    "planning",
    "executing",
    "paused",
    "awaiting_clarification",
    "awaiting_confirmation",
    "completed",
    "failed",
    "cancelled",
}

ACTIVE_TASK_STATES = {
    "pending",
    "planning",
    "executing",
    "paused",
    "awaiting_clarification",
    "awaiting_confirmation",
}

VALID_OUTCOME_STATES = {
    "attempted",
    "dispatched",
    "verified",
    "failed",
    "interrupted",
    "outcome_unknown",
    "denied",
    "unavailable",
    "stale",
    "blocked",
    "timeout",
    "ambiguous",
    "already_active",
    "not_found",
    "no_window",
    "unsupported",
}


@dataclass
class TaskRecord:
    task_id: str
    original_instruction: str
    objective: str
    plan: List[str] = field(default_factory=list)
    current_step_index: int = 0
    completed_steps: List[str] = field(default_factory=list)
    pending_steps: List[str] = field(default_factory=list)
    app_context: Dict[str, Any] = field(default_factory=dict)
    last_successful_action: str = ""
    verification_results: str = ""
    required_permissions: List[str] = field(default_factory=list)
    status: str = "pending"
    needs_reverify: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    @property
    def current_step(self) -> str:
        if 0 <= self.current_step_index < len(self.plan):
            return self.plan[self.current_step_index]
        if self.pending_steps:
            return self.pending_steps[0]
        return ""


class PersistentTaskManager:
    """Manages persistent multi-step tasks across interruptions, reconnects, and app restarts."""

    def __init__(self, store: MemoryStore) -> None:
        self._store = store
        self._conn = store.connection
        self._lock = store.lock
        self._ephemeral_tasks: Dict[str, TaskRecord] = {}
        self._ephemeral_outcomes: Dict[str, Dict[str, Any]] = {}
        # Set by the app from the Temporary/Private toggle. While on, nothing new is written to SQLite.
        self.is_temporary = lambda: False

    @property
    def temporary_mode(self) -> bool:
        try:
            return bool(self.is_temporary())
        except Exception:
            return False

    def _row_to_task(self, row) -> TaskRecord:
        return TaskRecord(
            task_id=row["task_id"],
            original_instruction=row["original_instruction"],
            objective=row["objective"],
            plan=json.loads(row["plan_json"] or "[]"),
            current_step_index=int(row["current_step_index"]),
            completed_steps=json.loads(row["completed_steps_json"] or "[]"),
            pending_steps=json.loads(row["pending_steps_json"] or "[]"),
            app_context=json.loads(row["app_context_json"] or "{}"),
            last_successful_action=row["last_successful_action"] or "",
            verification_results=row["verification_results"] or "",
            required_permissions=json.loads(row["required_permissions_json"] or "[]"),
            status=row["status"],
            needs_reverify=bool(row["needs_reverify"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def _save_task(self, task: TaskRecord) -> TaskRecord:
        if task.status not in VALID_TASK_STATES:
            raise ValueError(f"Invalid task status: {task.status!r}")
        task.updated_at = time.time()
        if task.app_context.get("temporary"):
            self._ephemeral_tasks[task.task_id] = task
            return task
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tasks(
                    task_id, original_instruction, objective, plan_json,
                    current_step_index, completed_steps_json, pending_steps_json,
                    app_context_json, last_successful_action, verification_results,
                    required_permissions_json, status, needs_reverify, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    original_instruction=excluded.original_instruction,
                    objective=excluded.objective,
                    plan_json=excluded.plan_json,
                    current_step_index=excluded.current_step_index,
                    completed_steps_json=excluded.completed_steps_json,
                    pending_steps_json=excluded.pending_steps_json,
                    app_context_json=excluded.app_context_json,
                    last_successful_action=excluded.last_successful_action,
                    verification_results=excluded.verification_results,
                    required_permissions_json=excluded.required_permissions_json,
                    status=excluded.status,
                    needs_reverify=excluded.needs_reverify,
                    updated_at=excluded.updated_at
                """,
                (
                    task.task_id,
                    task.original_instruction,
                    task.objective,
                    json.dumps(task.plan),
                    task.current_step_index,
                    json.dumps(task.completed_steps),
                    json.dumps(task.pending_steps),
                    json.dumps(task.app_context),
                    task.last_successful_action,
                    task.verification_results,
                    json.dumps(task.required_permissions),
                    task.status,
                    1 if task.needs_reverify else 0,
                    task.created_at,
                    task.updated_at,
                ),
            )
            self._conn.commit()
        return task

    def create_task(
        self,
        original_instruction: str,
        objective: str,
        plan: Optional[List[str]] = None,
        *,
        app_context: Optional[Dict[str, Any]] = None,
        required_permissions: Optional[List[str]] = None,
        status: str = "planning",
        temporary: bool = False,
    ) -> TaskRecord:
        now = time.time()
        steps = [str(s).strip() for s in (plan or []) if str(s).strip()]
        ctx = dict(app_context or {})
        if temporary or self.temporary_mode:
            ctx["temporary"] = True
        task = TaskRecord(
            task_id=f"tsk_{uuid.uuid4().hex[:10]}",
            original_instruction=original_instruction.strip(),
            objective=objective.strip() or original_instruction.strip(),
            plan=steps,
            current_step_index=0,
            completed_steps=[],
            pending_steps=list(steps),
            app_context=ctx,
            required_permissions=list(required_permissions or []),
            status=status if status in VALID_TASK_STATES else "planning",
            needs_reverify=False,
            created_at=now,
            updated_at=now,
        )
        return self._save_task(task)

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        if task_id in self._ephemeral_tasks:
            return self._ephemeral_tasks[task_id]
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def get_active_task(self) -> Optional[TaskRecord]:
        ephem = [t for t in self._ephemeral_tasks.values() if t.status in ACTIVE_TASK_STATES]
        if ephem:
            ephem.sort(key=lambda t: t.updated_at, reverse=True)
            return ephem[0]
        placeholders = ",".join("?" for _ in ACTIVE_TASK_STATES)
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY updated_at DESC LIMIT 1",
                tuple(ACTIVE_TASK_STATES),
            ).fetchone()
        return self._row_to_task(row) if row else None

    def list_tasks(self, limit: int = 20) -> List[TaskRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = [self._row_to_task(r) for r in rows]
        out.extend(self._ephemeral_tasks.values())
        out.sort(key=lambda t: t.updated_at, reverse=True)
        return out[:limit]

    def set_status(
        self,
        task_id: str,
        status: str,
        *,
        needs_reverify: Optional[bool] = None,
        verification: Optional[str] = None,
        pause_reason: Optional[str] = None,
    ) -> Optional[TaskRecord]:
        task = self.get_task(task_id)
        if not task:
            return None
        task.status = status
        if needs_reverify is not None:
            task.needs_reverify = needs_reverify
        if verification is not None:
            task.verification_results = verification
        if pause_reason is not None:
            task.app_context["pause_reason"] = pause_reason
        return self._save_task(task)

    def record_action_lifecycle(
        self,
        *,
        request_id: str,
        task_id: Optional[str],
        step_index: Optional[int],
        action_name: str,
        target_ref: str = "",
        status: str = "attempted",
        summary: str = "",
        result: Optional[Dict[str, Any]] = None,
        advance_step: bool = False,
    ) -> Optional[TaskRecord]:
        """Records split lifecycle state cleanly; ONLY status='verified' updates last_successful_action or step."""
        norm_status = status if status in VALID_OUTCOME_STATES else "outcome_unknown"
        now = time.time()
        res_json = json.dumps(result or {}, ensure_ascii=False, default=str)[:4000]

        task = self.get_task(task_id) if task_id else None
        if (task is not None and task.app_context.get("temporary")) or (task is None and self.temporary_mode):
            self._ephemeral_outcomes[request_id] = {
                "request_id": request_id,
                "task_id": task.task_id if task is not None else None,
                "step_index": step_index,
                "action_name": action_name,
                "target_ref": target_ref,
                "status": norm_status,
                "summary": summary,
                "result": dict(result or {}),
                "updated_at": now,
            }
            while len(self._ephemeral_outcomes) > 512:
                self._ephemeral_outcomes.pop(next(iter(self._ephemeral_outcomes)))
            if task is not None and norm_status == "verified":
                task.last_successful_action = summary or task.last_successful_action
                if advance_step and task.pending_steps:
                    if step_index is None or step_index == task.current_step_index:
                        done_step = task.pending_steps.pop(0)
                        task.completed_steps.append(done_step)
                        task.current_step_index = min(len(task.plan), task.current_step_index + 1)
                        if not task.pending_steps and task.plan:
                            task.status = "completed"
                elif task.status in ("pending", "planning"):
                    task.status = "executing"
                task.updated_at = now
            return task

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO action_outcomes(
                        request_id, task_id, step_index, action_name, target_ref, status, summary, result_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(request_id) DO UPDATE SET
                        status=excluded.status,
                        summary=excluded.summary,
                        result_json=excluded.result_json,
                        target_ref=excluded.target_ref,
                        updated_at=excluded.updated_at
                    """,
                    (
                        request_id,
                        task_id,
                        step_index,
                        action_name,
                        target_ref[:240],
                        norm_status,
                        summary[:300],
                        res_json,
                        now,
                        now,
                    ),
                )
                if task is not None and norm_status == "verified":
                    # Re-read exact task inside transaction for atomic step+checkpoint commit
                    row = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task.task_id,)).fetchone()
                    if row is not None:
                        task = self._row_to_task(row)
                        task.last_successful_action = summary or task.last_successful_action
                        if result and result.get("message"):
                            task.verification_results = str(result.get("message"))[:400]
                        if advance_step and task.pending_steps:
                            if step_index is None or step_index == task.current_step_index:
                                done_step = task.pending_steps.pop(0)
                                task.completed_steps.append(done_step)
                                task.current_step_index = min(len(task.plan), task.current_step_index + 1)
                                if not task.pending_steps and task.plan:
                                    task.status = "completed"
                        elif task.status in ("pending", "planning"):
                            task.status = "executing"
                        task.updated_at = now
                        self._conn.execute(
                            """
                            UPDATE tasks SET
                                current_step_index=?,
                                completed_steps_json=?,
                                pending_steps_json=?,
                                last_successful_action=?,
                                verification_results=?,
                                status=?,
                                updated_at=?
                            WHERE task_id=?
                            """,
                            (
                                task.current_step_index,
                                json.dumps(task.completed_steps),
                                json.dumps(task.pending_steps),
                                task.last_successful_action,
                                task.verification_results,
                                task.status,
                                task.updated_at,
                                task.task_id,
                            ),
                        )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return task

    def get_action_outcome(self, request_id: str) -> Optional[Dict[str, Any]]:
        if request_id in self._ephemeral_outcomes:
            return dict(self._ephemeral_outcomes[request_id])
        with self._lock:
            row = self._conn.execute("SELECT * FROM action_outcomes WHERE request_id=?", (request_id,)).fetchone()
        if not row:
            return None
        return {
            "request_id": row["request_id"],
            "task_id": row["task_id"],
            "step_index": row["step_index"],
            "action_name": row["action_name"],
            "target_ref": row["target_ref"],
            "status": row["status"],
            "summary": row["summary"],
            "result": json.loads(row["result_json"] or "{}"),
            "updated_at": row["updated_at"],
        }

    def get_latest_step_outcome(self, task_id: str, step_index: int) -> Optional[Dict[str, Any]]:
        ephem = [
            o for o in self._ephemeral_outcomes.values()
            if o.get("task_id") == task_id and o.get("step_index") == step_index
        ]
        if ephem:
            ephem.sort(key=lambda o: o["updated_at"], reverse=True)
            return dict(ephem[0])
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM action_outcomes WHERE task_id=? AND step_index=? ORDER BY updated_at DESC LIMIT 1",
                (task_id, step_index),
            ).fetchone()
        if not row:
            return None
        return {
            "request_id": row["request_id"],
            "task_id": row["task_id"],
            "step_index": row["step_index"],
            "action_name": row["action_name"],
            "target_ref": row["target_ref"],
            "status": row["status"],
            "summary": row["summary"],
            "result": json.loads(row["result_json"] or "{}"),
            "updated_at": row["updated_at"],
        }

    def record_action_checkpoint(
        self,
        action_summary: str,
        *,
        task_id: Optional[str] = None,
        step_index: Optional[int] = None,
        verification: str = "",
        app_context: Optional[Dict[str, Any]] = None,
        advance_step: bool = False,
        verified: bool = True,
        request_id: Optional[str] = None,
    ) -> Optional[TaskRecord]:
        """Records a task checkpoint strictly after verified execution unless verified=False."""
        task = self.get_task(task_id) if task_id else self.get_active_task()
        if not task:
            return None
        if not verified:
            if request_id:
                self.record_action_lifecycle(
                    request_id=request_id,
                    task_id=task.task_id,
                    step_index=step_index,
                    action_name="checkpoint",
                    status="outcome_unknown",
                    summary=action_summary,
                )
            return task

        if request_id:
            if app_context:
                task.app_context.update(app_context)
                self._save_task(task)
            res_dict = {"message": verification} if verification else {}
            return self.record_action_lifecycle(
                request_id=request_id,
                task_id=task.task_id,
                step_index=step_index,
                action_name="checkpoint",
                status="verified",
                summary=action_summary,
                result=res_dict,
                advance_step=advance_step,
            )

        task.last_successful_action = action_summary
        if verification:
            task.verification_results = verification
        if app_context:
            task.app_context.update(app_context)
        if advance_step and task.pending_steps:
            if step_index is None or step_index == task.current_step_index:
                done_step = task.pending_steps.pop(0)
                task.completed_steps.append(done_step)
                task.current_step_index = min(len(task.plan), task.current_step_index + 1)
                if not task.pending_steps and task.plan:
                    task.status = "completed"
        elif task.status in ("pending", "planning"):
            task.status = "executing"
        return self._save_task(task)

    def pause_active_task(self, reason: str = "interrupted_by_user", *, task_id: Optional[str] = None) -> Optional[TaskRecord]:
        """Pauses active task cleanly without deleting or erasing progress."""
        task = self.get_task(task_id) if task_id else self.get_active_task()
        if not task:
            return None
        if task.status in ("executing", "planning", "pending", "awaiting_clarification"):
            task.status = "paused"
        task.needs_reverify = True
        task.app_context["pause_reason"] = reason
        return self._save_task(task)

    def mark_startup_recovery(self) -> Optional[TaskRecord]:
        """On startup after restart, marks any previously executing task paused & requiring screen verification."""
        task = self.get_active_task()
        if not task:
            return None
        if task.status in ("executing", "planning"):
            task.status = "paused"
            task.app_context["pause_reason"] = "restart_recovery"
        task.needs_reverify = True
        return self._save_task(task)

    def resume_active_task(
        self,
        *,
        task_id: Optional[str] = None,
        screen_verified: bool = False,
        fresh_confirmation: bool = False,
    ) -> Dict[str, Any]:
        """Resumes a paused/awaiting task only when local verification (and local confirmation if required) holds."""
        task = self.get_task(task_id) if task_id else self.get_active_task()
        if not task:
            return {"status": "none", "message": "There is no active or paused task to resume."}

        if task.status == "awaiting_confirmation" and not fresh_confirmation:
            return {
                "status": "awaiting_confirmation",
                "task_id": task.task_id,
                "message": "Task is awaiting fresh local user confirmation before continuing consequential action.",
                "objective": task.objective,
                "pending_steps": task.pending_steps,
            }

        if task.needs_reverify and not screen_verified:
            return {
                "status": "needs_screen_verification",
                "task_id": task.task_id,
                "objective": task.objective,
                "completed_steps": task.completed_steps,
                "pending_steps": task.pending_steps,
                "last_successful_action": task.last_successful_action,
                "message": "Verify current screen/window state locally first; do not replay old coordinates or completed steps.",
            }

        task.status = "executing"
        task.needs_reverify = False
        self._save_task(task)
        return {
            "status": "resumed",
            "task_id": task.task_id,
            "objective": task.objective,
            "current_step": task.current_step,
            "completed_steps": task.completed_steps,
            "pending_steps": task.pending_steps,
            "last_successful_action": task.last_successful_action,
        }

    def forget_active_task(self, *, task_id: Optional[str] = None) -> Optional[TaskRecord]:
        task = self.get_task(task_id) if task_id else self.get_active_task()
        if not task:
            return None
        task.status = "cancelled"
        task.needs_reverify = False
        return self._save_task(task)

    def complete_active_task(self, verification: str = "", *, task_id: Optional[str] = None) -> Optional[TaskRecord]:
        task = self.get_task(task_id) if task_id else self.get_active_task()
        if not task:
            return None
        if task.pending_steps:
            task.completed_steps.extend(task.pending_steps)
            task.pending_steps = []
        task.current_step_index = len(task.plan)
        task.status = "completed"
        task.needs_reverify = False
        if verification:
            task.verification_results = verification
        return self._save_task(task)

    def format_task_status_for_user(self) -> str:
        task = self.get_active_task()
        if not task:
            return "No active task right now."
        done_txt = ", ".join(task.completed_steps) if task.completed_steps else "none yet"
        pend_txt = ", ".join(task.pending_steps) if task.pending_steps else "none"
        return (
            f"Task ({task.status}): {task.objective}. "
            f"Completed: {done_txt}. Remaining: {pend_txt}."
        )

    def format_task_checkpoint_for_prompt(self) -> str:
        task = self.get_active_task()
        if not task:
            return ""
        return (
            f"Active Task [{task.task_id}] status={task.status} needs_reverify={task.needs_reverify}\n"
            f"- Original instruction: {task.original_instruction}\n"
            f"- Objective: {task.objective}\n"
            f"- Completed steps: {task.completed_steps}\n"
            f"- Pending steps: {task.pending_steps}\n"
            f"- Last successful action: {task.last_successful_action or 'none'}\n"
            f"- Verification: {task.verification_results or 'pending'}\n"
            f"- App context: {json.dumps(task.app_context)}"
        )
