"""2D map: the surface (hillshade, elevation, intensity or RGB), perimeter drawing and vertex editing, cut/fill,
measurements, contours, exclusion areas and checkpoints.

Drawn with pyqtgraph on Qt's graphics engine: every layer is a graphics item that Qt moves and scales when you pan
or zoom, without redrawing it, and that it can draw through OpenGL (View ▸ Hardware-accelerated 2D map). The
heavy layers (the surface image and contours) are re-cut to the visible area and the screen's resolution shortly
after the view stops changing, so the cost of a frame depends on the window size, not on the size of the data.
"""
from __future__ import annotations

import math

import numpy as np
import pyqtgraph as pg
from matplotlib.colors import to_rgb
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QBrush, QColor, QCursor, QFont, QImage, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFileDialog, QGraphicsItem, QGraphicsPathItem, QLabel, QMenu,
                               QToolBar, QVBoxLayout, QWidget)

from ..symbology import (MAP_MODES, PALETTES, USES_PALETTE, USES_SHADE, available_map_modes, map_rgb,
                         map_style_with_defaults, ortho_map_image, palette_strip)
from ..units import VOLUME_UNITS

pg.setConfigOptions(imageAxisOrder="row-major")

PICK_PX = 9
LOD_DELAY_MS = 90  # re-cut the surface image and contours this long after the view stops changing
MAX_DISPLAY_CELLS = 8_000_000
MAX_ORTHO_PIXELS = 16_000_000  # orthophoto shown on the map (the image pyramid adds a third)
# the frame around the surface and the axes: light (default) or dark (View ▸ Dark Map Background)
THEMES = {"light": {"bg": "#e6e9ed", "axis_text": "#4a525c", "axis_line": "#aab1b9", "message": "#5a6470"},
          "dark": {"bg": "#20242a", "axis_text": "#8a929c", "axis_line": "#3a4049", "message": "#9aa3ad"}}
BG = THEMES["light"]["bg"]
EXCL_EDIT = "#a34be8"  # handles on an exclusion outline being edited


def _lw(slider):
    return 0.5 + slider / 100 * 5.5


def _ms(slider):
    return 2 + slider / 100 * 12


def _font(pt: float, bold: bool = False) -> QFont:
    f = QFont()
    f.setPointSizeF(pt)
    f.setBold(bold)
    return f


def _qcolor(c, alpha: float = 1.0) -> QColor:
    r, g, b = to_rgb(c)
    return QColor.fromRgbF(r, g, b, alpha)


def _path(polygon) -> QPainterPath:
    """QPainterPath of a shapely polygon (with holes)."""
    p = QPainterPath()
    for ring in [polygon.exterior] + list(polygon.interiors):
        xy = np.asarray(ring.coords)[:, :2]
        p.moveTo(QPointF(*xy[0]))
        for x, y in xy[1:]:
            p.lineTo(QPointF(x, y))
        p.closeSubpath()
    return p


def _nan_join(arrays) -> tuple:
    """Concatenate line arrays into x, y with NaN breaks (one curve item draws them all)."""
    if not arrays:
        return np.zeros(0), np.zeros(0)
    parts = []
    gap = np.array([[np.nan, np.nan]])
    for a in arrays:
        parts.append(a)
        parts.append(gap)
    xy = np.concatenate(parts)
    return xy[:, 0], xy[:, 1]


class _HatchItem(QGraphicsPathItem):
    """A polygon with diagonal hatching that keeps its spacing on screen at any zoom."""

    def __init__(self, path, colour, fill_alpha=0.22, width=1.4, dashed=False, hatch=True):
        super().__init__(path)
        pen = QPen(_qcolor(colour))
        pen.setCosmetic(True)
        pen.setWidthF(width)
        if dashed:
            pen.setStyle(Qt.DashLine)
        self.setPen(pen)
        self._fill = QBrush(_qcolor(colour, fill_alpha)) if fill_alpha > 0 else None
        self._hatch = QBrush(_qcolor(colour, 0.8), Qt.BDiagPattern) if hatch else None
        self.setBrush(Qt.NoBrush)

    def paint(self, painter, option, widget=None):
        if self._fill is not None:
            painter.fillPath(self.path(), self._fill)
        if self._hatch is not None:
            b = QBrush(self._hatch)
            inv, ok = painter.worldTransform().inverted()
            if ok:
                b.setTransform(inv)  # pattern in screen pixels, not map units
            painter.fillPath(self.path(), b)
        painter.setPen(self.pen())
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(self.path())


