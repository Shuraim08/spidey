"""SPIDEY Royal Liquid Glass UI: Pill, Picture-in-Picture, Mini Orb, Expanded Drawer, and 6-Tab Settings."""

from __future__ import annotations

from datetime import datetime
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from PySide6 import QtCore, QtGui, QtWidgets

from ubuntu_sky.audio_io import list_audio_devices
from ubuntu_sky.config import DEFAULT_VOICE_NAME, SUPPORTED_LIVE_MODELS, SkyConfig
from ubuntu_sky.desktop_backend import DisplayBackendKind, detect_display_backend
from ubuntu_sky.energy_core import MiniWaveformBar, SpideyEnergyCore
from ubuntu_sky.memory_db import MemoryStore
from ubuntu_sky.theme import DARK_PALETTE, ThemePalette, build_theme_qss, resolve_palette
from ubuntu_sky.voices import PRESET_VOICE_OPTIONS, discover_live_models_and_voices, preview_voice_async
from ubuntu_sky.wake_word import (
    download_vosk_model,
    is_vosk_model_installed,
    register_gnome_shortcut,
    register_gnome_stop_shortcut,
)


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.2f} MB"


class SkyUiBridge(QtCore.QObject):
    """Thread-safe signal bridge from background audio/vision/Live threads to Qt GUI."""

    status_changed = QtCore.Signal(str, str)
    transcript_received = QtCore.Signal(str, str)
    action_logged = QtCore.Signal(str, str)
    mic_level_changed = QtCore.Signal(float)
    spk_level_changed = QtCore.Signal(float)
    speech_state_changed = QtCore.Signal(bool)
    error_received = QtCore.Signal(str)
    preview_updated = QtCore.Signal(bytes)
    confirm_requested = QtCore.Signal(str, str, object, object)
    wake_detected = QtCore.Signal()
    history_dirty = QtCore.Signal()


class ConsentDialog(QtWidgets.QDialog):
    """Explicit user consent prompt before starting display-server capture and desktop control."""

    def __init__(
        self,
        cfg: SkyConfig,
        palette: ThemePalette,
        parent: Optional[QtWidgets.QWidget] = None,
        *,
        backend_name: str = "wayland",
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("SPIDEY · Consent & Desktop Permissions")
        self.setMinimumWidth(470)
        self.setStyleSheet(build_theme_qss(palette))

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(12)

        header = QtWidgets.QLabel("<b>Authorize SPIDEY Live Desktop Session</b>", self)
        header.setStyleSheet("font-size: 15px;")
        layout.addWidget(header)

        if backend_name == "x11":
            description = (
                "SPIDEY is connected to the X11 display. Screen capture starts only when you enable "
                "screen sharing; mouse and keyboard automation uses native XTest input.\n"
                "X11 offers less application isolation than Wayland. Keep desktop control disabled "
                "unless you want SPIDEY to operate the desktop.\n\n"
                "Press STOP at any moment to cancel desktop actions and release held input."
            )
            input_method = "Allow desktop control using X11 XTest"
        else:
            description = (
                "SPIDEY runs natively on GNOME Wayland and will request Portal permission for:\n"
                "• Screen streaming via XDG ScreenCast & PipeWire\n"
                "• Full-duplex voice via PipeWire WebRTC echo-cancelled microphone & speaker\n"
                "• Authorized mouse & keyboard control via XDG RemoteDesktop & libei\n\n"
                "Press the STOP button or Escape at any moment to halt desktop actions immediately."
            )
            input_method = "Allow autonomous mouse & keyboard desktop control (via libei)"
        desc = QtWidgets.QLabel(description, self)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        self.chk_control = QtWidgets.QCheckBox(input_method, self)
        self.chk_control.setChecked(cfg.allow_desktop_control)
        layout.addWidget(self.chk_control)

        self.chk_confirm = QtWidgets.QCheckBox(
            "Confirm before consequential actions (commands, destructive shortcuts, deletes)",
            self,
        )
        self.chk_confirm.setChecked(cfg.require_confirm_consequential)
        layout.addWidget(self.chk_confirm)

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        btns.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText("Continue & Authorize")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)


