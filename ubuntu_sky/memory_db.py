"""Permanent local conversational memory backed by SQLite + FTS5 with 15-day rolling retention."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from ubuntu_sky.config import get_config_dir, get_log_path, get_memory_db_path

DEFAULT_RETENTION_DAYS = 15

FACT_PATTERNS = [
    re.compile(r"\bmy name is\s+([A-Za-z][A-Za-z\s'-]{1,35})", re.IGNORECASE),
    re.compile(r"\bcall me\s+([A-Za-z][A-Za-z\s'-]{1,30})", re.IGNORECASE),
    re.compile(r"\bremember that\s+(.{6,160})", re.IGNORECASE),
    re.compile(r"\bi prefer\s+(.{4,120})", re.IGNORECASE),
    re.compile(r"\balways use\s+(.{4,100})", re.IGNORECASE),
]


@dataclass
class MemorySession:
    id: int
    title: str
    started_at: float
    updated_at: float
    summary: str


@dataclass
class MemoryMessage:
    id: int
    session_id: int
    role: str
    content: str
    created_at: float


@dataclass
class MemoryFact:
    id: int
    key: str
    content: str
    category: str
    updated_at: float
    is_explicit: bool = False
    source_session_id: Optional[int] = None


@dataclass
class StorageStats:
    retention_days: int
    session_count: int
    message_count: int
    fact_count: int
    db_bytes: int
    wal_bytes: int
    total_spidey_bytes: int
    oldest_session_ts: Optional[float]
    last_cleanup_ts: float
    next_cleanup_ts: float


def _sanitize_fts_query(raw: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]{2,}", raw)
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:8])


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


class MemoryStore:
    """Thread-safe SQLite + FTS5 memory store with rolling 15-day retention and storage telemetry."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else get_memory_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    summary TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT NOT NULL UNIQUE,
                    content TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    updated_at REAL NOT NULL,
                    is_explicit INTEGER NOT NULL DEFAULT 0,
                    source_session_id INTEGER
                );
                CREATE TABLE IF NOT EXISTS task_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER,
                    action_name TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    original_instruction TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    plan_json TEXT NOT NULL DEFAULT '[]',
                    current_step_index INTEGER NOT NULL DEFAULT 0,
                    completed_steps_json TEXT NOT NULL DEFAULT '[]',
                    pending_steps_json TEXT NOT NULL DEFAULT '[]',
                    app_context_json TEXT NOT NULL DEFAULT '{}',
                    last_successful_action TEXT NOT NULL DEFAULT '',
                    verification_results TEXT NOT NULL DEFAULT '',
                    required_permissions_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'pending',
                    needs_reverify INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS action_outcomes (
                    request_id TEXT PRIMARY KEY,
                    task_id TEXT,
                    step_index INTEGER,
                    action_name TEXT NOT NULL,
                    target_ref TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_action_outcomes_task_step
                    ON action_outcomes(task_id, step_index, updated_at);
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content, role, session_id UNINDEXED
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
                    key, content, category
                );
                """
            )
            # Safe migration for existing Phase 1 databases
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(facts)").fetchall()}
            if "is_explicit" not in cols:
                self._conn.execute("ALTER TABLE facts ADD COLUMN is_explicit INTEGER NOT NULL DEFAULT 0")
                self._conn.execute(
                    "UPDATE facts SET is_explicit=1 WHERE category IN ('manual', 'explicit', 'preference', 'profile')"
                )
            if "source_session_id" not in cols:
                self._conn.execute("ALTER TABLE facts ADD COLUMN source_session_id INTEGER")
            self._conn.commit()

    def create_session(self, title: str = "New Conversation", created_at: Optional[float] = None) -> int:
        now = time.time() if created_at is None else float(created_at)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO sessions(title, started_at, updated_at, summary) VALUES (?, ?, ?, '')",
                (title[:120], now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_session_summary(self, session_id: Optional[int], summary: str) -> None:
        if session_id is None:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE sessions SET summary=? WHERE id=?",
                (summary.strip()[:1200], session_id),
            )
            self._conn.commit()

    def get_session(self, session_id: int) -> Optional[MemorySession]:
        with self._lock:
            r = self._conn.execute(
                "SELECT id, title, started_at, updated_at, summary FROM sessions WHERE id=?",
                (session_id,),
            ).fetchone()
        if not r:
            return None
        return MemorySession(r["id"], r["title"], r["started_at"], r["updated_at"], r["summary"])

    def append_message(
        self,
        session_id: Optional[int],
        role: str,
        content: str,
        *,
        temporary: bool = False,
        created_at: Optional[float] = None,
    ) -> Optional[int]:
        clean = content.strip()
        if temporary or not clean or session_id is None:
            return None
        now = time.time() if created_at is None else float(created_at)
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages(session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, clean, now),
            )
            msg_id = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO messages_fts(rowid, content, role, session_id) VALUES (?, ?, ?, ?)",
                (msg_id, clean, role, session_id),
            )
            row = self._conn.execute("SELECT title, updated_at FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row:
                new_updated = max(float(row["updated_at"]), now) if created_at is not None else now
                if row["title"] == "New Conversation" and role == "user":
                    new_title = clean[:52] + ("..." if len(clean) > 52 else "")
                    self._conn.execute(
                        "UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                        (new_title, new_updated, session_id),
                    )
                else:
                    self._conn.execute(
                        "UPDATE sessions SET updated_at=? WHERE id=?",
                        (new_updated, session_id),
                    )
            self._conn.commit()

        if role == "user":
            self._extract_facts_from_text(clean, source_session_id=session_id, updated_at=now)
        return msg_id

    def _extract_facts_from_text(
        self,
        text: str,
        *,
        source_session_id: Optional[int] = None,
        updated_at: Optional[float] = None,
    ) -> None:
        for idx, pat in enumerate(FACT_PATTERNS):
            m = pat.search(text)
            if m:
                val = m.group(1).strip(" .!?,")
                if len(val) < 2:
                    continue
                if idx in (0, 1):
                    # Explicit user identity / preference
                    self.upsert_fact(
                        "user_name",
                        f"User's name is {val}",
                        category="profile",
                        is_explicit=True,
                        source_session_id=source_session_id,
                        updated_at=updated_at,
                    )
                elif idx == 2:
                    # Derived conversational memory tied to source session for 15-day expiration
                    self.upsert_fact(
                        f"note_{abs(hash(val)) % 100000}",
                        val,
                        category="remembered",
                        is_explicit=False,
                        source_session_id=source_session_id,
                        updated_at=updated_at,
                    )
                elif idx in (3, 4):
                    self.upsert_fact(
                        f"pref_{abs(hash(val)) % 100000}",
                        f"Preference: {val}",
                        category="preference",
                        is_explicit=True,
                        source_session_id=source_session_id,
                        updated_at=updated_at,
                    )

    def log_task(
        self,
        session_id: Optional[int],
        action_name: str,
        summary: str,
        status: str,
        *,
        temporary: bool = False,
        created_at: Optional[float] = None,
    ) -> None:
        if temporary:
            return
        now = time.time() if created_at is None else float(created_at)
        with self._lock:
            self._conn.execute(
                "INSERT INTO task_history(session_id, action_name, summary, status, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, action_name, summary, status, now),
            )
            self._conn.commit()

    def upsert_fact(
        self,
        key: str,
        content: str,
        category: str = "general",
        *,
        is_explicit: Optional[bool] = None,
        source_session_id: Optional[int] = None,
        updated_at: Optional[float] = None,
    ) -> int:
        now = time.time() if updated_at is None else float(updated_at)
        clean_key = key.strip()[:80]
        clean_content = content.strip()[:400]
        if is_explicit is None:
            explicit_flag = 1 if category in ("manual", "explicit", "preference", "profile") else 0
        else:
            explicit_flag = 1 if is_explicit else 0

        with self._lock:
            existing = self._conn.execute("SELECT id, is_explicit FROM facts WHERE key=?", (clean_key,)).fetchone()
            if existing:
                fid = int(existing["id"])
                keep_explicit = 1 if (existing["is_explicit"] or explicit_flag) else 0
                self._conn.execute(
                    "UPDATE facts SET content=?, category=?, updated_at=?, is_explicit=?, source_session_id=? WHERE id=?",
                    (clean_content, category, now, keep_explicit, source_session_id, fid),
                )
                self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (fid,))
            else:
                cur = self._conn.execute(
                    "INSERT INTO facts(key, content, category, updated_at, is_explicit, source_session_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (clean_key, clean_content, category, now, explicit_flag, source_session_id),
                )
                fid = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO facts_fts(rowid, key, content, category) VALUES (?, ?, ?, ?)",
                (fid, clean_key, clean_content, category),
            )
            self._conn.commit()
            return fid

    def list_facts(self, limit: int = 100, *, explicit_only: bool = False) -> List[MemoryFact]:
        sql = "SELECT id, key, content, category, updated_at, is_explicit, source_session_id FROM facts"
        if explicit_only:
            sql += " WHERE is_explicit=1"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, (limit,)).fetchall()
        return [
            MemoryFact(
                r["id"],
                r["key"],
                r["content"],
                r["category"],
                r["updated_at"],
                bool(r["is_explicit"]),
                r["source_session_id"],
            )
            for r in rows
        ]

    def update_fact(self, fact_id: int, content: str) -> None:
        now = time.time()
        clean = content.strip()[:400]
        with self._lock:
            row = self._conn.execute("SELECT key, category FROM facts WHERE id=?", (fact_id,)).fetchone()
            if not row:
                return
            self._conn.execute("UPDATE facts SET content=?, updated_at=?, is_explicit=1 WHERE id=?", (clean, now, fact_id))
            self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (fact_id,))
            self._conn.execute(
                "INSERT INTO facts_fts(rowid, key, content, category) VALUES (?, ?, ?, ?)",
                (fact_id, row["key"], clean, row["category"]),
            )
            self._conn.commit()

    def delete_fact(self, fact_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (fact_id,))
            self._conn.commit()

    def startup_profile_summary(self, limit: int = 6) -> str:
        facts = self.list_facts(limit=limit, explicit_only=True)
        if not facts:
            facts = self.list_facts(limit=limit)
        if not facts:
            return ""
        return "\n".join(f"- {f.content}" for f in facts)

    def retrieve_relevant_context(self, query: str, limit: int = 5) -> str:
        if query == "__startup_profile__":
            return self.startup_profile_summary(limit=limit)
        fts_q = _sanitize_fts_query(query)
        if not fts_q:
            return ""
        lines: List[str] = []
        with self._lock:
            try:
                f_rows = self._conn.execute(
                    "SELECT content FROM facts_fts WHERE facts_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_q, max(2, limit // 2)),
                ).fetchall()
                for r in f_rows:
                    lines.append(f"Fact: {r['content']}")
            except sqlite3.OperationalError:
                pass
            try:
                m_rows = self._conn.execute(
                    "SELECT role, content FROM messages_fts WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_q, limit),
                ).fetchall()
                for r in m_rows:
                    snippet = r["content"][:180]
                    lines.append(f"Past ({r['role']}): {snippet}")
            except sqlite3.OperationalError:
                pass
        return "\n".join(lines[:limit])

    def list_sessions(self, limit: int = 60) -> List[MemorySession]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, started_at, updated_at, summary FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [MemorySession(r["id"], r["title"], r["started_at"], r["updated_at"], r["summary"]) for r in rows]

    def search_sessions(self, query: str, limit: int = 30) -> List[MemorySession]:
        fts_q = _sanitize_fts_query(query)
        if not fts_q:
            return self.list_sessions(limit=limit)
        with self._lock:
            try:
                rows = self._conn.execute(
                    """
                    SELECT DISTINCT s.id, s.title, s.started_at, s.updated_at, s.summary
                    FROM sessions s
                    LEFT JOIN messages_fts mf ON mf.session_id = s.id
                    WHERE s.title LIKE ? OR mf.messages_fts MATCH ?
                    ORDER BY s.updated_at DESC
                    LIMIT ?
                    """,
                    (f"%{query.strip()}%", fts_q, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = self._conn.execute(
                    "SELECT id, title, started_at, updated_at, summary FROM sessions WHERE title LIKE ? ORDER BY updated_at DESC LIMIT ?",
                    (f"%{query.strip()}%", limit),
                ).fetchall()
        return [MemorySession(r["id"], r["title"], r["started_at"], r["updated_at"], r["summary"]) for r in rows]

    def get_session_messages(self, session_id: int) -> List[MemoryMessage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, session_id, role, content, created_at FROM messages WHERE session_id=? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        return [MemoryMessage(r["id"], r["session_id"], r["role"], r["content"], r["created_at"]) for r in rows]

    def delete_session(self, session_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM messages_fts WHERE session_id=?", (session_id,))
            self._conn.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
            self._conn.execute("DELETE FROM task_history WHERE session_id=?", (session_id,))
            exp_facts = self._conn.execute(
                "SELECT id FROM facts WHERE is_explicit=0 AND source_session_id=?",
                (session_id,),
            ).fetchall()
            for r in exp_facts:
                self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (r["id"],))
                self._conn.execute("DELETE FROM facts WHERE id=?", (r["id"],))
            self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            self._conn.commit()

    def clear_all_memory(self, *, preserve_explicit_preferences: bool = False) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM messages_fts")
            self._conn.execute("DELETE FROM messages")
            self._conn.execute("DELETE FROM task_history")
            self._conn.execute("DELETE FROM sessions")
            if preserve_explicit_preferences:
                derived = self._conn.execute("SELECT id FROM facts WHERE is_explicit=0").fetchall()
                for r in derived:
                    self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (r["id"],))
                self._conn.execute("DELETE FROM facts WHERE is_explicit=0")
            else:
                self._conn.execute("DELETE FROM facts_fts")
                self._conn.execute("DELETE FROM facts")
            self._conn.commit()
            self.checkpoint_and_reclaim(vacuum=True)

    def run_retention_cleanup(
        self,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        *,
        vacuum: bool = True,
        now_ts: Optional[float] = None,
    ) -> Dict[str, int]:
        """Transactionally deletes conversational history older than retention_days while preserving explicit prefs & active tasks."""
        days = max(1, int(retention_days))
        now = time.time() if now_ts is None else float(now_ts)
        cutoff = now - (days * 86400.0)

        removed_sessions = 0
        removed_messages = 0
        removed_facts = 0
        removed_logs = 0

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                expired_rows = self._conn.execute(
                    "SELECT id FROM sessions WHERE updated_at < ?",
                    (cutoff,),
                ).fetchall()
                expired_ids = [int(r["id"]) for r in expired_rows]

                if expired_ids:
                    placeholders = ",".join("?" for _ in expired_ids)
                    cur_m = self._conn.execute(
                        f"DELETE FROM messages_fts WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    self._conn.execute(
                        f"DELETE FROM messages WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    removed_messages += cur_m.rowcount if cur_m.rowcount >= 0 else 0

                    cur_l = self._conn.execute(
                        f"DELETE FROM task_history WHERE session_id IN ({placeholders})",
                        expired_ids,
                    )
                    removed_logs += cur_l.rowcount if cur_l.rowcount >= 0 else 0

                    # Delete auto-extracted facts derived from expired sessions (explicit prefs are preserved)
                    exp_facts = self._conn.execute(
                        f"SELECT id FROM facts WHERE is_explicit=0 AND source_session_id IN ({placeholders})",
                        expired_ids,
                    ).fetchall()
                    for fr in exp_facts:
                        self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (fr["id"],))
                        self._conn.execute("DELETE FROM facts WHERE id=?", (fr["id"],))
                        removed_facts += 1

                    cur_s = self._conn.execute(
                        f"DELETE FROM sessions WHERE id IN ({placeholders})",
                        expired_ids,
                    )
                    removed_sessions += cur_s.rowcount if cur_s.rowcount >= 0 else 0

                # Also remove orphaned expired messages / non-explicit facts / logs older than cutoff
                orphan_msgs = self._conn.execute(
                    "SELECT id FROM messages WHERE created_at < ?",
                    (cutoff,),
                ).fetchall()
                for mr in orphan_msgs:
                    self._conn.execute("DELETE FROM messages_fts WHERE rowid=?", (mr["id"],))
                    self._conn.execute("DELETE FROM messages WHERE id=?", (mr["id"],))
                    removed_messages += 1

                orphan_facts = self._conn.execute(
                    "SELECT id FROM facts WHERE is_explicit=0 AND updated_at < ?",
                    (cutoff,),
                ).fetchall()
                for fr in orphan_facts:
                    self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (fr["id"],))
                    self._conn.execute("DELETE FROM facts WHERE id=?", (fr["id"],))
                    removed_facts += 1

                cur_old_logs = self._conn.execute(
                    "DELETE FROM task_history WHERE created_at < ?",
                    (cutoff,),
                )
                if cur_old_logs.rowcount and cur_old_logs.rowcount > 0:
                    removed_logs += cur_old_logs.rowcount

                cur_old_outcomes = self._conn.execute(
                    """
                    DELETE FROM action_outcomes
                    WHERE updated_at < ?
                      AND (task_id IS NULL OR task_id NOT IN (
                          SELECT task_id FROM tasks WHERE status IN ('pending','planning','executing','paused','awaiting_clarification','awaiting_confirmation')
                      ))
                    """,
                    (cutoff,),
                )
                if cur_old_outcomes.rowcount and cur_old_outcomes.rowcount > 0:
                    removed_logs += cur_old_outcomes.rowcount

                # Clean up finished (completed/cancelled/failed) tasks past retention; keep unfinished tasks!
                self._conn.execute(
                    "DELETE FROM tasks WHERE status IN ('completed', 'cancelled', 'failed') AND updated_at < ?",
                    (cutoff,),
                )

                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        reclaimed = (removed_sessions + removed_messages + removed_facts + removed_logs) > 0
        self.checkpoint_and_reclaim(vacuum=(vacuum and reclaimed))

        return {
            "removed_sessions": removed_sessions,
            "removed_messages": removed_messages,
            "removed_facts": removed_facts,
            "removed_logs": removed_logs,
        }

    def checkpoint_and_reclaim(self, *, vacuum: bool = False) -> None:
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if vacuum:
                self._conn.execute("VACUUM")

    def get_storage_stats(
        self,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        last_cleanup_ts: float = 0.0,
        next_cleanup_ts: float = 0.0,
    ) -> StorageStats:
        with self._lock:
            s_cnt = int(self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            m_cnt = int(self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            f_cnt = int(self._conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            oldest_row = self._conn.execute("SELECT MIN(updated_at) FROM sessions").fetchone()
            oldest_ts = float(oldest_row[0]) if oldest_row and oldest_row[0] is not None else None

        db_main = _dir_size_bytes(self.db_path)
        wal_path = Path(str(self.db_path) + "-wal")
        shm_path = Path(str(self.db_path) + "-shm")
        wal_size = _dir_size_bytes(wal_path) + _dir_size_bytes(shm_path)
        db_total = db_main + wal_size

        cfg_dir = get_config_dir()
        total_spidey = _dir_size_bytes(cfg_dir) + _dir_size_bytes(get_log_path())
        if self.db_path.parent != cfg_dir:
            total_spidey += db_total

        return StorageStats(
            retention_days=retention_days,
            session_count=s_cnt,
            message_count=m_cnt,
            fact_count=f_cnt,
            db_bytes=db_total,
            wal_bytes=wal_size,
            total_spidey_bytes=total_spidey,
            oldest_session_ts=oldest_ts,
            last_cleanup_ts=last_cleanup_ts,
            next_cleanup_ts=next_cleanup_ts,
        )

    def export_history(self, fmt: str = "markdown") -> str:
        sessions = self.list_sessions(limit=500)
        facts = self.list_facts(limit=500)
        if fmt == "json":
            payload: Dict[str, Any] = {
                "facts": [
                    {"key": f.key, "content": f.content, "category": f.category, "explicit": f.is_explicit}
                    for f in facts
                ],
                "sessions": [],
            }
            for s in sessions:
                msgs = self.get_session_messages(s.id)
                payload["sessions"].append(
                    {
                        "id": s.id,
                        "title": s.title,
                        "summary": s.summary,
                        "started_at": s.started_at,
                        "messages": [{"role": m.role, "content": m.content, "created_at": m.created_at} for m in msgs],
                    }
                )
            return json.dumps(payload, indent=2)

        lines = ["# SPIDEY Conversation & Memory Export", ""]
        if facts:
            lines.append("## Remembered Facts & Preferences")
            for f in facts:
                lines.append(f"- **{f.key}** ({f.category}): {f.content}")
            lines.append("")
        lines.append("## Conversations")
        for s in sessions:
            lines.append(f"### {s.title}")
            if s.summary:
                lines.append(f"_Summary: {s.summary}_")
            for m in self.get_session_messages(s.id):
                lines.append(f"- **{m.role}**: {m.content}")
            lines.append("")
        return "\n".join(lines)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
