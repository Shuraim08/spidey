"""Desktop topology state, allowlisted application IDs, and deterministic candidate resolution."""

from __future__ import annotations

import configparser
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


# Allowlisted .desktop application stems/IDs resolved strictly without PATH arbitrary fallback.
APP_ALLOWLIST: Dict[str, List[str]] = {
    "chrome": ["google-chrome.desktop", "chromium.desktop", "chromium_chromium.desktop", "com.google.Chrome.desktop"],
    "google chrome": ["google-chrome.desktop", "com.google.Chrome.desktop"],
    "chromium": ["chromium.desktop", "chromium_chromium.desktop"],
    "firefox": ["firefox.desktop", "firefox_firefox.desktop", "org.mozilla.firefox.desktop"],
    "terminal": ["org.gnome.Terminal.desktop", "org.gnome.Console.desktop", "gnome-terminal.desktop"],
    "console": ["org.gnome.Console.desktop", "org.gnome.Terminal.desktop"],
    "files": ["org.gnome.Nautilus.desktop", "nautilus.desktop"],
    "nautilus": ["org.gnome.Nautilus.desktop", "nautilus.desktop"],
    "file manager": ["org.gnome.Nautilus.desktop", "nautilus.desktop"],
    "settings": ["org.gnome.Settings.desktop", "gnome-control-center.desktop"],
    "calculator": ["org.gnome.Calculator.desktop", "gnome-calculator.desktop"],
    "text editor": ["org.gnome.TextEditor.desktop", "org.gnome.gedit.desktop"],
    "editor": ["org.gnome.TextEditor.desktop", "code.desktop"],
    "vs code": ["code.desktop", "code_code.desktop"],
    "vscode": ["code.desktop", "code_code.desktop"],
    "code": ["code.desktop", "code_code.desktop"],
    "spotify": ["spotify.desktop", "com.spotify.Client.desktop"],
    "antigravity": ["antigravity_antigravity.desktop", "antigravity-ide-snap_antigravity-ide.desktop"],
    "google antigravity": ["antigravity_antigravity.desktop", "antigravity-ide-snap_antigravity-ide.desktop"],
    "libreoffice": ["libreoffice-startcenter.desktop", "libreoffice-writer.desktop", "libreoffice-calc.desktop"],
    "writer": ["libreoffice-writer.desktop"],
    "calc": ["libreoffice-calc.desktop"],
}

TERMINAL_DESKTOP_IDS = frozenset({
    "org.gnome.Terminal.desktop",
    "org.gnome.Console.desktop",
    "gnome-terminal.desktop",
    "kgx.desktop",
    "xterm.desktop",
    "alacritty.desktop",
    "kitty.desktop",
})

DESKTOP_APP_DIRS = (
    Path.home() / ".local/share/applications",
    Path("/usr/share/applications"),
    Path("/var/lib/snapd/desktop/applications"),
    Path("/var/lib/flatpak/exports/share/applications"),
    Path.home() / ".local/share/flatpak/exports/share/applications",
)


