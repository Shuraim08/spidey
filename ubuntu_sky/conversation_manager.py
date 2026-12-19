"""Human conversational turn-taking, multilingual semantic intent classification, and interruption diagnostics."""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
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
    effective_clause: str = ""


@dataclass
class DiagnosticEvent:
    timestamp: float
    category: str
    detail: str


class InterruptionDiagnostics:
    """Tracks distinct client VAD, server VAD, echo, cough, underrun, timeout, and network events."""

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


class HypothesisBuffer:
    """Accumulates delta, cumulative-replacement, and fragmented speech hypotheses per turn."""

    def __init__(self) -> None:
        self.revision: int = 0
        self.text: str = ""
        self.updated_at: float = 0.0

    def reset(self) -> None:
        self.revision += 1
        self.text = ""
        self.updated_at = 0.0

    def push_chunk(self, chunk: str) -> str:
        c = unicodedata.normalize("NFC", chunk or "").strip()
        if not c:
            return self.text
        self.revision += 1
        self.updated_at = time.monotonic()
        if not self.text:
            self.text = c
            return self.text
        # Handle cumulative ASR revisions (when chunk starts with existing prefix or overlaps significantly)
        low_cur = self.text.lower()
        low_new = c.lower()
        if low_new.startswith(low_cur) or (len(low_cur) >= 8 and low_cur in low_new):
            self.text = c
        elif low_cur.endswith(low_new):
            pass
        else:
            # Word overlap stitching for split words / deltas
            self.text = f"{self.text} {c}".strip()
        return self.text


def normalize_multilingual_text(raw: str) -> str:
    """Normalizes Unicode with NFC while preserving Hindi vowel matras (Mn/Mc) and Urdu diacritics."""
    nfc = unicodedata.normalize("NFC", raw or "")
    out_chars: List[str] = []
    for ch in nfc:
        cat = unicodedata.category(ch)
        # Preserve Letters (L*), Marks (M* - critical for Devanagari matras & Urdu marks!), Numbers (N*), whitespace
        if cat[0] in ("L", "M", "N") or ch.isspace() or ch in ("'", "-"):
            out_chars.append(ch)
        else:
            out_chars.append(" ")
    return " ".join("".join(out_chars).split()).lower()


# Multilingual backchannels (English, Roman Hindi/Urdu, Devanagari, Urdu script)
_ACK_TOKENS = {
    "hmm", "hm", "mm", "uh huh", "uh-huh", "mm-hmm", "mhm",
    "ok", "okay", "yes", "yeah", "yep", "yup", "right", "sure",
    "alright", "got it", "i see", "cool", "nice", "fine",
    "haan", "han", "ji", "theek", "theek hai", "thik hai", "achha", "accha", "sahi", "bilkul",
    "हाँ", "हां", "जी", "ठीक", "ठीक है", "अच्छा", "सही", "बिल्कुल",
    "ہاں", "جی", "ٹھیک", "ٹھیک ہے", "اچھا", "صحیح", "بالکل",
}

_NEGATED_STOP_RE = re.compile(
    r"\b(?:do not|don't|dont|never|please don't|mat)\s+(?:stop|cancel|pause|halt|abort)\b",
    re.IGNORECASE,
)

_DICTATION_OR_QUOTED_RE = re.compile(
    r"(?:\b(?:type|write|spell|say|insert|dictate|search for)\s+(?:the word\s+)?['\"]?(?:stop|cancel|wait|pause|exit|quit)\b|['\"][^'\"]*\b(?:stop|cancel|wait|pause)\b[^'\"]*['\"])",
    re.IGNORECASE,
)

_STOP_RE = re.compile(
    r"(?:^|\s)(?:stop|halt|freeze|shut up|be quiet|band karo|bas karo|chup|रुको मत नहीं)(?:\s|$)|(?:बंद करो|चुप रहो|رک جاؤ|بند کرو)",
    re.IGNORECASE,
)

