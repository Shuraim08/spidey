"""Application controller wiring XDG Portal, PipeWire, libei, audio, Gemini Live, and UI."""

from __future__ import annotations

import sys
import threading
from typing import Optional

from PySide6 import QtCore, QtWidgets

from ubuntu_sky.audio_io import AudioPlayback, MicrophoneCapture
from ubuntu_sky.config import SkyConfig
from ubuntu_sky.desktop_tools import DesktopActionExecutor
from ubuntu_sky.gemini_live import GeminiLiveSessionManager
from ubuntu_sky.input_ei import WaylandInputController
from ubuntu_sky.portal import DesktopPortalSession, PortalError
from ubuntu_sky.screen_pipewire import PipeWireScreenCapture
from ubuntu_sky.ui import ConsentDialog, FloatingSkyWindow, SettingsDialog, SkyUiBridge


class UbuntuSkyApp(QtCore.QObject):
    """Coordinates lifecycle of Wayland portals, audio I/O, Gemini Live, and floating UI."""

    def __init__(self, qt_app: QtWidgets.QApplication) -> None:
        super().__init__()
        self.qt_app = qt_app
        self.cfg = SkyConfig.load()
        self.bridge = SkyUiBridge()
        self.window = FloatingSkyWindow(self.cfg, self.bridge)

        self.portal: Optional[DesktopPortalSession] = None
        self.screen_cap: Optional[PipeWireScreenCapture] = None
        self.input_ctrl: Optional[WaylandInputController] = None
        self.mic: Optional[MicrophoneCapture] = None
        self.speaker: Optional[AudioPlayback] = None
        self.executor: Optional[DesktopActionExecutor] = None
        self.live: Optional[GeminiLiveSessionManager] = None

        self._preview_timer = QtCore.QTimer(self)
        self._preview_timer.timeout.connect(self._refresh_preview)

        self.window.connect_requested.connect(self.start_session)
        self.window.disconnect_requested.connect(self.stop_session)
        self.window.mic_toggled.connect(self._on_mic_toggled)
        self.window.screen_toggled.connect(self._on_screen_toggled)
        self.window.control_toggled.connect(self._on_control_toggled)
        self.window.stop_requested.connect(self._on_emergency_stop)
        self.window.text_submitted.connect(self._on_text_submitted)
        self.window.settings_updated.connect(self._on_settings_updated)
        self.qt_app.aboutToQuit.connect(self.stop_session)

    def show(self) -> None:
        self.window.show()
        self.window.append_feed(
            "system",
            "Ubuntu-Sky ready on GNOME Wayland. Click 'Start Live' to grant ScreenCast + RemoteDesktop access and start talking.",
        )

    def _confirm_from_worker(self, title: str, detail: str) -> bool:
        done = threading.Event()
        result_box = {"approved": False}
        self.bridge.confirm_requested.emit(title, detail, result_box, done)
        done.wait(timeout=120.0)
        return bool(result_box.get("approved", False))

    @QtCore.Slot()
    def start_session(self) -> None:
        if self.live is not None:
            return

        if not self.cfg.resolved_api_key():
            dlg = SettingsDialog(self.cfg, self.window)
            dlg.exec()
            if not self.cfg.resolved_api_key():
                self.bridge.error_received.emit("Gemini API key is required before starting Live session.")
                return

        consent = ConsentDialog(self.cfg, self.window)
        if consent.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            self.bridge.status_changed.emit("idle", "Consent cancelled")
            return

        self.cfg.allow_desktop_control = consent.chk_control.isChecked()
        self.cfg.require_confirm_consequential = consent.chk_confirm.isChecked()
        self.cfg.save()
        self.window.ctrl_btn.setChecked(self.cfg.allow_desktop_control)

        self.bridge.status_changed.emit("connecting", "Requesting Wayland portal...")
        self.qt_app.processEvents()

        try:
            portal = DesktopPortalSession()
            grants = portal.open(
                screencast=True,
                remote_desktop=self.cfg.allow_desktop_control,
                restore_token=self.cfg.portal_restore_token,
                timeout_sec=90.0,
            )
            if grants.restore_token:
                self.cfg.portal_restore_token = grants.restore_token
                self.cfg.save()

            stream = grants.streams[0]
            screen_cap = PipeWireScreenCapture(grants.pipewire_fd, stream.node_id)
            screen_cap.start()
            screen_cap.wait_for_frame(timeout_sec=5.0)

            input_ctrl: Optional[WaylandInputController] = None
            if self.cfg.allow_desktop_control and grants.eis_fd is not None:
                eis_fd = grants.eis_fd
                grants.eis_fd = None
                input_ctrl = WaylandInputController(eis_fd)
                input_ctrl.start(timeout_sec=5.0)

            speaker = AudioPlayback(
                on_level=lambda lvl: self.bridge.spk_level_changed.emit(lvl),
            )
            speaker.start()

            executor = DesktopActionExecutor(
                input_ctrl,
                screen_cap,
                allow_desktop_control=self.cfg.allow_desktop_control,
                require_confirm_consequential=self.cfg.require_confirm_consequential,
                confirm_callback=self._confirm_from_worker,
                on_action=lambda k, s, _x, _y: self.bridge.action_logged.emit(k, s),
            )

            mic = MicrophoneCapture(on_audio=lambda b, l: self._on_mic_audio(b, l))

            live = GeminiLiveSessionManager(
                self.cfg,
                executor,
                screen_cap,
                mic,
                speaker,
                on_status=lambda st, msg: self.bridge.status_changed.emit(st, msg),
                on_transcript=lambda r, t: self.bridge.transcript_received.emit(r, t),
                on_mic_level=lambda l: self.bridge.mic_level_changed.emit(l),
                on_spk_level=lambda l: self.bridge.spk_level_changed.emit(l),
                on_error=lambda err: self.bridge.error_received.emit(err),
            )

            self.portal = portal
            self.screen_cap = screen_cap
            self.input_ctrl = input_ctrl
            self.speaker = speaker
            self.executor = executor
            self.mic = mic
            self.live = live

            mic.set_muted(not self.window.mic_btn.isChecked())
            mic.start()
            live.set_screen_streaming(self.window.screen_btn.isChecked())
            live.start()
            self._preview_timer.start(1000)

        except PortalError as exc:
            self.bridge.error_received.emit(str(exc))
            self.bridge.status_changed.emit("idle", "Portal cancelled")
            self.stop_session()
        except Exception as exc:
            self.bridge.error_received.emit(f"Startup failed: {exc}")
            self.bridge.status_changed.emit("error", "Startup failed")
            self.stop_session()

    def _on_mic_audio(self, pcm_bytes: bytes, level: float) -> None:
        if self.live is not None:
            self.live.push_mic_pcm(pcm_bytes, level)
        else:
            self.bridge.mic_level_changed.emit(level)

    @QtCore.Slot()
    def _refresh_preview(self) -> None:
        if self.screen_cap is None:
            return
        jpeg = self.screen_cap.get_latest_jpeg(max_width=400, quality=65)
        if jpeg is not None:
            self.bridge.preview_updated.emit(jpeg[0])

    @QtCore.Slot(bool)
    def _on_mic_toggled(self, enabled: bool) -> None:
        if self.mic is not None:
            self.mic.set_muted(not enabled)

    @QtCore.Slot(bool)
    def _on_screen_toggled(self, enabled: bool) -> None:
        if self.live is not None:
            self.live.set_screen_streaming(enabled)

    @QtCore.Slot(bool)
    def _on_control_toggled(self, enabled: bool) -> None:
        if self.executor is not None:
            self.executor.allow_desktop_control = enabled

    @QtCore.Slot()
    def _on_emergency_stop(self) -> None:
        if self.live is not None:
            self.live.emergency_stop()
        elif self.executor is not None:
            self.executor.interrupt()

    @QtCore.Slot(str)
    def _on_text_submitted(self, text: str) -> None:
        if self.live is None:
            self.bridge.error_received.emit("Start Live session first to send prompts.")
            return
        self.live.send_text(text)

    @QtCore.Slot()
    def _on_settings_updated(self) -> None:
        if self.executor is not None:
            self.executor.allow_desktop_control = self.cfg.allow_desktop_control
            self.executor.require_confirm_consequential = self.cfg.require_confirm_consequential

    @QtCore.Slot()
    def stop_session(self) -> None:
        self._preview_timer.stop()
        if self.live is not None:
            self.live.stop()
            self.live = None
        if self.mic is not None:
            self.mic.stop()
            self.mic = None
        if self.speaker is not None:
            self.speaker.stop()
            self.speaker = None
        if self.screen_cap is not None:
            self.screen_cap.stop()
            self.screen_cap = None
        if self.input_ctrl is not None:
            self.input_ctrl.close()
            self.input_ctrl = None
        if self.portal is not None:
            self.portal.close()
            self.portal = None
        self.executor = None
        self.bridge.status_changed.emit("idle", "Ready · Wayland Native")


def main() -> int:
    qt_app = QtWidgets.QApplication(sys.argv)
    qt_app.setApplicationName("Ubuntu-Sky")
    qt_app.setDesktopFileName("ubuntu-sky")
    controller = UbuntuSkyApp(qt_app)
    controller.show()
    return qt_app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