class SettingsDialog(QtWidgets.QDialog):
    """6-tab SPIDEY Settings: Appearance, Voice & Audio, Intelligence, Activation, Memory, Desktop Control."""

    def __init__(
        self,
        cfg: SkyConfig,
        memory: Optional[MemoryStore],
        bridge: SkyUiBridge,
        palette: ThemePalette,
        run_cmd: str,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.memory = memory
        self.bridge = bridge
        self.run_cmd = run_cmd
        self.setWindowTitle("SPIDEY · Settings")
        self.setMinimumSize(620, 520)
        self.setStyleSheet(build_theme_qss(palette))

        root = QtWidgets.QVBoxLayout(self)
        self.tabs = QtWidgets.QTabWidget(self)
        root.addWidget(self.tabs, stretch=1)

        self._build_appearance_tab()
        self._build_audio_tab()
        self._build_intelligence_tab()
        self._build_activation_tab()
        self._build_memory_tab()
        self._build_desktop_tab()

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Save
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        btns.accepted.connect(self._save_and_accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

        self.bridge.mic_level_changed.connect(self._on_live_mic_level)
        self.bridge.speech_state_changed.connect(self._on_live_speech_state)

    def _build_appearance_tab(self) -> None:
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        self.theme_combo = QtWidgets.QComboBox()
        self.theme_combo.addItems(["auto", "light", "dark"])
        self.theme_combo.setCurrentText(self.cfg.theme_mode)
        form.addRow("Theme:", self.theme_combo)

        self.mode_combo = QtWidgets.QComboBox()
        self.mode_combo.addItems(["pill", "pip", "orb"])
        self.mode_combo.setCurrentText(self.cfg.interface_mode)
        form.addRow("Default Interface Mode:", self.mode_combo)

        self.pip_size_spin = QtWidgets.QSpinBox()
        self.pip_size_spin.setRange(160, 340)
        self.pip_size_spin.setSingleStep(10)
        self.pip_size_spin.setSuffix(" px")
        self.pip_size_spin.setValue(int(self.cfg.pip_size))
        form.addRow("Picture-in-Picture Size:", self.pip_size_spin)

        self.chk_pip_auto = QtWidgets.QCheckBox("Auto-switch to PiP when moving to another app")
        self.chk_pip_auto.setChecked(self.cfg.pip_auto_switch)
        form.addRow("", self.chk_pip_auto)

        self.anim_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.anim_slider.setRange(20, 150)
        self.anim_slider.setValue(int(self.cfg.animation_intensity * 100))
        form.addRow("Animation Intensity:", self.anim_slider)

        self.chk_reduced_motion = QtWidgets.QCheckBox("Reduced-motion mode (minimal CPU)")
        self.chk_reduced_motion.setChecked(self.cfg.reduced_motion)
        form.addRow("", self.chk_reduced_motion)

        self.tabs.addTab(w, "Appearance")

    def _build_audio_tab(self) -> None:
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        # Voice selection + Audition button
        v_row = QtWidgets.QHBoxLayout()
        self.voice_combo = QtWidgets.QComboBox()
        self.voice_combo.setEditable(True)
        for v in PRESET_VOICE_OPTIONS:
            tag = " (Recommended)" if v.recommended else ""
            self.voice_combo.addItem(f"{v.name}{tag}", v.name)
        idx = self.voice_combo.findData(self.cfg.voice_name)
        if idx >= 0:
            self.voice_combo.setCurrentIndex(idx)
        else:
            self.voice_combo.setCurrentText(self.cfg.voice_name or DEFAULT_VOICE_NAME)
        self.preview_voice_btn = QtWidgets.QPushButton("Preview Voice")
        self.preview_voice_btn.clicked.connect(self._on_preview_voice)
        v_row.addWidget(self.voice_combo, stretch=1)
        v_row.addWidget(self.preview_voice_btn)
        form.addRow("Assistant Voice:", v_row)

        self.voice_note_lbl = QtWidgets.QLabel("Young warm conversational delivery · English, Hindi, Urdu")
        self.voice_note_lbl.setObjectName("MutedLabel")
        form.addRow("", self.voice_note_lbl)

        mics, speakers = list_audio_devices()
        self.mic_combo = QtWidgets.QComboBox()
        self.mic_combo.addItem("System Default", "")
        for d in mics:
            self.mic_combo.addItem(d.description, d.name)
        m_idx = self.mic_combo.findData(self.cfg.mic_device)
        if m_idx >= 0:
            self.mic_combo.setCurrentIndex(m_idx)
        form.addRow("Microphone Input:", self.mic_combo)

        self.spk_combo = QtWidgets.QComboBox()
        self.spk_combo.addItem("System Default", "")
        for d in speakers:
            self.spk_combo.addItem(d.description, d.name)
        s_idx = self.spk_combo.findData(self.cfg.speaker_device)
        if s_idx >= 0:
            self.spk_combo.setCurrentIndex(s_idx)
        form.addRow("Speaker Output:", self.spk_combo)

        self.mic_sens_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.mic_sens_slider.setRange(10, 100)
        self.mic_sens_slider.setValue(int(self.cfg.mic_sensitivity * 100))
        form.addRow("Microphone Sensitivity:", self.mic_sens_slider)

        self.int_sens_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.int_sens_slider.setRange(10, 100)
        self.int_sens_slider.setValue(int(self.cfg.interruption_sensitivity * 100))
        form.addRow("Interruption Sensitivity:", self.int_sens_slider)

        self.eot_spin = QtWidgets.QSpinBox()
        self.eot_spin.setRange(400, 2500)
        self.eot_spin.setSingleStep(50)
        self.eot_spin.setSuffix(" ms")
        self.eot_spin.setValue(int(self.cfg.end_of_speech_delay_ms))
        form.addRow("Base End-of-Speech Delay:", self.eot_spin)

        self.chk_adaptive_eot = QtWidgets.QCheckBox("Adaptive turn-taking timing (550–2500 ms for short vs incomplete turns)")
        self.chk_adaptive_eot.setChecked(self.cfg.adaptive_eot_enabled)
        form.addRow("", self.chk_adaptive_eot)

        self.chk_aec = QtWidgets.QCheckBox("WebRTC Acoustic Echo Cancellation (PipeWire speaker reference)")
        self.chk_aec.setChecked(self.cfg.echo_cancellation)
        form.addRow("", self.chk_aec)

        self.chk_ns = QtWidgets.QCheckBox("Noise Suppression + Adaptive Noise Floor")
        self.chk_ns.setChecked(self.cfg.noise_suppression)
        form.addRow("", self.chk_ns)

        self.chk_client_vad = QtWidgets.QCheckBox("Strict Client-Controlled VAD (activity_start / activity_end)")
        self.chk_client_vad.setChecked(self.cfg.use_client_vad_control)
        form.addRow("", self.chk_client_vad)

        sfx_row = QtWidgets.QHBoxLayout()
        self.chk_sfx = QtWidgets.QCheckBox("UI Chimes")
        self.chk_sfx.setChecked(self.cfg.sfx_enabled)
        self.sfx_vol_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.sfx_vol_slider.setRange(0, 100)
        self.sfx_vol_slider.setValue(int(self.cfg.sfx_volume * 100))
        sfx_row.addWidget(self.chk_sfx)
        sfx_row.addWidget(self.sfx_vol_slider, stretch=1)
        form.addRow("Sound Effects:", sfx_row)

        # Live Mic Level & Speech-Detected Indicator
        live_row = QtWidgets.QHBoxLayout()
        self.mic_meter = QtWidgets.QProgressBar()
        self.mic_meter.setRange(0, 100)
        self.mic_meter.setTextVisible(False)
        self.mic_meter.setFixedHeight(12)
        self.speech_badge = QtWidgets.QLabel("Silence")
        self.speech_badge.setFixedWidth(110)
        live_row.addWidget(self.mic_meter, stretch=1)
        live_row.addWidget(self.speech_badge)
        form.addRow("Live Mic / VAD:", live_row)

        self.tabs.addTab(w, "Voice & Audio")

    def _build_intelligence_tab(self) -> None:
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        self.provider_combo = QtWidgets.QComboBox()
        self.provider_combo.addItems(["gemini", "nvidia_nim", "openai_compatible", "ollama"])
        self.provider_combo.setCurrentText(self.cfg.ai_provider if self.cfg.ai_provider in ("gemini", "nvidia_nim", "openai_compatible", "ollama") else "gemini")
        form.addRow("Active AI Provider:", self.provider_combo)

        self.api_key_edit = QtWidgets.QLineEdit(self.cfg.resolved_api_key())
        self.api_key_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("Stored in GNOME Keyring / GEMINI_API_KEY")
        form.addRow("Gemini API Key:", self.api_key_edit)

        self.nvidia_key_edit = QtWidgets.QLineEdit(self.cfg.resolved_provider_api_key("nvidia_nim"))
        self.nvidia_key_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.nvidia_key_edit.setPlaceholderText("Stored in GNOME Keyring / NVIDIA_API_KEY")
        form.addRow("NVIDIA NIM Key:", self.nvidia_key_edit)

        self.nvidia_model_combo = QtWidgets.QComboBox()
        self.nvidia_model_combo.setEditable(True)
        self.nvidia_model_combo.addItems([
            "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "stepfun-ai/step-3.7-flash",
            "meta/llama-3.3-70b-instruct",
            "nvidia/llama-3.1-nemotron-70b-instruct",
            "meta/llama-3.2-90b-vision-instruct",
            "qwen/qwen2.5-vl-72b-instruct",
        ])
        self.nvidia_model_combo.setCurrentText(self.cfg.nvidia_model)
        form.addRow("NVIDIA NIM Model:", self.nvidia_model_combo)

        self.chk_ondemand_vision = QtWidgets.QCheckBox("Send screenshots only when visual understanding is needed")
        self.chk_ondemand_vision.setChecked(self.cfg.send_screenshots_on_demand_only)
        form.addRow("", self.chk_ondemand_vision)

        self.chk_local_voice_pipe = QtWidgets.QCheckBox("Experimental local STT -> LLM -> TTS for non-Gemini providers")
        self.chk_local_voice_pipe.setChecked(self.cfg.experimental_local_voice_pipeline)
        form.addRow("", self.chk_local_voice_pipe)

        m_row = QtWidgets.QHBoxLayout()
        self.model_combo = QtWidgets.QComboBox()
        self.model_combo.setEditable(True)
        for m in SUPPORTED_LIVE_MODELS:
            self.model_combo.addItem(m)
        self.model_combo.setCurrentText(self.cfg.model)
        self.discover_btn = QtWidgets.QPushButton("Discover")
        self.discover_btn.clicked.connect(self._on_discover_models)
        m_row.addWidget(self.model_combo, stretch=1)
        m_row.addWidget(self.discover_btn)
        form.addRow("Gemini Live Model:", m_row)

        self.thinking_combo = QtWidgets.QComboBox()
        self.thinking_combo.addItems(["minimal", "low", "medium", "high"])
        self.thinking_combo.setCurrentText(self.cfg.thinking_level)
        form.addRow("Reasoning Level:", self.thinking_combo)

        self.chk_local_only = QtWidgets.QCheckBox("Local-only mode (disable all cloud Gemini calls, discovery & downloads)")
        self.chk_local_only.setChecked(self.cfg.local_only_mode)
        form.addRow("", self.chk_local_only)

        self.fps_spin = QtWidgets.QDoubleSpinBox()
        self.fps_spin.setRange(0.25, 1.0)
        self.fps_spin.setSingleStep(0.25)
        self.fps_spin.setValue(min(1.0, float(self.cfg.screen_fps)))
        form.addRow("Screen Stream FPS:", self.fps_spin)

        self.chk_adaptive_fps = QtWidgets.QCheckBox("Adaptive screen rate (skip unchanged frames to save quota)")
        self.chk_adaptive_fps.setChecked(self.cfg.adaptive_screen_fps)
        form.addRow("", self.chk_adaptive_fps)

        self.chk_proactive = QtWidgets.QCheckBox("Enable Proactive Video (gemini-4-live)")
        self.chk_proactive.setChecked(self.cfg.proactive_video)
        form.addRow("", self.chk_proactive)

        self.budget_spin = QtWidgets.QDoubleSpinBox()
        self.budget_spin.setRange(0.0, 240.0)
        self.budget_spin.setSingleStep(5.0)
        self.budget_spin.setSuffix(" min (0 = off)")
        self.budget_spin.setValue(float(self.cfg.daily_quota_minutes))
        form.addRow("Session Budget Alert:", self.budget_spin)

        self.intel_status_lbl = QtWidgets.QLabel(
            "Online Gemini Live sends selected screen frames, mic audio, and supplied context to Google servers (free-tier terms apply)."
        )
        self.intel_status_lbl.setWordWrap(True)
        self.intel_status_lbl.setObjectName("MutedLabel")
        form.addRow("Quota & Privacy:", self.intel_status_lbl)

        self.tabs.addTab(w, "Intelligence")

    def _build_activation_tab(self) -> None:
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        self.chk_wake = QtWidgets.QCheckBox("Enable local 'Spidey' wake word (0 API quota while dormant)")
        self.chk_wake.setChecked(self.cfg.wake_word_enabled)
        form.addRow("", self.chk_wake)

        self.wake_sens_slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.wake_sens_slider.setRange(10, 100)
        self.wake_sens_slider.setValue(int(self.cfg.wake_word_sensitivity * 100))
        form.addRow("Wake-Word Sensitivity:", self.wake_sens_slider)

        wk_row = QtWidgets.QHBoxLayout()
        self.vosk_status_lbl = QtWidgets.QLabel(
            "Installed (ready offline)" if is_vosk_model_installed() else "Not installed (~40 MB)"
        )
        self.vosk_dl_btn = QtWidgets.QPushButton("Download Model")
        self.vosk_dl_btn.setEnabled(not is_vosk_model_installed())
        self.vosk_dl_btn.clicked.connect(self._on_download_vosk)
        wk_row.addWidget(self.vosk_status_lbl, stretch=1)
        wk_row.addWidget(self.vosk_dl_btn)
        form.addRow("Local Wake Model:", wk_row)

        sc_row = QtWidgets.QHBoxLayout()
        self.shortcut_edit = QtWidgets.QLineEdit(self.cfg.global_shortcut)
        self.reg_shortcut_btn = QtWidgets.QPushButton("Register GNOME Shortcut")
        self.reg_shortcut_btn.clicked.connect(self._on_register_shortcut)
        sc_row.addWidget(self.shortcut_edit, stretch=1)
        sc_row.addWidget(self.reg_shortcut_btn)
        form.addRow("Global Shortcut:", sc_row)

        self.shortcut_note_lbl = QtWidgets.QLabel("Default: <Control><Alt>space (checks GNOME conflicts)")
        self.shortcut_note_lbl.setObjectName("MutedLabel")
        form.addRow("", self.shortcut_note_lbl)

        self.inactivity_spin = QtWidgets.QSpinBox()
        self.inactivity_spin.setRange(20, 900)
        self.inactivity_spin.setSingleStep(15)
        self.inactivity_spin.setSuffix(" sec")
        self.inactivity_spin.setValue(int(self.cfg.inactivity_timeout_sec))
        form.addRow("Sleep Inactivity Timeout:", self.inactivity_spin)

        self.chk_autostart = QtWidgets.QCheckBox("Launch manually from Applications menu (auto-start off)")
        self.chk_autostart.setChecked(not self.cfg.auto_start_enabled)
        self.chk_autostart.setEnabled(False)
        form.addRow("Startup:", self.chk_autostart)

        self.tabs.addTab(w, "Activation")

    def _build_memory_tab(self) -> None:
        w = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(w)

        top_form = QtWidgets.QFormLayout()
        self.retention_spin = QtWidgets.QSpinBox()
        self.retention_spin.setRange(1, 365)
        self.retention_spin.setSuffix(" days")
        self.retention_spin.setValue(int(self.cfg.retention_days))
        top_form.addRow("Conversation Retention:", self.retention_spin)

        self.storage_summary_lbl = QtWidgets.QLabel("Measuring local storage...")
        self.storage_summary_lbl.setWordWrap(True)
        self.storage_summary_lbl.setObjectName("MutedLabel")
        top_form.addRow("Measured Storage:", self.storage_summary_lbl)
        layout.addLayout(top_form)

        self.chk_temp_mode = QtWidgets.QCheckBox("Temporary conversation mode (do not save messages or facts)")
        self.chk_temp_mode.setChecked(self.cfg.temporary_mode)
        layout.addWidget(self.chk_temp_mode)

        add_row = QtWidgets.QHBoxLayout()
        self.fact_input = QtWidgets.QLineEdit()
        self.fact_input.setPlaceholderText("Add a remembered fact or explicit preference...")
        self.add_fact_btn = QtWidgets.QPushButton("Remember")
        self.add_fact_btn.clicked.connect(self._on_add_fact)
        add_row.addWidget(self.fact_input, stretch=1)
        add_row.addWidget(self.add_fact_btn)
        layout.addLayout(add_row)

        self.facts_list = QtWidgets.QListWidget()
        layout.addWidget(self.facts_list, stretch=1)

        btn_row = QtWidgets.QHBoxLayout()
        self.edit_fact_btn = QtWidgets.QPushButton("Edit Fact")
        self.edit_fact_btn.clicked.connect(self._on_edit_fact)
        self.del_fact_btn = QtWidgets.QPushButton("Delete Fact")
        self.del_fact_btn.clicked.connect(self._on_delete_fact)
        self.cleanup_now_btn = QtWidgets.QPushButton("Run Cleanup Now")
        self.cleanup_now_btn.clicked.connect(self._on_run_cleanup_now)
        self.export_btn = QtWidgets.QPushButton("Export (.md)")
        self.export_btn.clicked.connect(self._on_export_memory)
        self.clear_mem_btn = QtWidgets.QPushButton("Clear History")
        self.clear_mem_btn.clicked.connect(self._on_clear_memory)
        btn_row.addWidget(self.edit_fact_btn)
        btn_row.addWidget(self.del_fact_btn)
        btn_row.addWidget(self.cleanup_now_btn)
        btn_row.addWidget(self.export_btn)
        btn_row.addWidget(self.clear_mem_btn)
        layout.addLayout(btn_row)

        self._reload_facts()
        self._refresh_storage_stats()
        self.tabs.addTab(w, "Memory")

    def _build_desktop_tab(self) -> None:
        w = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(w)

        self.chk_screen_start = QtWidgets.QCheckBox("Start PipeWire screen sharing when waking/connecting (off by default)")
        self.chk_screen_start.setChecked(self.cfg.screen_stream_on_start)
        form.addRow("", self.chk_screen_start)

        self.chk_control = QtWidgets.QCheckBox("Allow desktop, workspace, tab, and libei control")
        self.chk_control.setChecked(self.cfg.allow_desktop_control)
        form.addRow("", self.chk_control)

        self.chk_browser_bridge = QtWidgets.QCheckBox("Allow optional Chrome MV3 Native Messaging tab bridge")
        self.chk_browser_bridge.setChecked(self.cfg.allow_browser_bridge)
        form.addRow("", self.chk_browser_bridge)

        self.chk_confirm = QtWidgets.QCheckBox("Require fresh confirmation before consequential actions")
        self.chk_confirm.setChecked(self.cfg.require_confirm_consequential)
        form.addRow("", self.chk_confirm)

        self.speed_combo = QtWidgets.QComboBox()
        self.speed_combo.addItems(["deliberate", "balanced", "fast"])
        self.speed_combo.setCurrentText(self.cfg.action_speed if self.cfg.action_speed in ("deliberate", "balanced", "fast") else "balanced")
        form.addRow("Action Execution Speed:", self.speed_combo)

        stop_row = QtWidgets.QHBoxLayout()
        self.stop_shortcut_edit = QtWidgets.QLineEdit(self.cfg.emergency_stop_shortcut or "<Control><Alt>x")
        self.reg_stop_btn = QtWidgets.QPushButton("Register Global Stop")
        self.reg_stop_btn.clicked.connect(self._on_register_stop_shortcut)
        stop_row.addWidget(self.stop_shortcut_edit, stretch=1)
        stop_row.addWidget(self.reg_stop_btn)
        form.addRow("Global Stop Shortcut:", stop_row)

        self.reset_token_btn = QtWidgets.QPushButton("Clear Saved Portal Consent Token")
        self.reset_token_btn.clicked.connect(self._clear_restore_token)
        form.addRow("Wayland Portal:", self.reset_token_btn)

        stop_lbl = QtWidgets.QLabel(
            "Emergency Stop: Crimson STOP button, focused Escape, panel menu, `spidey stop`, or registered GNOME accelerator "
            "(GNOME Wayland reserves bare global Esc/double-Esc for apps unless assigned cleanly)."
        )
        stop_lbl.setWordWrap(True)
        stop_lbl.setObjectName("MutedLabel")
        form.addRow("Safety:", stop_lbl)

        self.tabs.addTab(w, "Desktop Control")

    def _refresh_storage_stats(self) -> None:
        if self.memory is None:
            self.storage_summary_lbl.setText("Memory database unavailable.")
            return
        next_ts = (self.cfg.last_cleanup_ts + 21600.0) if self.cfg.last_cleanup_ts else 0.0
        st = self.memory.get_storage_stats(
            retention_days=int(self.retention_spin.value()),
            last_cleanup_ts=self.cfg.last_cleanup_ts,
            next_cleanup_ts=next_ts,
        )
        oldest_str = (
            datetime.fromtimestamp(st.oldest_session_ts).strftime("%Y-%m-%d %H:%M")
            if st.oldest_session_ts
            else "None"
        )
        next_str = (
            datetime.fromtimestamp(st.next_cleanup_ts).strftime("%Y-%m-%d %H:%M")
            if st.next_cleanup_ts > 0
            else "Scheduled on next 6h cycle / startup"
        )
        self.storage_summary_lbl.setText(
            f"Conversations: {st.session_count} · Messages: {st.message_count} · Facts: {st.fact_count}\n"
            f"SQLite + WAL size: {_fmt_bytes(st.db_bytes)} (WAL {_fmt_bytes(st.wal_bytes)}) · "
            f"Total SPIDEY storage: {_fmt_bytes(st.total_spidey_bytes)}\n"
            f"Oldest retained: {oldest_str} · Next cleanup: {next_str}"
        )

    def _on_run_cleanup_now(self) -> None:
        if self.memory is None:
            return
        days = int(self.retention_spin.value())
        res = self.memory.run_retention_cleanup(retention_days=days, vacuum=True)
        import time as _time
        self.cfg.last_cleanup_ts = _time.time()
        self.cfg.retention_days = days
        self.cfg.save()
        self._reload_facts()
        self._refresh_storage_stats()
        self.bridge.history_dirty.emit()
        QtWidgets.QMessageBox.information(
            self,
            "Storage Cleanup Complete",
            f"Removed {res['removed_sessions']} expired session(s), "
            f"{res['removed_messages']} message(s), and {res['removed_facts']} derived fact(s).",
        )

    def _reload_facts(self) -> None:
        self.facts_list.clear()
        if self.memory is None:
            return
        for f in self.memory.list_facts(limit=100):
            item = QtWidgets.QListWidgetItem(f"[{f.category}] {f.content}")
            item.setData(QtCore.Qt.ItemDataRole.UserRole, f.id)
            self.facts_list.addItem(item)

    def _on_add_fact(self) -> None:
        if self.memory is None:
            return
        txt = self.fact_input.text().strip()
        if not txt:
            return
        self.memory.upsert_fact(f"user_{abs(hash(txt)) % 100000}", txt, category="manual")
        self.fact_input.clear()
        self._reload_facts()
        self.bridge.history_dirty.emit()

    def _on_edit_fact(self) -> None:
        if self.memory is None:
            return
        item = self.facts_list.currentItem()
        if not item:
            return
        fid = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if fid is None:
            return
        cur_txt = item.text().split("] ", 1)[-1]
        new_txt, ok = QtWidgets.QInputDialog.getText(self, "Edit Remembered Preference", "Fact / preference:", text=cur_txt)
        if ok and new_txt.strip():
            self.memory.update_fact(int(fid), new_txt.strip())
            self._reload_facts()
            self.bridge.history_dirty.emit()

    def _on_delete_fact(self) -> None:
        if self.memory is None:
            return
        item = self.facts_list.currentItem()
        if not item:
            return
        fid = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if fid is not None:
            self.memory.delete_fact(int(fid))
            self._reload_facts()
            self.bridge.history_dirty.emit()

    def _on_export_memory(self) -> None:
        if self.memory is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Export SPIDEY Memory", str(Path.home() / "spidey_history.md"), "Markdown (*.md);;JSON (*.json)"
        )
        if not path:
            return
        fmt = "json" if path.endswith(".json") else "markdown"
        Path(path).write_text(self.memory.export_history(fmt=fmt), encoding="utf-8")

    def _on_clear_memory(self) -> None:
        if self.memory is None:
            return
        ans = QtWidgets.QMessageBox.question(
            self, "Clear Conversation History", "Permanently delete all saved conversation history (explicit preferences are preserved)?"
        )
        if ans == QtWidgets.QMessageBox.StandardButton.Yes:
            self.memory.clear_all_memory(preserve_explicit_preferences=True)
            self._reload_facts()
            self._refresh_storage_stats()
            self.bridge.history_dirty.emit()

    def _on_preview_voice(self) -> None:
        vname = self.voice_combo.currentData() or self.voice_combo.currentText().split(" (")[0].strip()
        self.preview_voice_btn.setEnabled(False)
        self.voice_note_lbl.setText(f"Auditioning '{vname}'...")

        def _done(_ok: bool, msg: str) -> None:
            QtCore.QTimer.singleShot(
                0,
                lambda: (
                    self.preview_voice_btn.setEnabled(True),
                    self.voice_note_lbl.setText(msg),
                ),
            )

        preview_voice_async(
            api_key=self.api_key_edit.text().strip() or self.cfg.resolved_api_key(),
            model=self.model_combo.currentText().strip(),
            voice_name=vname,
            speaker_device=str(self.spk_combo.currentData() or ""),
            local_only=self.chk_local_only.isChecked(),
            on_done=_done,
        )

    def _on_discover_models(self) -> None:
        key = self.api_key_edit.text().strip() or self.cfg.resolved_api_key()
        models, voices = discover_live_models_and_voices(key, local_only=self.chk_local_only.isChecked())
        cur_m = self.model_combo.currentText()
        self.model_combo.clear()
        for m in models:
            self.model_combo.addItem(m)
        self.model_combo.setCurrentText(cur_m)
        if self.chk_local_only.isChecked():
            self.intel_status_lbl.setText("Local-only mode active: using offline catalog without cloud calls.")
        else:
            self.intel_status_lbl.setText(f"Discovered {len(models)} Live model(s) & {len(voices)} voice(s).")

    def _on_download_vosk(self) -> None:
        if self.chk_local_only.isChecked():
            QtWidgets.QMessageBox.information(self, "Local-Only Mode", "Downloads are blocked while Local-only mode is active.")
            return
        self.vosk_dl_btn.setEnabled(False)
        self.vosk_status_lbl.setText("Downloading...")

        def _dl() -> None:
            try:
                download_vosk_model(local_only=self.chk_local_only.isChecked())
                QtCore.QTimer.singleShot(0, lambda: self.vosk_status_lbl.setText("Installed (ready offline)"))
            except Exception as exc:
                QtCore.QTimer.singleShot(
                    0,
                    lambda: (
                        self.vosk_status_lbl.setText(f"Download failed: {exc}"),
                        self.vosk_dl_btn.setEnabled(True),
                    ),
                )

        threading.Thread(target=_dl, daemon=True).start()

    def _on_register_shortcut(self) -> None:
        accel = self.shortcut_edit.text().strip()
        ok, msg = register_gnome_shortcut(accel, self.run_cmd)
        self.shortcut_note_lbl.setText(msg)
        if not ok:
            QtWidgets.QMessageBox.warning(self, "Global Shortcut", msg)

    def _on_register_stop_shortcut(self) -> None:
        accel = self.stop_shortcut_edit.text().strip()
        stop_cmd = self.run_cmd.replace("--activate", "--stop").replace("--toggle", "--stop")
        ok, msg = register_gnome_stop_shortcut(accel, stop_cmd)
        if not ok:
            QtWidgets.QMessageBox.warning(self, "Global Stop Shortcut", msg)
        else:
            QtWidgets.QMessageBox.information(self, "Global Stop Shortcut", msg)

    def _clear_restore_token(self) -> None:
        self.cfg.portal_restore_token = ""
        self.reset_token_btn.setText("Cleared (will prompt next connect)")
        self.reset_token_btn.setEnabled(False)

    @QtCore.Slot(float)
    def _on_live_mic_level(self, lvl: float) -> None:
        self.mic_meter.setValue(int(max(0.0, min(1.0, lvl)) * 100))

    @QtCore.Slot(bool)
    def _on_live_speech_state(self, active: bool) -> None:
        self.speech_badge.setText("Speech Active" if active else "Silence")

    def _save_and_accept(self) -> None:
        self.cfg.theme_mode = self.theme_combo.currentText()
        self.cfg.interface_mode = self.mode_combo.currentText()
        self.cfg.pip_size = int(self.pip_size_spin.value())
        self.cfg.pip_auto_switch = self.chk_pip_auto.isChecked()
        self.cfg.animation_intensity = self.anim_slider.value() / 100.0
        self.cfg.reduced_motion = self.chk_reduced_motion.isChecked()

        v_data = self.voice_combo.currentData()
        self.cfg.voice_name = str(v_data or self.voice_combo.currentText().split(" (")[0].strip() or DEFAULT_VOICE_NAME)
        self.cfg.mic_device = str(self.mic_combo.currentData() or "")
        self.cfg.speaker_device = str(self.spk_combo.currentData() or "")
        self.cfg.mic_sensitivity = self.mic_sens_slider.value() / 100.0
        self.cfg.interruption_sensitivity = self.int_sens_slider.value() / 100.0
        self.cfg.end_of_speech_delay_ms = int(self.eot_spin.value())
        self.cfg.adaptive_eot_enabled = self.chk_adaptive_eot.isChecked()
        self.cfg.echo_cancellation = self.chk_aec.isChecked()
        self.cfg.noise_suppression = self.chk_ns.isChecked()
        self.cfg.use_client_vad_control = self.chk_client_vad.isChecked()
        self.cfg.sfx_enabled = self.chk_sfx.isChecked()
        self.cfg.sfx_volume = self.sfx_vol_slider.value() / 100.0

        self.cfg.ai_provider = self.provider_combo.currentText()
        self.cfg.gemini_api_key = self.api_key_edit.text().strip()
        self.cfg.nvidia_api_key = self.nvidia_key_edit.text().strip()
        self.cfg.nvidia_model = self.nvidia_model_combo.currentText().strip() or "nvidia/nemotron-3.5-super-vl-120b-a12b"
        self.cfg.send_screenshots_on_demand_only = self.chk_ondemand_vision.isChecked()
        self.cfg.experimental_local_voice_pipeline = self.chk_local_voice_pipe.isChecked()
        self.cfg.local_only_mode = self.chk_local_only.isChecked()
        self.cfg.model = self.model_combo.currentText().strip() or SUPPORTED_LIVE_MODELS[0]
        self.cfg.thinking_level = self.thinking_combo.currentText()
        self.cfg.screen_fps = min(1.0, float(self.fps_spin.value()))
        self.cfg.adaptive_screen_fps = self.chk_adaptive_fps.isChecked()
        self.cfg.proactive_video = self.chk_proactive.isChecked()
        self.cfg.daily_quota_minutes = float(self.budget_spin.value())

        self.cfg.wake_word_enabled = self.chk_wake.isChecked()
        self.cfg.wake_word_sensitivity = self.wake_sens_slider.value() / 100.0
        self.cfg.global_shortcut = self.shortcut_edit.text().strip() or "<Control><Alt>space"
        self.cfg.inactivity_timeout_sec = int(self.inactivity_spin.value())

        self.cfg.temporary_mode = self.chk_temp_mode.isChecked()
        self.cfg.retention_days = int(self.retention_spin.value())

        self.cfg.screen_stream_on_start = self.chk_screen_start.isChecked()
        self.cfg.allow_desktop_control = self.chk_control.isChecked()
        self.cfg.allow_browser_bridge = self.chk_browser_bridge.isChecked()
        self.cfg.require_confirm_consequential = self.chk_confirm.isChecked()
        self.cfg.action_speed = self.speed_combo.currentText()
        self.cfg.emergency_stop_shortcut = self.stop_shortcut_edit.text().strip() or "Escape"

        keyring_ok = self.cfg.save()
        if self.cfg.gemini_api_key and not keyring_ok:
            QtWidgets.QMessageBox.warning(
                self,
                "Keyring Unavailable",
                "GNOME Keyring failed to store your API key. It will remain in memory for this session only and was NOT written to disk.",
            )
        self.accept()


class FloatingSkyWindow(QtWidgets.QWidget):
    """SPIDEY Royal Liquid Glass multi-mode floating interface (Pill, PiP, Mini Orb, Expanded Drawer)."""

    connect_requested = QtCore.Signal()
    disconnect_requested = QtCore.Signal()
    mic_toggled = QtCore.Signal(bool)
    screen_toggled = QtCore.Signal(bool)
    control_toggled = QtCore.Signal(bool)
    stop_requested = QtCore.Signal()
    text_submitted = QtCore.Signal(str)
    settings_updated = QtCore.Signal()
    new_conversation_requested = QtCore.Signal()
    session_selected = QtCore.Signal(int)
    session_deleted = QtCore.Signal(int)

    def __init__(
        self,
        cfg: SkyConfig,
        bridge: SkyUiBridge,
        memory: Optional[MemoryStore] = None,
        run_cmd: str = "",
    ) -> None:
        super().__init__()
        self.cfg = cfg
        self.bridge = bridge
        self.memory = memory
        self.run_cmd = run_cmd
        self._palette: ThemePalette = resolve_palette(cfg.theme_mode)
        self._backend_label = (
            "X11" if detect_display_backend().kind is DisplayBackendKind.X11 else "Wayland (limited input)"
        )
        self._is_connected = False
        self._expanded = False
        self._mode = cfg.interface_mode if cfg.interface_mode in ("pill", "pip", "orb") else "pill"
        self._speech_active = False

        self.setObjectName("SpideyRoot")
        self.setWindowTitle("SPIDEY")
        self.setWindowFlags(
            QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._build_ui()
        self.apply_palette(self._palette)
        self._wire_signals()

        esc = QtGui.QShortcut(QtGui.QKeySequence("Escape"), self)
        esc.activated.connect(self._on_stop_clicked)

        self.set_interface_mode(self._mode, save=False)

    def _build_ui(self) -> None:
        self._root = QtWidgets.QVBoxLayout(self)
        self._root.setContentsMargins(6, 6, 6, 6)
        self._root.setSpacing(8)

        # ==============================================================
        # MODE A: HORIZONTAL FLOATING PILL (Default)
        # ==============================================================
        self.pill = QtWidgets.QFrame(self)
        self.pill.setObjectName("PillFrame")
        self.pill.setFixedHeight(60)
        pill_l = QtWidgets.QHBoxLayout(self.pill)
        pill_l.setContentsMargins(12, 8, 12, 8)
        pill_l.setSpacing(7)

        self.orb = SpideyEnergyCore(38, self._palette, self.pill)
        self.orb.setToolTip("SPIDEY Core · Click to wake or open")
        self.orb.clicked.connect(self._on_core_clicked)
        pill_l.addWidget(self.orb)

        tbox = QtWidgets.QVBoxLayout()
        tbox.setSpacing(1)
        self.title_lbl = QtWidgets.QLabel("SPIDEY", self.pill)
        self.title_lbl.setObjectName("TitleLabel")
        self.status_lbl = QtWidgets.QLabel(f"Dormant · {self._backend_label}", self.pill)
        self.status_lbl.setObjectName("StatusLabel")
        self.status_lbl.setMinimumWidth(120)
        self.status_lbl.setMaximumWidth(185)
        tbox.addWidget(self.title_lbl)
        tbox.addWidget(self.status_lbl)
        pill_l.addLayout(tbox)

        self.wave_bar = MiniWaveformBar(self._palette, self.pill)
        self.wave_bar.setToolTip("Live voice-reactive audio meter")
        pill_l.addWidget(self.wave_bar)

        self.connect_btn = QtWidgets.QPushButton("Wake", self.pill)
        self.connect_btn.setObjectName("ConnectBtn")
        self.connect_btn.setToolTip("Start or pause live Gemini voice & screen session")
        self.connect_btn.clicked.connect(self._on_connect_clicked)
        pill_l.addWidget(self.connect_btn)

        self.mic_btn = QtWidgets.QPushButton("🎙", self.pill)
        self.mic_btn.setProperty("class", "CircleBtn")
        self.mic_btn.setCheckable(True)
        self.mic_btn.setChecked(self.cfg.mic_enabled_on_start)
        self.mic_btn.setToolTip("Toggle microphone (also disables wake-word when muted)")
        self.mic_btn.toggled.connect(self._on_mic_toggled)
        pill_l.addWidget(self.mic_btn)

        self.screen_btn = QtWidgets.QPushButton("🖥", self.pill)
        self.screen_btn.setProperty("class", "CircleBtn")
        self.screen_btn.setCheckable(True)
        self.screen_btn.setChecked(self.cfg.screen_stream_on_start)
        self.screen_btn.setToolTip("Toggle screen sharing")
        self.screen_btn.toggled.connect(self._on_screen_toggled)
        pill_l.addWidget(self.screen_btn)

        self.ctrl_btn = QtWidgets.QPushButton("🖱", self.pill)
        self.ctrl_btn.setProperty("class", "CircleBtn")
        self.ctrl_btn.setCheckable(True)
        self.ctrl_btn.setChecked(self.cfg.allow_desktop_control)
        self.ctrl_btn.setToolTip("Toggle autonomous desktop mouse & keyboard control")
        self.ctrl_btn.toggled.connect(self._on_ctrl_toggled)
        pill_l.addWidget(self.ctrl_btn)

        self.stop_btn = QtWidgets.QPushButton("STOP", self.pill)
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setToolTip("Emergency Stop (Esc): immediately halt actions and flush audio")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        pill_l.addWidget(self.stop_btn)

        self.pip_mode_btn = QtWidgets.QPushButton("▣", self.pill)
        self.pip_mode_btn.setProperty("class", "CircleBtn")
        self.pip_mode_btn.setToolTip("Switch to Picture-in-Picture mode")
        self.pip_mode_btn.clicked.connect(lambda: self.set_interface_mode("pip"))
        pill_l.addWidget(self.pip_mode_btn)

        self.orb_mode_btn = QtWidgets.QPushButton("◯", self.pill)
        self.orb_mode_btn.setProperty("class", "CircleBtn")
        self.orb_mode_btn.setToolTip("Minimize to floating orb")
        self.orb_mode_btn.clicked.connect(lambda: self.set_interface_mode("orb"))
        pill_l.addWidget(self.orb_mode_btn)

        self.expand_btn = QtWidgets.QPushButton("▾", self.pill)
        self.expand_btn.setProperty("class", "CircleBtn")
        self.expand_btn.setToolTip("Expand conversation, history & memory drawer")
        self.expand_btn.clicked.connect(self._toggle_drawer)
        pill_l.addWidget(self.expand_btn)

        self.settings_btn = QtWidgets.QPushButton("⚙", self.pill)
        self.settings_btn.setProperty("class", "CircleBtn")
        self.settings_btn.setToolTip("SPIDEY Settings")
        self.settings_btn.clicked.connect(self._open_settings)
        pill_l.addWidget(self.settings_btn)

        self.quit_btn = QtWidgets.QPushButton("✕", self.pill)
        self.quit_btn.setProperty("class", "CircleBtn")
        self.quit_btn.setToolTip("Quit SPIDEY")
        self.quit_btn.clicked.connect(self.close)
        pill_l.addWidget(self.quit_btn)

        self._root.addWidget(self.pill)

        # ==============================================================
        # MODE B: PICTURE-IN-PICTURE (~200x200)
        # ==============================================================
        self.pip_frame = QtWidgets.QFrame(self)
        self.pip_frame.setObjectName("PipFrame")
        self.pip_frame.setVisible(False)
        pip_l = QtWidgets.QVBoxLayout(self.pip_frame)
        pip_l.setContentsMargins(10, 8, 10, 10)
        pip_l.setSpacing(4)

        pip_top = QtWidgets.QHBoxLayout()
        self.pip_indicators = QtWidgets.QLabel("🎙 · 🖥", self.pip_frame)
        self.pip_indicators.setObjectName("MutedLabel")
        self.pip_min_btn = QtWidgets.QPushButton("◯", self.pip_frame)
        self.pip_min_btn.setProperty("class", "MiniBtn")
        self.pip_min_btn.setToolTip("Minimize to Orb")
        self.pip_min_btn.clicked.connect(lambda: self.set_interface_mode("orb"))
        self.pip_exp_btn = QtWidgets.QPushButton("⤢", self.pip_frame)
        self.pip_exp_btn.setProperty("class", "MiniBtn")
        self.pip_exp_btn.setToolTip("Expand to Pill")
        self.pip_exp_btn.clicked.connect(lambda: self.set_interface_mode("pill"))
        pip_top.addWidget(self.pip_indicators)
        pip_top.addStretch(1)
        pip_top.addWidget(self.pip_min_btn)
        pip_top.addWidget(self.pip_exp_btn)
        pip_l.addLayout(pip_top)

        self.pip_core = SpideyEnergyCore(92, self._palette, self.pip_frame)
        self.pip_core.clicked.connect(self._on_core_clicked)
        pip_l.addWidget(self.pip_core, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)

        self.pip_status_lbl = QtWidgets.QLabel(f"SPIDEY · {self._backend_label}", self.pip_frame)
        self.pip_status_lbl.setObjectName("StatusLabel")
        self.pip_status_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        pip_l.addWidget(self.pip_status_lbl)

        pip_bot = QtWidgets.QHBoxLayout()
        self.pip_mic_btn = QtWidgets.QPushButton("🎙", self.pip_frame)
        self.pip_mic_btn.setProperty("class", "MiniBtn")
        self.pip_mic_btn.setCheckable(True)
        self.pip_mic_btn.setChecked(self.cfg.mic_enabled_on_start)
        self.pip_mic_btn.toggled.connect(self.mic_btn.setChecked)
        self.pip_stop_btn = QtWidgets.QPushButton("STOP", self.pip_frame)
        self.pip_stop_btn.setObjectName("MiniStopBtn")
        self.pip_stop_btn.clicked.connect(self._on_stop_clicked)
        pip_bot.addWidget(self.pip_mic_btn)
        pip_bot.addStretch(1)
        pip_bot.addWidget(self.pip_stop_btn)
        pip_l.addLayout(pip_bot)

        self._root.addWidget(self.pip_frame)

        # ==============================================================
        # MODE C: MINI FLOATING ORB (~72x72)
        # ==============================================================
        self.orb_frame = QtWidgets.QFrame(self)
        self.orb_frame.setObjectName("OrbFrame")
        self.orb_frame.setFixedSize(72, 72)
        self.orb_frame.setVisible(False)
        orb_l = QtWidgets.QVBoxLayout(self.orb_frame)
        orb_l.setContentsMargins(6, 6, 6, 6)
        orb_l.setSpacing(0)

        self.mini_core = SpideyEnergyCore(56, self._palette, self.orb_frame)
        self.mini_core.setToolTip("SPIDEY Mini Orb · Click to expand, right-click for quick actions")
        self.mini_core.clicked.connect(lambda: self.set_interface_mode("pill"))
        orb_l.addWidget(self.mini_core, alignment=QtCore.Qt.AlignmentFlag.AlignCenter)
        self.orb_frame.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.orb_frame.customContextMenuRequested.connect(self._show_orb_menu)

        self._root.addWidget(self.orb_frame)

        # ==============================================================
        # EXPANDED CONVERSATION, HISTORY & MEMORY DRAWER
        # ==============================================================
        self.drawer = QtWidgets.QFrame(self)
        self.drawer.setObjectName("DrawerFrame")
        self.drawer.setVisible(False)
        d_lay = QtWidgets.QVBoxLayout(self.drawer)
        d_lay.setContentsMargins(12, 10, 12, 12)
        d_lay.setSpacing(8)

        d_top = QtWidgets.QHBoxLayout()
        self.new_chat_btn = QtWidgets.QPushButton("+ New Chat", self.drawer)
        self.new_chat_btn.setProperty("class", "GlassBtn")
        self.new_chat_btn.clicked.connect(self.new_conversation_requested.emit)
        self.temp_btn = QtWidgets.QPushButton("Temporary", self.drawer)
        self.temp_btn.setProperty("class", "GlassBtn")
        self.temp_btn.setCheckable(True)
        self.temp_btn.setChecked(self.cfg.temporary_mode)
        self.temp_btn.toggled.connect(self._on_temp_toggled)
        self.action_log_toggle = QtWidgets.QCheckBox("Show Action Log", self.drawer)
        self.action_log_toggle.setChecked(True)
        d_top.addWidget(self.new_chat_btn)
        d_top.addWidget(self.temp_btn)
        d_top.addStretch(1)
        d_top.addWidget(self.action_log_toggle)
        d_lay.addLayout(d_top)

        # JARVIS x Spider-Man Capability & Active Task Telemetry Strip
        self.cap_strip = QtWidgets.QFrame(self.drawer)
        self.cap_strip.setObjectName("CapStrip")
        cap_l = QtWidgets.QHBoxLayout(self.cap_strip)
        cap_l.setContentsMargins(8, 5, 8, 5)
        cap_l.setSpacing(6)
        self.backend_badge = QtWidgets.QLabel(self._backend_label, self.cap_strip)
        self.backend_badge.setObjectName("BackendBadge")
        self.backend_badge.setStyleSheet("font-size: 11px; font-weight: 600; padding: 2px 7px; border-radius: 9px; background: rgba(158, 146, 130, 32); border: 1px solid rgba(158, 146, 130, 90);")
        cap_l.addWidget(self.backend_badge)
        self.cap_pills: Dict[str, QtWidgets.QLabel] = {}
        for key, label in (
            ("gemini", "Gemini"),
            ("desktop", "Desktop ready"),
            ("mic", "Mic"),
            ("screen", "Screen"),
            ("bridge", "Tab Bridge"),
        ):
            lbl = QtWidgets.QLabel(f"● {label}", self.cap_strip)
            lbl.setStyleSheet("font-size: 11px; padding: 2px 7px; border-radius: 9px; background: rgba(59, 130, 246, 22); border: 1px solid rgba(59, 130, 246, 75);")
            cap_l.addWidget(lbl)
            self.cap_pills[key] = lbl
        cap_l.addStretch(1)
        d_lay.addWidget(self.cap_strip)

        self.task_banner = QtWidgets.QLabel("", self.drawer)
        self.task_banner.setObjectName("TaskBanner")
        self.task_banner.setVisible(False)
        self.task_banner.setWordWrap(True)
        self.task_banner.setStyleSheet("font-size: 11px; padding: 5px 9px; border-radius: 8px; background: rgba(185, 56, 48, 26); border: 1px solid rgba(185, 56, 48, 95);")
        d_lay.addWidget(self.task_banner)

        self.drawer_tabs = QtWidgets.QTabWidget(self.drawer)

        # Tab 1: Live Conversation
        conv_tab = QtWidgets.QWidget()
        conv_lay = QtWidgets.QVBoxLayout(conv_tab)
        mid_row = QtWidgets.QHBoxLayout()
        self.feed = QtWidgets.QTextEdit(conv_tab)
        self.feed.setObjectName("FeedView")
        self.feed.setReadOnly(True)
        self.feed.setMinimumHeight(185)
        mid_row.addWidget(self.feed, stretch=3)

        right_col = QtWidgets.QVBoxLayout()
        self.preview_lbl = QtWidgets.QLabel("Screen Preview\n(Dormant)", conv_tab)
        self.preview_lbl.setObjectName("PreviewThumb")
        self.preview_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.preview_lbl.setFixedSize(200, 125)
        self.action_lbl = QtWidgets.QLabel("No desktop actions yet.", conv_tab)
        self.action_lbl.setWordWrap(True)
        self.action_lbl.setObjectName("MutedLabel")
        self.action_lbl.setFixedWidth(200)
        right_col.addWidget(self.preview_lbl)
        right_col.addWidget(self.action_lbl)
        right_col.addStretch(1)
        mid_row.addLayout(right_col)
        conv_lay.addLayout(mid_row)

        prompt_row = QtWidgets.QHBoxLayout()
        self.prompt_input = QtWidgets.QLineEdit(conv_tab)
        self.prompt_input.setObjectName("PromptInput")
        self.prompt_input.setPlaceholderText("Ask SPIDEY anything or give a desktop task...")
        self.prompt_input.returnPressed.connect(self._on_send_text)
        self.send_btn = QtWidgets.QPushButton("Send", conv_tab)
        self.send_btn.setProperty("class", "GlassBtn")
        self.send_btn.clicked.connect(self._on_send_text)
        prompt_row.addWidget(self.prompt_input, stretch=1)
        prompt_row.addWidget(self.send_btn)
        conv_lay.addLayout(prompt_row)
        self.drawer_tabs.addTab(conv_tab, "Conversation")

        # Tab 2: History & Search
        hist_tab = QtWidgets.QWidget()
        hist_lay = QtWidgets.QVBoxLayout(hist_tab)
        search_row = QtWidgets.QHBoxLayout()
        self.history_search = QtWidgets.QLineEdit(hist_tab)
        self.history_search.setObjectName("SearchInput")
        self.history_search.setPlaceholderText("Search previous conversations & memories (FTS5)...")
        self.history_search.textChanged.connect(self._refresh_history_list)
        self.del_hist_btn = QtWidgets.QPushButton("Forget Selected", hist_tab)
        self.del_hist_btn.setProperty("class", "GlassBtn")
        self.del_hist_btn.clicked.connect(self._on_delete_selected_session)
        search_row.addWidget(self.history_search, stretch=1)
        search_row.addWidget(self.del_hist_btn)
        hist_lay.addLayout(search_row)

        self.history_list = QtWidgets.QListWidget(hist_tab)
        self.history_list.setObjectName("HistoryList")
        self.history_list.itemDoubleClicked.connect(self._on_history_item_activated)
        hist_lay.addWidget(self.history_list, stretch=1)
        self.drawer_tabs.addTab(hist_tab, "History && Memory")

        d_lay.addWidget(self.drawer_tabs)
        self._root.addWidget(self.drawer)

    def _wire_signals(self) -> None:
        self.bridge.status_changed.connect(self._on_status_changed)
        self.bridge.transcript_received.connect(self._on_transcript)
        self.bridge.action_logged.connect(self._on_action_logged)
        self.bridge.mic_level_changed.connect(self._on_mic_level)
        self.bridge.spk_level_changed.connect(self._on_spk_level)
        self.bridge.speech_state_changed.connect(self._on_speech_state)
        self.bridge.error_received.connect(self._on_error)
        self.bridge.preview_updated.connect(self._on_preview_updated)
        self.bridge.confirm_requested.connect(self._on_confirm_requested)
        self.bridge.history_dirty.connect(self._refresh_history_list)

    def apply_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.setStyleSheet(build_theme_qss(palette))
        self.orb.set_palette(palette)
        self.pip_core.set_palette(palette)
        self.mini_core.set_palette(palette)
        self.wave_bar.set_palette(palette)

    def apply_motion_prefs(self) -> None:
        for core in (self.orb, self.pip_core, self.mini_core):
            core.set_motion_prefs(self.cfg.animation_intensity, self.cfg.reduced_motion)

    def set_interface_mode(self, mode: str, *, save: bool = True) -> None:
        norm = mode.strip().lower()
        if norm not in ("pill", "pip", "orb"):
            norm = "pill"
        self._mode = norm
        if save:
            self.cfg.interface_mode = norm
            self.cfg.save()

        self.pill.setVisible(norm == "pill")
        self.pip_frame.setVisible(norm == "pip")
        self.orb_frame.setVisible(norm == "orb")

        if norm != "pill":
            self._expanded = False
            self.drawer.setVisible(False)
            self.expand_btn.setText("▾")

        self._apply_window_size()

    def _apply_window_size(self) -> None:
        if self._mode == "orb":
            w, h = 84, 84
        elif self._mode == "pip":
            s = max(160, min(340, int(self.cfg.pip_size)))
            self.pip_frame.setFixedSize(s, s)
            w, h = s + 12, s + 12
        else:
            w, h = (760, 395) if self._expanded else (760, 74)
        self.setFixedSize(w, h)
        self.resize(w, h)

    def open_history_drawer(self) -> None:
        if self._mode != "pill":
            self.set_interface_mode("pill")
        if not self._expanded:
            self._toggle_drawer()
        self.drawer_tabs.setCurrentIndex(1)
        self._refresh_history_list()

    def open_settings_dialog(self) -> None:
        self._open_settings()

    def update_capability_strip(self, caps: Dict[str, Any]) -> None:
        """Updates the capability pills and backend badge from RuntimeState."""
        if hasattr(self, "backend_badge"):
            backend_label = caps.get("backend_label")
            if backend_label:
                self._backend_label = str(backend_label)
                self.backend_badge.setText(self._backend_label)
        if not hasattr(self, "cap_pills"):
            return
        screen_on = caps.get("screen_sharing") is True or caps.get("screen_sharing") == "ready"
        desktop_ready = bool(
            caps.get("desktop_ready")
            if "desktop_ready" in caps
            else (caps.get("mouse_input") == "ready" and not caps.get("emergency_stop"))
        )
        mapping = {
            "gemini": ("Gemini", caps.get("gemini_connection") == "ready", True),
            "desktop": ("Desktop ready", desktop_ready, True),
            "mic": ("Mic", caps.get("microphone") == "ready", True),
            "screen": ("Screen", screen_on, True),
            "bridge": ("Tab Bridge", caps.get("browser_metadata") == "ready", False),
        }
        for key, (label, is_ready, required) in mapping.items():
            pill = self.cap_pills.get(key)
            if pill is None:
                continue
            if is_ready:
                pill.setText(f"● {label}")
                pill.setStyleSheet("font-size: 11px; padding: 2px 7px; border-radius: 9px; color: #93C5FD; background: rgba(59, 130, 246, 36); border: 1px solid rgba(96, 165, 250, 120);")
            elif not required:
                pill.setText(f"○ {label} (opt)")
                pill.setStyleSheet("font-size: 11px; padding: 2px 7px; border-radius: 9px; opacity: 0.72; background: rgba(158, 146, 130, 24); border: 1px solid rgba(158, 146, 130, 70);")
            else:
                pill.setText(f"○ {label}")
                pill.setStyleSheet("font-size: 11px; padding: 2px 7px; border-radius: 9px; color: #FCA5A5; background: rgba(185, 56, 48, 28); border: 1px solid rgba(217, 98, 89, 110);")

    def update_task_banner(self, task_summary: str) -> None:
        if not hasattr(self, "task_banner"):
            return
        clean = (task_summary or "").strip()
        self.task_banner.setVisible(bool(clean))
        self.task_banner.setText(clean)

    def _toggle_drawer(self) -> None:
        if self._mode != "pill":
            self.set_interface_mode("pill")
        self._expanded = not self._expanded
        self.expand_btn.setText("▴" if self._expanded else "▾")
        if self._expanded:
            self._refresh_history_list()
            self.drawer.setVisible(True)
            if not getattr(self.cfg, "reduced_motion", False):
                anim = QtCore.QPropertyAnimation(self.drawer, b"maximumHeight", self)
                anim.setDuration(180)
                anim.setStartValue(0)
                anim.setEndValue(440)
                anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
                anim.start(QtCore.QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)
            else:
                self.drawer.setMaximumHeight(440)
        else:
            self.drawer.setVisible(False)
        self._apply_window_size()

    def _on_core_clicked(self) -> None:
        if not self._is_connected:
            self.connect_requested.emit()
        elif self._mode == "orb":
            self.set_interface_mode("pill")

    def _show_orb_menu(self, pos: QtCore.QPoint) -> None:
        menu = QtWidgets.QMenu(self)
        menu.addAction("Expand to Pill", lambda: self.set_interface_mode("pill"))
        menu.addAction("Picture-in-Picture", lambda: self.set_interface_mode("pip"))
        menu.addAction("Emergency STOP", self._on_stop_clicked)
        menu.addSeparator()
        menu.addAction("Settings", self._open_settings)
        menu.addAction("Quit SPIDEY", self.close)
        menu.exec(self.orb_frame.mapToGlobal(pos))

    def _on_connect_clicked(self) -> None:
        if self._is_connected:
            self.disconnect_requested.emit()
        else:
            self.connect_requested.emit()

    def _on_mic_toggled(self, checked: bool) -> None:
        self.mic_btn.setText("🎙" if checked else "🔇")
        if self.pip_mic_btn.isChecked() != checked:
            self.pip_mic_btn.blockSignals(True)
            self.pip_mic_btn.setChecked(checked)
            self.pip_mic_btn.blockSignals(False)
        self._update_compact_indicators()
        self.mic_toggled.emit(checked)

    def _on_screen_toggled(self, checked: bool) -> None:
        if not checked:
            self.preview_lbl.clear()
            self.preview_lbl.setText("Screen Preview\n(Off)")
        self._update_compact_indicators()
        self.screen_toggled.emit(checked)

    def _on_ctrl_toggled(self, checked: bool) -> None:
        self.cfg.allow_desktop_control = checked
        self.cfg.save()
        self.control_toggled.emit(checked)

    def _on_temp_toggled(self, checked: bool) -> None:
        self.cfg.temporary_mode = checked
        self.cfg.save()
        self.append_feed("system", "Temporary conversation mode ON (not saved)." if checked else "Persistent memory ON.")

    def _update_compact_indicators(self) -> None:
        mic_txt = "🎙" if self.mic_btn.isChecked() else "🔇"
        scr_txt = "🖥" if self.screen_btn.isChecked() else "⏸"
        self.pip_indicators.setText(f"{mic_txt} · {scr_txt}")

    def _on_stop_clicked(self) -> None:
        self.stop_requested.emit()
        self.append_feed("system", "Emergency STOP triggered — desktop actions halted and audio flushed.")

    def _on_send_text(self) -> None:
        txt = self.prompt_input.text().strip()
        if not txt:
            return
        self.prompt_input.clear()
        self.append_feed("user", txt)
        self.text_submitted.emit(txt)

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.cfg, self.memory, self.bridge, self._palette, self.run_cmd, self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.ctrl_btn.setChecked(self.cfg.allow_desktop_control)
            self.temp_btn.setChecked(self.cfg.temporary_mode)
            self.apply_palette(resolve_palette(self.cfg.theme_mode))
            self.apply_motion_prefs()
            self._apply_window_size()
            self.settings_updated.emit()

    def _refresh_history_list(self) -> None:
        self.history_list.clear()
        if self.memory is None:
            return
        q = self.history_search.text().strip() if hasattr(self, "history_search") else ""
        sessions = self.memory.search_sessions(q) if q else self.memory.list_sessions()
        for s in sessions:
            item = QtWidgets.QListWidgetItem(s.title)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, s.id)
            self.history_list.addItem(item)

    def _on_history_item_activated(self, item: QtWidgets.QListWidgetItem) -> None:
        sid = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if sid is not None:
            self.session_selected.emit(int(sid))
            self.drawer_tabs.setCurrentIndex(0)

    def _on_delete_selected_session(self) -> None:
        item = self.history_list.currentItem()
        if not item:
            return
        sid = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if sid is not None:
            self.session_deleted.emit(int(sid))
            self._refresh_history_list()

    @QtCore.Slot(str, str)
    def _on_status_changed(self, state: str, message: str) -> None:
        for core in (self.orb, self.pip_core, self.mini_core):
            core.set_state(state)
        display_msg = message
        if state in ("dormant", "local_only") and self._backend_label not in message:
            display_msg = f"{message} · {self._backend_label}"
        self.status_lbl.setText(display_msg)
        self.pip_status_lbl.setText(f"SPIDEY · {state.title()} · {self._backend_label}")
        self._is_connected = state not in ("dormant", "disconnected", "error")
        self.connect_btn.setText("Sleep" if self._is_connected else "Wake")

    @QtCore.Slot(str, str)
    def _on_transcript(self, role: str, text: str) -> None:
        self.append_feed(role, text)

    @QtCore.Slot(str, str)
    def _on_action_logged(self, kind: str, summary: str) -> None:
        self.action_lbl.setText(f"[{kind}] {summary}")
        if self.action_log_toggle.isChecked():
            self.append_feed("action", summary)

    @QtCore.Slot(float)
    def _on_mic_level(self, lvl: float) -> None:
        for core in (self.orb, self.pip_core, self.mini_core):
            core.set_mic_level(lvl)
        self.wave_bar.push_level(lvl, speech_validated=self._speech_active)

    @QtCore.Slot(float)
    def _on_spk_level(self, lvl: float) -> None:
        for core in (self.orb, self.pip_core, self.mini_core):
            core.set_spk_level(lvl)
        if lvl > 0.03:
            self.wave_bar.push_level(lvl, speech_validated=True)

    @QtCore.Slot(bool)
    def _on_speech_state(self, active: bool) -> None:
        self._speech_active = active
        for core in (self.orb, self.pip_core, self.mini_core):
            core.set_speech_validated(active)

    @QtCore.Slot(str)
    def _on_error(self, message: str) -> None:
        self.append_feed("error", message)

    @QtCore.Slot(bytes)
    def _on_preview_updated(self, jpeg_bytes: bytes) -> None:
        pix = QtGui.QPixmap()
        if pix.loadFromData(jpeg_bytes, "JPEG"):
            scaled = pix.scaled(
                self.preview_lbl.size(),
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            self.preview_lbl.setPixmap(scaled)

    @QtCore.Slot(str, str, object, object)
    def _on_confirm_requested(
        self,
        title: str,
        detail: str,
        result_box: dict,
        done_event: threading.Event,
    ) -> None:
        box = QtWidgets.QMessageBox(self)
        box.setStyleSheet(build_theme_qss(self._palette))
        box.setWindowTitle(title)
        box.setText(detail)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        allow_btn = box.addButton("Allow Action", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        deny_btn = box.addButton("Deny", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setWindowFlags(box.windowFlags() | QtCore.Qt.WindowType.WindowStaysOnTopHint)

        # Wake blocked confirmation dialog immediately on Emergency STOP
        wake_timer = QtCore.QTimer(box)
        wake_timer.setInterval(40)
        wake_timer.timeout.connect(lambda: box.reject() if done_event.is_set() else None)
        wake_timer.start()

        box.exec()
        wake_timer.stop()
        result_box["approved"] = (not done_event.is_set()) and (box.clickedButton() == allow_btn)
        done_event.set()

    def append_feed(self, role: str, text: str) -> None:
        pal = self._palette
        colors = {
            "user": (pal.accent, "You"),
            "spidey": (pal.text_primary, "SPIDEY"),
            "sky": (pal.text_primary, "SPIDEY"),
            "action": (pal.amber, "Action"),
            "error": (pal.crimson, "Error"),
            "system": (pal.text_muted, "System"),
        }
        color, label = colors.get(role, (pal.text_primary, role.title()))
        escaped = (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br>")
        )
        self.feed.append(f'<span style="color:{color};font-weight:700;">{label}:</span> {escaped}')

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            wh = self.windowHandle()
            if wh is not None and wh.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)
