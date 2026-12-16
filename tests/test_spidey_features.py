"""Automated tests for SPIDEY theme, Energy Core, interface modes, SQLite FTS5 memory, sound FX, and wake word."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from PySide6 import QtWidgets

from ubuntu_sky.config import SkyConfig
from ubuntu_sky.energy_core import CORE_STATES, SpideyEnergyCore
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.sound_fx import CHIME_PATTERNS, SoundEffectsPlayer
from ubuntu_sky.theme import DARK_PALETTE, LIGHT_PALETTE, resolve_palette
from ubuntu_sky.ui import FloatingSkyWindow, SettingsDialog, SkyUiBridge
from ubuntu_sky.voices import PRESET_VOICE_OPTIONS
from ubuntu_sky.wake_word import LocalWakeWordDetector, is_vosk_model_installed


def test_royal_liquid_glass_palettes():
    light = resolve_palette("light")
    dark = resolve_palette("dark")
    assert light.bg_primary == "#F8F5EF"
    assert light.text_primary == "#392E25"
    assert dark.bg_primary == "#161513"
    assert dark.accent == "#D8C4A5"


def test_energy_core_all_states_paint():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    for pal in (DARK_PALETTE, LIGHT_PALETTE):
        for size in (38, 92):
            core = SpideyEnergyCore(size, pal)
            core.show()
            core.trigger_activation_emphasis()
            for state in CORE_STATES:
                core.set_state(state)
                core.set_mic_level(0.45)
                core.set_spk_level(0.35)
                core.set_speech_validated(state == "listening")
                app.processEvents()
                pix = core.grab()
                assert not pix.isNull()
            core.close()


def test_interface_modes_preserve_session_transcript():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cfg = SkyConfig()
    bridge = SkyUiBridge()
    win = FloatingSkyWindow(cfg, bridge)
    win.show()

    bridge.transcript_received.emit("user", "Hey Spidey, open Firefox")
    bridge.transcript_received.emit("spidey", "On it — launching Firefox now.")
    app.processEvents()

    for mode in ("pill", "pip", "orb", "pill"):
        win.set_interface_mode(mode, save=False)
        app.processEvents()

    win._toggle_drawer()
    app.processEvents()
    text = win.feed.toPlainText()
    assert "Hey Spidey, open Firefox" in text
    assert "launching Firefox now" in text
    win.close()


def test_memory_store_persistence_fts5_and_temp_mode(tmp_path: Path):
    db_file = tmp_path / "mem.db"
    store = MemoryStore(db_file)
    sid = store.create_session("Ubuntu Wayland Setup")
    store.append_message(sid, "user", "My name is Shuraim and I prefer dark Royal Glass themes.")
    store.append_message(sid, "spidey", "Got it, Shuraim — keeping Royal Liquid Glass in dark mode.")
    store.log_task(sid, "launch", "Launch Firefox", "executed")
    # Temporary message must NOT persist
    assert store.append_message(sid, "user", "Secret temporary note", temporary=True) is None
    store.close()

    # Reopen (simulating application restart)
    store2 = MemoryStore(db_file)
    sessions = store2.search_sessions("Wayland")
    assert len(sessions) == 1
    ctx = store2.retrieve_relevant_context("Shuraim Royal Glass")
    assert "Shuraim" in ctx
    assert "Secret temporary note" not in ctx

    # Edit & export
    facts = store2.list_facts()
    assert len(facts) >= 1
    store2.update_fact(facts[0].id, "User prefers dark Royal Liquid Glass")
    md = store2.export_history("markdown")
    assert "Royal Liquid Glass" in md

    # Delete & clear
    store2.delete_session(sid)
    assert store2.list_sessions() == []
    store2.clear_all_memory()
    assert store2.list_facts() == []
    store2.close()


def test_sound_effects_player_marks_playback():
    spk = MagicMock()
    sfx = SoundEffectsPlayer(speaker=spk, enabled=True, volume=0.5)
    for cue in CHIME_PATTERNS:
        assert sfx.play(cue) is True
    assert spk.mark_external_playback.call_count == len(CHIME_PATTERNS)
    assert spk.write.call_count == len(CHIME_PATTERNS)

    sfx.enabled = False
    assert sfx.play("activation") is False


def test_local_wake_word_model_and_silence():
    if is_vosk_model_installed():
        det = LocalWakeWordDetector(sensitivity=0.55)
        assert det.load() is True
        det.set_enabled(True)
        # 0.5s of silence must never trigger wake word
        assert det.process_pcm(b"\x00\x00" * 8000) is False


def test_voice_options_and_settings_tabs(tmp_path: Path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    assert any(v.name == "Puck" and v.recommended for v in PRESET_VOICE_OPTIONS)
    cfg = SkyConfig()
    bridge = SkyUiBridge()
    mem = MemoryStore(tmp_path / "settings_mem.db")
    dlg = SettingsDialog(cfg, mem, bridge, LIGHT_PALETTE, "echo test")
    assert dlg.tabs.count() == 6
    dlg.close()
    mem.close()
