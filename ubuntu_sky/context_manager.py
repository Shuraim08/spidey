"""Four-layer memory & context manager for SPIDEY conversation continuity."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional, Tuple

from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.task_manager import PersistentTaskManager


@dataclass
class WorkingTurn:
    role: str
    text: str


class ContextManager:
    """Coordinates 4 independent memory layers without bloating Gemini API payloads:

    1. Short-term conversational working memory (recent turns + rolling summary + interrupted partial output)
    2. Persistent active-task memory (TaskManager checkpoint)
    3. Historical conversation memory (SQLite FTS5 selective retrieval)
    4. Explicitly saved user preferences (MemoryStore explicit facts)
    """

    def __init__(
        self,
        memory: MemoryStore,
        task_manager: PersistentTaskManager,
        *,
        working_window: int = 14,
    ) -> None:
        self.memory = memory
        self.task_manager = task_manager
        self._working: Deque[WorkingTurn] = deque(maxlen=working_window)
        self._rolling_summary: str = ""
        self._interrupted_partial_assistant: str = ""
        self._active_assistant_buffer: str = ""
        self._user_turn_open: bool = False

    def clear_working_memory(self) -> None:
        self._working.clear()
        self._rolling_summary = ""
        self._interrupted_partial_assistant = ""
        self._active_assistant_buffer = ""
        self._user_turn_open = False

    def update_active_user_turn(self, full_text: str) -> None:
        """Updates the current in-progress spoken user turn without flooding working memory."""
        clean = full_text.strip()
        if not clean:
            return
        if self._user_turn_open and self._working and self._working[-1].role == "user":
            self._working[-1] = WorkingTurn("user", clean)
        else:
            self._working.append(WorkingTurn("user", clean))
            self._user_turn_open = True
            self._update_rolling_summary_if_needed()

    def record_user_turn(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        self._user_turn_open = False
        self._working.append(WorkingTurn("user", clean))
        self._update_rolling_summary_if_needed()

    def record_assistant_chunk(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        if self._active_assistant_buffer:
            self._active_assistant_buffer += " " + clean
        else:
            self._active_assistant_buffer = clean

    def finalize_assistant_turn(self, *, interrupted: bool = False) -> str:
        self._user_turn_open = False
        full = self._active_assistant_buffer.strip()
        self._active_assistant_buffer = ""
        if not full:
            return ""
        if interrupted:
            self._interrupted_partial_assistant = full[-600:]
        else:
            self._interrupted_partial_assistant = ""
        self._working.append(WorkingTurn("spidey", full))
        self._update_rolling_summary_if_needed()
        return full

    def consume_interrupted_partial(self) -> str:
        val = self._interrupted_partial_assistant
        self._interrupted_partial_assistant = ""
        return val

    def peek_interrupted_partial(self) -> str:
        return self._interrupted_partial_assistant

    def _update_rolling_summary_if_needed(self) -> None:
        if len(self._working) < 10:
            return
        # Compact lightweight summary from earlier working turns (zero extra LLM calls)
        snippets = []
        for turn in list(self._working)[:-4]:
            tag = "U" if turn.role == "user" else "A"
            snippets.append(f"{tag}: {turn.text[:90]}")
        self._rolling_summary = " | ".join(snippets[-6:])

    def get_rolling_summary(self) -> str:
        return self._rolling_summary

    def build_system_context_block(self) -> str:
        """Builds concise startup/reconnect context from Layer 2 (Task) and Layer 4 (Explicit Prefs)."""
        blocks = []

        # Layer 4: Explicitly saved user preferences
        prefs = self.memory.list_facts(limit=6, explicit_only=True)
        if prefs:
            pref_lines = "\n".join(f"- {f.content}" for f in prefs)
            blocks.append(f"Saved User Preferences:\n{pref_lines}")

        # Layer 2: Persistent active task checkpoint
        task_block = self.task_manager.format_task_checkpoint_for_prompt()
        if task_block:
            blocks.append(
                f"{task_block}\n"
                "Note: If resuming an interrupted or restarted task, verify the live screen before acting and never repeat completed steps."
            )

        # Layer 1: Recent working conversation & rolling summary (preserved across reconnects/wake)
        if self._rolling_summary:
            blocks.append(f"Conversation Summary:\n{self._rolling_summary}")
        recent = list(self._working)[-4:]
        if recent:
            lines = "\n".join(
                f"{'User' if t.role == 'user' else 'SPIDEY'}: {t.text[:220]}"
                for t in recent
            )
            blocks.append(f"Recent Conversation:\n{lines}")
        if self._interrupted_partial_assistant:
            blocks.append(
                "Interrupted Assistant Response (continue smoothly if requested):\n"
                f"{self._interrupted_partial_assistant}"
            )

        return "\n\n".join(blocks)

    def build_reconnection_context(self) -> str:
        """Restores Layer 1 (working memory + partial response) + Layer 2 (active task) after reconnect."""
        parts = []
        task_block = self.task_manager.format_task_checkpoint_for_prompt()
        if task_block:
            parts.append(task_block)

        if self._rolling_summary:
            parts.append(f"Rolling Summary: {self._rolling_summary}")

        recent = list(self._working)[-6:]
        if recent:
            lines = "\n".join(
                f"{'User' if t.role == 'user' else 'SPIDEY'}: {t.text[:220]}"
                for t in recent
            )
            parts.append(f"Recent Conversation:\n{lines}")

        if self._interrupted_partial_assistant:
            parts.append(
                "Interrupted Assistant Response (continue smoothly from here without repeating earlier parts if appropriate):\n"
                f"{self._interrupted_partial_assistant}"
            )
        return "\n\n".join(parts)

    def build_turn_augmentation(self, user_text: str) -> str:
        """Selectively retrieves Layer 3 (FTS5 history) + Layer 2 (Task) for a user utterance."""
        chunks = []
        task_block = self.task_manager.format_task_checkpoint_for_prompt()
        if task_block:
            chunks.append(f"[Active Task Checkpoint]\n{task_block}")

        hist = self.memory.retrieve_relevant_context(user_text, limit=4)
        if hist:
            chunks.append(f"[Relevant Historical Memory]\n{hist}")

        lower = user_text.lower()
        anaphoric = any(
            tok in lower
            for tok in ("that one", "this one", "do the same", "continue", "go back", "again", "resume", "what about", "it")
        )
        if (anaphoric or not hist) and self._working:
            recent = list(self._working)[-4:]
            lines = "\n".join(
                f"{'User' if t.role == 'user' else 'SPIDEY'}: {t.text[:200]}"
                for t in recent
            )
            chunks.append(f"[Recent Conversation Context]\n{lines}")

        if not chunks:
            return user_text
        return "\n\n".join(chunks) + f"\n\n[User]\n{user_text}"
