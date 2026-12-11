"""2D map: hillshaded surface, perimeter drawing / vertex editing, cut-fill overlay."""
from __future__ import annotations

import logging
import warnings

import numpy as np
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.colors import LightSource, to_rgb
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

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

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fig = Figure(facecolor="#20242a")
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.canvas.setFocusPolicy(Qt.StrongFocus)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.toolbar)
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
        self.draft: list = []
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
        self.canvas.mpl_connect("button_press_event", self._on_press)
        self.canvas.mpl_connect("button_release_event", self._on_release)
        self.canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.canvas.mpl_connect("key_press_event", self._on_key)
        self.canvas.mpl_connect("scroll_event", self._on_scroll)
        self.canvas.mpl_connect("draw_event", self._on_draw)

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
    def set_surface(self, surface, colour: bool = False):
        self.surface = surface
        self.ax.cla()
        self._style_axes()
        self._make_helpers()
        z, tr = surface.display_grid(MAX_DISPLAY_CELLS)
        valid = np.isfinite(z)
        zf = np.where(valid, z, np.nanmin(z) if valid.any() else 0)
        ls = LightSource(azdeg=315, altdeg=45)
        if colour:
            import matplotlib

            rgb = ls.shade(zf, cmap=matplotlib.colormaps["gist_earth"], blend_mode="soft",
                           vert_exag=1.0, dx=abs(tr.a), dy=abs(tr.e))[..., :3]
        else:
            hs = ls.hillshade(zf, vert_exag=1.0, dx=abs(tr.a), dy=abs(tr.e))
            rgb = np.repeat((0.15 + 0.75 * hs)[..., None], 3, axis=2)
        rgba = (np.dstack([rgb, valid.astype(float)]) * 255).astype(np.uint8)
        self._pyramid = _build_pyramid(rgba)
        self._img_tr = tr
        rows, cols = z.shape
        extent = (tr.c, tr.c + cols * tr.a, tr.f + rows * tr.e, tr.f)
        self._img = self.ax.imshow(self._pyramid[-1][0], extent=extent, origin="upper",
                                   interpolation="nearest", zorder=0)
        self.ax.set_autoscale_on(False)
        self.ax.callbacks.connect("xlim_changed", self._update_lod)
        self.ax.callbacks.connect("ylim_changed", self._update_lod)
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
        self._overlay_artists, self._item_artists = [], {}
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
        if c1 <= c0 or r1 <= r0:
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
            if not it.visible:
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
        if self.show_checkpoints:
            for cp in self.checkpoints:
                mk, = self.ax.plot(cp["x"], cp["y"], "s" if cp.get("control") else "^", ms=8,
                                   mfc=cp.get("colour", "#ffd400"), mec="black", mew=0.8, zorder=13)
                tx = self.ax.annotate(cp["name"], (cp["x"], cp["y"]), xytext=(5, 5), textcoords="offset points",
                                      fontsize=7, color="white", zorder=13,
                                      bbox=dict(boxstyle="round,pad=0.15", fc="#000000aa", ec="none"))
                self._overlay_artists += [mk, tx]
        self.canvas.draw_idle()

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
    def start_drawing(self):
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
        self.drawing = False
        self.draft = []
        self.canvas.unsetCursor()
        self._blit_draft(None)
        self.drawingChanged.emit(False)

    def _finish(self):
        if len(self.draft) >= 3:
            pts = np.array(self.draft)
            self.drawing = False
            self.draft = []
            self.canvas.unsetCursor()
            self._blit_draft(None)
            self.drawingChanged.emit(False)
            self.polygonFinished.emit(pts)

    def _on_draw(self, _evt):
        self._bg = self.canvas.copy_from_bbox(self.ax.bbox)
        if self.drawing and self.draft:
            self.ax.draw_artist(self.draft_line)

    def _blit_draft(self, cursor):
        if self._bg is None:
            return
        pts = list(self.draft) + ([cursor] if cursor is not None and self.draft else [])
        if len(self.draft) >= 2 and cursor is not None:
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
                    self._finish()
                    return
                self.draft.append((evt.xdata, evt.ydata))
                self._blit_draft((evt.xdata, evt.ydata))
            elif evt.button == 3:
                self._finish()
            elif evt.button == 2:
                self._pan_start(evt)
            return
        k = self._nearest_vertex(evt)
        if evt.button == 3 and k is not None:
            self._vertex_menu(evt, k)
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

    def _on_motion(self, evt):
        if self._pan is not None:
            self._pan_motion(evt)
            return
        if evt.inaxes != self.ax or evt.xdata is None:
            return
        if self.surface is not None:
            z = self._cursor_z(evt.xdata, evt.ydata)
            self.cursorInfo.emit(f"X {evt.xdata:,.2f}   Y {evt.ydata:,.2f}   Z {z:,.2f}")
        if self.drawing and self.draft:
            self._blit_draft((evt.xdata, evt.ydata))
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
            self._finish()
        elif evt.key == "escape":
            self.cancel_drawing()
        elif evt.key == "backspace" and self.draft:
            self.draft.pop()
            self._blit_draft(self.draft[-1] if self.draft else None)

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
