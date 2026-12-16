"""Bounded AT-SPI2 dynamic UI target locator for visible cursor automation (no hardcoded coords)."""

from __future__ import annotations

import time
from typing import Optional, Tuple

try:
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi

    _HAS_ATSPI = True
except Exception:
    Atspi = None
    _HAS_ATSPI = False


def _node_center(acc: object) -> Optional[Tuple[float, float]]:
    if not _HAS_ATSPI or acc is None:
        return None
    try:
        comp = acc.get_component_iface()
        if comp is None:
            return None
        ext = comp.get_extents(Atspi.CoordType.SCREEN)
        if ext.width <= 1 or ext.height <= 1 or ext.x < 0 or ext.y < 0:
            return None
        return (ext.x + ext.width * 0.5, ext.y + ext.height * 0.5)
    except Exception:
        return None


def _search_tree(
    node: object,
    *,
    name_tokens: Tuple[str, ...],
    roles: Tuple[str, ...],
    deadline: float,
    max_depth: int,
    depth: int = 0,
) -> Optional[Tuple[float, float]]:
    if depth > max_depth or time.monotonic() > deadline or node is None:
        return None
    try:
        name = (node.get_name() or "").strip().lower()
        role = (node.get_role_name() or "").strip().lower()
        if name and any(tok in name for tok in name_tokens):
            if not roles or any(r in role for r in roles):
                pt = _node_center(node)
                if pt is not None:
                    return pt
        count = min(node.get_child_count(), 60)
        for i in range(count):
            if time.monotonic() > deadline:
                break
            child = node.get_child_at_index(i)
            hit = _search_tree(
                child,
                name_tokens=name_tokens,
                roles=roles,
                deadline=deadline,
                max_depth=max_depth,
                depth=depth + 1,
            )
            if hit is not None:
                return hit
    except Exception:
        return None
    return None


def find_accessible_target(
    app_tokens: Tuple[str, ...],
    name_tokens: Tuple[str, ...],
    *,
    roles: Tuple[str, ...] = (),
    timeout_sec: float = 0.55,
    max_depth: int = 9,
) -> Optional[Tuple[float, float]]:
    """Finds screen (x, y) center of a matching AT-SPI2 UI element within a strict time budget."""
    if not _HAS_ATSPI:
        return None
    deadline = time.monotonic() + timeout_sec
    try:
        desktop = Atspi.get_desktop(0)
        n_apps = desktop.get_child_count()
        for i in range(n_apps):
            if time.monotonic() > deadline:
                break
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            aname = (app.get_name() or "").strip().lower()
            if app_tokens and not any(t in aname for t in app_tokens):
                continue
            hit = _search_tree(
                app,
                name_tokens=name_tokens,
                roles=roles,
                deadline=deadline,
                max_depth=max_depth,
            )
            if hit is not None:
                return hit
    except Exception:
        return None
    return None


def find_chrome_new_tab_button() -> Optional[Tuple[float, float]]:
    return find_accessible_target(
        app_tokens=("chrome", "chromium"),
        name_tokens=("new tab",),
        roles=("push button", "button"),
        timeout_sec=0.45,
        max_depth=10,
    )


def find_chrome_address_bar() -> Optional[Tuple[float, float]]:
    return find_accessible_target(
        app_tokens=("chrome", "chromium"),
        name_tokens=("address and search bar", "address bar"),
        roles=("text", "entry", "combo"),
        timeout_sec=0.45,
        max_depth=10,
    )


def find_gnome_search_result(app_name: str) -> Optional[Tuple[float, float]]:
    q = " ".join((app_name or "").strip().lower().split())
    if not q:
        return None
    return find_accessible_target(
        app_tokens=("gnome-shell",),
        name_tokens=(q,),
        roles=("push button", "button", "list item"),
        timeout_sec=0.50,
        max_depth=10,
    )