def normalize_desktop_id(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if s.endswith(".desktop"):
        return s
    return f"{s}.desktop"


def installed_desktop_entries() -> Dict[str, Tuple[Path, str]]:
    """Returns {desktop_id: (path, display_name_lower)} for installed .desktop entries."""
    out: Dict[str, Tuple[Path, str]] = {}
    for d in DESKTOP_APP_DIRS:
        if not d.is_dir():
            continue
        for f in d.glob("*.desktop"):
            did = f.name
            if did in out:
                continue
            disp_name = f.stem.lower()
            try:
                cp = configparser.ConfigParser(interpolation=None)
                cp.read(f, encoding="utf-8")
                if cp.has_section("Desktop Entry"):
                    if cp.getboolean("Desktop Entry", "NoDisplay", fallback=False):
                        continue
                    name = cp.get("Desktop Entry", "Name", fallback="").strip().lower()
                    if name:
                        disp_name = name
            except Exception:
                pass
            out[did] = (f, disp_name)
    return out


def resolve_allowlisted_app_ids(app_query: str, *, allow_installed_exact: bool = True) -> List[str]:
    """Resolves a natural app query into exact allowlisted .desktop IDs (never arbitrary executables)."""
    q = " ".join(app_query.strip().lower().split())
    if not q:
        return []

    installed = installed_desktop_entries()
    ordered: List[str] = []

    if q.endswith(".desktop"):
        ordered.append(q)

    # Exact alias match first, then word-token match against allowlist aliases
    if q in APP_ALLOWLIST:
        ordered.extend(APP_ALLOWLIST[q])
    else:
        for alias, ids in APP_ALLOWLIST.items():
            if q == alias or f" {alias} " in f" {q} ":
                for cid in ids:
                    if cid not in ordered:
                        ordered.append(cid)

    # Strict exact desktop ID / exact Desktop Entry Name match (only from .desktop inventory)
    if allow_installed_exact:
        for did, (_p, disp_name) in installed.items():
            stem = did[:-8].lower() if did.endswith(".desktop") else did.lower()
            if q == did.lower() or q == stem or q == disp_name:
                if did not in ordered:
                    ordered.append(did)
        # Word-token / substring fallback across installed .desktop entries (any installed Ubuntu app)
        if not ordered and len(q) >= 2:
            for did, (_p, disp_name) in installed.items():
                stem = did[:-8].lower() if did.endswith(".desktop") else did.lower()
                if f" {q} " in f" {disp_name} " or q in stem.split("."):
                    if did not in ordered:
                        ordered.append(did)
            if not ordered:
                for did, (_p, disp_name) in installed.items():
                    stem = did[:-8].lower() if did.endswith(".desktop") else did.lower()
                    if q in disp_name or q in stem:
                        if did not in ordered:
                            ordered.append(did)

    # Prioritize installed IDs first while preserving known alias IDs for running Shell window matching
    present = [did for did in ordered if did in installed]
    remaining = [did for did in ordered if did not in installed]
    return present + remaining


def resolve_launchable_desktop_id(app_query: str) -> Optional[str]:
    """Returns a single verified installed .desktop ID ready for gtk-launch, or None."""
    installed = installed_desktop_entries()
    for did in resolve_allowlisted_app_ids(app_query, allow_installed_exact=True):
        if did in installed:
            return did
    return None


@dataclass(frozen=True)
class WorkspaceInfo:
    id: str
    number: int
    active: bool = False
    window_count: int = 0


@dataclass(frozen=True)
class MonitorInfo:
    index: int
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    primary: bool = False


@dataclass(frozen=True)
class RunningAppInfo:
    app_id: str
    name: str
    state: str  # running | starting
    window_count: int
    background_only: bool
    can_open_new_window: bool


@dataclass(frozen=True)
class WindowInfo:
    id: str
    app_id: Optional[str]
    provisional: bool
    wm_class: str
    title: str
    ws: Optional[str]
    ws_number: int
    monitor: int
    minimized: bool
    maximized: bool
    sticky: bool
    focused: bool
    has_modal: bool
    is_modal: bool
    transient_parent: Optional[str]
    recent_rank: int


@dataclass
class DesktopSnapshot:
    v: int
    epoch: str
    topology_revision: int
    title_revision: int
    observed_mono_ms: int
    locked: bool
    active_ws: Optional[str]
    active_ws_number: int
    previous_ws: Optional[str]
    focus: Optional[str]
    previous_window: Optional[str]
    dynamic_workspaces: bool
    workspaces_only_on_primary: bool
    monitors: List[MonitorInfo] = field(default_factory=list)
    workspaces: List[WorkspaceInfo] = field(default_factory=list)
    windows: List[WindowInfo] = field(default_factory=list)
    running_apps: List[RunningAppInfo] = field(default_factory=list)
    last_window_by_app: Dict[str, str] = field(default_factory=dict)
    received_at_mono: float = field(default_factory=time.monotonic)

    @classmethod
    def from_wire(cls, raw: Dict[str, Any]) -> "DesktopSnapshot":
        return cls(
            v=int(raw.get("v", 1)),
            epoch=str(raw.get("epoch", "")),
            topology_revision=int(raw.get("topologyRevision", 0)),
            title_revision=int(raw.get("titleRevision", 0)),
            observed_mono_ms=int(raw.get("observedMonoMs", 0)),
            locked=bool(raw.get("locked", False)),
            active_ws=raw.get("activeWs"),
            active_ws_number=int(raw.get("activeWsNumber", 0)),
            previous_ws=raw.get("previousWs"),
            focus=raw.get("focus"),
            previous_window=raw.get("previousWindow"),
            dynamic_workspaces=bool(raw.get("dynamicWorkspaces", True)),
            workspaces_only_on_primary=bool(raw.get("workspacesOnlyOnPrimary", True)),
            monitors=[
                MonitorInfo(
                    index=int(m.get("index", 0)),
                    x=int(m.get("x", 0)),
                    y=int(m.get("y", 0)),
                    width=int(m.get("width", 1920)),
                    height=int(m.get("height", 1080)),
                    scale=float(m.get("scale", 1.0)),
                    primary=bool(m.get("primary", False)),
                )
                for m in raw.get("monitors", [])
            ],
            workspaces=[
                WorkspaceInfo(
                    id=str(w["id"]),
                    number=int(w["number"]),
                    active=bool(w.get("active", False)),
                    window_count=int(w.get("windowCount", 0)),
                )
                for w in raw.get("workspaces", [])
            ],
            windows=[
                WindowInfo(
                    id=str(win["id"]),
                    app_id=win.get("appId"),
                    provisional=bool(win.get("provisional", False)),
                    wm_class=str(win.get("wmClass", "")),
                    title=str(win.get("title", "")),
                    ws=win.get("ws"),
                    ws_number=int(win.get("wsNumber", 0)),
                    monitor=int(win.get("monitor", 0)),
                    minimized=bool(win.get("minimized", False)),
                    maximized=bool(win.get("maximized", False)),
                    sticky=bool(win.get("sticky", False)),
                    focused=bool(win.get("focused", False)),
                    has_modal=bool(win.get("hasModal", False)),
                    is_modal=bool(win.get("isModal", False)),
                    transient_parent=win.get("transientParent"),
                    recent_rank=int(win.get("recentRank", 999)),
                )
                for win in raw.get("windows", [])
            ],
            running_apps=[
                RunningAppInfo(
                    app_id=str(a["appId"]),
                    name=str(a.get("name", a["appId"])),
                    state=str(a.get("state", "running")),
                    window_count=int(a.get("windowCount", 0)),
                    background_only=bool(a.get("backgroundOnly", False)),
                    can_open_new_window=bool(a.get("canOpenNewWindow", False)),
                )
                for a in raw.get("runningApps", [])
            ],
            last_window_by_app=dict(raw.get("lastWindowByApp") or {}),
        )

    def window_by_id(self, handle: str) -> Optional[WindowInfo]:
        for w in self.windows:
            if w.id == handle:
                return w
        return None

    def workspace_by_number(self, number: int) -> Optional[WorkspaceInfo]:
        for ws in self.workspaces:
            if ws.number == number:
                return ws
        return None

    def workspace_by_id(self, ws_id: str) -> Optional[WorkspaceInfo]:
        for ws in self.workspaces:
            if ws.id == ws_id:
                return ws
        return None


class DesktopStateCache:
    """Maintains latest verified snapshot + per-turn opaque candidate aliases (never leaking raw titles)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._snapshot: Optional[DesktopSnapshot] = None
        self._turn_aliases: Dict[str, Dict[str, str]] = {}  # turn_id -> {ref: handle}
        self._reverse_aliases: Dict[str, Dict[str, str]] = {}  # turn_id -> {handle: ref}

    def update(self, snap: DesktopSnapshot) -> None:
        with self._lock:
            self._snapshot = snap

    def get(self) -> Optional[DesktopSnapshot]:
        with self._lock:
            return self._snapshot

    def assign_candidate_ref(self, turn_id: str, handle: str) -> str:
        with self._lock:
            fwd = self._turn_aliases.setdefault(turn_id, {})
            rev = self._reverse_aliases.setdefault(turn_id, {})
            if handle in rev:
                return rev[handle]
            idx = len(fwd)
            ref = chr(ord("A") + idx) if idx < 26 else f"C{idx + 1}"
            fwd[ref] = handle
            rev[handle] = ref
            # Keep only latest 16 turns
            if len(self._turn_aliases) > 16:
                oldest = next(iter(self._turn_aliases))
                if oldest != turn_id:
                    self._turn_aliases.pop(oldest, None)
                    self._reverse_aliases.pop(oldest, None)
            return ref

    def resolve_candidate_ref(self, turn_id: str, candidate: str) -> Optional[str]:
        with self._lock:
            snap = self._snapshot
            fwd = self._turn_aliases.get(turn_id, {})
            if candidate in fwd:
                return fwd[candidate]
            # Search recent turns only if epoch matches live snapshot
            for mapping in reversed(list(self._turn_aliases.values())):
                if candidate in mapping:
                    h = mapping[candidate]
                    if snap and h.startswith(f"{snap.epoch}:"):
                        return h
            # Allow opaque handle directly if it belongs to current epoch
            if snap and ":" in candidate and candidate.startswith(f"{snap.epoch}:"):
                return candidate
            return None

    def redact_window(self, turn_id: str, w: WindowInfo) -> Dict[str, Any]:
        ref = self.assign_candidate_ref(turn_id, w.id)
        label = (w.app_id or w.wm_class or "app").replace(".desktop", "")
        return {
            "candidate": ref,
            "app": w.app_id or w.wm_class or None,
            "label": f"{label} on desktop {w.ws_number}" + (" (minimized)" if w.minimized else ""),
            "workspace": w.ws_number,
            "minimized": w.minimized,
            "focused": w.focused,
            "hasModal": w.has_modal,
        }


def resolve_window_candidates(
    snap: DesktopSnapshot,
    *,
    app_query: str = "",
    app_ids: Optional[List[str]] = None,
    workspace_number: Optional[int] = None,
    title_hint: str = "",
    linked_handle: Optional[str] = None,
    prefer_previous_within_app: bool = False,
) -> Tuple[str, List[WindowInfo]]:
    """
    Deterministically ranks matching eligible windows without ever relaxing hard constraints.
    Returns (outcome_hint, ordered_candidates) where outcome_hint in
      {'unique', 'already_active', 'ambiguous', 'not_found', 'starting', 'background_only', 'provisional'}.
    """
    target_ids = list(app_ids or [])
    if app_query and not target_ids:
        target_ids = resolve_allowlisted_app_ids(app_query, allow_installed_exact=True)
    target_lower = {tid.lower() for tid in target_ids}
    target_stems = {tid[:-8].lower() if tid.endswith(".desktop") else tid.lower() for tid in target_ids}

    # Eligible top-level windows (exclude child modals unless queried explicitly)
    candidates: List[WindowInfo] = []
    has_provisional = False
    for w in snap.windows:
        if w.is_modal:
            continue
        if w.provisional and not target_lower:
            has_provisional = True
        if target_lower:
            aid = (w.app_id or "").lower()
            wmc = w.wm_class.lower()
            if aid in target_lower or (wmc and wmc in target_stems):
                candidates.append(w)
            elif w.provisional:
                has_provisional = True
        else:
            candidates.append(w)

    # Hard constraint 1: explicit workspace filter (NEVER silently relaxed)
    if workspace_number is not None:
        candidates = [w for w in candidates if w.sticky or w.ws_number == workspace_number]
        if not candidates:
            return "not_found", []

    # Hard constraint 2: explicit title/site tokens if provided alongside matches
    hint = title_hint.strip().lower()
    if hint and candidates:
        tokens = [t for t in hint.replace("-", " ").split() if len(t) >= 2]
        hinted = [w for w in candidates if all(tok in w.title.lower() for tok in tokens)]
        if hinted:
            candidates = hinted
        else:
            # Explicit title/site token failed to match any window
            return "not_found", []

    if not candidates:
        # Distinguish background-only / starting / provisional apps cleanly
        for ra in snap.running_apps:
            if not target_lower or ra.app_id.lower() in target_lower:
                if ra.state == "starting":
                    return "starting", []
                if ra.background_only:
                    return "background_only", []
        if has_provisional:
            return "provisional", []
        return "not_found", []

    if len(candidates) == 1:
        w = candidates[0]
        if w.focused and not w.minimized:
            return "already_active", [w]
        return "unique", [w]

    # Multi-window ranking:
    # 1) Explicit linked task handle
    if linked_handle:
        for w in candidates:
            if w.id == linked_handle:
                return ("already_active" if w.focused and not w.minimized else "unique"), [w]

    # 2) "Switch back to Chrome" while already in another Chrome window prefers previous non-focused window
    if prefer_previous_within_app:
        focused_in_app = any(w.focused for w in candidates)
        if focused_in_app:
            others = [w for w in candidates if not w.focused]
            if len(others) == 1:
                return "unique", others
            others.sort(key=lambda w: (0 if w.id == snap.previous_window else 1, w.recent_rank))
            if others and others[0].id == snap.previous_window:
                return "unique", others
            if len(others) >= 2 and others[0].recent_rank < others[1].recent_rank and others[0].recent_rank < 999:
                return "unique", others
            # Multiple remaining non-focused windows without previous or recency distinction -> ask once
            return "ambiguous", others
    elif workspace_number is None and not hint:
        # Generic "Switch to Chrome" is a clean no-op if a matching window is already focused
        for w in candidates:
            if w.focused and not w.minimized:
                return "already_active", [w]

    # 3) If previous_window is directly in candidates (e.g. "back to Chrome" from Workspace 3)
    if snap.previous_window:
        for w in candidates:
            if w.id == snap.previous_window:
                return "unique", [w]

    # 4) Ambiguous vs clear recency winner
    ordered = sorted(candidates, key=lambda w: (0 if w.focused else 1, w.recent_rank, w.ws_number))
    # Multiple same-app windows without explicit workspace/title/linked disambiguation -> ask once when >1 non-focused with tied/unknown recency or multiple distinct workspaces
    if workspace_number is None and not hint:
        if ordered[0].recent_rank < ordered[1].recent_rank and ordered[0].recent_rank < 999:
            return "unique", ordered
        return "ambiguous", ordered

    return "unique", ordered