_TASK_CANCEL_RE = re.compile(
    r"\b(?:cancel|forget|drop|abort|discard|never mind)\s+(?:that|the|this|my)?\s*task\b|(?:task\s+(?:band|khatam)\s+karo|bhool jao|chhodo|टास्क रद्द करो|ٹاسک منسوخ کرو)",
    re.IGNORECASE,
)

def _is_standalone_pause(clean: str) -> bool:
    """True only when the whole utterance is a pause command ("wait", "hold on, spidey", "ruko").
    A pause word inside a longer sentence ("wait, open Chrome", "wait for the page to load",
    "ek minute, search YouTube") is ordinary speech and must not pause desktop control."""
    core = re.sub(r"[,.!?।؟،]", " ", clean.lower())
    core = re.sub(r"\b(?:hey|ok|okay|please|spidey|ji|bhai|yaar)\b", " ", core)
    core = " ".join(core.split())
    if not core:
        return False
    alts = "|".join(re.escape(t) for t in sorted(_PAUSE_TOKENS, key=len, reverse=True))
    return re.fullmatch(rf"(?:{alts})(?:\s+(?:{alts}))*", core) is not None


_PAUSE_TOKENS = (
    "wait", "wait a minute", "wait a sec", "hold on", "pause", "hang on",
    "ek minute", "ek second", "ruko", "thairo", "zara ruko",
    "रुको", "ठहरो", "ज़रा रुको", "रुकिए",
    "رکو", "ٹھہرو", "ذرا رکو", "رکیں",
)

_RESUME_RE = re.compile(
    r"\b(?:continue|resume|go on|keep going|carry on|proceed|resume the previous task|aage badho|chalu rakho|wapas shuru)\b|(?:जारी रखो|आगे बढ़ो|جاری رکھو|آگے بڑھو)",
    re.IGNORECASE,
)

_EXPLICIT_RESUME_ONLY_RE = re.compile(
    r"^(?:(?:hey )?spidey[, ]+)?(?:please )?(?:resume|continue|proceed|go on|keep going|carry on|"
    r"resume (?:the )?(?:previous )?task|aage badho|chalu rakho|wapas shuru|जारी रखो|आगे बढ़ो|جاری رکھو|آگے بڑھو)[.!?]*$",
    re.IGNORECASE,
)

_QUERY_TASK_RE = re.compile(
    r"\b(?:where were we|what were you doing|what is still remaining|what's remaining|what is left|what's left|task status|kahan the|kya kar rahe the|kya bacha)\b|(?:कहाँ थे|क्या बाकी है|کہاں تھے|کیا باقی ہے)",
    re.IGNORECASE,
)

_CORRECTION_RE = re.compile(
    r"\b(?:actually|i meant|wait no|no i mean|rather|instead|change that to|not that|correction|sorry i meant|mera matlab|nahi balki|uske bajay)\b|(?:मेरा مطلب|अरे नहीं|میرا مطلب)",
    re.IGNORECASE,
)

_INCOMPLETE_TAILS = {
    "and", "or", "but", "so", "because", "if", "then", "while", "when", "that", "which", "to", "for", "with",
    "the", "a", "an", "my", "this", "that", "into", "on", "in", "at", "from",
    "um", "uh", "erm", "umm", "uhh", "hmm",
    "aur", "lekin", "magar", "toh", "kyunki", "matlab", "ya", "phir", "ke", "mein", "pe", "ko",
}

_TRANSITIVE_OPENERS = {
    "open", "switch", "move", "focus", "close", "launch", "find", "click", "type", "delete", "send",
}

_COMMAND_VERBS = {
    "open", "launch", "start", "close", "click", "scroll", "type", "press", "search",
    "find", "play", "pause", "stop", "mute", "switch", "check", "read", "show", "kholo", "band", "focus",
}


