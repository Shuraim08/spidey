"""Royal Liquid Glass theme system with automatic GNOME Wayland light/dark adaptation."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable, Optional

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402


@dataclass(frozen=True)
class ThemePalette:
    name: str
    is_dark: bool
    bg_primary: str
    bg_surface: str
    bg_glass: str
    bg_glass_strong: str
    bg_input: str
    accent: str
    accent_muted: str
    text_primary: str
    text_secondary: str
    text_muted: str
    border_subtle: str
    border_accent: str
    button_bg: str
    button_hover: str
    button_active: str
    stop_bg: str
    stop_hover: str
    stop_border: str
    amber: str
    crimson: str


LIGHT_PALETTE = ThemePalette(
    name="light",
    is_dark=False,
    bg_primary="#F8F5EF",          # Warm ivory
    bg_surface="#FFFDFA",          # Soft white
    bg_glass="rgba(248, 245, 239, 236)",
    bg_glass_strong="rgba(255, 253, 250, 244)",
    bg_input="rgba(255, 253, 250, 235)",
    accent="#B59A72",              # Muted gold
    accent_muted="#D8C4A5",        # Champagne
    text_primary="#392E25",        # Espresso text
    text_secondary="#5C4C3F",
    text_muted="#8A7968",
    border_subtle="rgba(181, 154, 114, 92)",
    border_accent="rgba(181, 154, 114, 175)",
    button_bg="rgba(216, 196, 165, 68)",
    button_hover="rgba(216, 196, 165, 130)",
    button_active="rgba(181, 154, 114, 175)",
    stop_bg="rgba(185, 56, 48, 224)",
    stop_hover="rgba(205, 64, 54, 244)",
    stop_border="rgba(220, 110, 98, 160)",
    amber="#C2822A",
    crimson="#B93830",
)

DARK_PALETTE = ThemePalette(
    name="dark",
    is_dark=True,
    bg_primary="#161513",          # Deep charcoal
    bg_surface="#25231F",          # Warm graphite
    bg_glass="rgba(22, 21, 19, 236)",
    bg_glass_strong="rgba(37, 35, 31, 242)",
    bg_input="rgba(22, 21, 19, 225)",
    accent="#D8C4A5",              # Champagne highlights
    accent_muted="#B59A72",        # Muted gold
    text_primary="#F3ECE1",        # Ivory text
    text_secondary="#D8C4A5",
    text_muted="#9E9282",
    border_subtle="rgba(216, 196, 165, 62)",
    border_accent="rgba(216, 196, 165, 135)",
    button_bg="rgba(243, 236, 225, 22)",
    button_hover="rgba(216, 196, 165, 58)",
    button_active="rgba(181, 154, 114, 128)",
    stop_bg="rgba(192, 57, 43, 225)",
    stop_hover="rgba(214, 69, 55, 245)",
    stop_border="rgba(241, 148, 138, 135)",
    amber="#D99B43",
    crimson="#D96259",
)


def detect_gnome_dark_mode() -> bool:
    """Queries GNOME Wayland desktop appearance via XDG Settings portal or gsettings."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Settings",
            "ReadOne",
            GLib.Variant("(ss)", ("org.freedesktop.appearance", "color-scheme")),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            1000,
            None,
        )
        scheme = int(res.unpack()[0])
        if scheme == 1:
            return True
        if scheme == 2:
            return False
    except Exception:
        pass

    try:
        out = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if out.returncode == 0:
            val = out.stdout.strip().lower()
            if "dark" in val:
                return True
            if "light" in val or "default" in val:
                return False
    except Exception:
        pass
    return True


def resolve_palette(theme_mode: str = "auto") -> ThemePalette:
    mode = (theme_mode or "auto").strip().lower()
    if mode == "light":
        return LIGHT_PALETTE
    if mode == "dark":
        return DARK_PALETTE
    return DARK_PALETTE if detect_gnome_dark_mode() else LIGHT_PALETTE


class GnomeThemeWatcher:
    """Subscribes to XDG Settings portal color-scheme changes for live theme adaptation."""

    def __init__(self, on_changed: Callable[[bool], None]) -> None:
        self._on_changed = on_changed
        self._bus: Optional[Gio.DBusConnection] = None
        self._sub_id: Optional[int] = None

    def start(self) -> None:
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._sub_id = self._bus.signal_subscribe(
                "org.freedesktop.portal.Desktop",
                "org.freedesktop.portal.Settings",
                "SettingChanged",
                "/org/freedesktop/portal/desktop",
                None,
                Gio.DBusSignalFlags.NONE,
                self._handle_signal,
                None,
            )
        except Exception:
            self._bus = None
            self._sub_id = None

    def _handle_signal(self, _conn, _sender, _path, _iface, _signal, params, _user_data) -> None:
        try:
            ns, key, val = params.unpack()
            if ns == "org.freedesktop.appearance" and key == "color-scheme":
                self._on_changed(int(val) == 1)
        except Exception:
            pass

    def stop(self) -> None:
        if self._bus is not None and self._sub_id is not None:
            try:
                self._bus.signal_unsubscribe(self._sub_id)
            except Exception:
                pass
        self._sub_id = None
        self._bus = None


