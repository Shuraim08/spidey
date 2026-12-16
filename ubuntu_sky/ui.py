"""Modern floating PySide6 interface for Ubuntu-Sky (Skydive-inspired Wayland UX)."""

from __future__ import annotations

import math
import threading
from typing import Optional

from PySide6 import QtCore, QtGui, QtWidgets

from ubuntu_sky.config import DEFAULT_VOICE_NAME, SUPPORTED_LIVE_MODELS, SkyConfig

PRESET_VOICES = ["Puck", "Charon", "Kore", "Fenrir", "Aoede", "Leda", "Orus", "Zephyr"]

DARK_QSS = """
QWidget#SkyRoot {
    background: transparent;
    font-family: "Ubuntu Sans", "Inter", "Segoe UI", sans-serif;
}
QFrame#PillFrame {
    background-color: rgba(15, 21, 33, 236);
    border: 1px solid rgba(116, 185, 255, 72);
    border-radius: 30px;
}
QFrame#DrawerFrame {
    background-color: rgba(15, 21, 33, 240);
    border: 1px solid rgba(116, 185, 255, 58);
    border-radius: 18px;
}
QLabel#TitleLabel {
    color: #F0F6FC;
    font-size: 13px;
    font-weight: 700;
}
QLabel#StatusLabel {
    color: #93C5FD;
    font-size: 11px;
    font-weight: 500;
}
QPushButton.IconBtn {
    background-color: rgba(255, 255, 255, 16);
    color: #E2E8F0;
    border: 1px solid rgba(255, 255, 255, 24);
    border-radius: 17px;
    padding: 0px 12px;
    min-height: 34px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton.CircleBtn {
    background-color: rgba(255, 255, 255, 16);
    color: #E2E8F0;
    border: 1px solid rgba(255, 255, 255, 24);
    border-radius: 17px;
    padding: 0px;
    min-width: 34px;
    max-width: 34px;
    min-height: 34px;
    max-height: 34px;
    font-size: 13px;
    font-weight: 600;
}
QPushButton.CircleBtn:hover {
    background-color: rgba(116, 185, 255, 42);
    border-color: rgba(116, 185, 255, 120);
}
QPushButton.IconBtn:hover {
    background-color: rgba(116, 185, 255, 42);
    border-color: rgba(116, 185, 255, 120);
}
QPushButton.IconBtn:checked {
    background-color: rgba(14, 165, 233, 72);
    border-color: rgba(56, 189, 248, 180);
    color: #FFFFFF;
}
QPushButton#StopBtn {
    background-color: rgba(220, 38, 38, 220);
    color: #FFFFFF;
    border: 1px solid rgba(252, 165, 165, 140);
    border-radius: 17px;
    padding: 0px 14px;
    min-height: 34px;
    font-size: 12px;
    font-weight: 700;
}
QPushButton#StopBtn:hover {
    background-color: rgba(239, 68, 68, 245);
}
QPushButton#ConnectBtn {
    background-color: rgba(16, 185, 129, 200);
    color: #FFFFFF;
    border: 1px solid rgba(110, 231, 183, 120);
    border-radius: 17px;
    padding: 0px 13px;
    min-height: 34px;
    font-size: 12px;
    font-weight: 700;
}
QPushButton#ConnectBtn:hover {
    background-color: rgba(5, 150, 105, 235);
}
QPushButton#ConnectBtn[connected="true"] {
    background-color: rgba(59, 130, 246, 180);
    border-color: rgba(147, 197, 253, 120);
}
QTextEdit#FeedView {
    background-color: rgba(9, 13, 22, 190);
    color: #E2E8F0;
    border: 1px solid rgba(255, 255, 255, 18);
    border-radius: 12px;
    padding: 8px;
    font-size: 12px;
}
QLineEdit#PromptInput {
    background-color: rgba(9, 13, 22, 220);
    color: #F8FAFC;
    border: 1px solid rgba(116, 185, 255, 65);
    border-radius: 12px;
    padding: 8px 12px;
    font-size: 12px;
}
QLineEdit#PromptInput:focus {
    border-color: #38BDF8;
}
QLabel#PreviewThumb {
    background-color: rgba(9, 13, 22, 210);
    border: 1px solid rgba(255, 255, 255, 24);
    border-radius: 10px;
    color: #64748B;
    font-size: 11px;
}
"""


