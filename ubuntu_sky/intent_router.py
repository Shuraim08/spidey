"""Shared deterministic intent router & immutable ActionScope policy for SPIDEY."""

from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ubuntu_sky.desktop_bridge import BrowserBridgeState, BrowserTabInfo, DesktopBridgeServer
from ubuntu_sky.desktop_backend import DesktopWindowManager
from ubuntu_sky.desktop_state import (
    APP_ALLOWLIST,
    TERMINAL_DESKTOP_IDS,
    DesktopSnapshot,
    WindowInfo,
    resolve_allowlisted_app_ids,
    resolve_launchable_desktop_id,
    resolve_window_candidates,
)
from ubuntu_sky.runtime_state import ControlMode, RuntimeState
from ubuntu_sky.security import ActionScope, ActionScopeKind, CancelToken, GenerationCoordinator


_WS_NUM_RE = re.compile(r"\b(?:workspace|desktop|space)\s*(?:#|number\s*)?(\d+)\b", re.I)
_CHROME_SITE_MAP = {
    "chatgpt": "chatgpt.com",
    "gmail": "mail.google.com",
    "youtube": "youtube.com",
    "github": "github.com",
    "google": "google.com",
    "claude": "claude.ai",
    "gemini": "gemini.google.com",
}
log = logging.getLogger("spidey.router")


def _strip_wake_word(text: str) -> str:
    clean = text.strip()
    clean = re.sub(r"^(?:hey\s+|ok(?:ay)?\s+)?spidey\s*[,:\-!\s]*", "", clean, flags=re.I)
    return clean.strip()