def _tool_icon(kind: str):
    """Small drawn toolbar icons (Qt's standard set has nothing for 'full extent' or 'zoom to box')."""
    from PySide6.QtGui import QIcon, QPainter

    pm = QPixmap(32, 32)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    ink = QColor("#3d6fb6")
    if kind == "extent":  # a map frame with arrows pointing out to its corners
        p.setPen(QPen(QColor("#7a8794"), 2))
        p.drawRect(9, 9, 14, 14)
        p.setPen(QPen(ink, 2.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            cx, cy = 16 + sx * 13, 16 + sy * 13
            p.drawLine(QPointF(16 + sx * 5, 16 + sy * 5), QPointF(cx, cy))
            p.drawLine(QPointF(cx, cy), QPointF(cx - sx * 6, cy))
            p.drawLine(QPointF(cx, cy), QPointF(cx, cy - sy * 6))
    else:  # "box": a dashed box and a magnifier
        p.setPen(QPen(QColor("#7a8794"), 2, Qt.DashLine))
        p.drawRect(3, 3, 18, 14)
        p.setPen(QPen(ink, 2.6))
        p.setBrush(QColor(255, 255, 255, 170))
        p.drawEllipse(QPointF(18, 17), 7, 7)
        p.setPen(QPen(ink, 4, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(23, 22), QPointF(29, 28))
    p.end()
    return QIcon(pm)


def opengl_available() -> bool:
    """True if Qt can make an OpenGL context here (not on remote desktops without a GPU driver, or headless)."""
    try:
        from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QOpenGLContext

        if QGuiApplication.platformName() in ("offscreen", "minimal"):
            return False
        ctx = QOpenGLContext()
        if not ctx.create():
            return False
        surf = QOffscreenSurface()
        surf.setFormat(ctx.format())
        surf.create()
        ok = ctx.makeCurrent(surf)
        ctx.doneCurrent()
        return bool(ok)
    except Exception:  # noqa: BLE001
        return False


class _CoordAxis(pg.AxisItem):
    """Plain map coordinates (3000150, not 3.00015e+06), with as many decimals as the tick spacing needs."""

    def tickStrings(self, values, scale, spacing):
        step = spacing * scale
        nd = 0
        while nd < 6 and step > 0 and abs(round(step, nd) - step) > step * 1e-6:
            nd += 1  # enough decimals to show the tick step exactly (0.25 -> 2)
        return [f"{v * scale:.{nd}f}" for v in values]


class _LabelItem(QGraphicsItem):
    """A map label (text on an optional box) drawn once into an image by Qt's software renderer, then placed on
    the map at a fixed screen size and angle. Used instead of pyqtgraph's TextItem so labels look the same on
    the OpenGL renderer (whose small and rotated text is unreliable) and need no text layout while panning."""

    PAD = 2.0

    def __init__(self, text, colour, font, fill=None, anchor=(0.5, 0.5), angle=0.0, dpr=1.0):
        super().__init__()
        from PySide6.QtGui import QFontMetricsF, QPainter

        self.setFlag(QGraphicsItem.ItemIgnoresTransformations, True)
        self.setAcceptedMouseButtons(Qt.NoButton)
        self.text = text
        fm = QFontMetricsF(font)
        lines = text.split("\n")
        w = max(fm.horizontalAdvance(t) for t in lines) + 2 * self.PAD
        h = fm.height() + fm.lineSpacing() * (len(lines) - 1) + 2 * self.PAD
        img = QImage(max(1, math.ceil(w * dpr)), max(1, math.ceil(h * dpr)), QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(Qt.transparent)
        p = QPainter(img)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        if fill is not None:
            p.fillRect(QRectF(0, 0, w, h), fill)
        p.setFont(font)
        p.setPen(_qcolor(colour) if not isinstance(colour, QColor) else colour)
        for k, t in enumerate(lines):
            p.drawText(QPointF(self.PAD, self.PAD + fm.ascent() + k * fm.lineSpacing()), t)
        p.end()
        self._img = img
        self._rect = QRectF(-anchor[0] * w, -anchor[1] * h, w, h)
        self.setRotation(-angle)  # angle is counter-clockwise; Qt rotates clockwise

    def boundingRect(self):
        return self._rect

    def paint(self, painter, option, widget=None):
        from PySide6.QtGui import QPainter

        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        painter.drawImage(self._rect.topLeft(), self._img)


class _MapViewBox(pg.ViewBox):
    """Mouse handling: clicks and drags go to the map first (drawing, vertex editing); what it doesn't use pans
    and zooms as usual. No right-drag zoom and no pyqtgraph menu."""

    def __init__(self, owner):
        super().__init__(lockAspect=True, enableMenu=False, invertY=False)
        self.owner = owner

    def mouseClickEvent(self, ev):
        ev.accept()
        self.owner._on_click(ev)

    def mouseDragEvent(self, ev, axis=None):
        if self.owner._on_drag(ev):
            ev.accept()
            return
        if ev.button() == Qt.RightButton:
            ev.ignore()
            return
        super().mouseDragEvent(ev, axis)


class MapView(QWidget):
    polygonFinished = Signal(object)  # (N, 2) ndarray
    vertexMoved = Signal(int)  # item index whose polygon changed (recompute it)
    editStarted = Signal(int, str)  # emitted just before a perimeter edit (for undo): index, label
    cursorInfo = Signal(str)
    drawingChanged = Signal(bool)
    symbologyChanged = Signal(dict)
    exclusionFinished = Signal(object)  # (N, 2) ndarray: a new exclusion area
    exclusionAction = Signal(int, str)  # exclusion index, "delete" | "toggle" | "rename" | "edit"
    exclusionEditStarted = Signal(int, str)  # just before an exclusion outline changes (for undo): index, label
    exclusionEdited = Signal(int, object)  # an exclusion outline changed: index, its polygon before the edit
    exclusionEditMode = Signal(int)  # editing this exclusion's outline (-1: no longer)
    measureChanged = Signal(str, object, bool)  # kind, (N, 2) points, finished?
    measureEnded = Signal()  # the measure tool was left (Esc)
    measurementChanged = Signal()  # a measurement was added to or removed from the map (layers panel)
    sectionFinished = Signal(object)  # (N, 2) ndarray: a new cross-section line
    overlaysChanged = Signal()  # the map redrew its overlays (volumes, exclusions, sections, measurement, ...)
    selectionFinished = Signal(object)  # (N, 2) ndarray: an outline to select points by (a box: 4 corners)

    # what a click sequence draws: a volume perimeter, an exclusion area, or a measurement
    DRAW_KINDS = {"volume": ("#ffd400", True, 3), "exclusion": ("#c77dff", True, 3),
                  "measure_line": ("#4fd1ff", False, 2), "measure_area": ("#4fd1ff", True, 3),
                  "measure_point": ("#4fd1ff", False, 1),
                  "section": ("#ff9f43", False, 2),
                  "select": ("#ff4fa3", True, 3), "select_box": ("#ff4fa3", True, 2)}  # colour, closed?, min points

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.toolbar = QToolBar()
        self.toolbar.setIconSize(self.toolbar.iconSize() * 0.8)
        lay.addWidget(self.toolbar)
        self.vb = _MapViewBox(self)
        self.view = pg.PlotWidget(viewBox=self.vb, background=BG,
                                  axisItems={"left": _CoordAxis("left"), "bottom": _CoordAxis("bottom")})
        self.plot = self.view.getPlotItem()
        self.plot.hideButtons()
        self.plot.setMenuEnabled(False)
        for name in ("left", "bottom"):
            ax = self.plot.getAxis(name)
            ax.enableAutoSIPrefix(False)
            ax.setTextPen(pg.mkPen(THEMES["light"]["axis_text"]))
            ax.setPen(pg.mkPen(THEMES["light"]["axis_line"]))
            ax.setStyle(tickFont=_font(7.5))
        # wide enough for projected coordinates from the first frame (pyqtgraph otherwise widens the axis
        # only after a repaint, so the first view has no Y labels)
        from PySide6.QtGui import QFontMetrics

        self.plot.getAxis("left").setWidth(QFontMetrics(_font(7.5)).horizontalAdvance("-00000000.00") + 14)
        self.view.setFocusPolicy(Qt.StrongFocus)
        self.view.installEventFilter(self)
        lay.addWidget(self.view, 1)
        self._make_toolbar()
        self._make_symbology_controls()
        self.message = QLabel(self.view)  # shown on an empty map
        self.message.setAlignment(Qt.AlignCenter)
        self.message.setWordWrap(True)
        self.message.setStyleSheet(f"color:{THEMES['light']['message']}; font-size:10pt; background:transparent;")
        self.message.hide()

        self.surface = None
        self.items = []
        self.selected = -1
        self.highlighted = set()
        self.checkpoints = []  # [{x, y, name, colour, control}] drawn on top (accuracy assessment)
        self.show_checkpoints = True
        self.label_unit = "yd3"  # volume unit in map labels (None = native unit)
        self.drawing = False
        self.draw_kind = "volume"
        self.draft: list = []
        self.measuring = False  # the measure tool stays active between measurements
        self.measurement = None  # (kind, (N, 2) points) of the last finished measurement, shown until cleared
        self.exclusions = []  # ExclusionArea list (shown hatched)
        self.edit_excl = -1  # exclusion whose outline is being edited (handles shown), or -1
        self._excl_before = None  # its polygon when the current edit started
        self._excl_edit_arts = None  # (outline, vertices, midpoint handles) of that outline
        self.show_exclusions = True
        self.show_surface = True  # layers panel ticks
        self.show_volumes = True
        self.show_measurement = True
        self.sections = []  # Section list (cross-section lines)
        self.show_sections = True
        self.show_removed = True  # where the surface cleanup removed objects or noise
        self.extra_images = []  # [(key, rgba uint8 top row first, transform, z)]: surface models, changes
        self._removed_img = None  # (key, rgba) cached overlay
        self.current_section = -1  # highlighted in the map
        self._section_marker = None  # where the profile's cursor is
        self.contours = None  # (lines, interval, ContourSettings) shown when show_contours
        self.show_contours = False
        self._contour_lod = None
        self._contour_artists = []  # [minor curve, index curve]
        self._contour_label_artists = []
        self._contour_counts = (0, 0)  # lines drawn (minor, index), for tests and the status
        self._drag = None  # [item index, vertex index, moved?]
        self._hover = None
        self._overlay_artists = []
        self._item_artists = {}  # item index -> (curve, markers[, midpoint markers])
        self._cutfill_cache = {}
        self._pyramid = []  # [(rgba uint8, step)] full-res image and 2x, 4x, ... reductions
        self._img = None
        self._img_tr = None
        self._img_key = None
        self.z_unit = ""  # shown in the elevation legend
        self.map_style = map_style_with_defaults(None)
        self._legend = None
        self._lod_timer = QTimer(self)
        self._lod_timer.setSingleShot(True)
        self._lod_timer.timeout.connect(self._update_view_layers)
        self.vb.sigRangeChanged.connect(lambda *_: self._lod_timer.start(LOD_DELAY_MS))
        self.view.scene().sigMouseMoved.connect(self._on_motion)
        self._make_helpers()
        self._sync_symbology_controls()

    # ------------------------------------------------------------------ toolbar
    def _make_toolbar(self):
        tb = self.toolbar
        st = self.style()
        from PySide6.QtWidgets import QStyle

        a = QAction(_tool_icon("extent"), "Full extent", self)
        a.setToolTip("Zoom to the whole surface")
        a.triggered.connect(self.zoom_full)
        tb.addAction(a)
        self.act_zoom_box = QAction(_tool_icon("box"), "Zoom to box", self)
        self.act_zoom_box.setCheckable(True)
        self.act_zoom_box.setToolTip("Drag a box to zoom to it (the mouse wheel zooms too; drag to pan)")
        self.act_zoom_box.toggled.connect(
            lambda on: self.vb.setMouseMode(pg.ViewBox.RectMode if on else pg.ViewBox.PanMode))
        tb.addAction(self.act_zoom_box)
        a = QAction(st.standardIcon(QStyle.SP_DialogSaveButton), "Save image…", self)
        a.setToolTip("Save the map view as a PNG image")
        a.triggered.connect(self.save_image)
        tb.addAction(a)

    def save_image(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save map image", "map.png", "PNG image (*.png)")
        if path:
            self.view.grab().save(path if path.lower().endswith(".png") else path + ".png")

    def use_opengl(self, on: bool) -> bool:
        """Draw the map through OpenGL (the graphics card) instead of Qt's software renderer.
        Returns False (and stays on the software renderer) if OpenGL isn't available here.

        The viewport becomes a plain QOpenGLWidget, so Qt's OpenGL paint engine draws every layer exactly as the
        software renderer does (pen widths, antialiasing). pyqtgraph's own GL widget is NOT used: with it,
        curves switch to a separate GPU code path that ignores line widths and smoothing, and on some Windows
        drivers lines that existed before the switch were not drawn until they were recreated."""
        from PySide6.QtWidgets import QGraphicsView, QWidget

        ok = True
        if on and not opengl_available():
            on, ok = False, False
        vp = self.view.viewport()
        if on:
            from PySide6.QtGui import QSurfaceFormat
            from PySide6.QtOpenGLWidgets import QOpenGLWidget

            if type(vp) is not QOpenGLWidget:
                gl = QOpenGLWidget()
                fmt = QSurfaceFormat()
                fmt.setSamples(4)  # multisampling: smooth lines and edges
                gl.setFormat(fmt)
                self.view.setViewport(gl)
            # an OpenGL viewport is redrawn whole; partial updates leave stale parts on some drivers
            self.view.setViewportUpdateMode(QGraphicsView.FullViewportUpdate)
        else:
            if type(vp) is not QWidget:
                self.view.setViewport(QWidget())
            self.view.setViewportUpdateMode(QGraphicsView.MinimalViewportUpdate)
        self.view.viewport().setMouseTracking(True)
        self.vb.update()
        self.view.viewport().update()
        return ok

    # ------------------------------------------------------------------ symbology
    def _make_symbology_controls(self):
        """Symbology controls at the end of the map toolbar: layer, palette, relief shading and a legend."""
        tb = self.toolbar
        tb.addSeparator()
        tb.addWidget(QLabel(" Symbology "))
        self.cmb_sym = QComboBox()
        for k, label in MAP_MODES:
            self.cmb_sym.addItem(label, k)
        self.cmb_sym.setToolTip("What the map shows: hillshade (grey or colour), elevation, LiDAR intensity, or the "
                                "point cloud's RGB colours")
        tb.addWidget(self.cmb_sym)
        self.cmb_map_pal = QComboBox()
        for k, label in PALETTES:
            self.cmb_map_pal.addItem(label, k)
        self.cmb_map_pal.setToolTip("Colour palette for elevation or intensity")
        self._act_pal = tb.addWidget(self.cmb_map_pal)  # in a toolbar, show/hide the widget's action
        self.chk_shade = QCheckBox("Relief")
        self.chk_shade.setToolTip("Shade the colours with the hillshade so the relief shows")
        self._act_shade = tb.addWidget(self.chk_shade)
        self.lbl_lo = QLabel()
        self.lbl_ramp = QLabel()
        self.lbl_hi = QLabel()
        self._act_legend = []
        for w in (self.lbl_lo, self.lbl_ramp, self.lbl_hi):
            w.setStyleSheet("padding: 0 3px;")
            self._act_legend.append(tb.addWidget(w))
        self.cmb_sym.currentIndexChanged.connect(self._symbology_ui_changed)
        self.cmb_map_pal.currentIndexChanged.connect(self._symbology_ui_changed)
        self.chk_shade.toggled.connect(self._symbology_ui_changed)

    def _sync_symbology_controls(self):
        st = self.map_style
        mode = st["mode"]
        for w in (self.cmb_sym, self.cmb_map_pal, self.chk_shade):
            w.blockSignals(True)
        avail = available_map_modes(self.surface)
        m = self.cmb_sym.model()
        for i in range(self.cmb_sym.count()):
            k = self.cmb_sym.itemData(i)
            ok = k in avail or self.surface is None
            m.item(i).setEnabled(ok)
            tip = {"intensity": "No intensity for this surface (a DEM, a point cloud without intensity, or a cache "
                                "saved before 0.5: delete the .vccache to rebuild)",
                   "rgb": "No RGB colours in this point cloud (or a cache saved before 0.7: delete the .vccache "
                          "to rebuild)",
                   "ortho": "No orthophoto for this site: Site ▸ Add Orthophoto…"}.get(k, "")
            m.item(i).setToolTip("" if ok else tip)
        self.cmb_sym.setCurrentIndex(max(self.cmb_sym.findData(mode), 0))
        self._act_pal.setVisible(mode in USES_PALETTE)
        if mode in USES_PALETTE:
            self.cmb_map_pal.setCurrentIndex(max(self.cmb_map_pal.findData(st["palettes"][mode]), 0))
        self._act_shade.setVisible(mode in USES_SHADE)
        if mode in USES_SHADE:
            self.chk_shade.setChecked(bool(st["shade"].get(mode)))
        for w in (self.cmb_sym, self.cmb_map_pal, self.chk_shade):
            w.blockSignals(False)
        self._show_legend()

    def _show_legend(self):
        lg = self._legend if self.surface is not None else None
        for a in self._act_legend:
            a.setVisible(lg is not None)
        if lg is None:
            return
        fmt = "{:,.0f}" if lg["label"] == "Intensity" or abs(lg["vmax"]) >= 1000 else "{:,.1f}"
        unit = f" {self.z_unit}" if lg["label"] == "Elevation" and self.z_unit else ""
        self.lbl_lo.setText(fmt.format(lg["vmin"]))
        self.lbl_hi.setText(fmt.format(lg["vmax"]) + unit)
        strip = palette_strip(lg["palette"], 110, 12)
        img = QImage(strip.data, strip.shape[1], strip.shape[0], strip.shape[1] * 3, QImage.Format_RGB888).copy()
        self.lbl_ramp.setPixmap(QPixmap.fromImage(img))
        self.lbl_ramp.setToolTip(f"{lg['label']} (2–98 % stretch; values beyond the ends are clipped)"
                                 if lg["label"] == "Intensity" else f"{lg['label']} (1–99 % range)")

    def _symbology_ui_changed(self, *_):
        st = map_style_with_defaults(self.map_style)
        mode = self.cmb_sym.currentData()
        prev = st["mode"]
        if mode == prev:  # palette or shading of the current mode changed
            if mode in USES_PALETTE:
                st["palettes"][mode] = self.cmb_map_pal.currentData()
            if mode in USES_SHADE:
                st["shade"][mode] = self.chk_shade.isChecked()
        st["mode"] = mode
        self.set_symbology(st)
        self.symbologyChanged.emit(self.symbology())

    def symbology(self) -> dict:
        return map_style_with_defaults(self.map_style)

    def set_symbology(self, style: dict):
        """Change what the map shows, keeping the current extent."""
        self.map_style = map_style_with_defaults(style)
        if self.surface is not None:
            self._render_surface()
        self._sync_symbology_controls()

    def effective_mode(self) -> str:
        m = self.map_style["mode"]
        return m if m in available_map_modes(self.surface) else "hillshade"

    # ------------------------------------------------------------------ view helpers
    def view_range(self):
        """((x0, x1), (y0, y1)) of the visible map."""
        (x0, x1), (y0, y1) = self.vb.viewRange()
        return (x0, x1), (y0, y1)

    def set_view_range(self, xlim=None, ylim=None):
        if xlim is not None and ylim is not None:
            self.vb.setRange(xRange=xlim, yRange=ylim, padding=0)
        elif xlim is not None:
            self.vb.setXRange(*xlim, padding=0)
        elif ylim is not None:
            self.vb.setYRange(*ylim, padding=0)
        self._update_view_layers()

    def zoom_to(self, bounds, pad=0.15):
        xmin, ymin, xmax, ymax = bounds
        dx, dy = (xmax - xmin) * pad, (ymax - ymin) * pad
        self.set_view_range((xmin - dx, xmax + dx), (ymin - dy, ymax + dy))

    def zoom_full(self):
        if self.surface is not None:
            self.zoom_to(self.surface.bounds, 0.0)

    def _px_size(self) -> float:
        """Map units per screen pixel."""
        pw, ph = self.vb.viewPixelSize()
        return float(max(pw, ph)) if np.isfinite(pw) and pw > 0 else 1.0

    def redraw_now(self):
        """Bring the view-dependent layers up to date and repaint immediately (tests, screenshots)."""
        self._lod_timer.stop()
        self._update_view_layers()
        self.view.viewport().repaint()

    def _update_view_layers(self):
        self._update_lod()
        self._update_contour_view()
        self._place_contour_labels()

    def resizeEvent(self, ev):  # noqa: N802 - Qt override
        super().resizeEvent(ev)
        self.message.setGeometry(self.view.rect().adjusted(40, 40, -40, -40))
        self._lod_timer.start(LOD_DELAY_MS)

    def _add(self, item, z):
        item.setZValue(z)
        self.vb.addItem(item, ignoreBounds=True)
        return item

    def _remove(self, item):
        try:
            self.vb.removeItem(item)
        except Exception:  # noqa: BLE001
            pass

    def _text(self, text, x, y, colour="white", pt=8.0, anchor=(0.5, 0.5), fill=None, angle=0.0, z=12, bold=False):
        t = _LabelItem(text, colour, _font(pt, bold), fill=fill, anchor=anchor, angle=angle,
                       dpr=self.view.devicePixelRatioF())
        t.setPos(x, y)
        return self._add(t, z)

    # ------------------------------------------------------------------ surface image
    def _render_surface(self):
        """Build the image pyramid for the current symbology and show it (the view extent is not changed)."""
        if self.effective_mode() == "ortho":  # the image itself, at up to its own resolution
            rgba, tr = ortho_map_image(self.surface, MAX_ORTHO_PIXELS)
            self._legend = None
        else:
            rgb, valid, tr, self._legend = map_rgb(self.surface, self.map_style, MAX_DISPLAY_CELLS)
            rgba = np.empty(rgb.shape[:2] + (4,), np.uint8)
            rgba[..., :3] = (np.clip(rgb, 0, 1) * 255).astype(np.uint8)
            rgba[..., 3] = np.where(valid, 255, 0)
        self._pyramid = _build_pyramid(rgba)
        self._img_tr = tr
        self._img_key = None
        if self._img is None:
            self._img = self._add(pg.ImageItem(), 0)
        self._update_lod()
        tr = self.surface.transform  # the view fits the surface (an orthophoto may cover less of it)
        rows, cols = self.surface.z.shape
        return (tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e, tr.f)

    def _make_helpers(self):
        self.draft_curve = self._add(pg.PlotCurveItem(pen=pg.mkPen("#ffd400", width=1.6), antialias=True), 20)
        self.draft_marks = self._add(pg.ScatterPlotItem(size=7, brush=pg.mkBrush("#ffd400"), pen=None), 20)
        self.selection_curve = self._add(pg.PlotCurveItem(pen=pg.mkPen("#ff4fa3", width=2, style=Qt.DashLine),
                                                          antialias=True), 19)
        self.selection_curve.setData(*self._selection_xy())

    def _selection_xy(self):
        a = getattr(self, "selection", None)
        if a is None or len(a) < 2:
            return [], []
        a = np.vstack([a, a[:1]])
        return a[:, 0], a[:, 1]

    def set_selection(self, polygon):
        """The outline points are being selected by (dashed pink; None to hide it)."""
        self.selection = None if polygon is None else np.asarray(polygon, float)[:, :2]
        self.selection_curve.setData(*self._selection_xy())
        self.overlaysChanged.emit()

    def set_surface(self, surface, colour=None, keep_view: bool = False):
        """Show a surface. colour (True/False) switches between the grey and colour hillshade when the map is
        showing a hillshade; keep_view keeps the current extent (same surface, new symbology)."""
        lims = self.view_range() if keep_view and self.surface is not None else None
        self.surface = surface
        self.message.hide()
        if colour is not None and self.map_style["mode"] in ("hillshade", "hillshade_colour"):
            self.map_style["mode"] = "hillshade_colour" if colour else "hillshade"
        extent = self._render_surface()
        self._sync_symbology_controls()
        if lims is not None:
            self.set_view_range(*lims)
        else:
            self.set_view_range((extent[0], extent[1]), (extent[2], extent[3]))
        self._draw_contour_artists()
        self.refresh()

    def clear_surface(self, message: str = ""):
        """No surface (e.g. a site whose surface hasn't been loaded): empty map, optional message."""
        if self.drawing:
            self.cancel_drawing()
        self.surface = None
        if self._img is not None:
            self._remove(self._img)
        self._pyramid, self._img, self._img_tr = [], None, None
        self._legend = None
        self._clear_contour_artists()
        self._sync_symbology_controls()
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self.message.setGeometry(self.view.rect().adjusted(40, 40, -40, -40))
        self.refresh()

    def _update_lod(self):
        """Show only the visible part of the surface image (plus a margin for panning), at roughly screen
        resolution: drawing cost then depends on the window size, not on the DEM size."""
        if self._img is None or not self._pyramid:
            return
        if not self.show_surface:
            self._img.setVisible(False)
            return
        tr = self._img_tr
        full_rows, full_cols = self._pyramid[0][0].shape[:2]
        (x0, x1), (y0, y1) = self.view_range()
        mx, my = (x1 - x0) * 0.5, (y1 - y0) * 0.5  # margin: panning half a screen needs no re-cut
        dx, dy = abs(tr.a), abs(tr.e)
        c0 = max(int(np.floor((x0 - mx - tr.c) / dx)) - 2, 0)
        c1 = min(int(np.ceil((x1 + mx - tr.c) / dx)) + 2, full_cols)
        r0 = max(int(np.floor((tr.f - y1 - my) / dy)) - 2, 0)
        r1 = min(int(np.ceil((tr.f - y0 + my) / dy)) + 2, full_rows)
        if c1 <= c0 or r1 <= r0:
            self._img.setVisible(False)
            return
        w = max(self.vb.width(), 1.0)
        h = max(self.vb.height(), 1.0)
        want = max(1.0, min((x1 - x0) / dx / w, (y1 - y0) / dy / h))  # data cells per screen pixel
        level, step = self._pyramid[0][0], 1
        for arr, st in self._pyramid:
            if st <= want:
                level, step = arr, st
        lc0, lc1 = c0 // step, -(-c1 // step)
        lr0, lr1 = r0 // step, -(-r1 // step)
        key = (id(level), lc0, lc1, lr0, lr1)
        if key != self._img_key:
            sub = level[lr0:lr1, lc0:lc1]
            nr, nc = sub.shape[:2]
            self._img.setImage(np.ascontiguousarray(sub[::-1]), autoLevels=False)  # row 0 at the bottom
            self._img.setRect(QRectF(tr.c + lc0 * step * dx, tr.f - (lr0 + nr) * step * dy, nc * step * dx,
                                     nr * step * dy))
            self._img_key = key
        self._img.setVisible(True)

    # ------------------------------------------------------------------ volumes and overlays
    def set_items(self, items, selected: int, highlighted=()):
        """selected: the volume being edited (vertex handles); highlighted: other selected volumes."""
        self.items = items
        self.selected = selected
        self.highlighted = set(highlighted)
        self.refresh()

    def refresh(self):
        for a in self._overlay_artists:
            self._remove(a)
        self._overlay_artists = []
        self._item_artists = {}
        for i, it in enumerate(self.items):
            if not it.visible or not self.show_volumes:
                continue
            d = it.display
            r = it.result
            if r is not None and (d.show_terrain or d.show_base):
                self._overlay_artists.append(self._cutfill_image(r, d))
            xy = np.asarray(it.polygon.exterior.coords)[:, :2]
            sel = i == self.selected and self.edit_excl < 0  # no volume handles while an exclusion is edited
            hl = i == self.selected or i in self.highlighted
            ln = self._add(pg.PlotCurveItem(xy[:, 0], xy[:, 1], antialias=True,
                                            pen=pg.mkPen(d.line_color, width=_lw(d.line_width) + (1.2 if hl else 0))),
                           10)
            size = _ms(d.vertex_radius) * 1.3
            mk = self._add(pg.ScatterPlotItem(xy[:-1, 0], xy[:-1, 1], size=size, brush=pg.mkBrush(d.vertex_color),
                                              pen=pg.mkPen("white", width=1.2) if hl else None), 11)
            c = it.polygon.representative_point()
            if r is None:
                label = it.name
            elif self.label_unit in VOLUME_UNITS:
                label = f"{it.name}\n{r.net_conv[self.label_unit]:,.0f} {VOLUME_UNITS[self.label_unit][0]}"
            else:
                label = f"{it.name}\n{r.net:,.0f} {r.units['volume_label']}"
            tx = self._text(label, c.x, c.y, fill=pg.mkBrush(0, 0, 0, 170), z=12)
            self._overlay_artists += [ln, mk, tx]
            self._item_artists[i] = (ln, mk)
            if sel:  # hollow handles at edge midpoints: drag one to insert a vertex
                mids = (xy[:-1] + xy[1:]) / 2
                mh = self._add(pg.ScatterPlotItem(mids[:, 0], mids[:, 1], size=max(size - 3, 6), brush=None,
                                                  pen=pg.mkPen(d.vertex_color, width=1.3)), 11)
                self._overlay_artists.append(mh)
                self._item_artists[i] = (ln, mk, mh)
        for _key, rgba, tr, z in self.extra_images:  # surface models and changes, under the volumes
            self._overlay_artists.append(self._image(rgba, tr, z))
        if self.show_removed and self.surface is not None and getattr(self.surface, "removed_mask", None) is not None:
            self._overlay_artists.append(self._removed_overlay())
        if self.show_exclusions and self.exclusions:
            self._overlay_artists += self._exclusion_artists()
        if self.measurement is not None and self.show_measurement and not (
                self.drawing and self.draw_kind.startswith("measure") and self.draft):
            self._overlay_artists += self._measure_artists(*self.measurement)
        if self.show_sections and self.sections:
            self._overlay_artists += self._section_artists()
        if self.show_checkpoints and self.checkpoints:
            cps = self.checkpoints
            sc = pg.ScatterPlotItem([c["x"] for c in cps], [c["y"] for c in cps], size=11,
                                    symbol=["s" if c.get("control") else "t1" for c in cps],
                                    brush=[pg.mkBrush(c.get("colour", "#ffd400")) for c in cps],
                                    pen=pg.mkPen("black", width=0.8))
            self._overlay_artists.append(self._add(sc, 13))
            for c in cps:
                self._overlay_artists.append(self._text(c["name"], c["x"], c["y"], pt=7, anchor=(-0.12, 1.15),
                                                        fill=pg.mkBrush(0, 0, 0, 170), z=13))
        self.overlaysChanged.emit()

    def edit_handles(self):
        """The outline whose vertices can be dragged (the selected volume, or the exclusion area being edited):
        {"xy": (N, 2) vertices, "colour"}, or None. Used by the viewer, which edits through this map's rules."""
        xy = self._sel_xy()
        if xy is None or self.drawing:
            return None
        kind, i = self._target()
        colour = "#c77dff" if kind == "excl" else self.items[i].display.vertex_color
        return {"xy": xy, "colour": colour, "kind": kind}

    def volume_at(self, x: float, y: float) -> int:
        """Index of the visible volume under map x, y (the smallest if they overlap), or -1."""
        from shapely.geometry import Point

        if not self.show_volumes:
            return -1
        pt = Point(x, y)
        hits = [(it.polygon.area, i) for i, it in enumerate(self.items) if it.visible and it.polygon.contains(pt)]
        return min(hits)[1] if hits else -1

    def exclusion_at(self, x: float, y: float):
        return self._exclusion_at(x, y) if self.show_exclusions and self.exclusions else None

    def image_layers(self) -> list:
        """The images the map lays on the terrain, bottom first, for the viewer: dicts of key, rgba (row 0 at the
        top), transform. The surface's symbology image, what the cleanup removed, surface models and changes."""
        out = []
        if self.surface is None:
            return out
        if self.show_surface and self._pyramid:
            out.append({"key": "surface", "rgba": self._pyramid[0][0], "transform": self._img_tr})
        rm = getattr(self.surface, "removed_mask", None)
        cached = getattr(self, "_removed_layer", None)
        if self.show_removed and rm is not None and cached is not None and cached[0] is rm:
            out.append(cached[1])
        elif self.show_removed and rm is not None and rm.any():
            step = max(1, int(np.ceil(np.sqrt(rm.size / 4_000_000))))
            m = rm
            if step > 1:  # keep small removals visible: any removed cell marks the block
                rows, cols = rm.shape
                mp = np.pad(rm, ((0, (-rows) % step), (0, (-cols) % step)))
                m = mp.reshape(mp.shape[0] // step, step, mp.shape[1] // step, step).any(axis=(1, 3))
            rgba = np.zeros(m.shape + (4,), np.uint8)
            rgba[m] = (255, 120, 20, 150)
            from rasterio.transform import Affine

            t = self.surface.transform
            layer = {"key": "removed", "rgba": rgba, "transform": Affine(t.a * step, t.b, t.c, t.d, t.e * step, t.f)}
            self._removed_layer = (rm, layer)  # the same image object each time: the viewer re-drapes nothing
            out.append(layer)
        for key, rgba, tr, _z in self.extra_images:
            out.append({"key": key, "rgba": rgba, "transform": tr})
        return out

    def label_points(self) -> list:
        """Text the map writes over the surface, for the viewer: (key, x, y, text)."""
        out = []
        if self.show_volumes:
            for it in self.items:
                if not it.visible:
                    continue
                r = it.result
                c = it.polygon.representative_point()
                if r is None:
                    label = it.name
                elif self.label_unit in VOLUME_UNITS:
                    label = f"{it.name}\n{r.net_conv[self.label_unit]:,.0f} {VOLUME_UNITS[self.label_unit][0]}"
                else:
                    label = f"{it.name}\n{r.net:,.0f} {r.units['volume_label']}"
                out.append(("volumes", c.x, c.y, label))
        if self.show_sections:
            for sec in self.sections:
                xy = sec.xy
                if len(xy) >= 2:
                    a, b = sec.end_labels()
                    out += [("sections", xy[0][0], xy[0][1], a), ("sections", xy[-1][0], xy[-1][1], b)]
        if self.show_exclusions:
            for a in self.exclusions:
                c = a.polygon.representative_point()
                out.append(("exclusions", c.x, c.y, a.name + ("" if a.enabled else " (off)")))
        return out

    def overlay_lines(self) -> list:
        """What the map draws over the surface as lines, for the 3D view (see View3DPanel.set_overlays)."""
        out = []
        if self.show_volumes:  # the selected volumes' outlines, drawn heavier
            for i, it in enumerate(self.items):
                if it.visible and (i == self.selected or i in self.highlighted):
                    out.append({"key": "selected", "colour": "#ffffff", "closed": True, "width": 4.0,
                                "xy": np.asarray(it.polygon.exterior.coords)[:, :2]})
        if self.show_exclusions:
            for k, a in enumerate(self.exclusions):
                out.append({"key": "exclusion", "colour": "#c77dff" if a.enabled else "#9a9a9a", "closed": True,
                            "xy": np.asarray(a.polygon.exterior.coords)[:, :2],
                            "width": 4.0 if k == self.edit_excl else 2.5})
        if self.show_sections:
            for s in self.sections:
                if len(s.coords) >= 2:
                    out.append({"key": "section", "colour": "#ff9f43", "xy": np.asarray(s.coords, float)[:, :2],
                                "width": 3})
        if self.measurement is not None and self.show_measurement:
            kind, pts = self.measurement
            out.append({"key": "measurement", "colour": "#4fd1ff", "xy": np.asarray(pts, float)[:, :2], "width": 3,
                        "closed": kind == "measure_area", "points": kind == "measure_point"})
        if getattr(self, "selection", None) is not None:
            out.append({"key": "selection", "colour": "#ff4fa3", "xy": self.selection, "closed": True, "width": 3})
        if self.show_contours and self.contours:
            lines, _iv, st = self.contours
            for idx in (False, True):
                xyz = [np.c_[ln.xy, np.full(len(ln.xy), ln.level)] for ln in lines if bool(ln.index) == idx]
                if xyz:
                    out.append({"key": "contours", "xyz": xyz, "width": 2 if idx else 1,
                                "colour": getattr(st, "index_colour" if idx else "minor_colour", "#c8a165")})
        return out

    def _cutfill_image(self, r, d):
        key = (id(r.dz), d.terrain_color, d.base_color, d.show_terrain, d.show_base)
        rgba = self._cutfill_cache.get(key)
        if rgba is None:
            dz = r.dz
            rgba = np.zeros(dz.shape + (4,), np.uint8)
            m = np.isfinite(dz)
            vmax = max(np.nanpercentile(np.abs(dz[m]), 98) if m.any() else 1.0, 1e-6)
            tc = (np.array(to_rgb(d.terrain_color)) * 255).astype(np.uint8)
            bc = (np.array(to_rgb(d.base_color)) * 255).astype(np.uint8)
            cut = m & (dz > 0)
            fill = m & (dz < 0)
            if d.show_terrain:
                rgba[cut, :3] = tc
                rgba[cut, 3] = (255 * (0.35 + 0.55 * np.clip(dz[cut] / vmax, 0, 1))).astype(np.uint8)
            if d.show_base:
                rgba[fill, :3] = bc
                rgba[fill, 3] = (255 * (0.35 + 0.55 * np.clip(-dz[fill] / vmax, 0, 1))).astype(np.uint8)
            rgba = np.ascontiguousarray(rgba[::-1])
            if len(self._cutfill_cache) > 64:
                self._cutfill_cache.clear()
            self._cutfill_cache[key] = rgba
        tr = r.transform
        rows, cols = r.dz.shape
        img = pg.ImageItem(rgba)
        img.setRect(QRectF(tr.c, tr.f + rows * tr.e, cols * tr.a, -rows * tr.e))
        return self._add(img, 5)

    def set_extra_images(self, images: list):
        """Images drawn over the surface (surface models, change layers): [(key, rgba, transform, z)]."""
        self.extra_images = list(images)
        self.refresh()

    def _image(self, rgba, tr, z):
        rows, cols = rgba.shape[:2]
        img = pg.ImageItem(np.ascontiguousarray(rgba[::-1]))
        img.setRect(QRectF(tr.c, tr.f + rows * tr.e, cols * tr.a, -rows * tr.e))
        return self._add(img, z)

    def _removed_overlay(self):
        """Orange cells where the surface cleanup removed objects or noise (the surface there is interpolated)."""
        rm = self.surface.removed_mask
        key = id(rm)
        if self._removed_img is None or self._removed_img[0] != key:
            step = max(1, int(np.ceil(np.sqrt(rm.size / 4_000_000))))
            m = rm
            if step > 1:  # keep small removals visible: any removed cell marks the block
                rows, cols = rm.shape
                pr, pc = (-rows) % step, (-cols) % step
                mp = np.pad(rm, ((0, pr), (0, pc)))
                m = mp.reshape(mp.shape[0] // step, step, mp.shape[1] // step, step).any(axis=(1, 3))
            rgba = np.zeros(m.shape + (4,), np.uint8)
            rgba[m] = (255, 120, 20, 150)
            self._removed_img = (key, np.ascontiguousarray(rgba[::-1]), step)
        _k, rgba, step = self._removed_img
        tr = self.surface.transform
        rows, cols = rgba.shape[:2]
        img = pg.ImageItem(rgba)
        img.setRect(QRectF(tr.c, tr.f + rows * step * tr.e, cols * step * tr.a, -rows * step * tr.e))
        return self._add(img, 4)

    # ------------------------------------------------------------------ exclusion areas
    def set_exclusions(self, areas):
        self.exclusions = list(areas)
        if self.edit_excl >= len(self.exclusions) or (self.edit_excl >= 0 and not self._excl_editable(self.edit_excl)):
            self.edit_excl = -1
            self.exclusionEditMode.emit(-1)
        self.refresh()

    def _excl_editable(self, k) -> bool:
        return 0 <= k < len(self.exclusions) and self.exclusions[k].polygon.geom_type == "Polygon"

    def edit_exclusion(self, k: int):
        """Show handles on exclusion k's outline: drag a vertex, drag a midpoint handle to add one, right-click or
        Ctrl+click a vertex to delete it. Esc, Enter or a click outside it ends the edit."""
        if not self._excl_editable(k) or self.drawing:
            return
        self.edit_excl = k
        self.show_exclusions = True
        self.refresh()
        self.exclusionEditMode.emit(k)

    def stop_exclusion_edit(self):
        if self.edit_excl >= 0:
            self.edit_excl = -1
            self.refresh()
            self.exclusionEditMode.emit(-1)

    def _exclusion_artists(self):
        arts = []
        for a in self.exclusions:
            p = a.polygon
            for part in getattr(p, "geoms", [p]):
                arts.append(self._add(_HatchItem(_path(part), "#b44dff", fill_alpha=0.22 if a.enabled else 0.0,
                                                 dashed=not a.enabled, hatch=a.enabled), 8))
            c = p.representative_point()
            arts.append(self._text(a.name + ("" if a.enabled else " (off)"), c.x, c.y, colour="#f0dcff", pt=7,
                                   fill=pg.mkBrush(60, 10, 90, 205), z=9))
        self._excl_edit_arts = None
        if self.edit_excl >= 0 and self._excl_editable(self.edit_excl):
            xy = np.asarray(self.exclusions[self.edit_excl].polygon.exterior.coords)[:, :2]
            ln = self._add(pg.PlotCurveItem(xy[:, 0], xy[:, 1], antialias=True, pen=pg.mkPen(EXCL_EDIT, width=2.4)),
                           13)
            mk = self._add(pg.ScatterPlotItem(xy[:-1, 0], xy[:-1, 1], size=10, brush=pg.mkBrush(EXCL_EDIT),
                                              pen=pg.mkPen("white", width=1.4)), 14)
            mids = (xy[:-1] + xy[1:]) / 2
            mh = self._add(pg.ScatterPlotItem(mids[:, 0], mids[:, 1], size=8, brush=None,
                                              pen=pg.mkPen(EXCL_EDIT, width=1.4)), 14)
            arts += [ln, mk, mh]
            self._excl_edit_arts = (ln, mk, mh)
        return arts

    def _exclusion_at(self, x, y):
        import shapely

        for k in range(len(self.exclusions) - 1, -1, -1):
            if shapely.contains_xy(self.exclusions[k].polygon, x, y):
                return k
        return None

    def _exclusion_menu(self, k):
        a = self.exclusions[k]
        menu = QMenu(self)
        menu.addAction(f"Exclusion area “{a.name}”").setEnabled(False)
        menu.addSeparator()
        menu.addAction("Turn off (keep the outline)" if a.enabled else "Turn on",
                       lambda: self.exclusionAction.emit(k, "toggle"))
        ed = menu.addAction("Edit outline", lambda: self.edit_exclusion(k))
        if not self._excl_editable(k):
            ed.setEnabled(False)
            ed.setText("Edit outline (not for a multi-part area)")
        menu.addAction("Rename…", lambda: self.exclusionAction.emit(k, "rename"))
        menu.addAction("Delete", lambda: self.exclusionAction.emit(k, "delete"))
        menu.exec(QCursor.pos())

    # ------------------------------------------------------------------ contours
    # Only the contours in view are drawn, simplified to about a screen pixel; when zoomed out, features smaller
    # than a couple of pixels are left out until you zoom in (see _ContourLOD).
    def set_contours(self, data, show: bool):
        """data: (lines, interval, ContourSettings) or None."""
        if data is None or self.contours is None or data[0] is not self.contours[0]:
            self._contour_lod = _ContourLOD(data[0]) if data and data[0] else None
        self.contours = data
        self.show_contours = bool(show)
        self._draw_contour_artists()
        self.overlaysChanged.emit()

    def _clear_contour_artists(self):
        for a in self._contour_artists + self._contour_label_artists:
            self._remove(a)
        self._contour_artists, self._contour_label_artists = [], []
        self._contour_counts = (0, 0)

    def _draw_contour_artists(self):
        self._clear_contour_artists()
        if not self.show_contours or not self.contours or self.surface is None or self._contour_lod is None:
            return
        st = self.contours[2]
        self._contour_artists = [
            self._add(pg.PlotCurveItem(pen=pg.mkPen(_qcolor(st.minor_colour, 0.9), width=1.0), connect="finite",
                                       antialias=True, skipFiniteCheck=True), 4),
            # Qt strokes a wide antialiased pen over one huge path very slowly (~1.7 s
            # for 1M vertices); drawing it as separate segments takes ~40 ms.
            self._add(pg.PlotCurveItem(pen=pg.mkPen(st.index_colour, width=1.7), connect="finite", antialias=True,
                                       skipFiniteCheck=True), 4.1)]
        self._contour_artists[1].setSegmentedLineMode("on")
        self._contour_lod._last = None
        self._update_contour_view()
        self._place_contour_labels()

    def _update_contour_view(self):
        lod = self._contour_lod
        if not self._contour_artists or lod is None:
            return
        (x0, x1), (y0, y1) = self.view_range()
        segs = lod.view((x0, y0, x1, y1), self._px_size())
        if segs is not None:  # only when the visible set changed
            for curve, arrays in zip(self._contour_artists, segs):
                x, y = _nan_join(arrays)
                curve.setData(x, y, connect="finite", skipFiniteCheck=True)
            self._contour_counts = (len(segs[0]), len(segs[1]))

    def _place_contour_labels(self):
        """Index-contour labels for the current view: about four per line across the visible width."""
        from ..contours import ContourLine, label_points, level_text

        for a in self._contour_label_artists:
            self._remove(a)
        self._contour_label_artists = []
        lod = self._contour_lod
        if (not self.show_contours or not self.contours or not self.contours[2].labels or self.surface is None
                or lod is None):
            return
        _lines, iv, st = self.contours
        (x0, x1), (y0, y1) = self.view_range()
        vis = []
        for level, xy in lod.visible_index((x0, y0, x1, y1), self._px_size()):
            m = (xy[:, 0] >= x0) & (xy[:, 0] <= x1) & (xy[:, 1] >= y0) & (xy[:, 1] <= y1)
            if m.sum() >= 2:  # label only the visible part of each line
                idx = np.flatnonzero(m)
                for part in np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1):
                    if len(part) >= 2:
                        vis.append(ContourLine(level, True, xy[part]))
        for x, y, ang, level in label_points(vis, spacing=(x1 - x0) / 4, max_labels=60):
            self._contour_label_artists.append(self._text(level_text(level, iv), x, y, colour=st.index_colour, pt=6.5,
                                                          fill=pg.mkBrush(32, 36, 42, 200), angle=ang, z=4.5))

    # ------------------------------------------------------------------ measurements
    def _measure_artists(self, kind, pts):
        pts = np.asarray(pts)
        if len(pts) == 0:
            return []
        colour = self.DRAW_KINDS[kind][0]
        arts = []
        if kind == "measure_point":
            arts.append(self._add(pg.ScatterPlotItem(pts[:, 0], pts[:, 1], symbol="+", size=16,
                                                     pen=pg.mkPen(colour, width=2.2), brush=None), 15))
            for k, (x, y) in enumerate(pts, 1):
                arts.append(self._text(str(k), x, y, colour=colour, pt=8, anchor=(-0.3, 1.2),
                                       fill=pg.mkBrush(0, 0, 0, 150), z=15))
            return arts
        closed = kind == "measure_area" and len(pts) >= 3
        xy = np.vstack([pts, pts[:1]]) if closed else pts
        if closed:
            from shapely.geometry import Polygon

            arts.append(self._add(_HatchItem(_path(Polygon(pts)), colour, fill_alpha=0.15, width=0.01, hatch=False),
                                  14))
        arts.append(self._add(pg.PlotCurveItem(xy[:, 0], xy[:, 1], pen=pg.mkPen("black", width=4), antialias=True), 14.9))
        arts.append(self._add(pg.PlotCurveItem(xy[:, 0], xy[:, 1], pen=pg.mkPen(colour, width=2), antialias=True), 15))
        arts.append(self._add(pg.ScatterPlotItem(pts[:, 0], pts[:, 1], size=7, brush=pg.mkBrush(colour),
                                                 pen=pg.mkPen("black", width=1)), 15))
        if kind == "measure_line":  # segment lengths
            for a, b in zip(pts[:-1], pts[1:]):
                d = float(np.hypot(*(b - a)))
                ang = np.degrees(np.arctan2(b[1] - a[1], b[0] - a[0]))
                ang = ang - 180 if ang > 90 else ang + 180 if ang < -90 else ang
                arts.append(self._text(f"{d:,.2f}", (a[0] + b[0]) / 2, (a[1] + b[1]) / 2, pt=7.5, anchor=(0.5, 1.0),
                                       fill=pg.mkBrush(0, 0, 0, 150), angle=ang, z=16))
        return arts

    def _set_measurement(self, value):
        had = self.measurement is not None
        self.measurement = value
        if had or value is not None:
            self.measurementChanged.emit()

    def put_measurement(self, kind: str, pts):
        """A measurement made elsewhere (the 3D view): shown on the map and in the Layers panel."""
        self._set_measurement((kind, np.asarray(pts, float)) if pts is not None and len(pts) else None)
        self.refresh()

    def start_measuring(self, kind: str):
        """Measure tool: click points; double-click / right-click / Enter finishes a distance or area and the tool
        stays on for the next one. Esc leaves it."""
        self.measuring = True
        self._set_measurement(None)
        self.start_drawing(kind)
        self.refresh()

    def stop_measuring(self, clear: bool = False):
        self.measuring = False
        if self.drawing and self.draw_kind.startswith("measure"):
            self.cancel_drawing()
        if clear:
            self._set_measurement(None)
        self.refresh()

    def clear_measurement(self):
        self._set_measurement(None)
        if self.drawing and self.draw_kind.startswith("measure"):
            self.draft = []
            self._show_draft(None)
        self.refresh()

    def set_layer_visible(self, key: str, on: bool):
        """Layers panel: show or hide the surface image, all volumes, the measurement or the sections."""
        setattr(self, {"surface": "show_surface", "volumes": "show_volumes", "measurement": "show_measurement",
                       "sections": "show_sections", "removed": "show_removed"}[key], bool(on))
        if key == "surface":
            self._img_key = None
            self._update_lod()
        self.refresh()

    def set_checkpoints(self, cps: list):
        self.checkpoints = list(cps)
        self.refresh()

    # ------------------------------------------------------------------ cross-sections
    def set_sections(self, sections: list, current: int = -1):
        self.sections = list(sections)
        self.current_section = current
        self.refresh()

    def _section_artists(self) -> list:
        out = []
        for k, sec in enumerate(self.sections):
            xy = sec.xy
            if len(xy) < 2:
                continue
            cur = k == self.current_section
            colour = self.DRAW_KINDS["section"][0]
            under = self._add(pg.PlotCurveItem(xy[:, 0], xy[:, 1], pen=pg.mkPen("black", width=4.5 if cur else 3.2)),
                              9.5)
            ln = self._add(pg.PlotCurveItem(xy[:, 0], xy[:, 1], pen=pg.mkPen(colour, width=2.6 if cur else 1.6,
                                                                            style=Qt.SolidLine if cur else Qt.DashLine)),
                           9.6)
            out += [under, ln]
            a, b = sec.end_labels()
            for lab, (x, y), (dx, dy) in ((a, xy[0], xy[0] - xy[1]), (b, xy[-1], xy[-1] - xy[-2])):
                n = math.hypot(dx, dy) or 1.0
                # just beyond the end of the line, away from it
                anchor = (0.5 - 0.65 * dx / n, 0.5 + 0.65 * dy / n)
                out.append(self._text(lab, x, y, colour="#ffffff", anchor=anchor, pt=9, bold=True,
                                      fill=pg.mkBrush(170, 90, 20, 220) if cur else pg.mkBrush(0, 0, 0, 170), z=12))
        return out

    def set_section_marker(self, xy):
        """The profile's cursor position on the map (None to hide it). One item, moved — no redraw of the rest."""
        if self._section_marker is None:
            self._section_marker = self._add(pg.ScatterPlotItem(size=12, symbol="o", brush=pg.mkBrush("#ff9f43"),
                                                                pen=pg.mkPen("black", width=1.5)), 14)
        if xy is None:
            self._section_marker.setData([], [])
        else:
            self._section_marker.setData([xy[0]], [xy[1]])

    def set_dark(self, dark: bool):
        """Dark or light frame around the surface (and axis colours to match)."""
        t = THEMES["dark" if dark else "light"]
        self.dark = dark
        self.view.setBackground(t["bg"])
        for name in ("left", "bottom"):
            ax = self.plot.getAxis(name)
            ax.setTextPen(pg.mkPen(t["axis_text"]))
            ax.setPen(pg.mkPen(t["axis_line"]))
        self.message.setStyleSheet(f"color:{t['message']}; font-size:10pt; background:transparent;")

    # ------------------------------------------------------------------ drawing
    def start_drawing(self, kind: str = "volume"):
        self.stop_exclusion_edit()
        self.draw_kind = kind if kind in self.DRAW_KINDS else "volume"
        if not self.draw_kind.startswith("measure"):
            self.measuring = False
        colour = self.DRAW_KINDS[self.draw_kind][0]
        self.draft_curve.setPen(pg.mkPen(colour, width=1.6))
        point = self.draw_kind == "measure_point"
        self.draft_marks.setSymbol("+" if point else "o")
        self.draft_marks.setSize(16 if point else 7)
        self.draft_marks.setBrush(pg.mkBrush(colour))
        self.draft_marks.setPen(pg.mkPen(colour, width=2) if point else None)
        self.act_zoom_box.setChecked(False)
        self.drawing = True
        self.draft = []
        self._show_draft(None)
        self.view.setCursor(Qt.CrossCursor)
        self.view.setFocus()
        self.drawingChanged.emit(True)

    def cancel_drawing(self):
        was_measuring = self.measuring
        self.drawing = False
        self.measuring = False
        self.draft = []
        self.view.unsetCursor()
        self._show_draft(None)
        self.drawingChanged.emit(False)
        if was_measuring:
            self.measureEnded.emit()

    def _finish(self):
        kind = self.draw_kind
        if len(self.draft) < self.DRAW_KINDS[kind][2]:
            return
        pts = np.array(self.draft)
        if kind == "select_box":
            (x0, y0), (x1, y1) = pts[0], pts[-1]
            if abs(x1 - x0) < 1e-9 or abs(y1 - y0) < 1e-9:  # a double-click: wait for the second corner
                self.draft = self.draft[:1]
                return
            pts = np.array([[min(x0, x1), min(y0, y1)], [max(x0, x1), min(y0, y1)],
                            [max(x0, x1), max(y0, y1)], [min(x0, x1), max(y0, y1)]])
        elif len(pts) > 1:  # a double-click adds its point twice
            keep = np.r_[True, np.hypot(*np.diff(pts, axis=0).T) > 1e-9]
            pts = pts[keep]
            if len(pts) < self.DRAW_KINDS[kind][2]:
                return
        if kind.startswith("measure"):  # keep it on the map, stay in the tool for the next measurement
            self._set_measurement((kind, pts))
            self.draft = []
            self._show_draft(None)
            self.refresh()
            self.measureChanged.emit(kind, pts, True)
            return
        self.drawing = False
        self.draft = []
        self.view.unsetCursor()
        self._show_draft(None)
        self.drawingChanged.emit(False)
        if kind == "exclusion":
            self.exclusionFinished.emit(pts)
        elif kind == "section":
            self.sectionFinished.emit(pts)
        elif kind.startswith("select"):
            self.selectionFinished.emit(pts)
        else:
            self.polygonFinished.emit(pts)

    def _show_draft(self, cursor):
        """The polygon or path being drawn, with a rubber band to the cursor."""
        closed = self.DRAW_KINDS.get(self.draw_kind, ("", True))[1]
        live = cursor is not None and self.draft and self.draw_kind != "measure_point"
        if self.draw_kind == "select_box":  # a rubber-band box from the first corner to the cursor
            if self.draft and cursor is not None:
                (x0, y0), (x1, y1) = self.draft[0], cursor
                self.draft_curve.setData([x0, x1, x1, x0, x0], [y0, y0, y1, y1, y0])
            else:
                self.draft_curve.setData([], [])
            d = np.array(self.draft) if self.draft else np.zeros((0, 2))
            self.draft_marks.setData(d[:, 0], d[:, 1])
            return
        pts = list(self.draft) + ([cursor] if live else [])
        if closed and len(self.draft) >= 2 and cursor is not None:
            pts.append(self.draft[0])
        if pts and self.draw_kind != "measure_point":
            a = np.array(pts)
            self.draft_curve.setData(a[:, 0], a[:, 1])
        else:
            self.draft_curve.setData([], [])
        if self.draft:
            d = np.array(self.draft)
            self.draft_marks.setData(d[:, 0], d[:, 1])
        else:
            self.draft_marks.setData([], [])

    _blit_draft = _show_draft  # older name

    def _target(self):
        """What vertex edits apply to: ("excl", k) while an exclusion outline is being edited, else ("vol", i)."""
        return ("excl", self.edit_excl) if self.edit_excl >= 0 else ("vol", self.selected)

    def _sel_xy(self):
        if getattr(self, "locked", False):  # a job that changes the project is running: no vertex edits
            return None
        kind, i = self._target()
        if kind == "excl":
            return (np.asarray(self.exclusions[i].polygon.exterior.coords)[:-1, :2]
                    if self._excl_editable(i) else None)
        if self.selected < 0 or self.selected >= len(self.items) or not self.items[self.selected].visible:
            return None
        return np.asarray(self.items[self.selected].polygon.exterior.coords)[:-1, :2]

    def _edit_started(self, target, label):
        kind, i = target
        if kind == "excl":
            self._excl_before = self.exclusions[i].polygon
            self.exclusionEditStarted.emit(i, label.replace("vertex", "exclusion vertex"))
        else:
            self.editStarted.emit(i, label)

    def _edited(self, target):
        kind, i = target
        if kind == "excl":
            before, self._excl_before = self._excl_before, None
            self.exclusionEdited.emit(i, before)
        else:
            self.vertexMoved.emit(i)

    def _px_dist(self, pts, x, y):
        pw, ph = self.vb.viewPixelSize()
        return np.hypot((pts[:, 0] - x) / pw, (pts[:, 1] - y) / ph)

    def _nearest_vertex(self, x, y):
        xy = self._sel_xy()
        if xy is None:
            return None
        d = self._px_dist(xy, x, y)
        k = int(np.argmin(d))
        return k if d[k] <= PICK_PX else None

    def _nearest_midpoint(self, x, y):
        """Edge index whose midpoint handle is under the cursor."""
        xy = self._sel_xy()
        if xy is None:
            return None
        mids = (xy + np.roll(xy, -1, axis=0)) / 2
        d = self._px_dist(mids, x, y)
        k = int(np.argmin(d))
        return k if d[k] <= PICK_PX else None

    def _nearest_edge(self, x, y):
        """(edge index, point on edge in map coords) if the cursor is on an edge of the selected volume."""
        xy = self._sel_xy()
        if xy is None:
            return None
        pw, ph = self.vb.viewPixelSize()
        a = xy / [pw, ph]
        b = np.roll(a, -1, axis=0)
        p = np.array([x / pw, y / ph])
        ab = b - a
        t = np.clip(((p[0] - a[:, 0]) * ab[:, 0] + (p[1] - a[:, 1]) * ab[:, 1]) / np.maximum((ab ** 2).sum(1), 1e-9),
                    0, 1)
        q = a + t[:, None] * ab
        d = np.hypot(q[:, 0] - p[0], q[:, 1] - p[1])
        k = int(np.argmin(d))
        if d[k] > PICK_PX:
            return None
        return k, (float(q[k, 0] * pw), float(q[k, 1] * ph))

    def _set_polygon(self, target, xy):
        from shapely.geometry import Polygon

        kind, idx = target if isinstance(target, tuple) else ("vol", target)
        if kind == "excl":
            a = self.exclusions[idx]  # the app's own area object: it reads the new outline from it
            a.polygon = Polygon(xy, [r.coords for r in a.polygon.interiors])
            return
        it = self.items[idx]
        it.polygon = Polygon(xy)
        it.result = None

    def insert_vertex(self, edge, point, notify_start: bool = True):
        target = self._target()
        xy = self._sel_xy()
        if xy is None:
            return None
        if notify_start:
            self._edit_started(target, "Insert vertex")
        xy = np.insert(xy, edge + 1, point, axis=0)
        self._set_polygon(target, xy)
        return edge + 1

    def delete_vertex(self, k):
        target = self._target()
        xy = self._sel_xy()
        if xy is None or len(xy) <= 3:
            return False
        self._edit_started(target, "Delete vertex")
        self._set_polygon(target, np.delete(xy, k, axis=0))
        self.refresh()
        self._edited(target)
        return True

    def _vertex_menu(self, k):
        menu = QMenu(self)
        a = menu.addAction("Delete vertex", lambda: self.delete_vertex(k))
        a.setEnabled(len(self._sel_xy()) > 3)
        if len(self._sel_xy()) <= 3:
            a.setText("Delete vertex (an outline needs at least 3)")
        if self.edit_excl >= 0:
            menu.addSeparator()
            menu.addAction("Done editing (Esc)", self.stop_exclusion_edit)
        menu.exec(QCursor.pos())

    # ------------------------------------------------------------------ mouse and keys
    def _data_pos(self, ev):
        p = self.vb.mapToView(ev.pos())
        return float(p.x()), float(p.y())

    def _on_click(self, ev):
        """Clicks (press and release without dragging)."""
        x, y = self._data_pos(ev)
        btn = ev.button()
        if self.drawing:
            if btn == Qt.LeftButton:
                if ev.double():
                    if self.draw_kind != "measure_point":
                        self._finish()
                    return
                if self.draw_kind.startswith("measure") and not self.draft and self.measurement is not None:
                    self._set_measurement(None)  # a new measurement replaces the last one
                    self.refresh()
                self.draft.append((x, y))
                self._show_draft((x, y))
                if self.draw_kind == "select_box" and len(self.draft) >= 2:  # second corner: done
                    self._finish()
                    return
                if self.draw_kind == "measure_point":
                    self._set_measurement(("measure_point", np.array(self.draft)))
                    self.measureChanged.emit("measure_point", np.array(self.draft), False)
            elif btn == Qt.RightButton:
                self._finish()
            return
        k = self._nearest_vertex(x, y)
        if btn == Qt.RightButton:
            if k is not None:
                self._vertex_menu(k)
            elif self.show_exclusions and self.exclusions:
                e = self._exclusion_at(x, y)
                if e is not None:
                    self._exclusion_menu(e)
            return
        if btn == Qt.LeftButton:
            mods = QApplication.keyboardModifiers()
            if k is not None and mods & (Qt.ControlModifier | Qt.AltModifier):
                self.delete_vertex(k)
                return
            if ev.double() and k is None:
                e = self._nearest_edge(x, y)
                if e is not None:
                    target = self._target()
                    self.insert_vertex(*e)
                    self.refresh()
                    self._edited(target)
                    return
                # double-click inside an exclusion area: edit its outline
                if self.show_exclusions and self.exclusions:
                    ex = self._exclusion_at(x, y)
                    if ex is not None and ex != self.edit_excl:
                        self.edit_exclusion(ex)
                        return
            if (self.edit_excl >= 0 and k is None and self._nearest_midpoint(x, y) is None
                    and self._nearest_edge(x, y) is None and self._exclusion_at(x, y) != self.edit_excl):
                self.stop_exclusion_edit()  # a click away from the outline being edited ends the edit

    def _on_drag(self, ev) -> bool:
        """Dragging a vertex or a midpoint handle of the selected volume. Returns True if it handled the drag
        (otherwise the map pans)."""
        if ev.button() != Qt.LeftButton:
            return False
        x, y = self._data_pos(ev)
        if ev.isStart():
            if self.drawing or self.act_zoom_box.isChecked():
                return False
            d = ev.buttonDownPos(Qt.LeftButton)
            p = self.vb.mapToView(d)
            sx, sy = float(p.x()), float(p.y())
            k = self._nearest_vertex(sx, sy)
            if k is not None:
                self._drag = [self._target(), k, False]
            else:
                m = self._nearest_midpoint(sx, sy)
                if m is None:
                    return False
                xy = self._sel_xy()
                mid = tuple((xy[m] + xy[(m + 1) % len(xy)]) / 2)
                target = self._target()
                self._edit_started(target, "Insert vertex")
                nk = self.insert_vertex(m, mid, notify_start=False)
                self._drag = [target, nk, True]
                self.refresh()
        if self._drag is None:
            return False
        target, k, moved = self._drag
        if not moved:
            self._edit_started(target, "Move vertex")
            self._drag[2] = True
        xy = self._sel_xy().copy()
        xy[k] = (x, y)
        self._set_polygon(target, xy)
        arts = self._excl_edit_arts if target[0] == "excl" else self._item_artists.get(target[1])
        if arts:  # move just this outline; the full refresh happens after recompute
            closed = np.vstack([xy, xy[:1]])
            arts[0].setData(closed[:, 0], closed[:, 1])
            arts[1].setData(xy[:, 0], xy[:, 1])
            if len(arts) > 2:
                mids = (closed[:-1] + closed[1:]) / 2
                arts[2].setData(mids[:, 0], mids[:, 1])
        if ev.isFinish():
            self._drag = None
            self.refresh()
            self._edited(target)
        return True

    def _cursor_z(self, x, y) -> float:
        """Nearest-cell elevation: O(1), cheap enough for every mouse move."""
        s = self.surface
        row, col = s.xy_to_rc(x, y)
        r, c = int(round(float(row))), int(round(float(col)))
        if 0 <= r < s.z.shape[0] and 0 <= c < s.z.shape[1]:
            return float(s.z[r, c])
        return float("nan")

    def _cursor_extra(self, x, y) -> str:
        """Intensity or RGB under the cursor when the map shows it."""
        mode = self.effective_mode()
        if mode not in ("intensity", "rgb"):
            return ""
        s = self.surface
        row, col = s.xy_to_rc(x, y)
        r, c = int(round(float(row))), int(round(float(col)))
        if not (0 <= r < s.z.shape[0] and 0 <= c < s.z.shape[1]):
            return ""
        if mode == "intensity":
            v = float(s.intensity[r, c])
            return f"   Intensity {v:,.0f}" if np.isfinite(v) else "   Intensity —"
        px = s.rgb[r, c]
        return f"   RGB {px[0]}, {px[1]}, {px[2]}" if px[3] else "   RGB —"

    def cursor_text(self, x: float, y: float) -> str:
        """The status bar readout for map x, y (also for the viewer)."""
        if self.surface is None:
            return ""
        return f"X {x:,.2f}   Y {y:,.2f}   Z {self._cursor_z(x, y):,.2f}" + self._cursor_extra(x, y)

    def _on_motion(self, scene_pos):
        if not self.vb.sceneBoundingRect().contains(scene_pos):
            return
        p = self.vb.mapSceneToView(scene_pos)
        x, y = float(p.x()), float(p.y())
        if self.surface is not None:
            z = self._cursor_z(x, y)
            self.cursorInfo.emit(f"X {x:,.2f}   Y {y:,.2f}   Z {z:,.2f}" + self._cursor_extra(x, y))
        if self.drawing and self.draft:
            self._show_draft((x, y))
            if self.draw_kind in ("measure_line", "measure_area"):  # live numbers while moving
                self.measureChanged.emit(self.draw_kind, np.array(self.draft + [(x, y)]), False)
        elif not self.drawing and self._drag is None and not self.act_zoom_box.isChecked():
            shape = (Qt.SizeAllCursor if self._nearest_vertex(x, y) is not None
                     else Qt.PointingHandCursor if self._nearest_midpoint(x, y) is not None else None)
            if shape != self._hover:
                self._hover = shape
                if shape is None:
                    self.view.unsetCursor()
                else:
                    self.view.setCursor(shape)

    def undo_draft_point(self) -> bool:
        """While drawing, Ctrl+Z removes the last clicked point. Returns True if it did."""
        if self.drawing and self.draft:
            self.draft.pop()
            self._show_draft(self.draft[-1] if self.draft else None)
            return True
        return False

    def eventFilter(self, obj, ev):  # noqa: N802 - Qt override
        from PySide6.QtCore import QEvent

        if (obj is self.view and ev.type() == QEvent.KeyPress and not self.drawing and self.edit_excl >= 0
                and ev.key() in (Qt.Key_Escape, Qt.Key_Return, Qt.Key_Enter)):
            self.stop_exclusion_edit()
            return True
        if obj is self.view and ev.type() == QEvent.KeyPress and self.drawing:
            key = ev.key()
            if key in (Qt.Key_Return, Qt.Key_Enter):
                if self.draw_kind == "measure_point":
                    self.cancel_drawing()  # done placing points
                else:
                    self._finish()
                return True
            if key == Qt.Key_Escape:
                if self.measuring and self.draft and self.draw_kind != "measure_point":
                    self.draft = []  # first Esc drops the measurement in progress, the second leaves the tool
                    self._show_draft(None)
                    self.refresh()
                else:
                    self.cancel_drawing()
                return True
            if key == Qt.Key_Backspace and self.draft:
                self.draft.pop()
                self._show_draft(self.draft[-1] if self.draft else None)
                if self.draw_kind == "measure_point":
                    self._set_measurement(("measure_point", np.array(self.draft)) if self.draft else None)
                    self.refresh()
                    self.measureChanged.emit("measure_point", np.array(self.draft).reshape(-1, 2), False)
                return True
        return super().eventFilter(obj, ev)


def _build_pyramid(rgba: np.ndarray, min_size: int = 256):
    """[(image, step)] with step 1, 2, 4, ... using 2x2 block means (smooth, no aliasing)."""
    levels = [(rgba, 1)]
    cur, step = rgba, 1
    while min(cur.shape[:2]) > min_size:
        r, c = (cur.shape[0] // 2) * 2, (cur.shape[1] // 2) * 2
        blk = cur[:r, :c].astype(np.uint16)
        cur = ((blk[0::2, 0::2] + blk[1::2, 0::2] + blk[0::2, 1::2] + blk[1::2, 1::2] + 2) // 4).astype(np.uint8)
        step *= 2
        levels.append((cur, step))
    return levels


class _ContourLOD:
    """Contour lines prepared for fast drawing.

    - Culling: only lines whose bounding box touches the view are drawn.
    - Simplification: copies simplified to fractions of a screen pixel (made the first time a zoom level needs
      them), so a zoomed-out view doesn't draw every vertex.
    - A vertex budget: when even that is too much (rough surfaces give tens of thousands of small loops), the
      smallest features are left out until you zoom in. Index contours come first.
    """
    MIN_PX = 2.0  # features smaller than this many pixels are never drawn
    TOL_PX = 0.75  # simplification tolerance, in pixels
    BUDGET = 100_000  # vertices drawn at most (keeps a redraw well under 0.1 s)

    def __init__(self, lines):
        import shapely

        counts = np.array([len(ln.xy) for ln in lines])
        coords = np.concatenate([ln.xy for ln in lines])
        self.geoms = shapely.linestrings(coords, indices=np.repeat(np.arange(len(lines)), counts))
        b = shapely.bounds(self.geoms)
        self.bounds = b
        self.size = np.maximum(b[:, 2] - b[:, 0], b[:, 3] - b[:, 1])
        self.index = np.array([ln.index for ln in lines], bool)
        self.levels = np.array([ln.level for ln in lines], float)
        seg = np.hypot(*np.diff(coords, axis=0).T)
        same = np.diff(np.repeat(np.arange(len(lines)), counts)) == 0
        self.base = float(np.median(seg[same])) if same.any() else 1.0
        # priority: index contours first, then bigger features first
        self.order = np.lexsort((-self.size, ~self.index))
        self._cache = {0: (self._split(coords, counts), counts)}
        self._last = None

    @staticmethod
    def _split(coords, counts):
        return np.split(coords, np.cumsum(counts)[:-1])

    def tolerance(self, k: int) -> float:
        return 0.0 if k == 0 else self.base * 0.25 * 2 ** (k / 2)

    def _arrays(self, k: int):
        if k not in self._cache:
            import shapely

            simp = shapely.simplify(self.geoms, self.tolerance(k), preserve_topology=False)
            xy, idx = shapely.get_coordinates(simp, return_index=True)
            counts = np.bincount(idx, minlength=len(self.geoms))
            self._cache[k] = (self._split(xy, counts), counts)
        return self._cache[k]

    def _select(self, view, px):
        x0, y0, x1, y1 = view
        pad = 0.05 * max(x1 - x0, y1 - y0)
        k = 0
        while k < 30 and self.tolerance(k + 1) <= self.TOL_PX * px:
            k += 1
        arrs, counts = self._arrays(k)
        b = self.bounds[self.order]
        m = (b[:, 2] >= x0 - pad) & (b[:, 0] <= x1 + pad) & (b[:, 3] >= y0 - pad) & (b[:, 1] <= y1 + pad)
        m &= self.size[self.order] >= self.MIN_PX * px
        sel = self.order[m]
        cum = np.cumsum(counts[sel])
        sel = sel[cum <= self.BUDGET] if len(cum) and cum[-1] > self.BUDGET else sel
        return np.sort(sel), arrs

    def view(self, view, px):
        """(minor, index) segment lists for this view and pixel size; None when unchanged since the last call."""
        sel, arrs = self._select(view, px)
        key = (id(arrs), sel.tobytes())
        if key == self._last:
            return None
        self._last = key
        idx = self.index[sel]
        return [arrs[i] for i in sel[~idx]], [arrs[i] for i in sel[idx]]

    def visible_index(self, view, px, limit: int = 300):
        """(level, xy) of the visible index contours, biggest first (the ones worth labelling)."""
        sel, arrs = self._select(view, px)
        sel = sel[self.index[sel]]
        sel = sel[np.argsort(-self.size[sel], kind="stable")][:limit]
        return [(self.levels[i], arrs[i]) for i in sel]

    def view_xy(self, view, px):
        """Like view(), as (x, y) arrays with NaN breaks for the minor and the index contours."""
        segs = self.view(view, px)
        return None if segs is None else (_nan_join(segs[0]), _nan_join(segs[1]))