class SkyUiBridge(QtCore.QObject):
    """Thread-safe signal bridge from background audio/vision/Live threads to Qt GUI."""

    status_changed = QtCore.Signal(str, str)
    transcript_received = QtCore.Signal(str, str)
    action_logged = QtCore.Signal(str, str)
    mic_level_changed = QtCore.Signal(float)
    spk_level_changed = QtCore.Signal(float)
    error_received = QtCore.Signal(str)
    preview_updated = QtCore.Signal(bytes)
    confirm_requested = QtCore.Signal(str, str, object, object)


class SkyOrbWidget(QtWidgets.QWidget):
    """Animated live sky orb reflecting mic/speaker activity and assistant state."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(40, 40)
        self._state = "idle"
        self._mic_level = 0.0
        self._spk_level = 0.0
        self._phase = 0.0

        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(33)

    def set_state(self, state: str) -> None:
        self._state = state
        self.update()

    def set_mic_level(self, lvl: float) -> None:
        self._mic_level = max(self._mic_level * 0.65, min(1.0, float(lvl)))

    def set_spk_level(self, lvl: float) -> None:
        self._spk_level = max(self._spk_level * 0.65, min(1.0, float(lvl)))

    def _tick(self) -> None:
        self._phase = (self._phase + 0.14) % (2.0 * math.pi)
        self._mic_level *= 0.88
        self._spk_level *= 0.88
        self.update()

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        energy = max(self._mic_level, self._spk_level)

        if self._state in ("error", "paused"):
            c_outer = QtGui.QColor(239, 68, 68, 95)
            c_core = QtGui.QColor(248, 113, 113)
        elif self._spk_level > 0.05:
            c_outer = QtGui.QColor(56, 189, 248, 120)
            c_core = QtGui.QColor(125, 211, 252)
        elif self._state == "live":
            c_outer = QtGui.QColor(16, 185, 129, 100)
            c_core = QtGui.QColor(52, 211, 153)
        elif self._state in ("connecting", "reconnecting"):
            c_outer = QtGui.QColor(245, 158, 11, 100)
            c_core = QtGui.QColor(251, 191, 36)
        else:
            c_outer = QtGui.QColor(96, 165, 250, 70)
            c_core = QtGui.QColor(59, 130, 246)

        pulse = 1.0 + 0.12 * math.sin(self._phase) + 0.35 * energy
        r_outer = min(18.5, 12.5 * pulse)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(c_outer)
        p.drawEllipse(QtCore.QPointF(cx, cy), r_outer, r_outer)

        r_core = 8.0 + 3.0 * energy
        grad = QtGui.QRadialGradient(cx - 2, cy - 2, r_core * 1.3)
        grad.setColorAt(0.0, QtGui.QColor(255, 255, 255, 230))
        grad.setColorAt(0.55, c_core)
        grad.setColorAt(1.0, c_core.darker(140))
        p.setBrush(grad)
        p.drawEllipse(QtCore.QPointF(cx, cy), r_core, r_core)


class ConsentDialog(QtWidgets.QDialog):
    """Explicit user consent prompt before starting Wayland capture and desktop control."""

    def __init__(self, cfg: SkyConfig, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Ubuntu-Sky · Consent & Permissions")
        self.setMinimumWidth(460)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(12)

        header = QtWidgets.QLabel("<b>Authorize Ubuntu-Sky Live Desktop Session</b>", self)
        header.setStyleSheet("font-size: 15px;")
        layout.addWidget(header)

        desc = QtWidgets.QLabel(
            "Ubuntu-Sky runs natively on Wayland and will request GNOME Portal access for:\n"
            "• Screen streaming via XDG ScreenCast & PipeWire\n"
            "• Audio conversation via microphone (16 kHz) and speaker (24 kHz) via Gemini Live API\n"
            "• Authorized mouse & keyboard control via XDG RemoteDesktop & libei\n\n"
            "You can press the crimson STOP button at any time to halt all desktop actions.",
            self,
        )
        desc.setWordWrap(True)
        layout.addWidget(desc)

        self.chk_control = QtWidgets.QCheckBox(
            "Allow autonomous mouse & keyboard desktop control (via libei)", self
        )
        self.chk_control.setChecked(cfg.allow_desktop_control)
        layout.addWidget(self.chk_control)

        self.chk_confirm = QtWidgets.QCheckBox(
            "Ask confirmation before consequential actions (commands, destructive shortcuts)",
            self,
        )
        self.chk_confirm.setChecked(cfg.require_confirm_consequential)
        layout.addWidget(self.chk_confirm)

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        btns.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText("Continue & Grant Access")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)


class SettingsDialog(QtWidgets.QDialog):
    """Configuration dialog for Gemini API key, free-tier Live models, and stream settings."""

    def __init__(self, cfg: SkyConfig, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Ubuntu-Sky · Settings")
        self.setMinimumWidth(460)

        form = QtWidgets.QFormLayout(self)

        self.api_key_edit = QtWidgets.QLineEdit(cfg.gemini_api_key, self)
        self.api_key_edit.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("GEMINI_API_KEY (or set in environment)")
        form.addRow("Gemini API Key:", self.api_key_edit)

        self.model_combo = QtWidgets.QComboBox(self)
        self.model_combo.setEditable(True)
        for m in SUPPORTED_LIVE_MODELS:
            self.model_combo.addItem(m)
        self.model_combo.setCurrentText(cfg.model)
        form.addRow("Gemini Live Model:", self.model_combo)

        self.voice_combo = QtWidgets.QComboBox(self)
        self.voice_combo.setEditable(True)
        for v in PRESET_VOICES:
            self.voice_combo.addItem(v)
        self.voice_combo.setCurrentText(cfg.voice_name or DEFAULT_VOICE_NAME)
        form.addRow("Voice Preset:", self.voice_combo)

        self.thinking_combo = QtWidgets.QComboBox(self)
        self.thinking_combo.addItems(["minimal", "low", "medium", "high"])
        self.thinking_combo.setCurrentText(cfg.thinking_level)
        form.addRow("Reasoning Level:", self.thinking_combo)

        self.fps_spin = QtWidgets.QDoubleSpinBox(self)
        self.fps_spin.setRange(0.25, 3.0)
        self.fps_spin.setSingleStep(0.25)
        self.fps_spin.setValue(float(cfg.screen_fps))
        form.addRow("Screen Stream FPS:", self.fps_spin)

        self.chk_proactive = QtWidgets.QCheckBox("Enable Proactive Video (gemini-4-live)", self)
        self.chk_proactive.setChecked(cfg.proactive_video)
        form.addRow("", self.chk_proactive)

        self.chk_control = QtWidgets.QCheckBox("Allow desktop mouse & keyboard control", self)
        self.chk_control.setChecked(cfg.allow_desktop_control)
        form.addRow("", self.chk_control)

        self.chk_confirm = QtWidgets.QCheckBox("Require confirmation for consequential actions", self)
        self.chk_confirm.setChecked(cfg.require_confirm_consequential)
        form.addRow("", self.chk_confirm)

        self.reset_token_btn = QtWidgets.QPushButton("Clear Saved Portal Consent Token", self)
        self.reset_token_btn.clicked.connect(self._clear_restore_token)
        form.addRow("Portal Consent:", self.reset_token_btn)

        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Save
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        btns.accepted.connect(self._save_and_accept)
        btns.rejected.connect(self.reject)
        form.addRow(btns)

    def _clear_restore_token(self) -> None:
        self.cfg.portal_restore_token = ""
        self.reset_token_btn.setText("Cleared (will prompt next connect)")
        self.reset_token_btn.setEnabled(False)

    def _save_and_accept(self) -> None:
        self.cfg.gemini_api_key = self.api_key_edit.text().strip()
        self.cfg.model = self.model_combo.currentText().strip() or SUPPORTED_LIVE_MODELS[0]
        self.cfg.voice_name = self.voice_combo.currentText().strip() or DEFAULT_VOICE_NAME
        self.cfg.thinking_level = self.thinking_combo.currentText().strip()
        self.cfg.screen_fps = float(self.fps_spin.value())
        self.cfg.proactive_video = self.chk_proactive.isChecked()
        self.cfg.allow_desktop_control = self.chk_control.isChecked()
        self.cfg.require_confirm_consequential = self.chk_confirm.isChecked()
        self.cfg.save()
        self.accept()


class FloatingSkyWindow(QtWidgets.QWidget):
    """Floating Skydive-style desktop assistant pill + expandable workspace drawer."""

    connect_requested = QtCore.Signal()
    disconnect_requested = QtCore.Signal()
    mic_toggled = QtCore.Signal(bool)
    screen_toggled = QtCore.Signal(bool)
    control_toggled = QtCore.Signal(bool)
    stop_requested = QtCore.Signal()
    text_submitted = QtCore.Signal(str)
    settings_updated = QtCore.Signal()

    def __init__(self, cfg: SkyConfig, bridge: SkyUiBridge) -> None:
        super().__init__()
        self.cfg = cfg
        self.bridge = bridge
        self._is_connected = False
        self._expanded = False

        self.setObjectName("SkyRoot")
        self.setWindowTitle("Ubuntu-Sky")
        self.setWindowFlags(
            QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(DARK_QSS)

        self._build_ui()
        self._wire_signals()

        # Escape key acts as immediate Emergency Stop when window is focused
        esc = QtGui.QShortcut(QtGui.QKeySequence("Escape"), self)
        esc.activated.connect(self._on_stop_clicked)

        self._apply_compact_size()

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # --- Top Floating Pill ---
        self.pill = QtWidgets.QFrame(self)
        self.pill.setObjectName("PillFrame")
        self.pill.setFixedHeight(60)
        pill_layout = QtWidgets.QHBoxLayout(self.pill)
        pill_layout.setContentsMargins(12, 8, 12, 8)
        pill_layout.setSpacing(8)

        self.orb = SkyOrbWidget(self.pill)
        pill_layout.addWidget(self.orb)

        title_box = QtWidgets.QVBoxLayout()
        title_box.setSpacing(1)
        self.title_lbl = QtWidgets.QLabel("Ubuntu-Sky", self.pill)
        self.title_lbl.setObjectName("TitleLabel")
        self.status_lbl = QtWidgets.QLabel("Ready · Wayland Native", self.pill)
        self.status_lbl.setObjectName("StatusLabel")
        self.status_lbl.setMinimumWidth(145)
        self.status_lbl.setMaximumWidth(175)
        title_box.addWidget(self.title_lbl)
        title_box.addWidget(self.status_lbl)
        pill_layout.addLayout(title_box)

        self.connect_btn = QtWidgets.QPushButton("Start Live", self.pill)
        self.connect_btn.setObjectName("ConnectBtn")
        self.connect_btn.setProperty("connected", "false")
        self.connect_btn.clicked.connect(self._on_connect_clicked)
        pill_layout.addWidget(self.connect_btn)

        self.mic_btn = QtWidgets.QPushButton("Mic On", self.pill)
        self.mic_btn.setProperty("class", "IconBtn")
        self.mic_btn.setCheckable(True)
        self.mic_btn.setChecked(True)
        self.mic_btn.toggled.connect(self._on_mic_toggled)
        pill_layout.addWidget(self.mic_btn)

        self.screen_btn = QtWidgets.QPushButton("Screen", self.pill)
        self.screen_btn.setProperty("class", "IconBtn")
        self.screen_btn.setCheckable(True)
        self.screen_btn.setChecked(True)
        self.screen_btn.toggled.connect(self._on_screen_toggled)
        pill_layout.addWidget(self.screen_btn)

        self.ctrl_btn = QtWidgets.QPushButton("Control", self.pill)
        self.ctrl_btn.setProperty("class", "IconBtn")
        self.ctrl_btn.setCheckable(True)
        self.ctrl_btn.setChecked(self.cfg.allow_desktop_control)
        self.ctrl_btn.toggled.connect(self._on_ctrl_toggled)
        pill_layout.addWidget(self.ctrl_btn)

        self.stop_btn = QtWidgets.QPushButton("STOP", self.pill)
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setToolTip("Emergency Stop (Esc): halt mouse/keyboard and flush voice")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        pill_layout.addWidget(self.stop_btn)

        self.expand_btn = QtWidgets.QPushButton("▾", self.pill)
        self.expand_btn.setProperty("class", "CircleBtn")
        self.expand_btn.setToolTip("Toggle live transcript & preview drawer")
        self.expand_btn.clicked.connect(self._toggle_drawer)
        pill_layout.addWidget(self.expand_btn)

        self.settings_btn = QtWidgets.QPushButton("⚙", self.pill)
        self.settings_btn.setProperty("class", "CircleBtn")
        self.settings_btn.setToolTip("Settings & API Key")
        self.settings_btn.clicked.connect(self._open_settings)
        pill_layout.addWidget(self.settings_btn)

        self.quit_btn = QtWidgets.QPushButton("✕", self.pill)
        self.quit_btn.setProperty("class", "CircleBtn")
        self.quit_btn.setToolTip("Quit Ubuntu-Sky")
        self.quit_btn.clicked.connect(self.close)
        pill_layout.addWidget(self.quit_btn)

        root.addWidget(self.pill)

        # --- Expandable Drawer ---
        self.drawer = QtWidgets.QFrame(self)
        self.drawer.setObjectName("DrawerFrame")
        self.drawer.setVisible(False)
        drawer_layout = QtWidgets.QVBoxLayout(self.drawer)
        drawer_layout.setContentsMargins(12, 12, 12, 12)
        drawer_layout.setSpacing(8)

        mid_row = QtWidgets.QHBoxLayout()
        mid_row.setSpacing(10)

        self.feed = QtWidgets.QTextEdit(self.drawer)
        self.feed.setObjectName("FeedView")
        self.feed.setReadOnly(True)
        self.feed.setMinimumHeight(180)
        mid_row.addWidget(self.feed, stretch=3)

        right_col = QtWidgets.QVBoxLayout()
        right_col.setSpacing(6)
        self.preview_lbl = QtWidgets.QLabel("Screen Preview\n(Disconnected)", self.drawer)
        self.preview_lbl.setObjectName("PreviewThumb")
        self.preview_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.preview_lbl.setFixedSize(200, 125)
        right_col.addWidget(self.preview_lbl)

        self.action_lbl = QtWidgets.QLabel("No desktop actions yet.", self.drawer)
        self.action_lbl.setWordWrap(True)
        self.action_lbl.setStyleSheet("color: #CBD5E1; font-size: 11px;")
        self.action_lbl.setFixedWidth(200)
        right_col.addWidget(self.action_lbl)
        right_col.addStretch(1)
        mid_row.addLayout(right_col)

        drawer_layout.addLayout(mid_row)

        prompt_row = QtWidgets.QHBoxLayout()
        self.prompt_input = QtWidgets.QLineEdit(self.drawer)
        self.prompt_input.setObjectName("PromptInput")
        self.prompt_input.setPlaceholderText("Ask Ubuntu-Sky or type a desktop instruction...")
        self.prompt_input.returnPressed.connect(self._on_send_text)
        prompt_row.addWidget(self.prompt_input, stretch=1)

        self.send_btn = QtWidgets.QPushButton("Send", self.drawer)
        self.send_btn.setProperty("class", "IconBtn")
        self.send_btn.clicked.connect(self._on_send_text)
        prompt_row.addWidget(self.send_btn)
        drawer_layout.addLayout(prompt_row)

        root.addWidget(self.drawer)

    def _wire_signals(self) -> None:
        self.bridge.status_changed.connect(self._on_status_changed)
        self.bridge.transcript_received.connect(self._on_transcript)
        self.bridge.action_logged.connect(self._on_action_logged)
        self.bridge.mic_level_changed.connect(self.orb.set_mic_level)
        self.bridge.spk_level_changed.connect(self.orb.set_spk_level)
        self.bridge.error_received.connect(self._on_error)
        self.bridge.preview_updated.connect(self._on_preview_updated)
        self.bridge.confirm_requested.connect(self._on_confirm_requested)

    def _apply_compact_size(self) -> None:
        if self._expanded:
            self.setFixedSize(780, 340)
        else:
            self.setFixedSize(780, 74)

    def _toggle_drawer(self) -> None:
        self._expanded = not self._expanded
        self.drawer.setVisible(self._expanded)
        self.expand_btn.setText("▴" if self._expanded else "▾")
        self._apply_compact_size()

    def _on_connect_clicked(self) -> None:
        if self._is_connected:
            self.disconnect_requested.emit()
        else:
            self.connect_requested.emit()

    def _on_mic_toggled(self, checked: bool) -> None:
        self.mic_btn.setText("Mic On" if checked else "Muted")
        self.mic_toggled.emit(checked)

    def _on_screen_toggled(self, checked: bool) -> None:
        self.screen_btn.setText("Screen" if checked else "Paused")
        self.screen_toggled.emit(checked)

    def _on_ctrl_toggled(self, checked: bool) -> None:
        self.cfg.allow_desktop_control = checked
        self.cfg.save()
        self.control_toggled.emit(checked)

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
        dlg = SettingsDialog(self.cfg, self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.ctrl_btn.setChecked(self.cfg.allow_desktop_control)
            self.settings_updated.emit()

    @QtCore.Slot(str, str)
    def _on_status_changed(self, state: str, message: str) -> None:
        self.orb.set_state(state)
        self.status_lbl.setText(message)
        self._is_connected = state in ("live", "connecting", "reconnecting", "paused")
        self.connect_btn.setText("Stop Live" if self._is_connected else "Start Live")
        self.connect_btn.setProperty("connected", "true" if self._is_connected else "false")
        self.connect_btn.style().unpolish(self.connect_btn)
        self.connect_btn.style().polish(self.connect_btn)

    @QtCore.Slot(str, str)
    def _on_transcript(self, role: str, text: str) -> None:
        self.append_feed(role, text)

    @QtCore.Slot(str, str)
    def _on_action_logged(self, kind: str, summary: str) -> None:
        self.action_lbl.setText(f"[{kind}] {summary}")
        self.append_feed("action", summary)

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
        box.setWindowTitle(title)
        box.setText(detail)
        box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        allow_btn = box.addButton("Allow Action", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Deny", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setWindowFlags(box.windowFlags() | QtCore.Qt.WindowType.WindowStaysOnTopHint)
        box.exec()
        result_box["approved"] = box.clickedButton() == allow_btn
        done_event.set()

    def append_feed(self, role: str, text: str) -> None:
        colors = {
            "user": ("#38BDF8", "You"),
            "sky": ("#34D399", "Sky"),
            "action": ("#FBBF24", "Action"),
            "error": ("#F87171", "Error"),
            "system": ("#94A3B8", "System"),
        }
        color, label = colors.get(role, ("#E2E8F0", role.title()))
        escaped = (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br>")
        )
        self.feed.append(f'<span style="color:{color};font-weight:700;">{label}:</span> {escaped}')

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        # Native Wayland compositor drag via startSystemMove
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            wh = self.windowHandle()
            if wh is not None and wh.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)
