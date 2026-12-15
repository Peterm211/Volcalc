"""2D map: hillshaded surface, perimeter drawing / vertex editing, cut-fill overlay, measurements, contours and
exclusion areas."""
from __future__ import annotations

import logging
import warnings

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.colors import LightSource, to_rgb
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QLabel, QMenu, QVBoxLayout, QWidget

from ..symbology import (MAP_MODES, PALETTES, USES_PALETTE, USES_SHADE, available_map_modes, map_rgb,
                         map_style_with_defaults, palette_strip)

from ..units import VOLUME_UNITS

PICK_PX = 9
PAN_SETTLE_MS = 140  # while dragging, re-render properly after the mouse pauses this long
MAX_DISPLAY_CELLS = 8_000_000
warnings.filterwarnings("ignore", message="Ignoring fixed")
logging.getLogger("matplotlib.axes._base").setLevel(logging.ERROR)


def _lw(slider):
    return 0.5 + slider / 100 * 5.5


def _ms(slider):
    return 2 + slider / 100 * 12


class MapView(QWidget):
    polygonFinished = Signal(object)  # (N, 2) ndarray
    vertexMoved = Signal(int)  # item index whose polygon changed (recompute it)
    editStarted = Signal(int, str)  # emitted just before a perimeter edit (for undo): index, label
    cursorInfo = Signal(str)
    drawingChanged = Signal(bool)
    symbologyChanged = Signal(dict)
    exclusionFinished = Signal(object)  # (N, 2) ndarray: a new exclusion area
    exclusionAction = Signal(int, str)  # exclusion index, "delete" | "toggle" | "rename"
    measureChanged = Signal(str, object, bool)  # kind, (N, 2) points, finished?
    measureEnded = Signal()  # the measure tool was left (Esc)
    measurementChanged = Signal()  # a measurement was added to or removed from the map (layers panel)

    # what a click sequence draws: a volume perimeter, an exclusion area, or a measurement
    DRAW_KINDS = {"volume": ("#ffd400", True, 3), "exclusion": ("#c77dff", True, 3),
                  "measure_line": ("#4fd1ff", False, 2), "measure_area": ("#4fd1ff", True, 3),
                  "measure_point": ("#4fd1ff", False, 1)}  # colour, closed?, minimum points

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fig = Figure(facecolor="#20242a")
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.canvas.setFocusPolicy(Qt.StrongFocus)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.toolbar)
        self._make_symbology_controls()
        lay.addWidget(self.canvas)
        self.ax = self.fig.add_axes([0, 0, 1, 1])
        self._style_axes()
        self.surface = None
        self.items = []
        self.selected = -1
        self.highlighted = set()
        self.checkpoints = []  # [{x, y, name, dz, colour, control}] drawn on top (accuracy assessment)
        self.show_checkpoints = True
        self.label_unit = "yd3"  # volume unit in map labels (None = native unit)
        self.drawing = False
        self.draw_kind = "volume"
        self.draft: list = []
        self.measuring = False  # the measure tool stays active between measurements
        self.measurement = None  # (kind, (N, 2) points) of the last finished measurement, shown until cleared
        self.exclusions = []  # ExclusionArea list (shown hatched)
        self.show_exclusions = True
        self.show_surface = True  # layers panel ticks
        self.show_volumes = True
        self.show_measurement = True
        self.contours = None  # (lines, interval, ContourSettings) shown when show_contours
        self.show_contours = False
        self._contour_artists = []
        self._contour_label_artists = []
        self._contour_lod = None
        self._label_timer = QTimer(self)
        self._label_timer.setSingleShot(True)
        self._label_timer.timeout.connect(self._place_contour_labels)
        self._drag = None  # (item_index, vertex_index, moved?)
        self._hover = None  # last cursor shape set while hovering handles
        self._pan = None
        self._bg = None
        self._overlay_artists = []
        self._item_artists = {}  # item index -> (line, markers)
        self._pyramid = []  # [(rgba uint8, step)] full-res hillshade and 2x, 4x, ... reductions
        self._img = None
        self._img_tr = None
        self._last_cursor = None
        self._pan_timer = QTimer(self)
        self._pan_timer.setSingleShot(True)
        self._pan_timer.timeout.connect(lambda: self._pan_commit(final=False))
        self._make_helpers()
        self.z_unit = ""  # shown in the elevation legend
        self.map_style = map_style_with_defaults(None)
        self._legend = None
        self._sync_symbology_controls()
        self.canvas.mpl_connect("button_press_event", self._on_press)
        self.canvas.mpl_connect("button_release_event", self._on_release)
        self.canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.canvas.mpl_connect("key_press_event", self._on_key)
        self.canvas.mpl_connect("scroll_event", self._on_scroll)
        self.canvas.mpl_connect("draw_event", self._on_draw)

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
                          "to rebuild)"}.get(k, "")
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
            self.canvas.draw_idle()
        self._sync_symbology_controls()

    def effective_mode(self) -> str:
        m = self.map_style["mode"]
        return m if m in available_map_modes(self.surface) else "hillshade"

    def _render_surface(self):
        """Build the image pyramid for the current symbology and show it (the view extent is not changed)."""
        rgb, valid, tr, self._legend = map_rgb(self.surface, self.map_style, MAX_DISPLAY_CELLS)
        rgba = np.empty(rgb.shape[:2] + (4,), np.uint8)
        rgba[..., :3] = (np.clip(rgb, 0, 1) * 255).astype(np.uint8)
        rgba[..., 3] = np.where(valid, 255, 0)
        self._pyramid = _build_pyramid(rgba)
        self._img_tr = tr
        rows, cols = rgb.shape[:2]
        extent = (tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e, tr.f)
        if self._img is None:
            self._img = self.ax.imshow(self._pyramid[-1][0], extent=extent, origin="upper",
                                       interpolation="nearest", zorder=0)
        else:
            self._img.set_data(self._pyramid[-1][0])
            self._img.set_extent(extent)
        self._update_lod()
        return extent

    def _make_helpers(self):
        self.draft_line, = self.ax.plot([], [], "-o", color="#ffd400", lw=1.5, ms=5, zorder=20, animated=True)
        # fills the axes with the background colour while a pan is being blitted
        self._bg_rect = Rectangle((0, 0), 1, 1, transform=self.ax.transAxes, facecolor="#20242a",
                                  edgecolor="none", animated=True, zorder=-100)
        self.ax.add_patch(self._bg_rect)

    def _style_axes(self):
        self.ax.set_facecolor("#20242a")
        self.ax.set_aspect("equal", adjustable="datalim")
        self.ax.tick_params(colors="#888", labelsize=7, direction="in", pad=-14)
        for s in self.ax.spines.values():
            s.set_visible(False)
        self.ax.ticklabel_format(useOffset=False, style="plain")

    # ------------------------------------------------------------------ data
    def set_surface(self, surface, colour=None, keep_view: bool = False):
        """Show a surface. colour (True/False) switches between the grey and colour hillshade when the map is
        showing a hillshade; keep_view keeps the current extent (same surface, new symbology)."""
        lims = (self.ax.get_xlim(), self.ax.get_ylim()) if keep_view and self.surface is not None else None
        self.surface = surface
        if colour is not None and self.map_style["mode"] in ("hillshade", "hillshade_colour"):
            self.map_style["mode"] = "hillshade_colour" if colour else "hillshade"
        self.ax.cla()
        self._style_axes()
        self._make_helpers()
        self._img = None
        extent = self._render_surface()
        self._sync_symbology_controls()
        self.ax.set_autoscale_on(False)
        self.ax.callbacks.connect("xlim_changed", self._update_lod)
        self.ax.callbacks.connect("ylim_changed", self._update_lod)
        self.ax.callbacks.connect("xlim_changed", lambda _a: self._label_timer.start(150))
        self.ax.callbacks.connect("xlim_changed", self._update_contour_view)
        self.ax.callbacks.connect("ylim_changed", self._update_contour_view)
        self._contour_artists, self._contour_label_artists = [], []
        self._draw_contour_artists()
        if lims is not None:
            self.ax.set_xlim(*lims[0])
            self.ax.set_ylim(*lims[1])
        else:
            self.ax.set_xlim(extent[0], extent[1])
            self.ax.set_ylim(extent[2], extent[3])
        self._overlay_artists = []
        self._item_artists = {}
        self.refresh()

    def clear_surface(self, message: str = ""):
        """No surface (e.g. a site whose surface hasn't been loaded): empty map, optional message."""
        if self.drawing:
            self.cancel_drawing()
        self.surface = None
        self.ax.cla()
        self._style_axes()
        self._make_helpers()
        self._pyramid, self._img, self._img_tr = [], None, None
        self._legend = None
        self._sync_symbology_controls()
        self._overlay_artists, self._item_artists = [], {}
        self._contour_artists, self._contour_label_artists = [], []
        self.ax.set_autoscale_on(True)
        if message:
            self.ax.text(0.5, 0.5, message, transform=self.ax.transAxes, ha="center", va="center", color="#9aa3ad",
                         fontsize=10, wrap=True)
        self.refresh()

    def _update_lod(self, _ax=None):
        """Show only the visible part of the hillshade, at roughly screen resolution.

        Drawing cost then depends on the window size, not on the DEM size, which is what
        keeps panning and zooming smooth on large surfaces.
        """
        if self._img is None or not self._pyramid:
            return
        tr = self._img_tr
        full_rows, full_cols = self._pyramid[0][0].shape[:2]
        x0, x1 = sorted(self.ax.get_xlim())
        y0, y1 = sorted(self.ax.get_ylim())
        dx, dy = abs(tr.a), abs(tr.e)
        c0 = int(np.floor((x0 - tr.c) / dx)) - 2
        c1 = int(np.ceil((x1 - tr.c) / dx)) + 2
        r0 = int(np.floor((tr.f - y1) / dy)) - 2
        r1 = int(np.ceil((tr.f - y0) / dy)) + 2
        c0, c1 = max(c0, 0), min(c1, full_cols)
        r0, r1 = max(r0, 0), min(r1, full_rows)
        if c1 <= c0 or r1 <= r0 or not self.show_surface:
            self._img.set_visible(False)
            return
        w = max(self.ax.bbox.width, 1.0)
        h = max(self.ax.bbox.height, 1.0)
        want = max(1.0, min((c1 - c0) / w, (r1 - r0) / h))  # data cells per screen pixel
        level, step = self._pyramid[0][0], 1
        for arr, st in self._pyramid:
            if st <= want:
                level, step = arr, st
        lc0, lc1 = c0 // step, -(-c1 // step)
        lr0, lr1 = r0 // step, -(-r1 // step)
        sub = level[lr0:lr1, lc0:lc1]
        nr, nc = sub.shape[:2]
        self._img.set_data(sub)
        self._img.set_extent((tr.c + lc0 * step * dx, tr.c + (lc0 + nc) * step * dx,
                              tr.f - (lr0 + nr) * step * dy, tr.f - lr0 * step * dy))
        self._img.set_visible(True)

    def set_items(self, items, selected: int, highlighted=()):
        """selected: the volume being edited (vertex handles); highlighted: other selected volumes."""
        self.items = items
        self.selected = selected
        self.highlighted = set(highlighted)
        self.refresh()

    def refresh(self):
        for a in self._overlay_artists:
            try:
                a.remove()
            except Exception:  # noqa: BLE001
                pass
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
            sel = i == self.selected
            hl = sel or i in self.highlighted
            ln, = self.ax.plot(xy[:, 0], xy[:, 1], "-", color=d.line_color, lw=_lw(d.line_width) + (1.2 if hl else 0),
                               zorder=10)
            mk, = self.ax.plot(xy[:-1, 0], xy[:-1, 1], "o", color=d.vertex_color, ms=_ms(d.vertex_radius),
                               mec="white" if hl else d.vertex_color, mew=1.2 if hl else 0, zorder=11)
            c = it.polygon.representative_point()
            if r is None:
                label = it.name
            elif self.label_unit in VOLUME_UNITS:
                label = f"{it.name}\n{r.net_conv[self.label_unit]:,.0f} {VOLUME_UNITS[self.label_unit][0]}"
            else:
                label = f"{it.name}\n{r.net:,.0f} {r.units['volume_label']}"
            tx = self.ax.text(c.x, c.y, label, color="white", fontsize=8, ha="center", va="center", zorder=12,
                              bbox=dict(boxstyle="round,pad=0.25", fc="#000000aa", ec="none"))
            self._overlay_artists += [ln, mk, tx]
            self._item_artists[i] = (ln, mk)
            if sel:  # hollow handles at edge midpoints: drag one to insert a vertex
                mids = (xy[:-1] + xy[1:]) / 2
                mh, = self.ax.plot(mids[:, 0], mids[:, 1], "o", ms=max(_ms(d.vertex_radius) - 2, 4), mfc="none",
                                   mec=d.vertex_color, mew=1.3, zorder=11, alpha=0.9)
                self._overlay_artists.append(mh)
                self._item_artists[i] = (ln, mk, mh)
        if self.show_exclusions and self.exclusions:
            self._overlay_artists += self._exclusion_artists()
        if self.measurement is not None and self.show_measurement and not (
                self.drawing and self.draw_kind.startswith("measure") and self.draft):
            self._overlay_artists += self._measure_artists(*self.measurement)
        if self.show_checkpoints:
            for cp in self.checkpoints:
                mk, = self.ax.plot(cp["x"], cp["y"], "s" if cp.get("control") else "^", ms=8,
                                   mfc=cp.get("colour", "#ffd400"), mec="black", mew=0.8, zorder=13)
                tx = self.ax.annotate(cp["name"], (cp["x"], cp["y"]), xytext=(5, 5), textcoords="offset points",
                                      fontsize=7, color="white", zorder=13,
                                      bbox=dict(boxstyle="round,pad=0.15", fc="#000000aa", ec="none"))
                self._overlay_artists += [mk, tx]
        self.canvas.draw_idle()

    # ------------------------------------------------------------------ exclusion areas
    def set_exclusions(self, areas):
        self.exclusions = list(areas)
        self.refresh()

    def _exclusion_artists(self):
        from ..report import _draw_exclusions

        arts = []
        for a in self.exclusions:
            p = a.polygon
            if a.enabled:
                arts += _draw_exclusions(self.ax, p, zorder=8)
            else:  # disabled: dashed outline only
                xy = np.asarray(p.exterior.coords)[:, :2]
                ln, = self.ax.plot(xy[:, 0], xy[:, 1], "--", color="#d9a6ff", lw=1.0, zorder=8, alpha=0.8)
                arts.append(ln)
            c = p.representative_point()
            arts.append(self.ax.text(c.x, c.y, a.name + ("" if a.enabled else " (off)"), color="#f0dcff", fontsize=7,
                                     ha="center", va="center", zorder=9,
                                     bbox=dict(boxstyle="round,pad=0.15", fc="#3c0a5acc", ec="none")))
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
        menu.addAction("Rename…", lambda: self.exclusionAction.emit(k, "rename"))
        menu.addAction("Delete", lambda: self.exclusionAction.emit(k, "delete"))
        menu.exec(QCursor.pos())

    # ------------------------------------------------------------------ contours
    # Drawing every vertex of every contour made each redraw slow on rough surfaces (tens of thousands of small
    # loops, a million vertices). Instead, only contours inside the view are drawn, simplified to about the size
    # of a screen pixel, and features smaller than a couple of pixels are left out until you zoom in.
    def set_contours(self, data, show: bool):
        """data: (lines, interval, ContourSettings) or None."""
        if data is None or self.contours is None or data[0] is not self.contours[0]:
            self._contour_lod = _ContourLOD(data[0]) if data and data[0] else None
        self.contours = data
        self.show_contours = bool(show)
        self._draw_contour_artists()
        self.canvas.draw_idle()

    def _clear_contour_artists(self):
        for a in self._contour_artists + self._contour_label_artists:
            try:
                a.remove()
            except Exception:  # noqa: BLE001
                pass
        self._contour_artists, self._contour_label_artists = [], []

    def _draw_contour_artists(self):
        from matplotlib.collections import LineCollection

        self._clear_contour_artists()
        if not self.show_contours or not self.contours or self.surface is None or self._contour_lod is None:
            return
        st = self.contours[2]
        self._contour_artists = [
            self.ax.add_collection(LineCollection([], colors=st.minor_colour, linewidths=0.6, alpha=0.9, zorder=4)),
            self.ax.add_collection(LineCollection([], colors=st.index_colour, linewidths=1.3, zorder=4))]
        self._contour_lod._last = None  # new collections: fill them
        self._update_contour_view()
        self._place_contour_labels(draw=False)

    def _px_size(self) -> float:
        """Map units per screen pixel."""
        x0, x1 = self.ax.get_xlim()
        return abs(x1 - x0) / max(self.ax.bbox.width, 1.0)

    def _update_contour_view(self, _ax=None):
        """Show the contours inside the view at the detail the zoom level needs (cheap: called on every zoom)."""
        lod = getattr(self, "_contour_lod", None)
        if not self._contour_artists or lod is None:
            return
        x0, x1 = sorted(self.ax.get_xlim())
        y0, y1 = sorted(self.ax.get_ylim())
        segs = lod.view((x0, y0, x1, y1), self._px_size())
        if segs is not None:  # only when the visible set changed
            self._contour_artists[0].set_segments(segs[0])
            self._contour_artists[1].set_segments(segs[1])

    def _place_contour_labels(self, draw: bool = True):
        """Index-contour labels for the current view: about four per line across the visible width."""
        import matplotlib.patheffects as pe

        from ..contours import ContourLine, label_points, level_text

        for a in self._contour_label_artists:
            try:
                a.remove()
            except Exception:  # noqa: BLE001
                pass
        self._contour_label_artists = []
        lod = getattr(self, "_contour_lod", None)
        if (not self.show_contours or not self.contours or not self.contours[2].labels or self.surface is None
                or lod is None):
            return
        _lines, iv, st = self.contours
        x0, x1 = sorted(self.ax.get_xlim())
        y0, y1 = sorted(self.ax.get_ylim())
        vis = []
        for level, xy in lod.visible_index((x0, y0, x1, y1), self._px_size()):
            m = (xy[:, 0] >= x0) & (xy[:, 0] <= x1) & (xy[:, 1] >= y0) & (xy[:, 1] <= y1)
            if m.sum() >= 2:  # label only the visible part of each line
                idx = np.flatnonzero(m)
                for part in np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1):
                    if len(part) >= 2:
                        vis.append(ContourLine(level, True, xy[part]))
        halo = [pe.withStroke(linewidth=2.4, foreground="#20242a")]
        for x, y, ang, level in label_points(vis, spacing=(x1 - x0) / 4, max_labels=60):
            self._contour_label_artists.append(self.ax.text(
                x, y, level_text(level, iv), fontsize=6.5, color=st.index_colour, rotation=ang, rotation_mode="anchor",
                ha="center", va="center", zorder=4.5, path_effects=halo, clip_on=True))
        if draw:
            self.canvas.draw_idle()

    # ------------------------------------------------------------------ measurements
    def _measure_artists(self, kind, pts):
        import matplotlib.patheffects as pe

        pts = np.asarray(pts)
        if len(pts) == 0:
            return []
        colour = self.DRAW_KINDS[kind][0]
        halo = [pe.withStroke(linewidth=3, foreground="#000000")]
        arts = []
        if kind == "measure_point":
            mk, = self.ax.plot(pts[:, 0], pts[:, 1], "+", color=colour, ms=12, mew=2, zorder=15, path_effects=halo)
            arts.append(mk)
            for k, (x, y) in enumerate(pts, 1):
                arts.append(self.ax.annotate(str(k), (x, y), xytext=(6, 6), textcoords="offset points", fontsize=8,
                                             color=colour, zorder=15, path_effects=halo))
            return arts
        xy = np.vstack([pts, pts[:1]]) if kind == "measure_area" and len(pts) >= 3 else pts
        if kind == "measure_area" and len(pts) >= 3:
            arts.append(self.ax.fill(pts[:, 0], pts[:, 1], color=colour, alpha=0.15, zorder=14)[0])
        ln, = self.ax.plot(xy[:, 0], xy[:, 1], "-", color=colour, lw=2, zorder=15, path_effects=halo)
        mk, = self.ax.plot(pts[:, 0], pts[:, 1], "o", color=colour, mec="black", ms=5, zorder=15)
        arts += [ln, mk]
        if kind == "measure_line":  # segment lengths
            for a, b in zip(pts[:-1], pts[1:]):
                d = float(np.hypot(*(b - a)))
                ang = np.degrees(np.arctan2(b[1] - a[1], b[0] - a[0]))
                ang = ang - 180 if ang > 90 else ang + 180 if ang < -90 else ang
                arts.append(self.ax.text((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, f"{d:,.2f}", fontsize=7.5,
                                         color="white", rotation=ang, rotation_mode="anchor", ha="center",
                                         va="bottom", zorder=16, path_effects=halo))
        return arts

    def _set_measurement(self, value):
        had = self.measurement is not None
        self.measurement = value
        if had or value is not None:
            self.measurementChanged.emit()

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
            self._blit_draft(None)
        self.refresh()

    def set_layer_visible(self, key: str, on: bool):
        """Layers panel: show or hide the surface image, all volumes, or the measurement."""
        setattr(self, {"surface": "show_surface", "volumes": "show_volumes",
                       "measurement": "show_measurement"}[key], bool(on))
        if key == "surface":
            self._update_lod()
        self.refresh()

    def set_checkpoints(self, cps: list):
        self.checkpoints = list(cps)
        self.refresh()

    def _cutfill_image(self, r, d):
        dz = r.dz
        rows, cols = dz.shape
        tr = r.transform
        rgba = np.zeros((rows, cols, 4))
        m = np.isfinite(dz)
        vmax = np.nanpercentile(np.abs(dz[m]), 98) if m.any() else 1.0
        vmax = max(vmax, 1e-6)
        tc, bc = np.array(to_rgb(d.terrain_color)), np.array(to_rgb(d.base_color))
        cut = m & (dz > 0)
        fill = m & (dz < 0)
        if d.show_terrain:
            rgba[cut, :3] = tc
            rgba[cut, 3] = 0.35 + 0.55 * np.clip(dz[cut] / vmax, 0, 1)
        if d.show_base:
            rgba[fill, :3] = bc
            rgba[fill, 3] = 0.35 + 0.55 * np.clip(-dz[fill] / vmax, 0, 1)
        extent = (tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e, tr.f)
        return self.ax.imshow(rgba, extent=extent, origin="upper", interpolation="nearest", zorder=5)

    # ------------------------------------------------------------------ drawing
    def start_drawing(self, kind: str = "volume"):
        if self.drawing and self.draft:
            self._blit_draft(None)
        self.draw_kind = kind if kind in self.DRAW_KINDS else "volume"
        if not self.draw_kind.startswith("measure"):
            self.measuring = False
        colour = self.DRAW_KINDS[self.draw_kind][0]
        self.draft_line.set_color(colour)
        self.draft_line.set_linestyle("none" if self.draw_kind == "measure_point" else "-")
        self.draft_line.set_marker("+" if self.draw_kind == "measure_point" else "o")
        if self.toolbar.mode:
            self.toolbar.mode = ""  # leave pan/zoom mode
            for a in ("pan", "zoom"):
                if getattr(self.toolbar, "_actions", {}).get(a) is not None:
                    self.toolbar._actions[a].setChecked(False)
        self._pan = None
        self.drawing = True
        self.draft = []
        self.canvas.setCursor(Qt.CrossCursor)
        self.canvas.setFocus()
        self.drawingChanged.emit(True)

    def cancel_drawing(self):
        was_measuring = self.measuring
        self.drawing = False
        self.measuring = False
        self.draft = []
        self.canvas.unsetCursor()
        self._blit_draft(None)
        self.drawingChanged.emit(False)
        if was_measuring:
            self.measureEnded.emit()

    def _finish(self):
        kind = self.draw_kind
        if len(self.draft) < self.DRAW_KINDS[kind][2]:
            return
        pts = np.array(self.draft)
        if len(pts) > 1:  # a double-click adds its point twice
            keep = np.r_[True, np.hypot(*np.diff(pts, axis=0).T) > 1e-9]
            pts = pts[keep]
            if len(pts) < self.DRAW_KINDS[kind][2]:
                return
        if kind.startswith("measure"):  # keep it on the map, stay in the tool for the next measurement
            self._set_measurement((kind, pts))
            self.draft = []
            self._blit_draft(None)
            self.refresh()
            self.measureChanged.emit(kind, pts, True)
            return
        self.drawing = False
        self.draft = []
        self.canvas.unsetCursor()
        self._blit_draft(None)
        self.drawingChanged.emit(False)
        if kind == "exclusion":
            self.exclusionFinished.emit(pts)
        else:
            self.polygonFinished.emit(pts)

    def _on_draw(self, _evt):
        self._bg = self.canvas.copy_from_bbox(self.ax.bbox)
        if self.drawing and self.draft:
            self.ax.draw_artist(self.draft_line)

    def _blit_draft(self, cursor):
        if self._bg is None:
            return
        closed = self.DRAW_KINDS.get(self.draw_kind, ("", True))[1]
        live = cursor is not None and self.draft and self.draw_kind != "measure_point"
        pts = list(self.draft) + ([cursor] if live else [])
        if closed and len(self.draft) >= 2 and cursor is not None:
            pts.append(self.draft[0])
        if pts:
            a = np.array(pts)
            self.draft_line.set_data(a[:, 0], a[:, 1])
        else:
            self.draft_line.set_data([], [])
        self.canvas.restore_region(self._bg)
        self.ax.draw_artist(self.draft_line)
        self.canvas.blit(self.ax.bbox)

    def _sel_xy(self):
        if self.selected < 0 or self.selected >= len(self.items) or not self.items[self.selected].visible:
            return None
        return np.asarray(self.items[self.selected].polygon.exterior.coords)[:-1, :2]

    def _nearest_vertex(self, evt):
        xy = self._sel_xy()
        if xy is None:
            return None
        disp = self.ax.transData.transform(xy)
        d = np.hypot(disp[:, 0] - evt.x, disp[:, 1] - evt.y)
        k = int(np.argmin(d))
        return k if d[k] <= PICK_PX else None

    def _nearest_midpoint(self, evt):
        """Edge index whose midpoint handle is under the cursor."""
        xy = self._sel_xy()
        if xy is None:
            return None
        mids = (xy + np.roll(xy, -1, axis=0)) / 2
        disp = self.ax.transData.transform(mids)
        d = np.hypot(disp[:, 0] - evt.x, disp[:, 1] - evt.y)
        k = int(np.argmin(d))
        return k if d[k] <= PICK_PX else None

    def _nearest_edge(self, evt):
        """(edge index, point on edge in map coords) if the cursor is on an edge of the selected volume."""
        xy = self._sel_xy()
        if xy is None:
            return None
        a = self.ax.transData.transform(xy)
        b = np.roll(a, -1, axis=0)
        ab = b - a
        t = np.clip(((evt.x - a[:, 0]) * ab[:, 0] + (evt.y - a[:, 1]) * ab[:, 1]) / np.maximum((ab**2).sum(1), 1e-9), 0, 1)
        q = a + t[:, None] * ab
        d = np.hypot(q[:, 0] - evt.x, q[:, 1] - evt.y)
        k = int(np.argmin(d))
        if d[k] > PICK_PX:
            return None
        pt = self.ax.transData.inverted().transform(q[k])
        return k, (float(pt[0]), float(pt[1]))

    def _set_polygon(self, idx, xy):
        from shapely.geometry import Polygon

        it = self.items[idx]
        it.polygon = Polygon(xy)
        it.result = None

    def insert_vertex(self, edge, point):
        idx = self.selected
        xy = self._sel_xy()
        if xy is None:
            return None
        self.editStarted.emit(idx, "Insert vertex")
        xy = np.insert(xy, edge + 1, point, axis=0)
        self._set_polygon(idx, xy)
        return edge + 1

    def delete_vertex(self, k):
        idx = self.selected
        xy = self._sel_xy()
        if xy is None or len(xy) <= 3:
            return False
        self.editStarted.emit(idx, "Delete vertex")
        self._set_polygon(idx, np.delete(xy, k, axis=0))
        self.refresh()
        self.vertexMoved.emit(idx)
        return True

    def _vertex_menu(self, evt, k):
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        a = menu.addAction("Delete vertex", lambda: self.delete_vertex(k))
        a.setEnabled(len(self._sel_xy()) > 3)
        if len(self._sel_xy()) <= 3:
            a.setText("Delete vertex (a volume needs at least 3)")
        menu.exec(QCursor.pos())

    def _on_press(self, evt):
        if evt.inaxes != self.ax or self.toolbar.mode:
            return
        if self.drawing:
            if evt.button == 1:
                if evt.dblclick:
                    if self.draw_kind == "measure_point":
                        return
                    self._finish()
                    return
                if self.draw_kind.startswith("measure") and not self.draft and self.measurement is not None:
                    self._set_measurement(None)  # a new measurement replaces the last one
                    self.refresh()
                self.draft.append((evt.xdata, evt.ydata))
                self._blit_draft((evt.xdata, evt.ydata))
                if self.draw_kind == "measure_point":
                    self._set_measurement(("measure_point", np.array(self.draft)))
                    self.measureChanged.emit("measure_point", np.array(self.draft), False)
            elif evt.button == 3:
                self._finish()
            elif evt.button == 2:
                self._pan_start(evt)
            return
        k = self._nearest_vertex(evt)
        if evt.button == 3 and k is not None:
            self._vertex_menu(evt, k)
            return
        if evt.button == 3 and self.show_exclusions and self.exclusions:
            e = self._exclusion_at(evt.xdata, evt.ydata)
            if e is not None:
                self._exclusion_menu(e)
                return
        if evt.button == 1:
            mods = QApplication.keyboardModifiers()
            if k is not None and mods & (Qt.ControlModifier | Qt.AltModifier):
                self.delete_vertex(k)
                return
            if k is not None:
                self._drag = [self.selected, k, False]
                return
            m = self._nearest_midpoint(evt)
            if m is not None:  # drag a midpoint handle -> new vertex
                xy = self._sel_xy()
                mid = tuple((xy[m] + xy[(m + 1) % len(xy)]) / 2)
                nk = self.insert_vertex(m, mid)
                self._drag = [self.selected, nk, True]
                self.refresh()
                return
            if evt.dblclick:
                e = self._nearest_edge(evt)
                if e is not None:
                    self.insert_vertex(*e)
                    self.refresh()
                    self.vertexMoved.emit(self.selected)
                    return
        if evt.button in (1, 2):  # drag on empty map (or middle-drag) pans
            self._pan_start(evt)

    def _on_release(self, evt):
        if self._pan is not None:
            self._pan_commit(final=True)
            return
        if self._drag is not None:
            idx, _k, moved = self._drag
            self._drag = None
            if moved:  # a plain click on a vertex changes nothing
                self.refresh()
                self.vertexMoved.emit(idx)

    # ------------------------------------------------------------------ panning
    # While dragging, the last rendered frame is shifted with blitting (no re-render at all), so
    # the map follows the mouse at full frame rate. When the mouse pauses or is released, the
    # view is re-rendered at the new position.
    def _pan_start(self, evt):
        self._pan_timer.stop()
        self._pan = {"x": evt.x, "y": evt.y, "last": (evt.x, evt.y), "xlim": self.ax.get_xlim(),
                     "ylim": self.ax.get_ylim(), "inv": self.ax.transData.inverted().frozen(),
                     "bg": self.canvas.copy_from_bbox(self.ax.bbox)}
        self.canvas.setCursor(Qt.ClosedHandCursor)

    def _pan_motion(self, evt):
        p = self._pan
        if evt.x is None:
            return
        p["last"] = (evt.x, evt.y)
        dx, dy = evt.x - p["x"], evt.y - p["y"]
        x1, y1, _x2, _y2 = p["bg"].get_extents()
        self.ax.draw_artist(self._bg_rect)
        self.canvas.restore_region(p["bg"], xy=(x1 + dx, y1 - dy))  # buffer y runs downwards
        self.canvas.blit(self.ax.bbox)
        self._pan_timer.start(PAN_SETTLE_MS)

    def _pan_commit(self, final: bool):
        p = self._pan
        if p is None:
            return
        self._pan_timer.stop()
        lx, ly = p["last"]
        (ax0, ay0), (ax1, ay1) = p["inv"].transform([(p["x"], p["y"]), (lx, ly)])
        shift_x, shift_y = ax1 - ax0, ay1 - ay0
        self.ax.set_xlim(p["xlim"][0] - shift_x, p["xlim"][1] - shift_x)
        self.ax.set_ylim(p["ylim"][0] - shift_y, p["ylim"][1] - shift_y)
        self.canvas.draw()
        if final:
            self._pan = None
            if self.drawing:
                self.canvas.setCursor(Qt.CrossCursor)
            else:
                self.canvas.unsetCursor()
        else:  # mouse paused mid-drag: re-anchor on the freshly rendered frame
            self._pan.update(x=lx, y=ly, xlim=self.ax.get_xlim(), ylim=self.ax.get_ylim(),
                             inv=self.ax.transData.inverted().frozen(),
                             bg=self.canvas.copy_from_bbox(self.ax.bbox))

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

    def _on_motion(self, evt):
        if self._pan is not None:
            self._pan_motion(evt)
            return
        if evt.inaxes != self.ax or evt.xdata is None:
            return
        if self.surface is not None:
            z = self._cursor_z(evt.xdata, evt.ydata)
            self.cursorInfo.emit(f"X {evt.xdata:,.2f}   Y {evt.ydata:,.2f}   Z {z:,.2f}" + self._cursor_extra(
                evt.xdata, evt.ydata))
        if self.drawing and self.draft:
            self._blit_draft((evt.xdata, evt.ydata))
            if self.draw_kind in ("measure_line", "measure_area"):  # live numbers while moving
                self.measureChanged.emit(self.draw_kind, np.array(self.draft + [(evt.xdata, evt.ydata)]), False)
        elif self._drag is not None:
            idx, k, moved = self._drag
            if not moved:
                self.editStarted.emit(idx, "Move vertex")
                self._drag[2] = True
            it = self.items[idx]
            xy = np.asarray(it.polygon.exterior.coords)[:-1, :2].copy()
            xy[k] = (evt.xdata, evt.ydata)
            self._set_polygon(idx, xy)
            arts = self._item_artists.get(idx)
            if arts:  # move just this outline; the full refresh happens after recompute
                closed = np.vstack([xy, xy[:1]])
                arts[0].set_data(closed[:, 0], closed[:, 1])
                arts[1].set_data(xy[:, 0], xy[:, 1])
                if len(arts) > 2:
                    mids = (closed[:-1] + closed[1:]) / 2
                    arts[2].set_data(mids[:, 0], mids[:, 1])
                self.canvas.draw_idle()
            else:
                self.refresh()
        elif not self.drawing and not self.toolbar.mode:
            shape = (Qt.SizeAllCursor if self._nearest_vertex(evt) is not None
                     else Qt.PointingHandCursor if self._nearest_midpoint(evt) is not None else None)
            if shape != self._hover:
                self._hover = shape
                if shape is None:
                    self.canvas.unsetCursor()
                else:
                    self.canvas.setCursor(shape)

    def undo_draft_point(self) -> bool:
        """While drawing, Ctrl+Z removes the last clicked point. Returns True if it did."""
        if self.drawing and self.draft:
            self.draft.pop()
            self._blit_draft(self.draft[-1] if self.draft else None)
            return True
        return False

    def _on_key(self, evt):
        if not self.drawing:
            return
        if evt.key in ("enter", "return"):
            if self.draw_kind == "measure_point":
                self.cancel_drawing()  # done placing points
            else:
                self._finish()
        elif evt.key == "escape":
            if self.measuring and self.draft and self.draw_kind != "measure_point":
                self.draft = []  # first Esc drops the measurement in progress, the second leaves the tool
                self._blit_draft(None)
                self.refresh()
            else:
                self.cancel_drawing()
        elif evt.key == "backspace" and self.draft:
            self.draft.pop()
            self._blit_draft(self.draft[-1] if self.draft else None)
            if self.draw_kind == "measure_point":
                self._set_measurement(("measure_point", np.array(self.draft)) if self.draft else None)
                self.refresh()
                self.measureChanged.emit("measure_point", np.array(self.draft).reshape(-1, 2), False)

    def _on_scroll(self, evt):
        if evt.inaxes != self.ax:
            return
        f = 1 / 1.25 if evt.button == "up" else 1.25
        xl, yl = self.ax.get_xlim(), self.ax.get_ylim()
        x, y = evt.xdata, evt.ydata
        self.ax.set_xlim(x + (xl[0] - x) * f, x + (xl[1] - x) * f)
        self.ax.set_ylim(y + (yl[0] - y) * f, y + (yl[1] - y) * f)
        self.canvas.draw_idle()

    def zoom_to(self, bounds, pad=0.15):
        xmin, ymin, xmax, ymax = bounds
        dx, dy = (xmax - xmin) * pad, (ymax - ymin) * pad
        self.ax.set_xlim(xmin - dx, xmax + dx)
        self.ax.set_ylim(ymin - dy, ymax + dy)
        self.canvas.draw_idle()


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
