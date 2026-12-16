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
    ) -> TaskRecord:
        now = time.time()
        steps = [str(s).strip() for s in (plan or []) if str(s).strip()]
        task = TaskRecord(
            task_id=f"tsk_{uuid.uuid4().hex[:10]}",
            original_instruction=original_instruction.strip(),
            objective=objective.strip() or original_instruction.strip(),
            plan=steps,
            current_step_index=0,
            completed_steps=[],
            pending_steps=list(steps),
            app_context=dict(app_context or {}),
            required_permissions=list(required_permissions or []),
            status=status if status in VALID_TASK_STATES else "planning",
            needs_reverify=False,
            created_at=now,
            updated_at=now,
        )
        return self._save_task(task)

    def get_task(self, task_id: str) -> Optional[TaskRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def get_active_task(self) -> Optional[TaskRecord]:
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
        return [self._row_to_task(r) for r in rows]

    def set_status(
        self,
        task_id: str,
        status: str,
        *,
        needs_reverify: Optional[bool] = None,
        verification: Optional[str] = None,
    ) -> Optional[TaskRecord]:
        task = self.get_task(task_id)
        if not task:
            return None
        task.status = status
        if needs_reverify is not None:
            task.needs_reverify = needs_reverify
        if verification is not None:
            task.verification_results = verification
        return self._save_task(task)

    def record_action_checkpoint(
        self,
        action_summary: str,
        *,
        verification: str = "",
        app_context: Optional[Dict[str, Any]] = None,
        advance_step: bool = False,
    ) -> Optional[TaskRecord]:
        task = self.get_active_task()
        if not task:
            return None
        task.last_successful_action = action_summary
        if verification:
            task.verification_results = verification
        if app_context:
            task.app_context.update(app_context)
        if advance_step and task.pending_steps:
            done_step = task.pending_steps.pop(0)
            task.completed_steps.append(done_step)
            task.current_step_index = min(len(task.plan), task.current_step_index + 1)
            if not task.pending_steps and task.plan:
                task.status = "completed"
        elif task.status in ("pending", "planning"):
            task.status = "executing"
        return self._save_task(task)

    def pause_active_task(self, reason: str = "interrupted_by_user") -> Optional[TaskRecord]:
        """Pauses active task cleanly without deleting or erasing progress."""
        task = self.get_active_task()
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
        task.needs_reverify = True
        return self._save_task(task)

    def resume_active_task(self, *, screen_verified: bool = False, fresh_confirmation: bool = False) -> Dict[str, Any]:
        task = self.get_active_task()
        if not task:
            return {"status": "none", "message": "There is no active or paused task to resume."}

        if task.status == "awaiting_confirmation" and not fresh_confirmation:
            return {
                "status": "awaiting_confirmation",
                "task_id": task.task_id,
                "message": "Task is awaiting fresh user confirmation before continuing consequential action.",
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
                "message": "Verify current screen and application state first; do not replay old coordinates or completed steps.",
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

    def forget_active_task(self) -> Optional[TaskRecord]:
        task = self.get_active_task()
        if not task:
            return None
        task.status = "cancelled"
        task.needs_reverify = False
        return self._save_task(task)

    def complete_active_task(self, verification: str = "") -> Optional[TaskRecord]:
        task = self.get_active_task()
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
