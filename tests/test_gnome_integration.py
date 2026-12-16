"""Tests for GNOME Shell 46 top-panel extension, global 'spidey' CLI, IPC commands, and state file."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from PySide6 import QtWidgets

from ubuntu_sky.app import (
    EXTENSION_UUID,
    SpideyApp,
    get_state_file_path,
    is_gnome_extension_enabled,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_SRC = REPO_ROOT / "gnome_extension" / "spidey@local"
EXT_USER = Path.home() / ".local" / "share" / "gnome-shell" / "extensions" / "spidey@local"


def test_gnome_extension_files_and_menu_items_installed():
    for base in (EXT_SRC, EXT_USER):
        assert (base / "metadata.json").is_file()
        assert (base / "extension.js").is_file()
        assert (base / "stylesheet.css").is_file()
        for icon_name in (
            "spidey-offline-symbolic.svg",
            "spidey-idle-symbolic.svg",
            "spidey-listening-symbolic.svg",
            "spidey-speaking-symbolic.svg",
            "spidey-executing-symbolic.svg",
            "spidey-muted-symbolic.svg",
        ):
            assert (base / "icons" / icon_name).is_file()

    meta = json.loads((EXT_USER / "metadata.json").read_text(encoding="utf-8"))
    assert meta["uuid"] == EXTENSION_UUID
    assert "46" in meta["shell-version"]

    js = (EXT_USER / "extension.js").read_text(encoding="utf-8")
    for label in (
        "Open SPIDEY",
        "Start voice conversation",
        "Mute microphone",
        "Stop current task",
        "Conversation history",
        "Settings",
        "Quit SPIDEY",
    ):
        assert label in js


def test_extension_js_esm_syntax_valid():
    node = shutil.which("node")
    if node:
        res = subprocess.run([node, "--check", str(EXT_USER / "extension.js")], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr


def test_global_spidey_cli_installed():
    cli = shutil.which("spidey")
    assert cli is not None
    res = subprocess.run([cli, "--help"], capture_output=True, text=True, timeout=3)
    assert res.returncode == 0
    assert "status" in res.stdout


def test_spidey_ipc_dispatch_and_state_file(tmp_path, monkeypatch):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    with patch("ubuntu_sky.app.is_gnome_extension_enabled", return_value=True):
        spidey = SpideyApp(app)
        try:
            # No duplicate Qt tray icon when GNOME Shell extension is enabled
            assert spidey.tray is None

            state_path = get_state_file_path()
            assert state_path.exists()
            data = json.loads(state_path.read_text(encoding="utf-8"))
            assert data["running"] is True
            assert data["state"] == "dormant"

            # Verify IPC state transitions
            spidey.bridge.status_changed.emit("listening", "Listening")
            app.processEvents()
            data2 = json.loads(state_path.read_text(encoding="utf-8"))
            assert data2["state"] == "listening"

            spidey.bridge.status_changed.emit("speaking", "Speaking")
            app.processEvents()
            data3 = json.loads(state_path.read_text(encoding="utf-8"))
            assert data3["state"] == "speaking"

            spidey.bridge.status_changed.emit("executing", "Working on desktop...")
            app.processEvents()
            data4 = json.loads(state_path.read_text(encoding="utf-8"))
            assert data4["state"] == "executing"

            # Verify IPC command dispatchers
            assert "ok:muted=" in spidey._dispatch_ipc_command("toggle_mute")
            assert spidey._dispatch_ipc_command("history") == "ok:history"
            assert spidey.window._expanded is True
            assert spidey._dispatch_ipc_command("stop_task") == "ok:stopped"
            assert spidey._dispatch_ipc_command("open") == "ok:opened"

            status_json = json.loads(spidey._dispatch_ipc_command("status"))
            assert status_json["running"] is True
            assert status_json["pid"] == os.getpid()
        finally:
            spidey.shutdown()
            data_off = json.loads(get_state_file_path().read_text(encoding="utf-8"))
            assert data_off["running"] is False
            assert data_off["state"] == "offline"


def test_is_gnome_extension_enabled_detects_registered_extension():
    # Confirmed spidey@local was added to gsettings enabled-extensions on this host
    if "gnome" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower():
        assert is_gnome_extension_enabled(EXTENSION_UUID) is True
