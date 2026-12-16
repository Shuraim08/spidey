"""Permanent local conversational memory backed by SQLite + FTS5."""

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

from ubuntu_sky.config import MEMORY_DB_PATH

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


def _sanitize_fts_query(raw: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]{2,}", raw)
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:8])


class MemoryStore:
    """Thread-safe SQLite + FTS5 memory store with retrieval, editing, export, and temp mode."""

    def __init__(self, db_path: Path = MEMORY_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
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
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER,
                    action_name TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content, role, session_id UNINDEXED
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
                    key, content, category
                );
                """
            )
            self._conn.commit()

    def create_session(self, title: str = "New Conversation") -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO sessions(title, started_at, updated_at, summary) VALUES (?, ?, ?, '')",
                (title[:120], now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def append_message(
        self,
        session_id: Optional[int],
        role: str,
        content: str,
        *,
        temporary: bool = False,
    ) -> Optional[int]:
        clean = content.strip()
        if temporary or not clean or session_id is None:
            return None
        now = time.time()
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
            # Update session title from first user message if default
            row = self._conn.execute("SELECT title FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row and row["title"] == "New Conversation" and role == "user":
                new_title = clean[:52] + ("..." if len(clean) > 52 else "")
                self._conn.execute(
                    "UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                    (new_title, now, session_id),
                )
            else:
                self._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))
            self._conn.commit()

        if role == "user":
            self._extract_facts_from_text(clean)
        return msg_id

    def _extract_facts_from_text(self, text: str) -> None:
        for idx, pat in enumerate(FACT_PATTERNS):
            m = pat.search(text)
            if m:
                val = m.group(1).strip(" .!?,")
                if len(val) < 2:
                    continue
                if idx in (0, 1):
                    self.upsert_fact("user_name", f"User's name is {val}", category="profile")
                elif idx == 2:
                    self.upsert_fact(f"note_{abs(hash(val)) % 100000}", val, category="remembered")
                elif idx in (3, 4):
                    self.upsert_fact(f"pref_{abs(hash(val)) % 100000}", f"Preference: {val}", category="preference")

    def log_task(
        self,
        session_id: Optional[int],
        action_name: str,
        summary: str,
        status: str,
        *,
        temporary: bool = False,
    ) -> None:
        if temporary:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO task_history(session_id, action_name, summary, status, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, action_name, summary, status, time.time()),
            )
            self._conn.commit()

    def upsert_fact(self, key: str, content: str, category: str = "general") -> int:
        now = time.time()
        clean_key = key.strip()[:80]
        clean_content = content.strip()[:400]
        with self._lock:
            existing = self._conn.execute("SELECT id FROM facts WHERE key=?", (clean_key,)).fetchone()
            if existing:
                fid = int(existing["id"])
                self._conn.execute(
                    "UPDATE facts SET content=?, category=?, updated_at=? WHERE id=?",
                    (clean_content, category, now, fid),
                )
                self._conn.execute("DELETE FROM facts_fts WHERE rowid=?", (fid,))
            else:
                cur = self._conn.execute(
                    "INSERT INTO facts(key, content, category, updated_at) VALUES (?, ?, ?, ?)",
                    (clean_key, clean_content, category, now),
                )
                fid = int(cur.lastrowid)
            self._conn.execute(
                "INSERT INTO facts_fts(rowid, key, content, category) VALUES (?, ?, ?, ?)",
                (fid, clean_key, clean_content, category),
            )
            self._conn.commit()
            return fid

    def list_facts(self, limit: int = 100) -> List[MemoryFact]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, key, content, category, updated_at FROM facts ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [MemoryFact(r["id"], r["key"], r["content"], r["category"], r["updated_at"]) for r in rows]

    def update_fact(self, fact_id: int, content: str) -> None:
        now = time.time()
        clean = content.strip()[:400]
        with self._lock:
            row = self._conn.execute("SELECT key, category FROM facts WHERE id=?", (fact_id,)).fetchone()
            if not row:
                return
            self._conn.execute("UPDATE facts SET content=?, updated_at=? WHERE id=?", (clean, now, fact_id))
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
            self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            self._conn.commit()

    def clear_all_memory(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                DELETE FROM messages_fts;
                DELETE FROM facts_fts;
                DELETE FROM messages;
                DELETE FROM task_history;
                DELETE FROM facts;
                DELETE FROM sessions;
                """
            )
            self._conn.commit()

    def export_history(self, fmt: str = "markdown") -> str:
        sessions = self.list_sessions(limit=500)
        facts = self.list_facts(limit=500)
        if fmt == "json":
            payload: Dict[str, Any] = {
                "facts": [{"key": f.key, "content": f.content, "category": f.category} for f in facts],
                "sessions": [],
            }
            for s in sessions:
                msgs = self.get_session_messages(s.id)
                payload["sessions"].append(
                    {
                        "id": s.id,
                        "title": s.title,
                        "started_at": s.started_at,
                        "messages": [{"role": m.role, "content": m.content, "created_at": m.created_at} for m in msgs],
                    }
                )
            return json.dumps(payload, indent=2)

        lines = ["# SPIDEY Conversation & Memory Export", ""]
        if facts:
            lines.append("## Remembered Facts")
            for f in facts:
                lines.append(f"- **{f.key}** ({f.category}): {f.content}")
            lines.append("")
        lines.append("## Conversations")
        for s in sessions:
            lines.append(f"### {s.title}")
            for m in self.get_session_messages(s.id):
                lines.append(f"- **{m.role}**: {m.content}")
            lines.append("")
        return "\n".join(lines)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