def _extract_target_app(lower_clean: str) -> str:
    for alias in sorted(APP_ALLOWLIST.keys(), key=len, reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", lower_clean):
            return alias
    return ""


def _extract_site_hint(lower_clean: str) -> Tuple[str, str]:
    for key, host in _CHROME_SITE_MAP.items():
        if re.search(rf"\b{re.escape(key)}\b", lower_clean):
            return host, key
    m = re.search(r"\b([a-z0-9\-]+\.[a-z]{2,})\b", lower_clean)
    if m:
        return m.group(1), m.group(1)
    return "", ""


_NO_SUBMIT_RE = re.compile(
    r"\b(?:do not|don't|dont|never|without|no need to|should not|shouldn't|must not|mustn't)\s+"
    r"(?:(?:press(?:ing)?|hit(?:ting)?)\s+(?:enter|return)|send(?:ing)?|submit(?:ting)?|post(?:ing)?)\b"
    r"|\b(?:send|submit|enter|post)\s+(?:mat|nahi|nahin|na)\b"
    r"|\bmat\s+(?:bhejo|bhejna|bhejiye|send|submit)\b"
    r"|\b(?:just|only)\s+paste\b|\bpaste\s+only\b",
    re.I,
)


def forbids_submit(text: str) -> bool:
    """True when the user explicitly said not to send/submit what is typed or pasted."""
    return bool(_NO_SUBMIT_RE.search(text or ""))


def derive_action_scope(text: str, turn_id: str = "") -> ActionScope:
    scope = _derive_action_scope(text, turn_id)
    if forbids_submit(text) and not scope.no_submit:
        from dataclasses import replace as _replace
        scope = _replace(scope, no_submit=True)
    return scope


def _derive_action_scope(text: str, turn_id: str = "") -> ActionScope:
    """Derives an immutable ActionScope from final trusted user input before routing or Gemini proposals."""
    clean = _strip_wake_word(text)
    lower = " ".join(clean.lower().split())

    # 1) Immediate stop / cancel
    if re.match(r"^(?:stop|emergency stop|freeze|halt|cancel(?: everything)?)\b", lower):
        return ActionScope(kind=ActionScopeKind.STOP_ONLY, trusted_text=clean, turn_id=turn_id)

    # 2) Task coordination commands (never spawn apps directly from pause/resume)
    if re.match(r"^(?:wait|wait a minute|hold on|pause(?: task)?|continue|resume|where were we|what (?:were you doing|is still remaining)|forget that task|cancel that task)\b", lower):
        return ActionScope(kind=ActionScopeKind.TASK_CONTROL, trusted_text=clean, turn_id=turn_id)

    # 3) Guidance overlay mode ("show me", "highlight", "circle", "arrow", "clear")
    if re.search(r"\b(?:show me where|point to|highlight|draw (?:a |an )?(?:circle|arrow|box|rectangle)|clear (?:guidance|marks|overlay)|guide me)\b", lower):
        return ActionScope(kind=ActionScopeKind.GUIDE_ONLY, trusted_text=clean, turn_id=turn_id)

    # 4) Explicit local read-only desktop/window inventory queries
    if re.match(r"^(?:what windows|list windows|which workspace|where is chrome|what is focused|whats open|what's open)\b", lower):
        return ActionScope(kind=ActionScopeKind.LOCAL_QUERY, trusted_text=clean, turn_id=turn_id)

    ws_match = _WS_NUM_RE.search(lower)
    ws_num = int(ws_match.group(1)) if ws_match else None
    app = _extract_target_app(lower)
    site_host, site_token = _extract_site_hint(lower)

    # 5) Self-corrected phrasing: keep the tail after correction marker ("actually", "no wait", "i meant")
    corr = re.split(r"\b(?:actually|i meant|rather|sorry,? i meant|make that)\b", lower, maxsplit=1)
    effective = corr[-1].strip() if len(corr) > 1 and corr[-1].strip() else lower
    if len(corr) > 1:
        ws_match = _WS_NUM_RE.search(effective) or ws_match
        ws_num = int(ws_match.group(1)) if ws_match else None
        app = _extract_target_app(effective) or app
        sh2, st2 = _extract_site_hint(effective)
        if sh2:
            site_host, site_token = sh2, st2

    # 6) Explicit new window vs open vs switch
    if re.search(r"\b(?:create|add|new)\s+(?:a\s+)?(?:workspace|desktop)\b", effective):
        return ActionScope(kind=ActionScopeKind.CREATE_WORKSPACE, trusted_text=clean, turn_id=turn_id)

    if re.search(r"\bmove\b.*\b(?:to\s+)?(?:workspace|desktop)\b", effective):
        return ActionScope(kind=ActionScopeKind.WORKSPACE_NAV, trusted_text=clean, target_app=app, workspace_number=ws_num, turn_id=turn_id)

    if re.search(r"\b(?:previous|last)\s+(?:workspace|desktop)\b", effective) and not app and not site_host:
        return ActionScope(kind=ActionScopeKind.WORKSPACE_NAV, trusted_text=clean, turn_id=turn_id)

    if ws_num is not None and not app and re.search(r"\b(?:switch|go|move)\b", effective):
        return ActionScope(kind=ActionScopeKind.WORKSPACE_NAV, trusted_text=clean, workspace_number=ws_num, turn_id=turn_id)

    if re.search(r"\b(?:previous\s+window|go back|return to previous)\b", effective) and not app and not site_host:
        return ActionScope(kind=ActionScopeKind.SWITCH_ONLY, trusted_text=clean, turn_id=turn_id)

    explicit_new_window = re.search(r"\b(?:open\s+a\s+new|new)\s+.*\bwindow\b", effective)
    negated_new_window = re.search(
        r"\b(?:do not|don't|never|without|should not|shouldn't|must not|mustn't)\s+"
        r"(?:open|create|launch|opening|creating)\s+(?:a\s+)?new\s+(?:window|tab)\b",
        effective,
    )
    if negated_new_window and not re.search(r"\b(?:switch|focus|return|existing)\b", effective):
        return ActionScope(kind=ActionScopeKind.CHAT_ONLY, trusted_text=clean, turn_id=turn_id)
    if explicit_new_window and not negated_new_window:
        return ActionScope(kind=ActionScopeKind.OPEN_NEW_WINDOW, trusted_text=clean, target_app=app, workspace_number=ws_num, turn_id=turn_id)

    # A new tab and an existing tab require opposite creation permissions.
    from ubuntu_sky.browser_navigation import direct_navigation
    try:
        destination = direct_navigation(clean, _CHROME_SITE_MAP)
    except ValueError:
        # An invalid or credential-bearing address: answer, but authorize no desktop change.
        return ActionScope(kind=ActionScopeKind.LOCAL_QUERY, trusted_text=clean, turn_id=turn_id)
    if destination is not None:
        return ActionScope(kind=ActionScopeKind.BROWSER_NAVIGATION, trusted_text=clean,
                           target_site=site_host, turn_id=turn_id, navigation_url=destination)

    _COMPOUND_INPUT_VERBS_RE = re.compile(
        r"\b(?:click|double[- ]?click|right[- ]?click|type|write|paste|copy|press|hotkey|shortcut|"
        r"fill|enter|select|scroll|search|find|ask|submit|send|download|upload|toggle|"
        r"close|save|rename|reload|refresh|bookmark|mute|unmute|play|pause the video|band\s+karo|"
        r"turn\s+(?:on|off)|enable|disable|dark\s+mode|light\s+mode|theme|"
        r"karo|likho|chala[oa]?|dabao|bhejo|likh|batao)\b",
        re.IGNORECASE,
    )

    # Browser tab switching: pure switch requests ONLY (any compound input verb delegates to FULL_ASSISTANT)
    if site_host and re.search(r"\b(?:switch|back|return|focus|go to|show|tab|conversation|talking)\b", effective) and not _COMPOUND_INPUT_VERBS_RE.search(effective):
        return ActionScope(
            kind=ActionScopeKind.BROWSER_TAB_ONLY,
            trusted_text=clean,
            target_app=app or "chrome",
            target_site=site_host,
            workspace_number=ws_num,
            turn_id=turn_id,
        )

    # Window switching ("switch back to Chrome", "focus Files", "bring up Terminal")
    if re.search(r"\b(?:switch(?:\s+back)?\s+to|go back to|return to|focus|bring up|activate)\b", effective) and not _COMPOUND_INPUT_VERBS_RE.search(effective) and not re.search(r"\b(?:delete|install|edit)\b", effective):
        return ActionScope(
            kind=ActionScopeKind.SWITCH_ONLY,
            trusted_text=clean,
            target_app=app,
            target_site=site_host,
            workspace_number=ws_num,
            turn_id=turn_id,
        )

    if re.match(r"^(?:open|launch|start)\s+([a-z0-9\.\-\s]+)$", effective) and app and not re.search(r"\b(?:url|http|and\s+)\b", effective):
        return ActionScope(
            kind=ActionScopeKind.OPEN_APP,
            trusted_text=clean,
            target_app=app,
            workspace_number=ws_num,
            turn_id=turn_id,
        )

    # Pure informational / conversational queries without desktop action verbs or follow-up references stay CHAT_ONLY
    _ACTION_VERBS_RE = re.compile(
        r"\b(?:open|launch|start|close|click|double[- ]click|right[- ]click|drag|scroll|type|press|hotkey|shortcut|"
        r"switch|move|focus|restore|minimize|maximize|select|check|toggle|turn\s+(?:on|off)|create|delete|remove|edit|"
        r"download|upload|install|send|save|copy|paste|cut|rename|draw|highlight|show\s+me|guide|"
        r"search|navigate|browse|play|calculate|compute|fill|submit|refresh|reload|write|read|look|see|explain|"
        r"do\s+the\s+same|that\s+one|continue|again)\b",
        re.IGNORECASE,
    )
    if not app and not site_host and ws_num is None and not _ACTION_VERBS_RE.search(effective):
        return ActionScope(
            kind=ActionScopeKind.CHAT_ONLY,
            trusted_text=clean,
            turn_id=turn_id,
        )

    return ActionScope(
        kind=ActionScopeKind.FULL_ASSISTANT,
        trusted_text=clean,
        target_app=app,
        target_site=site_host,
        workspace_number=ws_num,
        turn_id=turn_id,
    )


@dataclass
class LocalRouteOutcome:
    handled_locally: bool
    reply_text: str
    result: Dict[str, Any]
    silent: bool = False  # True for clean routine switches where unnecessary narration should be avoided


class IntentRouter:
    """Executes deterministic local desktop/browser operations cleanly without cloud startup."""

    def __init__(
        self,
        bridge: DesktopBridgeServer,
        coordinator: GenerationCoordinator,
        *,
        task_manager: Any = None,
        allow_desktop_control: Optional[bool] = None,
        allow_browser_bridge: Optional[bool] = None,
        native_desktop: Optional[DesktopWindowManager] = None,
        runtime_state: Optional[RuntimeState] = None,
    ) -> None:
        self.bridge = bridge
        self.coord = coordinator
        self.task_manager = task_manager
        self.native_desktop = native_desktop
        self.runtime_state = runtime_state or RuntimeState(
            coordinator=coordinator,
            desktop_control_consent=(True if allow_desktop_control is None else bool(allow_desktop_control)),
            browser_bridge_consent=(True if allow_browser_bridge is None else bool(allow_browser_bridge)),
            window_service_ready=True,
            workspace_service_ready=True,
            mode=(ControlMode.STOPPED if coordinator.stopped else ControlMode.RUNNING),
        )

    @property
    def allow_desktop_control(self) -> bool:
        return self.runtime_state.snapshot().desktop_control_consent

    @property
    def allow_browser_bridge(self) -> bool:
        return self.runtime_state.snapshot().browser_bridge_consent

    def _desktop_allowed(self) -> Tuple[bool, str]:
        s = self.runtime_state.snapshot()
        if not s.desktop_control_consent:
            return False, "Desktop control is disabled."
        if s.session_locked:
            return False, "Desktop is locked."
        if s.mode == ControlMode.STOPPED:
            return False, s.stop_reason or "Stopped by user."
        return True, "ready"

    def _fresh_snapshot(self, token: Optional[CancelToken]) -> Tuple[Optional[DesktopSnapshot], Optional[str]]:
        if self.bridge.desktop_connected:
            snap = self.bridge.refresh_snapshot(cancel_token=token)
        elif self.native_desktop is not None:
            try:
                snap = self.native_desktop.snapshot()
            except RuntimeError as exc:
                return None, str(exc)
            self.bridge.state.update(snap)
        else:
            return None, "GNOME Shell desktop service is unavailable."
        if snap is None:
            return None, "Could not inspect desktop windows right now."
        if snap.locked:
            return None, "Desktop is locked."
        return snap, None

    def try_handle_locally(self, text: str, scope: ActionScope, token: CancelToken) -> Optional[LocalRouteOutcome]:
        """Handles purely local navigation/switch/query/open intents synchronously without starting Gemini."""
        if scope.kind == ActionScopeKind.STOP_ONLY:
            self.runtime_state.stop("local_stop_command")
            return LocalRouteOutcome(True, "Stopped.", {"status": "interrupted"})

        if scope.kind == ActionScopeKind.LOCAL_QUERY:
            snap, err = self._fresh_snapshot(token)
            if snap is None:
                return LocalRouteOutcome(True, err or "Desktop service is unavailable.", {"status": "unavailable"})
            wins = [self.bridge.state.redact_window(scope.turn_id, w) for w in snap.windows if not w.is_modal][:5]
            summary = f"Active workspace is {snap.active_ws_number} of {len(snap.workspaces)}."
            if wins:
                summary += " Windows: " + "; ".join(w["label"] for w in wins) + "."
            else:
                summary += " No open application windows."
            return LocalRouteOutcome(True, summary, {"status": "verified", "workspace": snap.active_ws_number, "windows": wins})

        if scope.kind == ActionScopeKind.SWITCH_ONLY:
            return self._local_switch(scope, token)

        if scope.kind == ActionScopeKind.BROWSER_TAB_ONLY:
            return self._local_switch_tab(scope, token)

        if scope.kind == ActionScopeKind.WORKSPACE_NAV:
            return self._local_workspace_nav(scope, token)

        if scope.kind == ActionScopeKind.CREATE_WORKSPACE:
            return self._local_create_workspace(token)

        if scope.kind == ActionScopeKind.OPEN_APP and scope.target_app:
            return self._local_open_app(scope, token)

        if scope.kind == ActionScopeKind.OPEN_NEW_WINDOW and scope.target_app:
            return self._local_open_new_window(scope, token)

        return None

    def _local_switch(self, scope: ActionScope, token: CancelToken) -> LocalRouteOutcome:
        if not self.allow_desktop_control:
            return LocalRouteOutcome(True, "Desktop control is currently turned off.", {"status": "denied"})

        clean_lower = scope.trusted_text.lower()
        snap, err = self._fresh_snapshot(token)
        if snap is None:
            return LocalRouteOutcome(True, err or "Desktop service is unavailable.", {"status": "unavailable"})

        # Check "go back" / "previous window" without explicit app name
        if not scope.target_app and ("previous window" in clean_lower or "go back" in clean_lower):
            if not snap.previous_window:
                return LocalRouteOutcome(True, "There isn't a previous window to switch back to.", {"status": "not_found"})
            res = self.activate_handle_verified(snap.previous_window, expected_app_id=None, token=token)
            if res.get("status") in ("verified", "already_active"):
                return LocalRouteOutcome(True, "", res, silent=True)
            return LocalRouteOutcome(True, f"Couldn't switch to the previous window ({res.get('status')}).", res)

        if not scope.target_app:
            return LocalRouteOutcome(True, "Which application window would you like to switch to?", {"status": "ambiguous"})

        prefer_back = ("back" in clean_lower or "other" in clean_lower)
        res = self.switch_to_application(
            app_query=scope.target_app,
            workspace_number=scope.workspace_number,
            title_hint=scope.target_site,
            prefer_previous_within_app=prefer_back,
            turn_id=scope.turn_id,
            token=token,
        )
        st = res.get("status")
        if st in ("verified", "already_active"):
            # Routine successful switch stays crisp & silent (or brief visual status only)
            return LocalRouteOutcome(True, "", res, silent=True)
        if st == "not_found" or st == "no_window":
            label = scope.target_app.title()
            ws_note = f" on workspace {scope.workspace_number}" if scope.workspace_number else ""
            if res.get("backgroundOnly"):
                msg = f"{label} is running only in the background with no open window{ws_note}. Want me to open it?"
            else:
                msg = f"I couldn't find an open {label} window{ws_note}. Want me to open {label}?"
            return LocalRouteOutcome(True, msg, res)
        if st == "ambiguous":
            opts = [o["label"] for o in res.get("options", [])[:4]]
            return LocalRouteOutcome(True, "Which one? " + ", ".join(opts) + ".", res)
        if st == "blocked":
            return LocalRouteOutcome(True, f"{scope.target_app.title()} has a blocking modal dialog open.", res)
        return LocalRouteOutcome(True, res.get("message") or f"Couldn't switch to {scope.target_app} ({st}).", res)

    def _local_switch_tab(self, scope: ActionScope, token: CancelToken) -> Optional[LocalRouteOutcome]:
        if not self.allow_desktop_control:
            return LocalRouteOutcome(True, "Desktop control is currently turned off.", {"status": "denied"})
        if not self.allow_browser_bridge or not self.bridge.browser_connected:
            if self.bridge.desktop_connected or self.native_desktop is not None:
                win_res = self.switch_to_application(
                    app_query=scope.target_app or "chrome",
                    workspace_number=scope.workspace_number,
                    turn_id=scope.turn_id,
                    token=token,
                )
                status = win_res.get("status")
                if status in ("not_found", "no_window"):
                    return LocalRouteOutcome(
                        True,
                        "I couldn't find an existing Chrome window, so I won't open a duplicate.",
                        win_res,
                    )
                if status == "ambiguous":
                    options = [item["label"] for item in win_res.get("options", [])[:4]]
                    return LocalRouteOutcome(
                        True,
                        "Which existing Chrome window should I use? " + ", ".join(options) + ".",
                        win_res,
                    )
                if status not in ("verified", "already_active"):
                    log.warning("Could not focus Chrome before visual tab fallback: %s", win_res)
            return None

        res = self.switch_to_tab_by_query(
            site=scope.target_site,
            title_hint=scope.target_site,
            turn_id=scope.turn_id,
            token=token,
        )
        st = res.get("status")
        if st in ("verified", "already_active"):
            return LocalRouteOutcome(True, "", res, silent=True)
        if st == "ambiguous":
            opts = [o["label"] for o in res.get("options", [])[:4]]
            return LocalRouteOutcome(True, "Found multiple matching tabs — which one? " + ", ".join(opts) + ".", res)
        return LocalRouteOutcome(True, res.get("message") or f"Could not switch to {scope.target_site} tab ({st}).", res)

    def _local_workspace_nav(self, scope: ActionScope, token: CancelToken) -> LocalRouteOutcome:
        if not self.allow_desktop_control:
            return LocalRouteOutcome(True, "Desktop control is currently turned off.", {"status": "denied"})
        lower = scope.trusted_text.lower()
        snap, err = self._fresh_snapshot(token)
        if snap is None:
            return LocalRouteOutcome(True, err or "Desktop service is unavailable.", {"status": "unavailable"})

        if "move" in lower and scope.workspace_number is not None:
            handle = None
            if scope.target_app:
                hint, cands = resolve_window_candidates(snap, app_query=scope.target_app)
                if hint in ("unique", "already_active") and cands:
                    handle = cands[0].id
                elif hint == "ambiguous":
                    opts = [self.bridge.state.redact_window(scope.turn_id, w)["label"] for w in cands[:4]]
                    return LocalRouteOutcome(True, "Which window should I move? " + ", ".join(opts) + ".", {"status": "ambiguous"})
            else:
                handle = snap.focus
            if not handle:
                return LocalRouteOutcome(True, "Couldn't identify which window to move.", {"status": "not_found"})
            follow = "follow" in lower or "with me" in lower or "switch with" in lower
            res = self.move_window_to_workspace(handle=handle, number=scope.workspace_number, follow=follow, token=token)
            if res.get("status") == "verified":
                return LocalRouteOutcome(True, "", res, silent=True)
            return LocalRouteOutcome(True, res.get("message") or f"Could not move window ({res.get('status')}).", res)

        if "previous" in lower:
            if not snap.previous_ws:
                return LocalRouteOutcome(True, "No previous workspace recorded yet.", {"status": "not_found"})
            prev = snap.workspace_by_id(snap.previous_ws)
            if not prev:
                return LocalRouteOutcome(True, "The previous workspace no longer exists.", {"status": "not_found"})
            res = self.switch_workspace(prev.number, token=token)
            return LocalRouteOutcome(True, "" if res.get("status") == "verified" else res.get("message", ""), res, silent=(res.get("status") == "verified"))

        if scope.workspace_number is not None:
            res = self.switch_workspace(scope.workspace_number, token=token)
            if res.get("status") in ("verified", "already_active"):
                return LocalRouteOutcome(True, "", res, silent=True)
            return LocalRouteOutcome(True, res.get("message") or f"Workspace {scope.workspace_number} does not exist.", res)

        return LocalRouteOutcome(True, "Which workspace number should I switch to?", {"status": "ambiguous"})

    def _local_create_workspace(self, token: CancelToken) -> LocalRouteOutcome:
        if not self.allow_desktop_control:
            return LocalRouteOutcome(True, "Desktop control is currently turned off.", {"status": "denied"})
        res = self.create_workspace(token=token)
        if res.get("status") == "verified":
            return LocalRouteOutcome(True, f"Created workspace {res.get('workspace')}.", res)
        return LocalRouteOutcome(True, res.get("message") or "Could not create workspace.", res)

    def _local_open_app(self, scope: ActionScope, token: CancelToken) -> LocalRouteOutcome:
        if not self.allow_desktop_control:
            return LocalRouteOutcome(True, "Desktop control is currently turned off.", {"status": "denied"})
        res = self.open_application(scope.target_app, workspace_number=scope.workspace_number, token=token)
        st = res.get("status")
        if st in ("verified", "already_active"):
            return LocalRouteOutcome(True, "", res, silent=True)
        return LocalRouteOutcome(True, res.get("message") or f"Could not open {scope.target_app} ({st}).", res)

    def _local_open_new_window(self, scope: ActionScope, token: CancelToken) -> LocalRouteOutcome:
        if not self.allow_desktop_control:
            return LocalRouteOutcome(True, "Desktop control is currently turned off.", {"status": "denied"})
        res = self.open_new_window(scope.target_app, workspace_number=scope.workspace_number, token=token)
        st = res.get("status")
        if st == "verified":
            return LocalRouteOutcome(True, "", res, silent=True)
        return LocalRouteOutcome(True, res.get("message") or f"Could not open a new {scope.target_app} window ({st}).", res)

    # ------------------------------------------------------------------
    # Core typed desktop & browser operations shared by local & Gemini calls
    # ------------------------------------------------------------------
    def activate_handle_verified(
        self,
        handle: str,
        *,
        expected_app_id: Optional[str],
        token: Optional[CancelToken],
        allow_reresolve_on_stale: bool = True,
    ) -> Dict[str, Any]:
        if not self.bridge.desktop_connected and self.native_desktop is not None:
            return self.native_desktop.activate_window(handle)
        snap = self.bridge.state.get()
        epoch = snap.epoch if snap else ""
        res = self.bridge.request_desktop(
            "activate_window",
            {"handle": handle, "epoch": epoch, "expectedAppId": expected_app_id},
            timeout_sec=2.0,
            cancel_token=token,
        )
        # Allow exactly one read-only re-resolution on stale epoch while preserving exact expected_app_id
        if res.get("status") == "stale" and allow_reresolve_on_stale and expected_app_id:
            snap2 = self.bridge.refresh_snapshot(cancel_token=token)
            if snap2:
                hint, cands = resolve_window_candidates(snap2, app_ids=[expected_app_id])
                if hint in ("unique", "already_active") and cands:
                    return self.bridge.request_desktop(
                        "activate_window",
                        {"handle": cands[0].id, "epoch": snap2.epoch, "expectedAppId": expected_app_id},
                        timeout_sec=2.0,
                        cancel_token=token,
                    )
        return res

    def switch_to_application(
        self,
        *,
        app_query: str,
        workspace_number: Optional[int] = None,
        title_hint: str = "",
        prefer_previous_within_app: bool = False,
        turn_id: str = "",
        token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        snap, err = self._fresh_snapshot(token)
        if snap is None:
            return {"status": "unavailable", "message": err or "Desktop service unavailable."}

        linked_handle = None
        if self.task_manager is not None:
            active_task = self.task_manager.get_active_task()
            if active_task and isinstance(active_task.app_context, dict):
                linked_handle = active_task.app_context.get("window_handle")

        hint, cands = resolve_window_candidates(
            snap,
            app_query=app_query,
            workspace_number=workspace_number,
            title_hint=title_hint,
            linked_handle=linked_handle,
            prefer_previous_within_app=prefer_previous_within_app,
        )
        if hint == "already_active" and cands:
            w = cands[0]
            return {"status": "already_active", "operation": "switch", "workspace": w.ws_number, "createdWindows": 0, "candidate": self.bridge.state.assign_candidate_ref(turn_id, w.id)}
        if hint == "unique" and cands:
            w = cands[0]
            res = self.activate_handle_verified(w.id, expected_app_id=w.app_id, token=token)
            res["candidate"] = self.bridge.state.assign_candidate_ref(turn_id, w.id)
            return res
        if hint == "ambiguous":
            opts = [self.bridge.state.redact_window(turn_id, w) for w in cands[:5]]
            return {"status": "ambiguous", "options": [{"ref": o["candidate"], "label": o["label"], "workspace": o["workspace"]} for o in opts], "createdWindows": 0}
        if hint == "starting":
            return {"status": "no_window", "starting": True, "message": f"{app_query} is currently starting; wait for its window.", "createdWindows": 0}
        if hint == "background_only":
            return {"status": "no_window", "backgroundOnly": True, "message": f"{app_query} has only a background process without a window.", "createdWindows": 0}
        if hint == "provisional":
            return {"status": "not_found", "provisional": True, "message": "Window identity is still resolving.", "createdWindows": 0}
        return {"status": "not_found", "message": f"No accessible window found for {app_query!r}.", "createdWindows": 0}

    def switch_workspace(self, number: int, *, token: Optional[CancelToken] = None) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        if not self.bridge.desktop_connected:
            if self.native_desktop is not None:
                return self.native_desktop.switch_workspace(int(number))
            return {"status": "unavailable", "message": "Desktop service unavailable."}
        snap = self.bridge.state.get()
        epoch = snap.epoch if snap else ""
        return self.bridge.request_desktop(
            "switch_workspace",
            {"number": int(number), "epoch": epoch},
            timeout_sec=1.5,
            cancel_token=token,
        )

    def create_workspace(self, *, token: Optional[CancelToken] = None) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        if not self.bridge.desktop_connected:
            return {"status": "unavailable", "message": "Desktop service unavailable."}
        snap = self.bridge.state.get()
        epoch = snap.epoch if snap else ""
        return self.bridge.request_desktop("create_workspace", {"epoch": epoch}, timeout_sec=1.5, cancel_token=token)

    def move_window_to_workspace(
        self,
        *,
        handle: str,
        number: int,
        follow: bool = False,
        token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        if not self.bridge.desktop_connected:
            if self.native_desktop is not None:
                return self.native_desktop.move_window_to_workspace(handle, int(number), follow=follow)
            return {"status": "unavailable", "message": "Desktop service unavailable."}
        snap = self.bridge.state.get()
        epoch = snap.epoch if snap else ""
        return self.bridge.request_desktop(
            "move_window",
            {"handle": handle, "number": int(number), "follow": bool(follow), "epoch": epoch},
            timeout_sec=1.8,
            cancel_token=token,
        )

    def open_application(
        self,
        app_query: str,
        *,
        workspace_number: Optional[int] = None,
        token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        """Opens means focus an existing window first; launch once ONLY if fresh inventory proves absence."""
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        snap, err = self._fresh_snapshot(token)
        if snap is None:
            return {"status": "unavailable", "message": err or "Desktop service unavailable."}

        hint, cands = resolve_window_candidates(snap, app_query=app_query, workspace_number=workspace_number)
        if hint in ("unique", "already_active") and cands:
            return self.activate_handle_verified(cands[0].id, expected_app_id=cands[0].app_id, token=token)
        if hint == "ambiguous" and cands:
            return self.activate_handle_verified(cands[0].id, expected_app_id=cands[0].app_id, token=token)
        if hint == "starting":
            return {"status": "no_window", "starting": True, "message": f"{app_query} is already starting.", "createdWindows": 0}

        desktop_id = resolve_launchable_desktop_id(app_query)
        if not desktop_id:
            return {"status": "unsupported", "message": f"Application {app_query!r} is not an installed allowlisted desktop entry."}

        # Record eligible window set before single launch
        before_ids = {w.id for w in snap.windows}
        subprocess.Popen(
            ["gtk-launch", desktop_id[:-8] if desktop_id.endswith(".desktop") else desktop_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        # Observe bounded window emergence without blind re-launch
        target_ids_lower = {desktop_id.lower()}
        end = token.deadline if (token and token.deadline > 0) else 0.0
        import time
        wait_until = min(time.monotonic() + 5.0, end) if end > 0 else (time.monotonic() + 5.0)
        while time.monotonic() < wait_until:
            if token and token.is_cancelled():
                return {"status": "interrupted"}
            time.sleep(0.25)
            if self.bridge.desktop_connected:
                snap2 = self.bridge.refresh_snapshot(cancel_token=token)
            elif self.native_desktop is not None:
                try:
                    snap2 = self.native_desktop.snapshot()
                except RuntimeError:
                    snap2 = None
                if snap2 is not None:
                    self.bridge.state.update(snap2)
            else:
                snap2 = None
            if snap2:
                new_wins = [
                    w for w in snap2.windows
                    if w.id not in before_ids and not w.is_modal and (w.app_id or "").lower() in target_ids_lower
                ]
                if len(new_wins) == 1:
                    w0 = new_wins[0]
                    if not w0.focused:
                        time.sleep(0.35)
                        if self.bridge.desktop_connected:
                            snap3 = self.bridge.refresh_snapshot(cancel_token=token)
                        elif self.native_desktop is not None:
                            try:
                                snap3 = self.native_desktop.snapshot()
                            except RuntimeError:
                                snap3 = None
                            if snap3 is not None:
                                self.bridge.state.update(snap3)
                        else:
                            snap3 = None
                        w_now = snap3.window_by_id(w0.id) if snap3 else None
                        if w_now and not w_now.focused:
                            self.activate_handle_verified(w_now.id, expected_app_id=desktop_id, token=token)
                            if self.bridge.desktop_connected:
                                snap3 = self.bridge.refresh_snapshot(cancel_token=token) or snap3
                            elif self.native_desktop is not None:
                                try:
                                    snap3 = self.native_desktop.snapshot()
                                except RuntimeError:
                                    pass
                                else:
                                    self.bridge.state.update(snap3)
                            w_now = snap3.window_by_id(w0.id) if snap3 else None
                        if w_now:
                            w0 = w_now
                    return {
                        "status": "verified",
                        "operation": "open_application",
                        "appId": desktop_id,
                        "handle": w0.id,
                        "workspace": w0.ws_number,
                        "createdWindows": 1,
                    }
                if len(new_wins) > 1:
                    return {"status": "outcome_unknown", "createdWindows": len(new_wins)}
        return {"status": "outcome_unknown", "message": f"Launched {desktop_id}, awaiting window emergence.", "createdWindows": 0}

    def open_new_window(
        self,
        app_query: str,
        *,
        workspace_number: Optional[int] = None,
        token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        if not self.bridge.desktop_connected:
            if self.native_desktop is not None:
                return {
                    "status": "unavailable",
                    "message": "Creating a new application window requires the GNOME Shell bridge.",
                }
            return {"status": "unavailable", "message": "Desktop service unavailable."}
        snap = self.bridge.state.get()
        desktop_id = resolve_launchable_desktop_id(app_query)
        if not desktop_id:
            return {"status": "not_found", "message": f"Allowlisted desktop app {app_query!r} not found."}
        return self.bridge.request_desktop(
            "open_new_window",
            {
                "appId": desktop_id,
                "workspace": workspace_number,
                "epoch": snap.epoch if snap else "",
            },
            timeout_sec=3.5,
            cancel_token=token,
        )

    def _switch_by_window_title(self, site: str, token: Optional[CancelToken]) -> Optional[Dict[str, Any]]:
        word = re.sub(r"^(?:www\.)?([^./]+).*$", r"\1", (site or "").lower().strip())
        if len(word) < 3:
            return None
        snap, _err = self._fresh_snapshot(token)
        if snap is None:
            return None
        hits = [w for w in snap.windows
                if any(b in ((w.app_id or "") + " " + w.wm_class).lower() for b in ("chrome", "chromium"))
                and word in (w.title or "").lower()]
        if len(hits) != 1:
            return None
        res = self.activate_handle_verified(hits[0].id, expected_app_id=hits[0].app_id, token=token)
        if res.get("status") in ("verified", "already_active"):
            res = {**res, "method": "window_title_fallback",
                   "message": f"Focused the Chrome window showing {word}."}
        return res

    def switch_to_tab_by_query(
        self,
        *,
        site: str = "",
        title_hint: str = "",
        profile_alias: str = "",
        turn_id: str = "",
        token: Optional[CancelToken] = None,
    ) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        if not self.allow_browser_bridge or not self.bridge.browser_connected:
            return {"status": "unavailable", "message": "I can switch to Chrome, but I can't check its hidden tabs without the Chrome tab bridge."}

        tabs = self.bridge.browser.query_tabs(site=site, title_hint=title_hint, profile_alias=profile_alias, limit=5)
        if not tabs:
            # The bridge can miss tabs (another profile, a window it has not reported yet). A
            # Chrome window whose title shows the site means its front tab is the one wanted.
            fallback = self._switch_by_window_title(site or title_hint, token)
            if fallback is not None:
                return fallback
            return {"status": "not_found", "message": f"No open browser tab matched {site or title_hint!r}."}
        if len(tabs) > 1:
            return {
                "status": "ambiguous",
                "options": [
                    {
                        "ref": t.ref,
                        "label": f"{t.title or t.hostname} (profile {t.profile_alias}, window {t.window_id})",
                    }
                    for t in tabs
                ],
            }
        return self.activate_tab(tabs[0], token=token)

    def activate_tab(self, tab: BrowserTabInfo, *, token: Optional[CancelToken] = None) -> Dict[str, Any]:
        if not self.allow_desktop_control:
            return {"status": "denied", "message": "Desktop control is disabled."}
        # Restore minimized Chrome window + verify tab & window focus cleanly
        res = self.bridge.request_browser(
            tab.profile_id,
            "activate_tab",
            {"windowId": tab.window_id, "tabId": tab.tab_id, "epoch": tab.epoch},
            timeout_sec=2.0,
            cancel_token=token,
        )
        gnome_handle = self.bridge.browser.get_verified_gnome_window(tab.profile_id, tab.window_id)
        if res.get("status") in ("verified", "partial_focus_denied") and gnome_handle:
            # Verify foreground through GNOME Shell native window path when Wayland denies window.update focus
            win_res = self.activate_handle_verified(gnome_handle, expected_app_id=None, token=token)
            if win_res.get("status") in ("verified", "already_active"):
                return {
                    "status": "verified",
                    "operation": "switch_tab",
                    "tabRef": tab.ref,
                    "workspace": win_res.get("workspace"),
                    "createdWindows": 0,
                }
            return {
                "status": "partial" if res.get("status") == "partial_focus_denied" else win_res.get("status", "timeout"),
                "message": "Tab activated inside Chrome, but GNOME window focus could not be verified.",
                "tabRef": tab.ref,
            }
        return res
