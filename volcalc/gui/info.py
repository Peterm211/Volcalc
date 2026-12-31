"""Small "i" icons beside settings that need explaining: hovering (or clicking) one shows a short description
straight away, the way ArcGIS Pro's tool parameters do.

    form.addRow(info_label("Grid cell size", "Size of the surface's cells..."), self.res)
    form.addRow(with_info(self.fill, "Interpolates..."))
"""
from __future__ import annotations

import html

from PySide6.QtCore import QPoint, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QToolTip, QWidget

SIZE = 14  # logical pixels
_IDLE, _HOVER = QColor("#6b7a90"), QColor("#1f6fd1")


def tip_html(text: str) -> str:
    """A tooltip that wraps (Qt wraps rich text, not plain text). Blank lines start new paragraphs; text that
    already looks like HTML is kept as it is."""
    if text.lstrip().startswith("<"):
        body = text
    else:
        body = "".join(f"<p style='margin:0 0 4px 0'>{html.escape(p).replace(chr(10), '<br>')}</p>"
                       for p in text.strip().split("\n\n"))
    return f"<div style='max-width:340px'>{body}</div>"


def _pixmap(color: QColor, filled: bool, dpr: float) -> QPixmap:
    pm = QPixmap(int(SIZE * dpr), int(SIZE * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    r = QRectF(1, 1, SIZE - 2, SIZE - 2)
    if filled:
        p.setPen(Qt.NoPen)
        p.setBrush(color)
    else:
        p.setPen(QPen(color, 1.3))
        p.setBrush(Qt.NoBrush)
    p.drawEllipse(r)
    f = QFont()
    f.setBold(True)
    f.setFamily("Georgia")
    f.setPixelSize(int(SIZE * 0.72))
    p.setFont(f)
    p.setPen(QColor("white") if filled else color)
    p.drawText(r.adjusted(0, 0.5, 0, 0), Qt.AlignCenter, "i")
    p.end()
    return pm


class InfoIcon(QLabel):
    """A small circled "i". Its explanation shows as soon as the pointer is over it, or when it is clicked."""

    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self._html = tip_html(text)
        self.setToolTip(self._html)  # also read by screen readers and kept if the instant popup is missed
        self.setFixedSize(QSize(SIZE + 4, SIZE + 2))
        self.setAlignment(Qt.AlignCenter)
        self.setCursor(Qt.WhatsThisCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setAccessibleName("More information")
        self.setAccessibleDescription(text)
        self._set(False)

    def text_html(self) -> str:
        return self._html

    def _set(self, hover: bool):
        dpr = self.devicePixelRatioF() if self.window() is not None else 1.0
        self.setPixmap(_pixmap(_HOVER if hover else _IDLE, hover, max(dpr, 1.0)))

    def _show(self):
        QToolTip.showText(self.mapToGlobal(QPoint(self.width() + 2, self.height() // 2)), self._html, self)

    def enterEvent(self, e):  # noqa: N802
        self._set(True)
        self._show()
        super().enterEvent(e)

    def leaveEvent(self, e):  # noqa: N802
        self._set(False)
        QToolTip.hideText()
        super().leaveEvent(e)

    def mousePressEvent(self, e):  # noqa: N802
        self._show()
        e.accept()


def with_info(widget: QWidget, text: str, stretch: bool = True) -> QWidget:
    """The widget (a check box, a spin box, a row of controls...) followed by an info icon."""
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(4)
    h.addWidget(widget)
    h.addWidget(InfoIcon(text), 0, Qt.AlignVCenter)
    if stretch:
        h.addStretch(1)
    return w


def info_label(label: str, text: str) -> QWidget:
    """A form row's label with an info icon after it."""
    lab = QLabel(label)
    return with_info(lab, text)