def build_theme_qss(pal: ThemePalette) -> str:
    """Builds the Royal Liquid Glass stylesheet for Pill, PiP, Orb, Drawer, and Dialogs."""
    return f"""
QWidget#SpideyRoot {{
    background: transparent;
    color: {pal.text_primary};
    font-family: "Ubuntu Sans", "Inter", "Cantarell", sans-serif;
}}
QCheckBox, QRadioButton, QGroupBox {{
    color: {pal.text_primary};
    font-size: 12px;
}}
QFrame#PillFrame {{
    background-color: {pal.bg_glass};
    border: 1px solid {pal.border_subtle};
    border-radius: 30px;
}}
QFrame#PipFrame {{
    background-color: {pal.bg_glass};
    border: 1px solid {pal.border_accent};
    border-radius: 26px;
}}
QFrame#OrbFrame {{
    background-color: {pal.bg_glass};
    border: 1px solid {pal.border_accent};
    border-radius: 36px;
}}
QFrame#DrawerFrame {{
    background-color: {pal.bg_glass_strong};
    border: 1px solid {pal.border_subtle};
    border-radius: 20px;
}}
QLabel#TitleLabel {{
    color: {pal.text_primary};
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.4px;
}}
QLabel#StatusLabel {{
    color: {pal.text_secondary};
    font-size: 11px;
    font-weight: 500;
}}
QLabel#MutedLabel {{
    color: {pal.text_muted};
    font-size: 11px;
}}
QPushButton.GlassBtn {{
    background-color: {pal.button_bg};
    color: {pal.text_primary};
    border: 1px solid {pal.border_subtle};
    border-radius: 17px;
    padding: 0px 11px;
    min-height: 34px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton.GlassBtn:hover {{
    background-color: {pal.button_hover};
    border-color: {pal.border_accent};
}}
QPushButton.GlassBtn:checked {{
    background-color: {pal.button_active};
    border-color: {pal.accent};
}}
QPushButton.CircleBtn {{
    background-color: {pal.button_bg};
    color: {pal.text_primary};
    border: 1px solid {pal.border_subtle};
    border-radius: 17px;
    padding: 0px;
    min-width: 34px;
    max-width: 34px;
    min-height: 34px;
    max-height: 34px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton.CircleBtn:hover {{
    background-color: {pal.button_hover};
    border-color: {pal.border_accent};
}}
QPushButton.CircleBtn:checked {{
    background-color: {pal.button_active};
    border-color: {pal.accent};
}}
QPushButton.MiniBtn {{
    background-color: {pal.button_bg};
    color: {pal.text_primary};
    border: 1px solid {pal.border_subtle};
    border-radius: 13px;
    padding: 0px;
    min-width: 26px;
    max-width: 26px;
    min-height: 26px;
    max-height: 26px;
    font-size: 11px;
    font-weight: 600;
}}
QPushButton.MiniBtn:hover {{
    background-color: {pal.button_hover};
    border-color: {pal.border_accent};
}}
QPushButton.MiniBtn:checked {{
    background-color: {pal.button_active};
    border-color: {pal.accent};
}}
QPushButton#StopBtn {{
    background-color: {pal.stop_bg};
    color: #FFFDFA;
    border: 1px solid {pal.stop_border};
    border-radius: 17px;
    padding: 0px 13px;
    min-height: 34px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.4px;
}}
QPushButton#StopBtn:hover {{
    background-color: {pal.stop_hover};
}}
QPushButton#MiniStopBtn {{
    background-color: {pal.stop_bg};
    color: #FFFDFA;
    border: 1px solid {pal.stop_border};
    border-radius: 13px;
    padding: 0px 10px;
    min-height: 26px;
    font-size: 10px;
    font-weight: 700;
}}
QPushButton#MiniStopBtn:hover {{
    background-color: {pal.stop_hover};
}}
QPushButton#ConnectBtn {{
    background-color: {"#D8C4A5" if pal.is_dark else "#8C7049"};
    color: {"#161513" if pal.is_dark else "#FFFDFA"};
    border: 1px solid {pal.border_accent};
    border-radius: 17px;
    padding: 0px 13px;
    min-height: 34px;
    font-size: 12px;
    font-weight: 700;
}}
QPushButton#ConnectBtn:hover {{
    background-color: {pal.accent_muted};
}}
QTextEdit#FeedView, QListWidget#HistoryList {{
    background-color: {pal.bg_input};
    color: {pal.text_primary};
    border: 1px solid {pal.border_subtle};
    border-radius: 12px;
    padding: 8px;
    font-size: 12px;
}}
QLineEdit#PromptInput, QLineEdit#SearchInput {{
    background-color: {pal.bg_input};
    color: {pal.text_primary};
    border: 1px solid {pal.border_subtle};
    border-radius: 12px;
    padding: 7px 11px;
    font-size: 12px;
}}
QLineEdit#PromptInput:focus, QLineEdit#SearchInput:focus {{
    border-color: {pal.accent};
}}
QLabel#PreviewThumb {{
    background-color: {pal.bg_input};
    border: 1px solid {pal.border_subtle};
    border-radius: 10px;
    color: {pal.text_muted};
    font-size: 11px;
}}
QDialog {{
    background-color: {pal.bg_primary};
    color: {pal.text_primary};
}}
QTabWidget::pane {{
    border: 1px solid {pal.border_subtle};
    border-radius: 10px;
    background-color: {pal.bg_surface};
}}
QTabBar::tab {{
    background-color: {pal.button_bg};
    color: {pal.text_secondary};
    padding: 7px 12px;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
    margin-right: 3px;
}}
QTabBar::tab:selected {{
    background-color: {pal.bg_surface};
    color: {pal.text_primary};
    font-weight: 700;
}}
"""
