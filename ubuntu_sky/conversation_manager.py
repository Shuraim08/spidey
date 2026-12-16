"""Human conversational turn-taking, semantic intent classification, and interruption diagnostics."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Deque, Dict, List, Optional

log = logging.getLogger("spidey.conversation")


class TurnIntent(str, Enum):
    ACKNOWLEDGEMENT = "acknowledgement"
    STOP_EXPLICIT = "stop_explicit"
    PAUSE_TASK = "pause_task"
    RESUME_TASK = "resume_task"
    QUERY_TASK = "query_task"
    FORGET_TASK = "forget_task"
    CORRECTION = "correction"
    INCOMPLETE = "incomplete"
    SHORT_COMMAND = "short_command"
    NORMAL_TURN = "normal_turn"


@dataclass
class IntentAnalysis:
    intent: TurnIntent
    recommended_eot_ms: int
    should_interrupt_playback: bool
    is_backchannel: bool
    normalized_text: str
    reason: str = ""


@dataclass
class DiagnosticEvent:
    timestamp: float
    category: str
    detail: str


class InterruptionDiagnostics:
    """Tracks and logs distinct interruption, echo, underrun, timeout, and network events."""

    CATEGORIES = (
        "client_vad_interruption",
        "server_vad_interruption",
        "acoustic_echo_rejected",
        "cough_breath_rejected",
        "playback_buffer_underrun",
        "network_disconnection",
        "session_timeout",
        "assistant_end_of_turn",
        "backchannel_ignored",
        "incomplete_sentence_extended",
    )

    def __init__(self, max_events: int = 200) -> None:
        self._lock = threading.Lock()
        self._counts: Dict[str, int] = {k: 0 for k in self.CATEGORIES}
        self._events: Deque[DiagnosticEvent] = deque(maxlen=max_events)

    def record(self, category: str, detail: str = "") -> None:
        with self._lock:
            self._counts[category] = self._counts.get(category, 0) + 1
            self._events.append(DiagnosticEvent(time.time(), category, detail))
        log.info("[diag:%s] %s", category, detail)

    def counts(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def recent(self, limit: int = 20) -> List[DiagnosticEvent]:
        with self._lock:
            return list(self._events)[-limit:]


# Multilingual (English, Hindi, Urdu) backchannel acknowledgements
_ACK_TOKENS = {
    "hmm", "hm", "mm", "uh huh", "uh-huh", "mm-hmm", "mhm",
    "ok", "okay", "yes", "yeah", "yep", "yup", "right", "sure",
    "alright", "got it", "i see", "cool", "nice", "fine",
    "haan", "han", "ji", "theek", "theek hai", "thik hai", "achha", "accha", "sahi", "bilkul",
}

_STOP_PATTERNS = [
    re.compile(r"\b(stop|cancel|abort|halt|freeze|shut up|be quiet|band karo|bas karo|chup)\b", re.IGNORECASE),
]

_PAUSE_PATTERNS = [
    re.compile(r"\b(wait a minute|wait a sec|hold on|pause|hang on|ek minute|ek second|ruko|thairo|zara ruko)\b", re.IGNORECASE),
]

_RESUME_PATTERNS = [
    re.compile(r"\b(continue|resume|go on|keep going|carry on|proceed|resume the previous task|aage badho|chalu rakho|wapas shuru)\b", re.IGNORECASE),
]

_QUERY_TASK_PATTERNS = [
    re.compile(r"\b(where were we|what were you doing|what is still remaining|what's remaining|what is left|what's left|task status|kahan the|kya kar rahe the|kya bacha)\b", re.IGNORECASE),
]

_FORGET_TASK_PATTERNS = [
    re.compile(r"\b(forget that task|forget the task|drop that task|cancel that task|never mind that task|bhool jao|chhodo)\b", re.IGNORECASE),
]

_CORRECTION_PATTERNS = [
    re.compile(r"\b(actually|i meant|wait no|no i mean|instead|change that to|not that|correction|mera matlab|nahi balki|uske bajay)\b", re.IGNORECASE),
]

_INCOMPLETE_TAILS = (
    "and", "or", "but", "so", "because", "if", "then", "while", "when", "that", "which", "to", "for", "with",
    "um", "uh", "erm", "like", "you know", "well", "actually",
    "aur", "lekin", "magar", "toh", "kyunki", "matlab", "ya", "phir",
)

_COMMAND_VERBS = {
    "open", "launch", "start", "close", "click", "scroll", "type", "press", "search",
    "find", "play", "pause", "stop", "mute", "switch", "check", "read", "show", "kholo", "band",
}


class ConversationTurnManager:
    """Evaluates spoken/typed utterances for human turn-taking, backchannels, corrections, and adaptive EOT."""

    def __init__(self, base_eot_ms: int = 900, adaptive_eot: bool = True) -> None:
        self.base_eot_ms = max(400, min(2500, int(base_eot_ms)))
        self.adaptive_eot = bool(adaptive_eot)
        self.diagnostics = InterruptionDiagnostics()
        self._last_partial_transcript = ""

    def update_settings(self, *, base_eot_ms: Optional[int] = None, adaptive_eot: Optional[bool] = None) -> None:
        if base_eot_ms is not None:
            self.base_eot_ms = max(400, min(2500, int(base_eot_ms)))
        if adaptive_eot is not None:
            self.adaptive_eot = bool(adaptive_eot)

    def analyze_utterance(
        self,
        text: str,
        *,
        ai_speaking: bool = False,
        has_active_task: bool = False,
    ) -> IntentAnalysis:
        raw = (text or "").strip()
        clean = re.sub(r"[^\w\s'?-]", " ", raw).strip().lower()
        clean_no_q = clean.rstrip("?").strip()
        words = clean_no_q.split()

        if not words:
            return IntentAnalysis(
                intent=TurnIntent.NORMAL_TURN,
                recommended_eot_ms=self.base_eot_ms,
                should_interrupt_playback=False,
                is_backchannel=False,
                normalized_text="",
                reason="empty",
            )

        # 1. Explicit Stop (always interrupts immediately)
        if any(p.search(clean_no_q) for p in _STOP_PATTERNS):
            return IntentAnalysis(
                intent=TurnIntent.STOP_EXPLICIT,
                recommended_eot_ms=550,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="explicit_stop",
            )

        # 2. Pure short backchannel acknowledgements (must NOT interrupt AI or task)
        if clean_no_q in _ACK_TOKENS or (len(words) <= 2 and all(w in _ACK_TOKENS for w in words)):
            if ai_speaking:
                self.diagnostics.record("backchannel_ignored", f"Ignored short acknowledgement during playback: {raw!r}")
            return IntentAnalysis(
                intent=TurnIntent.ACKNOWLEDGEMENT,
                recommended_eot_ms=650,
                should_interrupt_playback=False,
                is_backchannel=True,
                normalized_text=raw,
                reason="short_backchannel",
            )

        # 3. Task continuity intents (pause, resume, query, forget)
        if any(p.search(clean_no_q) for p in _FORGET_TASK_PATTERNS):
            return IntentAnalysis(
                intent=TurnIntent.FORGET_TASK,
                recommended_eot_ms=650,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="forget_task",
            )

        if any(p.search(clean_no_q) for p in _PAUSE_PATTERNS):
            return IntentAnalysis(
                intent=TurnIntent.PAUSE_TASK,
                recommended_eot_ms=650,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="pause_task",
            )

        if has_active_task and any(p.search(clean_no_q) for p in _QUERY_TASK_PATTERNS):
            return IntentAnalysis(
                intent=TurnIntent.QUERY_TASK,
                recommended_eot_ms=700,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="query_task",
            )

        if has_active_task and any(p.search(clean_no_q) for p in _RESUME_PATTERNS):
            return IntentAnalysis(
                intent=TurnIntent.RESUME_TASK,
                recommended_eot_ms=650,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="resume_task",
            )

        # 4. Self-correction / change of instruction (give extra thinking space if brief)
        if any(p.search(clean_no_q) for p in _CORRECTION_PATTERNS):
            eot = 1500 if len(words) <= 4 else max(self.base_eot_ms, 1050)
            return IntentAnalysis(
                intent=TurnIntent.CORRECTION,
                recommended_eot_ms=eot,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="self_correction",
            )

        # 5. Incomplete sentence or hesitation -> extend EOT to 1500-2500 ms
        last_word = words[-1]
        has_ellipsis = raw.endswith("...") or raw.endswith(",") or raw.endswith("-")
        if has_ellipsis or last_word in _INCOMPLETE_TAILS:
            eot = 1900 if self.adaptive_eot else self.base_eot_ms
            self.diagnostics.record("incomplete_sentence_extended", f"Extended EOT to {eot}ms for {raw!r}")
            return IntentAnalysis(
                intent=TurnIntent.INCOMPLETE,
                recommended_eot_ms=eot,
                should_interrupt_playback=len(words) >= 3,
                is_backchannel=False,
                normalized_text=raw,
                reason="trailing_hesitation_or_conjunction",
            )

        # 6. Short, complete command -> snappy 550-800 ms
        if self.adaptive_eot and len(words) <= 5 and (words[0] in _COMMAND_VERBS or raw.endswith("?")):
            return IntentAnalysis(
                intent=TurnIntent.SHORT_COMMAND,
                recommended_eot_ms=680,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=raw,
                reason="short_complete_command",
            )

        # 7. Normal conversational turn -> 800-1200 ms
        return IntentAnalysis(
            intent=TurnIntent.NORMAL_TURN,
            recommended_eot_ms=max(800, min(1200, self.base_eot_ms)) if self.adaptive_eot else self.base_eot_ms,
            should_interrupt_playback=True,
            is_backchannel=False,
            normalized_text=raw,
            reason="normal_conversation",
        )
