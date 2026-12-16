"""Small drawn icons for the main toolbar (same style as the map's own buttons; no image files to ship)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF

INK = QColor("#3d6fb6")
GREY = QColor("#7a8794")


def _poly(points):
    return QPolygonF([QPointF(x, y) for x, y in points])


def tool_icon(kind: str) -> QIcon:
    pm = QPixmap(32, 32)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    round_pen = lambda c, w: QPen(QColor(c), w, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)  # noqa: E731
    if kind == "open":  # folder
        p.setPen(round_pen("#9a6b12", 1.6))
        p.setBrush(QColor("#f2c14e"))
        p.drawPolygon(_poly([(3, 9), (12, 9), (15, 12), (29, 12), (29, 26), (3, 26)]))
        p.setBrush(QColor("#f7d785"))
        p.drawPolygon(_poly([(3, 26), (7, 15), (31, 15), (28, 26)]))
    elif kind == "save":  # floppy disk
        p.setPen(round_pen("#2f4f7a", 1.6))
        p.setBrush(QColor("#5b8fd6"))
        p.drawPolygon(_poly([(4, 4), (24, 4), (28, 8), (28, 28), (4, 28)]))
        p.setBrush(QColor("#ffffff"))
        p.drawRect(QRectF(9, 4, 13, 8))
        p.drawRect(QRectF(8, 17, 16, 11))
    elif kind in ("volume", "exclusion"):  # a perimeter with vertices
        pts = [(5, 20), (10, 7), (22, 5), (28, 15), (21, 27), (9, 26)]
        if kind == "volume":
            p.setPen(round_pen("#b08a00", 2.2))
            p.setBrush(QColor(255, 212, 0, 90))
        else:
            p.setPen(round_pen("#8a3fc4", 2.2))
            p.setBrush(QBrush(QColor(180, 77, 255, 140), Qt.BDiagPattern))
        p.drawPolygon(_poly(pts))
        p.setPen(QPen(QColor("#333"), 1))
        p.setBrush(QColor("#ffffff"))
        for x, y in pts:
            p.drawEllipse(QPointF(x, y), 2.4, 2.4)
    elif kind == "measure":  # a ruler, at an angle
        p.translate(16, 16)
        p.rotate(-35)
        p.setPen(round_pen("#7a5a1c", 1.4))
        p.setBrush(QColor("#e8c37a"))
        p.drawRect(QRectF(-14, -5, 28, 10))
        p.setPen(QPen(QColor("#5a3f0c"), 1.2))
        for k, x in enumerate(range(-11, 13, 3)):
            p.drawLine(QPointF(x, -5), QPointF(x, -5 + (5 if k % 2 == 0 else 3)))
    elif kind == "section":  # a profile line A–A' over a mound
        path = QPainterPath(QPointF(3, 26))
        path.cubicTo(QPointF(10, 26), QPointF(12, 10), QPointF(17, 10))
        path.cubicTo(QPointF(22, 10), QPointF(24, 26), QPointF(29, 26))
        p.setPen(round_pen("#1f6fb2", 2.2))
        p.setBrush(QColor(159, 211, 255, 120))
        p.drawPath(path)
        p.setPen(QPen(QColor("#ff9f43"), 2, Qt.DashLine))
        p.drawLine(QPointF(3, 5), QPointF(29, 5))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#ff9f43"))
        p.drawEllipse(QPointF(3, 5), 2.6, 2.6)
        p.drawEllipse(QPointF(29, 5), 2.6, 2.6)
    elif kind in ("compute", "compute_all"):  # a pile with a play arrow (all: two piles)
        p.setPen(round_pen("#5f6b77", 1.4))
        p.setBrush(QColor("#c9d1d9"))
        if kind == "compute_all":
            p.drawPolygon(_poly([(1, 27), (8, 15), (15, 27)]))
        p.drawPolygon(_poly([(7, 27), (16, 10), (25, 27)]))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#2e9e4f"))
        p.drawPolygon(_poly([(20, 4), (31, 10.5), (20, 17)]))
    elif kind == "accuracy":  # a target with crosshairs
        p.setPen(round_pen(INK.name(), 2))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QPointF(16, 16), 11, 11)
        p.drawEllipse(QPointF(16, 16), 5, 5)
        p.drawLine(QPointF(16, 1), QPointF(16, 9))
        p.drawLine(QPointF(16, 23), QPointF(16, 31))
        p.drawLine(QPointF(1, 16), QPointF(9, 16))
        p.drawLine(QPointF(23, 16), QPointF(31, 16))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#e15759"))
        p.drawEllipse(QPointF(16, 16), 2, 2)
    elif kind == "report":  # a page with a chart
        p.setPen(round_pen("#5f6b77", 1.4))
        p.setBrush(QColor("#ffffff"))
        p.drawPolygon(_poly([(6, 3), (21, 3), (27, 9), (27, 29), (6, 29)]))
        p.drawPolyline(_poly([(21, 3), (21, 9), (27, 9)]))
        p.setPen(Qt.NoPen)
        for x, h, c in ((10, 7, "#4e79a7"), (15, 11, "#f28e2b"), (20, 5, "#59a14f")):
            p.setBrush(QColor(c))
            p.drawRect(QRectF(x, 25 - h, 4, h))
        p.setPen(QPen(GREY, 1.2))
        p.drawLine(QPointF(9, 25.5), QPointF(25, 25.5))
    else:
        raise ValueError(kind)
    p.end()
    return QIcon(pm)