class ConversationTurnManager:
    """Evaluates spoken/typed utterances for human turn-taking, backchannels, repairs, and adaptive EOT."""

    def __init__(self, base_eot_ms: int = 900, adaptive_eot: bool = True) -> None:
        self.base_eot_ms = max(400, min(2500, int(base_eot_ms)))
        self.adaptive_eot = bool(adaptive_eot)
        self.diagnostics = InterruptionDiagnostics()
        self.hypothesis = HypothesisBuffer()

    def update_settings(self, *, base_eot_ms: Optional[int] = None, adaptive_eot: Optional[bool] = None) -> None:
        if base_eot_ms is not None:
            self.base_eot_ms = max(400, min(2500, int(base_eot_ms)))
        if adaptive_eot is not None:
            self.adaptive_eot = bool(adaptive_eot)

    def push_partial_hypothesis(self, chunk: str) -> str:
        return self.hypothesis.push_chunk(chunk)

    def reset_utterance(self) -> None:
        self.hypothesis.reset()

    def analyze_utterance(
        self,
        text: str,
        *,
        ai_speaking: bool = False,
        has_active_task: bool = False,
    ) -> IntentAnalysis:
        raw = unicodedata.normalize("NFC", (text or "").strip())
        clean = normalize_multilingual_text(raw)
        words = clean.split()

        if not words:
            return IntentAnalysis(
                intent=TurnIntent.NORMAL_TURN,
                recommended_eot_ms=self.base_eot_ms,
                should_interrupt_playback=False,
                is_backchannel=False,
                normalized_text="",
                reason="empty",
            )

        # 0. Guard quoted / dictation text & explicit negations ("do not stop", "type the word stop")
        is_dictation = bool(_DICTATION_OR_QUOTED_RE.search(raw))
        is_negated_stop = bool(_NEGATED_STOP_RE.search(clean))

        if not is_dictation and not is_negated_stop:
            # Explicit task cancellation ("cancel that task", "forget that task") vs generic stop
            if _TASK_CANCEL_RE.search(clean):
                return IntentAnalysis(
                    intent=TurnIntent.FORGET_TASK,
                    recommended_eot_ms=600,
                    should_interrupt_playback=True,
                    is_backchannel=False,
                    normalized_text=clean,
                    reason="forget_or_cancel_task",
                    effective_clause=raw,
                )

            # Explicit urgent Stop ("stop", "band karo", etc.)
            if _STOP_RE.search(clean):
                return IntentAnalysis(
                    intent=TurnIntent.STOP_EXPLICIT,
                    recommended_eot_ms=520,
                    should_interrupt_playback=True,
                    is_backchannel=False,
                    normalized_text=clean,
                    reason="explicit_stop",
                    effective_clause=raw,
                )

        # 2. Pure short acknowledgements ("hmm", "okay", "haan", "हाँ", "ہاں", "theek hai", "ठीक है", "ٹھیک ہے")
        if clean in _ACK_TOKENS or (len(words) <= 2 and all(w in _ACK_TOKENS for w in words)):
            if ai_speaking:
                self.diagnostics.record("backchannel_ignored", f"Ignored acknowledgement during playback: {raw!r}")
            return IntentAnalysis(
                intent=TurnIntent.ACKNOWLEDGEMENT,
                recommended_eot_ms=650,
                should_interrupt_playback=False,
                is_backchannel=True,
                normalized_text=clean,
                reason="short_backchannel",
                effective_clause=raw,
            )

        # 3. Bare Wait / Pause tokens across English, Roman HI/UR, Devanagari, and Urdu script
        if not is_dictation and _is_standalone_pause(clean):
            # Guard "wait no / wait actually" -> correction rather than bare Wait
            if not _CORRECTION_RE.search(clean):
                return IntentAnalysis(
                    intent=TurnIntent.PAUSE_TASK,
                    recommended_eot_ms=620,
                    should_interrupt_playback=True,
                    is_backchannel=False,
                    normalized_text=clean,
                    reason="pause_task",
                    effective_clause=raw,
                )

        if has_active_task and _QUERY_TASK_RE.search(clean):
            return IntentAnalysis(
                intent=TurnIntent.QUERY_TASK,
                recommended_eot_ms=680,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=clean,
                reason="query_task",
                effective_clause=raw,
            )

        if (has_active_task and _RESUME_RE.search(clean)) or _EXPLICIT_RESUME_ONLY_RE.match(clean):
            return IntentAnalysis(
                intent=TurnIntent.RESUME_TASK,
                recommended_eot_ms=620,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=clean,
                reason="resume_task",
                effective_clause=raw,
            )

        # 4. Self-correction & repair ("Can you open the... umm... actually switch to...")
        corr_split = _CORRECTION_RE.split(raw, maxsplit=1)
        if len(corr_split) > 1 or _CORRECTION_RE.search(clean):
            tail = corr_split[-1].strip() if len(corr_split) > 1 else raw
            tail_words = normalize_multilingual_text(tail).split()
            tail_incomplete = (
                not tail_words
                or tail.endswith(("...", ",", "-"))
                or tail_words[-1] in _INCOMPLETE_TAILS
            )
            if tail_incomplete:
                eot = 1850 if self.adaptive_eot else self.base_eot_ms
                self.diagnostics.record("incomplete_sentence_extended", f"Extended EOT during repair: {raw!r}")
                return IntentAnalysis(
                    intent=TurnIntent.INCOMPLETE,
                    recommended_eot_ms=eot,
                    should_interrupt_playback=len(words) >= 3,
                    is_backchannel=False,
                    normalized_text=clean,
                    reason="incomplete_self_correction",
                    effective_clause=tail,
                )
            eot = 1350 if len(tail_words) <= 3 else max(self.base_eot_ms, 950)
            return IntentAnalysis(
                intent=TurnIntent.CORRECTION,
                recommended_eot_ms=eot,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=clean,
                reason="completed_self_correction",
                effective_clause=tail,
            )

        # 5. Incomplete fragments / fillers / missing direct object ("open the", "open the umm", "switch to...")
        last_word = words[-1]
        has_ellipsis = raw.endswith(("...", "…", ",", "-"))
        missing_object = (
            len(words) <= 3
            and words[0] in _TRANSITIVE_OPENERS
            and last_word in (_TRANSITIVE_OPENERS | {"to", "the", "a", "an", "um", "uh", "umm", "uhh"})
        )
        if has_ellipsis or last_word in _INCOMPLETE_TAILS or missing_object:
            eot = 1900 if self.adaptive_eot else self.base_eot_ms
            self.diagnostics.record("incomplete_sentence_extended", f"Extended EOT to {eot}ms for {raw!r}")
            return IntentAnalysis(
                intent=TurnIntent.INCOMPLETE,
                recommended_eot_ms=eot,
                should_interrupt_playback=len(words) >= 3,
                is_backchannel=False,
                normalized_text=clean,
                reason="trailing_hesitation_or_missing_object",
                effective_clause=raw,
            )

        # 6. High-confidence short complete command -> 450..700 ms (bounded in adaptive range 450..800 ms)
        if self.adaptive_eot and len(words) <= 5 and (words[0] in _COMMAND_VERBS or raw.endswith("?")):
            return IntentAnalysis(
                intent=TurnIntent.SHORT_COMMAND,
                recommended_eot_ms=650,
                should_interrupt_playback=True,
                is_backchannel=False,
                normalized_text=clean,
                reason="short_complete_command",
                effective_clause=raw,
            )

        # 7. Ordinary conversation -> 800..1200 ms
        return IntentAnalysis(
            intent=TurnIntent.NORMAL_TURN,
            recommended_eot_ms=max(800, min(1200, self.base_eot_ms)) if self.adaptive_eot else self.base_eot_ms,
            should_interrupt_playback=True,
            is_backchannel=False,
            normalized_text=clean,
            reason="normal_conversation",
            effective_clause=raw,
        )
