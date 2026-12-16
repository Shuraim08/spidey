"""SPIDEY Living Energy Core widget with integrated custom SPIDEY emblem & waveform bar."""

from __future__ import annotations

import math
from typing import List, Optional

from PySide6 import QtCore, QtGui, QtWidgets

from ubuntu_sky.theme import DARK_PALETTE, ThemePalette

CORE_STATES = (
    "dormant",
    "idle",
    "listening",
    "thinking",
    "speaking",
    "executing",
    "permission",
    "error",
    "disconnected",
)


class SpideyEnergyCore(QtWidgets.QWidget):
    """Organic living circular energy core with centered custom SPIDEY vector emblem."""

    clicked = QtCore.Signal()

    def __init__(
        self,
        size: int = 38,
        palette: ThemePalette = DARK_PALETTE,
        parent: Optional[QtWidgets.QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._palette = palette
        self._state = "dormant"
        self._mic_level = 0.0
        self._spk_level = 0.0
        self._speech_validated = False
        self._phase = 0.0
        self._intensity = 1.0
        self._reduced_motion = False
        self._activation_boost = 0.0

        # Deterministic soft particles (radius_frac, angle_offset, speed, size_px)
        self._particles = [
            (0.68, 0.2, 0.55, 1.9),
            (0.76, 1.4, -0.42, 1.6),
            (0.62, 2.7, 0.72, 1.5),
            (0.80, 3.9, -0.35, 1.7),
            (0.71, 5.1, 0.48, 1.6),
        ]

        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._update_timer_cadence()

    def set_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def set_motion_prefs(self, intensity: float, reduced_motion: bool) -> None:
        self._intensity = max(0.2, min(1.5, float(intensity)))
        self._reduced_motion = bool(reduced_motion)
        self._update_timer_cadence()
        self.update()

    def trigger_activation_emphasis(self) -> None:
        """Triggers a gentle expansion & glow emphasis on wake-word or manual activation."""
        self._activation_boost = 1.0
        if not self._reduced_motion and not self._timer.isActive():
            self._timer.start(33)
        self.update()

    def set_state(self, state: str) -> None:
        norm = state.strip().lower()
        if norm in ("live",):
            norm = "idle"
        elif norm in ("connecting", "reconnecting"):
            norm = "thinking"
        elif norm in ("paused",):
            norm = "permission"
        self._state = norm if norm in CORE_STATES else "idle"
        self._update_timer_cadence()
        self.update()

    def set_mic_level(self, lvl: float) -> None:
        val = max(0.0, min(1.0, float(lvl)))
        self._mic_level = max(self._mic_level * 0.55, val)

    def set_spk_level(self, lvl: float) -> None:
        val = max(0.0, min(1.0, float(lvl)))
        self._spk_level = max(self._spk_level * 0.55, val)

    def set_speech_validated(self, active: bool) -> None:
        self._speech_validated = bool(active)

    def _update_timer_cadence(self) -> None:
        if self._reduced_motion or self._state == "disconnected":
            self._timer.stop()
            return
        if self._state in ("listening", "speaking", "thinking", "executing") or self._activation_boost > 0.02:
            self._timer.start(33)
        elif self._state == "dormant":
            self._timer.start(110)
        else:
            self._timer.start(65)

    def _tick(self) -> None:
        step = 0.09 * self._intensity
        if self._state in ("speaking", "listening"):
            step *= 1.35
        elif self._state == "dormant":
            step *= 0.25
        self._phase = (self._phase + step) % (200.0 * math.pi)
        self._mic_level *= 0.84
        self._spk_level *= 0.84
        if self._activation_boost > 0.0:
            self._activation_boost = max(0.0, self._activation_boost * 0.90 - 0.015)
            if self._activation_boost == 0.0:
                self._update_timer_cadence()
        self.update()

    def _state_colors(self) -> tuple[QtGui.QColor, QtGui.QColor, QtGui.QColor]:
        pal = self._palette
        if self._state == "disconnected":
            base = QtGui.QColor(pal.text_muted)
            return base, base.darker(125), QtGui.QColor(255, 253, 250, 75)
        if self._state == "error":
            c = QtGui.QColor(pal.crimson)
            return c, c.darker(130), QtGui.QColor(255, 240, 235, 165)
        if self._state == "permission":
            c = QtGui.QColor(pal.amber)
            return c, QtGui.QColor(pal.accent), QtGui.QColor(255, 250, 235, 190)
        if self._state == "dormant":
            c = QtGui.QColor(pal.accent_muted)
            return c, QtGui.QColor(pal.accent), QtGui.QColor(255, 253, 250, 120)

        return QtGui.QColor(pal.accent), QtGui.QColor(pal.accent_muted), QtGui.QColor(255, 253, 250, 225)

    def _draw_spidey_emblem(
        self,
        p: QtGui.QPainter,
        cx: float,
        cy: float,
        emblem_radius: float,
        energy: float,
    ) -> None:
        """Draws the original faceted geometric SPIDEY emblem inside the inner circular core."""
        pal = self._palette
        is_compact = min(self.width(), self.height()) <= 44
        is_dim = self._state in ("dormant", "disconnected")

        # Gentle non-distorting pulse during idle, audio activity, or wake activation
        idle_breath = 0.0 if self._reduced_motion else 0.025 * math.sin(self._phase * 0.7)
        pulse_scale = 1.0 + idle_breath + 0.055 * energy + 0.09 * self._activation_boost

        p.save()
        p.translate(cx, cy)
        p.scale(emblem_radius * pulse_scale, emblem_radius * pulse_scale)

        if pal.is_dark:
            # Dark mode: muted crimson core, warm champagne highlights, subtle glow
            if self._state == "disconnected":
                body_fill = QtGui.QColor(135, 124, 112, 165)
                crimson_fill = QtGui.QColor(125, 86, 82, 165)
                leg_color = QtGui.QColor(216, 196, 165, 130)
            else:
                glow_alpha = int(55 + 95 * energy + 80 * self._activation_boost) if not is_dim else 35
                glow_grad = QtGui.QRadialGradient(0.0, 0.0, 0.92)
                glow_grad.setColorAt(0.0, QtGui.QColor(184, 67, 59, min(195, glow_alpha + 25)))
                glow_grad.setColorAt(0.55, QtGui.QColor(216, 196, 165, min(145, glow_alpha)))
                glow_grad.setColorAt(1.0, QtGui.QColor(216, 196, 165, 0))
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(glow_grad)
                p.drawEllipse(QtCore.QPointF(0.0, 0.0), 0.92, 0.92)

                body_fill = QtGui.QColor(216, 196, 165, 235 if not is_dim else 170)
                crimson_fill = QtGui.QColor(184, 67, 59, 240 if not is_dim else 165)
                leg_color = QtGui.QColor(243, 236, 225, 225 if not is_dim else 155)
        else:
            # Light mode: crisp espresso/charcoal linework, champagne highlight, restrained crimson core
            body_fill = QtGui.QColor(57, 46, 37, 235 if not is_dim else 165)       # Espresso #392E25
            crimson_fill = QtGui.QColor(168, 56, 49, 225 if not is_dim else 145)    # Restrained muted crimson
            leg_color = QtGui.QColor(46, 37, 30, 235 if not is_dim else 160)

        # Stroke width normalized into unit space so lines stay sharp at 38px..256px
        px_per_unit = max(12.0, emblem_radius)
        stroke_w = (2.1 if is_compact else 1.75) / px_per_unit

        # --- Spider legs (symmetric left/right) ---
        leg_pen = QtGui.QPen(leg_color, stroke_w, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.MiterJoin)
        p.setPen(leg_pen)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)

        for sx in (-1.0, 1.0):
            if not is_compact:
                # Inner upper curving pair
                path1 = QtGui.QPainterPath()
                path1.moveTo(sx * 0.06, -0.17)
                path1.lineTo(sx * 0.21, -0.34)
                path1.lineTo(sx * 0.12, -0.58)
                p.drawPath(path1)

            # Outer upper sweeping pair
            path2 = QtGui.QPainterPath()
            path2.moveTo(sx * 0.08, -0.11)
            path2.lineTo(sx * 0.40, -0.20)
            path2.lineTo(sx * 0.46, -0.44)
            path2.lineTo(sx * 0.27, -0.66)
            p.drawPath(path2)

            if not is_compact:
                # Inner elongated lower pair
                path3 = QtGui.QPainterPath()
                path3.moveTo(sx * 0.08, -0.02)
                path3.lineTo(sx * 0.26, 0.09)
                path3.lineTo(sx * 0.19, 0.71)
                p.drawPath(path3)

            # Outer sharp-shouldered elongated lower pair
            path4 = QtGui.QPainterPath()
            path4.moveTo(sx * 0.09, -0.08)
            path4.lineTo(sx * 0.54, -0.01)
            path4.lineTo(sx * 0.34, 0.74)
            p.drawPath(path4)

        # --- Faceted Thorax & Tapered Abdomen ---
        # Upper cephalothorax (champagne/espresso)
        thorax = QtGui.QPolygonF([
            QtCore.QPointF(0.0, -0.29),
            QtCore.QPointF(0.11, -0.15),
            QtCore.QPointF(0.0, -0.02),
            QtCore.QPointF(-0.11, -0.15),
        ])
        p.setPen(QtGui.QPen(leg_color, stroke_w * 0.65))
        p.setBrush(body_fill)
        p.drawPolygon(thorax)

        # Lower tapered abdomen (restrained muted crimson accent)
        abdomen = QtGui.QPolygonF([
            QtCore.QPointF(0.0, -0.03),
            QtCore.QPointF(0.12, 0.09),
            QtCore.QPointF(0.0, 0.44),
            QtCore.QPointF(-0.12, 0.09),
        ])
        p.setPen(QtGui.QPen(leg_color, stroke_w * 0.65))
        p.setBrush(crimson_fill)
        p.drawPolygon(abdomen)

        # Crisp champagne/ivory center ridge highlight on upper facet
        if not is_compact:
            p.setPen(QtCore.Qt.PenStyle.NoPen)
            p.setBrush(QtGui.QColor(255, 253, 250, 150 if pal.is_dark else 95))
            facet = QtGui.QPolygonF([
                QtCore.QPointF(0.0, -0.23),
                QtCore.QPointF(0.05, -0.14),
                QtCore.QPointF(0.0, -0.06),
                QtCore.QPointF(-0.05, -0.14),
            ])
            p.drawPolygon(facet)

        p.restore()

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)

        w, h = float(self.width()), float(self.height())
        cx, cy = w / 2.0, h / 2.0
        radius = min(w, h) * 0.45

        c_primary, c_secondary, c_white = self._state_colors()
        energy = self._spk_level if self._state == "speaking" else (
            self._mic_level if self._speech_validated or self._state == "listening" else max(self._mic_level, self._spk_level) * 0.5
        )
        if self._reduced_motion:
            energy *= 0.4

        # 1. Soft breathing outer aura
        breath = 0.0 if self._reduced_motion else 0.04 * math.sin(self._phase * 0.65)
        aura_r = radius * (0.95 + breath + 0.12 * energy + 0.10 * self._activation_boost)
        aura_grad = QtGui.QRadialGradient(cx, cy, aura_r)
        aura_alpha = 38 if self._state in ("dormant", "disconnected") else int(75 + 85 * energy + 70 * self._activation_boost)
        c_aura = QtGui.QColor(c_primary)
        c_aura.setAlpha(min(180, aura_alpha))
        aura_grad.setColorAt(0.2, c_aura)
        aura_grad.setColorAt(1.0, QtGui.QColor(c_primary.red(), c_primary.green(), c_primary.blue(), 0))
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(aura_grad)
        p.drawEllipse(QtCore.QPointF(cx, cy), aura_r, aura_r)

        # 2. Fluid voice-reactive outer energy membrane
        ring_base = radius * (0.76 + 0.03 * math.sin(self._phase * 0.8))
        n_pts = 48
        poly = QtGui.QPolygonF()
        for i in range(n_pts):
            ang = (2.0 * math.pi * i) / n_pts
            if self._state in ("speaking", "listening"):
                wave = (
                    0.55 * math.sin(3.0 * ang + self._phase * 1.6)
                    + 0.45 * math.cos(5.0 * ang - self._phase * 1.1)
                ) * (0.035 + 0.16 * energy)
            elif self._state == "thinking":
                wave = 0.07 * math.sin(4.0 * ang + self._phase * 1.3) * math.cos(2.0 * ang - self._phase * 0.7)
            elif self._state == "executing":
                wave = 0.06 * math.sin(2.0 * ang + self._phase * 1.8)
            else:
                wave = 0.02 * math.sin(3.0 * ang + self._phase * 0.5)
            rr = ring_base * (1.0 + wave)
            poly.append(QtCore.QPointF(cx + rr * math.cos(ang), cy + rr * math.sin(ang)))

        bg_core = QtGui.QColor(24, 22, 19, 225) if self._palette.is_dark else QtGui.QColor(255, 253, 250, 232)
        membrane_grad = QtGui.QRadialGradient(cx, cy, ring_base * 1.15)
        membrane_grad.setColorAt(0.0, bg_core)
        membrane_grad.setColorAt(0.72, bg_core)
        c_edge = QtGui.QColor(c_primary)
        c_edge.setAlpha(115 if self._state == "dormant" else 185)
        membrane_grad.setColorAt(1.0, c_edge)
        p.setBrush(membrane_grad)
        pen_ring = QtGui.QPen(QtGui.QColor(c_primary.red(), c_primary.green(), c_primary.blue(), 175 if self._state != "dormant" else 90), 1.3)
        p.setPen(pen_ring)
        p.drawPolygon(poly)

        # 3. Soft energy ripple ring behind the SPIDEY emblem
        ripple_phase = (self._phase * 0.35) % 1.0
        ripple_r = radius * (0.36 + 0.38 * ripple_phase)
        ripple_alpha = int((1.0 - ripple_phase) * (50 + 90 * energy + 90 * self._activation_boost))
        if not self._reduced_motion and self._state != "disconnected" and ripple_alpha > 4:
            p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            p.setPen(QtGui.QPen(QtGui.QColor(c_primary.red(), c_primary.green(), c_primary.blue(), min(190, ripple_alpha)), 1.1))
            p.drawEllipse(QtCore.QPointF(cx, cy), ripple_r, ripple_r)

        # 4. Inner circular frame housing the SPIDEY emblem
        inner_r = radius * 0.64
        p.setPen(QtGui.QPen(QtGui.QColor(c_secondary.red(), c_secondary.green(), c_secondary.blue(), 80), 0.9))
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawEllipse(QtCore.QPointF(cx, cy), inner_r, inner_r)

        # 5. Custom SPIDEY vector emblem centered inside the inner circular area
        self._draw_spidey_emblem(p, cx, cy, inner_r * 0.86, energy)

        # 6. Luminous orbital particles outside inner ring
        if not self._reduced_motion and self._state != "disconnected":
            scale_px = max(0.55, radius / 22.0)
            for idx, (r_frac, ang0, speed, psize) in enumerate(self._particles):
                ang = ang0 + self._phase * speed * (1.8 if self._state == "executing" else 0.7)
                dist = radius * (r_frac + (0.06 * energy if idx % 2 == 0 else 0.0))
                px = cx + dist * math.cos(ang)
                py = cy + dist * math.sin(ang)
                alpha = 65 if self._state == "dormant" else int(120 + 100 * energy)
                p.setPen(QtCore.Qt.PenStyle.NoPen)
                p.setBrush(QtGui.QColor(c_white.red(), c_white.green(), c_white.blue(), min(230, alpha)))
                pr = psize * scale_px * (0.8 if self._state == "dormant" else 1.0)
                p.drawEllipse(QtCore.QPointF(px, py), pr, pr)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class MiniWaveformBar(QtWidgets.QWidget):
    """Compact horizontal voice-reactive waveform driven by real mic/playback levels."""

    def __init__(self, palette: ThemePalette = DARK_PALETTE, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(46, 22)
        self._palette = palette
        self._bars: List[float] = [0.12] * 7
        self._speech_validated = False

    def set_palette(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.update()

    def push_level(self, level: float, speech_validated: bool = False) -> None:
        self._speech_validated = speech_validated
        lvl = max(0.08, min(1.0, float(level)))
        self._bars.pop(0)
        self._bars.append(lvl)
        self.update()

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        color = QtGui.QColor(self._palette.accent if self._speech_validated else self._palette.text_muted)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(color)
        bw = 3.5
        gap = 3.0
        x = 1.5
        mid_y = self.height() / 2.0
        for val in self._bars:
            bh = max(3.0, val * (self.height() - 4.0))
            p.drawRoundedRect(QtCore.QRectF(x, mid_y - bh / 2.0, bw, bh), 1.7, 1.7)
            x += bw + gap
