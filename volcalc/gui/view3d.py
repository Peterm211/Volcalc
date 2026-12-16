"""3D view tab (Qt): an interactive VTK view of the scene built by volcalc.render3d."""
from __future__ import annotations

import math
import os
import platform
import traceback

import numpy as np

# pyvistaqt goes through qtpy, which picks the *first* Qt binding it finds. If PyQt5/PyQt6 is
# also installed it can pick that one, and the 3D widget then can't live in our PySide6 window.
os.environ.setdefault("QT_API", "pyside6")

from ..render3d import (IMPORT_ERROR, PALETTES, POINT_COLOURS, SURFACE_LAYERS, _base_mesh,  # noqa: E402,F401
                        _grid_mesh, _pull_forward, _sample_grid, _with_normals, add_checkpoints, available_point_colours,
                        build_scene, checkpoint_size,
                        pv, resolve_point_colour, resolve_surface_layer, scene_origin, style_with_defaults)

LAST_ERROR = ""

DRAFT_POINT_PX = 9  # size on screen of the points clicked while drawing a volume in 3D


def make_widget(parent=None):
    """QtInteractor for embedding, or None when 3D isn't available (reason in LAST_ERROR)."""
    global LAST_ERROR
    if pv is None:
        LAST_ERROR = IMPORT_ERROR
        return None
    try:
        from pyvistaqt import QtInteractor
    except Exception as e:  # noqa: BLE001
        LAST_ERROR = f"import pyvistaqt failed: {e!r}"
        return None
    try:
        # auto_update=False: no 5-per-second redraw of the whole scene when nothing changes (it competed with
        # the interactive frames while dragging); the panel renders after every change itself.
        w = QtInteractor(parent, auto_update=False)
        _steady_event_positions(w)
        w.enable_trackball_style()
        w.add_axes()
        return w
    except Exception as e:  # noqa: BLE001 - usually no usable OpenGL context
        LAST_ERROR = f"creating the OpenGL view failed: {e!r}\n\n{traceback.format_exc(limit=3)}"
        return None


def _steady_event_positions(w):
    """Give VTK mouse positions that move as evenly as the mouse does.

    VTK's Qt widget converts each position with round(), which rounds .5 to the nearest even number, and
    scales a 1-pixel offset by the display scale. With Windows display scaling (125 %, 150 %) positions
    regularly land on .5, so a steady drag reached VTK as steps of 0 and 2 pixels and the view jiggled while
    panning or rotating. Here positions are rounded half-up and flipped against the render window's real
    height in device pixels."""
    iren = w._Iren if hasattr(w, "_Iren") else w.iren.interactor

    def set_event_information(x, y, ctrl, shift, key, repeat=0, keysum=None):
        scale = w.devicePixelRatioF() or 1.0
        h = iren.GetRenderWindow().GetSize()[1] or int(round(w.height() * scale))
        px = math.floor(x * scale + 0.5)
        py = h - 1 - math.floor(y * scale + 0.5)
        iren.SetEventInformation(px, py, ctrl, shift, key, repeat, keysum)

    w._setEventInformation = set_event_information


def diagnostics() -> str:
    import sys

    lines = [f"Python {sys.version.split()[0]} ({platform.machine()})", f"QT_API={os.environ.get('QT_API')}"]
    for mod in ("PySide6", "PyQt5", "PyQt6", "qtpy", "vtk", "pyvista", "pyvistaqt"):
        try:
            m = __import__(mod)
            lines.append(f"{mod} {getattr(m, '__version__', 'ok')}")
        except Exception as e:  # noqa: BLE001
            lines.append(f"{mod}: not available ({type(e).__name__})")
    return "\n".join(lines)


# ====================================================================== interactive panel
import math  # noqa: E402
import time  # noqa: E402

from PySide6.QtCore import Qt, Signal  # noqa: E402
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QHBoxLayout, QLabel,  # noqa: E402
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)

DEFAULT_TILT = 35  # degrees above the horizon
CLICK_TOL_PX = 4  # a left press/release closer than this is a click (vertex), farther is a rotate


class View3DPanel(QWidget):
    """3D tab: toolbar + VTK view. Upright camera with lockable tilt; click-to-draw perimeters."""

    polygonFinished = Signal(object)  # (N, 2) ndarray of map XY
    drawingChanged = Signal(bool)
    statusMessage = Signal(str)
    styleChanged = Signal(dict)  # point size / colours / surface layer changed (the scene was redrawn)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        bar = QWidget()
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(6, 4, 6, 4)
        self.btn_draw = QPushButton("Draw Volume")
        self.btn_draw.setToolTip("Click points on the surface. Double-click, right-click or Enter to finish.\n"
                                 "Backspace removes the last point, Esc cancels. Drag still rotates.")
        self.btn_draw.clicked.connect(self.start_drawing)
        self.chk_lock = QCheckBox("Lock tilt")
        self.chk_lock.setChecked(True)
        self.chk_lock.setToolTip("Keep the viewing angle fixed: dragging only spins around the scene.\n"
                                 "Unlocked, you can also tilt up and down. The horizon always stays level.")
        self.spin_tilt = QSpinBox()
        self.spin_tilt.setRange(5, 89)
        self.spin_tilt.setSuffix("°")
        self.spin_tilt.setValue(DEFAULT_TILT)
        self.spin_tilt.setToolTip("Tilt angle above the horizon (89° = looking straight down)")
        self.btn_top = QPushButton("Top")
        self.btn_reset = QPushButton("Reset View")
        self.hint = QLabel("")
        self.hint.setStyleSheet("color:#c77700")
        for wdg in (self.btn_draw, self.chk_lock, QLabel("Tilt"), self.spin_tilt, self.btn_top, self.btn_reset):
            bl.addWidget(wdg)
        bl.addSpacing(12)
        bl.addWidget(self.hint, 1)
        lay.addWidget(bar)

        # display: points (size, colour) and the surface layer
        bar2 = QWidget()
        b2 = QHBoxLayout(bar2)
        b2.setContentsMargins(6, 0, 6, 4)
        self.chk_points = QCheckBox("Points")
        self.chk_points.setChecked(True)
        self.chk_points.setToolTip("Show the point cloud (a sample of up to 1.5 million points)")
        self.spin_size = QSpinBox()
        self.spin_size.setRange(1, 12)
        self.spin_size.setValue(2)
        self.spin_size.setSuffix(" px")
        self.spin_size.setToolTip("Point size on screen")
        self.chk_round = QCheckBox("Round")
        self.chk_round.setToolTip("Draw points as small spheres (nicer, a little slower)")
        self.cmb_colour = QComboBox()
        for k, label in POINT_COLOURS:
            self.cmb_colour.addItem(label, k)
        self.cmb_colour.setToolTip("Colour points by their RGB, LiDAR intensity, elevation, ASPRS class, or one colour")
        self.btn_single = QPushButton()
        self.btn_single.setFixedWidth(28)
        self.btn_single.setToolTip("Colour for 'Single colour'")
        self.btn_single.clicked.connect(self._pick_single)
        self.cmb_palette = QComboBox()
        for k, label in PALETTES:
            self.cmb_palette.addItem(label, k)
        self.cmb_palette.setToolTip("Colour palette for intensity and elevation")
        self.cmb_surface = QComboBox()
        self.cmb_surface.addItem("Automatic", "auto")
        for k, label in SURFACE_LAYERS:
            self.cmb_surface.addItem(label, k)
        self.cmb_surface.setToolTip("Show the gridded surface (DEM) as a 3D mesh: draped with the 2D map's "
                                    "hillshade, coloured by elevation, or draped with the LiDAR intensity")
        for wdg in (self.chk_points, QLabel("Size"), self.spin_size, self.chk_round, QLabel("Colour"),
                    self.cmb_colour, self.btn_single, QLabel("Palette"), self.cmb_palette):
            b2.addWidget(wdg)
        b2.addSpacing(12)
        b2.addWidget(QLabel("Surface"))
        b2.addWidget(self.cmb_surface)
        b2.addSpacing(12)
        self.chk_cps = QCheckBox("Checkpoints")
        self.chk_cps.setChecked(True)
        self.chk_cps.setToolTip("Show the surveyed checkpoints and GCPs from the accuracy assessment at their surveyed "
                                "position: checkpoints as cones (tip on the point) coloured by |Δz| like the 2D map, "
                                "control points as grey cubes")
        self.chk_cp_labels = QCheckBox("Labels")
        self.chk_cp_labels.setChecked(True)
        self.chk_cp_labels.setToolTip("Checkpoint names and Δz")
        b2.addWidget(self.chk_cps)
        b2.addWidget(self.chk_cp_labels)
        b2.addStretch()
        lay.addWidget(bar2)
        self._style = style_with_defaults(None)
        self._single = self._style["single_colour"]
        self._set_single_button()
        self._hillshade_colour = False
        self._checkpoints = []

        self.plotter = make_widget(self)
        if self.plotter is None:
            msg = QLabel(f"<b>3D view unavailable</b><br><br><pre>{LAST_ERROR}</pre><pre>{diagnostics()}</pre>"
                         "The 2D map and all volume calculations still work. Select this text to copy it.")
            msg.setTextInteractionFlags(Qt.TextSelectableByMouse)
            msg.setWordWrap(True)
            msg.setAlignment(Qt.AlignTop | Qt.AlignLeft)
            msg.setContentsMargins(16, 16, 16, 16)
            lay.addWidget(msg, 1)
            bar.setEnabled(False)
            bar2.setEnabled(False)
            return
        lay.addWidget(self.plotter, 1)
        self._items = None
        self.surface = None
        self.origin = None
        self.drawing = False
        self.draft: list[np.ndarray] = []  # absolute XYZ
        self._press = None
        self._last_move = 0.0
        self._framed = False
        self._setup_interaction()
        self.chk_lock.toggled.connect(lambda on: (self.spin_tilt.setEnabled(True), self._apply_tilt(force=on)))
        self.spin_size.valueChanged.connect(self._size_changed)
        self.chk_round.toggled.connect(self._size_changed)
        self.chk_cps.toggled.connect(self._cps_toggled)
        self.chk_cp_labels.toggled.connect(self._cps_toggled)
        for w in (self.chk_points, self.cmb_colour, self.cmb_palette, self.cmb_surface):
            (w.toggled if isinstance(w, QCheckBox) else w.currentIndexChanged).connect(self._style_changed)
        self.spin_tilt.valueChanged.connect(lambda _v: self._apply_tilt(force=True))
        self.btn_top.clicked.connect(lambda: self.spin_tilt.setValue(89))
        self.btn_reset.clicked.connect(self.reset_view)

    @property
    def ok(self) -> bool:
        return self.plotter is not None

    # ------------------------------------------------------------------ camera
    def _setup_interaction(self):
        p = self.plotter
        # terrain style: Z always up (no rolling/flipping); left-drag orbits, middle/shift-drag pans,
        # wheel zooms
        p.enable_terrain_style(mouse_wheel_zooms=True, shift_pans=True)
        iren = p.iren.interactor
        style = iren.GetInteractorStyle()
        style.AddObserver("InteractionEvent", lambda *_: self._apply_tilt())
        # Rotation is done here rather than by the style: the style draws each frame before telling us,
        # so with Lock tilt every mouse move was drawn at the dragged tilt and then again snapped back -
        # the view bounced up and down while dragging. Here the tilt rule is applied first, then one frame
        # is drawn. Other states (pan, zoom) keep the style's own handling.
        style.AddObserver("MouseMoveEvent", self._on_style_move)
        # Presses: observed on the interactor (we see them before the style does).
        # Releases: once a button is down the style grabs focus and the interactor stops passing
        # events to other observers, so the release is detected through the style's
        # EndInteractionEvent instead (plain release observers stay as a fallback).
        iren.AddObserver("LeftButtonPressEvent", self._on_left_press, 10.0)
        iren.AddObserver("RightButtonPressEvent", self._on_right_press, 10.0)
        style.AddObserver("EndInteractionEvent", lambda *_: self._on_release())
        iren.AddObserver("LeftButtonReleaseEvent", lambda *_: self._on_release(), 10.0)
        iren.AddObserver("RightButtonReleaseEvent", lambda *_: self._on_release(), 10.0)
        iren.AddObserver("MouseMoveEvent", self._on_move, 10.0)
        iren.AddObserver("KeyPressEvent", self._on_key, 10.0)

    def _on_style_move(self, style, _evt):
        VTKIS_ROTATE = 1
        if style.GetState() != VTKIS_ROTATE or not self.ok:
            style.OnMouseMove()
            return
        iren = self.plotter.iren.interactor
        (x, y), (lx, ly) = iren.GetEventPosition(), iren.GetLastEventPosition()
        w, h = iren.GetRenderWindow().GetSize()
        a = -(x - lx) / max(w, 1) * 180.0  # same rates as VTK's terrain style
        e = -(y - ly) / max(h, 1) * 180.0
        if iren.GetShiftKey():  # constrain to the larger direction, as the terrain style does
            if abs(x - lx) >= abs(y - ly):
                e = 0.0
            else:
                a = 0.0
        cam = self.plotter.renderer.GetActiveCamera()
        cam.Azimuth(a)
        if not self.chk_lock.isChecked() and e:
            cam.Elevation(e)
        self._apply_tilt()  # upright, and the tilt limits / lock, before the frame is drawn
        if iren.GetLightFollowCamera():
            self.plotter.renderer.UpdateLightsGeometryToFollowCamera()
        iren.Render()

    def _camera_vectors(self):
        cam = self.plotter.renderer.GetActiveCamera()
        fp = np.array(cam.GetFocalPoint())
        pos = np.array(cam.GetPosition())
        return cam, fp, pos

    def _apply_tilt(self, force: bool = False):
        """Keep the camera upright; when locked, also hold the elevation angle at the tilt setting."""
        if not self.ok:
            return
        cam, fp, pos = self._camera_vectors()
        v = pos - fp
        d = float(np.linalg.norm(v)) or 1.0
        az = math.atan2(v[1], v[0]) if abs(v[0]) + abs(v[1]) > 1e-9 * d else -math.pi / 2
        cur = math.asin(max(-1.0, min(1.0, v[2] / d)))
        if self.chk_lock.isChecked() or force:
            el = math.radians(self.spin_tilt.value())
        else:  # free tilt, but never below the horizon or past straight-down
            el = min(max(cur, math.radians(5)), math.radians(89))
        if self.chk_lock.isChecked() or force or abs(el - cur) > 1e-9:
            pos = fp + d * np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)])
            cam.SetPosition(*pos)
        if not self.chk_lock.isChecked() and not force:
            self.spin_tilt.blockSignals(True)
            self.spin_tilt.setValue(int(round(math.degrees(el))))  # show the current tilt
            self.spin_tilt.blockSignals(False)
        cam.SetViewUp(0, 0, 1)
        cam.OrthogonalizeViewUp()
        self.plotter.renderer.ResetCameraClippingRange()
        if force:
            self.plotter.render()

    def reset_view(self, bounds=None):
        """Frame `bounds` (map coords; default whole surface) from the south-west at the tilt angle."""
        if not self.ok or self.surface is None:
            return
        o = self.origin
        b = bounds or self.surface.bounds
        z = self.surface.z
        zmin = float(np.nanmin(z)) - o[2] if np.isfinite(z).any() else 0.0
        zmax = float(np.nanmax(z)) - o[2] if np.isfinite(z).any() else 1.0
        fp = np.array([(b[0] + b[2]) / 2 - o[0], (b[1] + b[3]) / 2 - o[1], (zmin + zmax) / 2])
        span = max(b[2] - b[0], b[3] - b[1], 1e-6)
        d = span * 1.35
        el = math.radians(self.spin_tilt.value())
        az = math.radians(-135)  # looking towards north-east
        cam = self.plotter.renderer.GetActiveCamera()
        cam.SetFocalPoint(*fp)
        cam.SetPosition(*(fp + d * np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az),
                                             math.sin(el)])))
        cam.SetViewUp(0, 0, 1)
        self._apply_tilt(force=True)

    # ------------------------------------------------------------------ display style
    def style(self) -> dict:
        return {"points": self.chk_points.isChecked(), "point_size": float(self.spin_size.value()),
                "round_points": self.chk_round.isChecked(), "point_colour": self.cmb_colour.currentData(),
                "palette": self.cmb_palette.currentData(), "single_colour": self._single,
                "surface": self.cmb_surface.currentData(), "hillshade_colour": self._hillshade_colour,
                "checkpoints": self.chk_cps.isChecked(), "checkpoint_labels": self.chk_cp_labels.isChecked()}

    def set_style(self, style: dict):
        st = style_with_defaults(style)
        widgets = (self.chk_points, self.spin_size, self.chk_round, self.cmb_colour, self.cmb_palette, self.cmb_surface,
                   self.chk_cps, self.chk_cp_labels)
        for w in widgets:
            w.blockSignals(True)
        self.chk_points.setChecked(bool(st["points"]))
        self.spin_size.setValue(int(round(st["point_size"])))
        self.chk_round.setChecked(bool(st["round_points"]))
        self.chk_cps.setChecked(bool(st["checkpoints"]))
        self.chk_cp_labels.setChecked(bool(st["checkpoint_labels"]))
        for cmb, key in ((self.cmb_colour, "point_colour"), (self.cmb_palette, "palette"), (self.cmb_surface, "surface")):
            i = cmb.findData(st[key])
            if i >= 0:
                cmb.setCurrentIndex(i)
        self._single = st["single_colour"]
        self._set_single_button()
        for w in widgets:
            w.blockSignals(False)
        self._update_style_controls()

    def set_hillshade_colour(self, on: bool):
        """Follow the 2D map's colour hillshade setting."""
        if bool(on) != self._hillshade_colour:
            self._hillshade_colour = bool(on)
            if self.surface is not None and resolve_surface_layer(self.surface, self.cmb_surface.currentData()) \
                    == "hillshade":
                self._style_changed()

    def _set_single_button(self):
        self.btn_single.setStyleSheet(f"background:{self._single}; border:1px solid #666;")

    def _pick_single(self):
        from PySide6.QtGui import QColor

        c = QColorDialog.getColor(QColor(self._single), self, "Point colour")
        if c.isValid():
            self._single = c.name()
            self._set_single_button()
            i = self.cmb_colour.findData("single")
            if self.cmb_colour.currentIndex() != i:
                self.cmb_colour.setCurrentIndex(i)  # redraws
            else:
                self._style_changed()

    def _update_style_controls(self):
        """Enable only the choices this surface supports; palette only where it is used."""
        s = self.surface
        avail = available_point_colours(s) if s is not None else set()
        m = self.cmb_colour.model()
        for i in range(self.cmb_colour.count()):
            k = self.cmb_colour.itemData(i)
            m.item(i).setEnabled(k in avail)
            tip = {"rgb": "No RGB colours in this point cloud", "intensity": "No intensity stored for the 3D points "
                   "(point cloud without intensity, or a cache saved before 0.6: delete the .vccache to rebuild)",
                   "class": "No classification stored for the 3D points (cache saved before 0.6)"}.get(k, "")
            m.item(i).setToolTip("" if k in avail else tip)
        has_pts = bool(avail)
        for w in (self.chk_points, self.spin_size, self.chk_round, self.cmb_colour):
            w.setEnabled(has_pts)
        ms = self.cmb_surface.model()
        for i in range(self.cmb_surface.count()):
            k = self.cmb_surface.itemData(i)
            ok = not ((k == "intensity" and (s is None or s.intensity is None))
                      or (k == "rgb" and (s is None or getattr(s, "rgb", None) is None)))
            ms.item(i).setEnabled(ok)
            tip = ("No intensity grid for this surface" if k == "intensity" else
                   "No RGB colours in this point cloud (or a cache saved before 0.7: delete the .vccache to rebuild)")
            ms.item(i).setToolTip("" if ok else tip)
        mode = resolve_point_colour(s, self.cmb_colour.currentData()) if s is not None and has_pts else ""
        layer = resolve_surface_layer(s, self.cmb_surface.currentData()) if s is not None else ""
        pts_on = has_pts and self.chk_points.isChecked()
        self.cmb_palette.setEnabled((pts_on and mode in ("intensity", "height")) or layer in ("height", "intensity"))
        self.btn_single.setEnabled(pts_on)
        self.spin_size.setEnabled(pts_on)
        self.chk_round.setEnabled(pts_on)
        self.cmb_colour.setEnabled(pts_on)
        self.chk_cps.setEnabled(bool(self._checkpoints))
        self.chk_cp_labels.setEnabled(bool(self._checkpoints) and self.chk_cps.isChecked())
        self.chk_cps.setToolTip(self.chk_cps.toolTip().split("\n\n")[0] + (
            "" if self._checkpoints else "\n\nNo checkpoints yet: load them in Tools ▸ Accuracy Assessment"))

    def _size_changed(self, *_):
        """Point size and shape change without rebuilding the scene."""
        if not self.ok:
            return
        actor = self.plotter.actors.get("context") if hasattr(self.plotter, "actors") else None
        if actor is not None and self.chk_points.isChecked():
            prop = actor.GetProperty()
            prop.SetPointSize(float(self.spin_size.value()))
            prop.SetRenderPointsAsSpheres(self.chk_round.isChecked())
            self.plotter.render()
        self.styleChanged.emit(self.style())

    def _style_changed(self, *_):
        self._update_style_controls()
        if self.ok and self.surface is not None and self._items is not None:
            self.set_scene(self.surface, self._items)
        self.styleChanged.emit(self.style())

    # ------------------------------------------------------------------ scene
    def set_scene(self, surface, items, focus_bounds=None):
        if not self.ok:
            return
        new_surface = surface is not self.surface
        self.surface = surface
        self._items = items
        if new_surface:
            self._update_style_controls()
        if new_surface:
            self.origin = None
            self._framed = False
            self.cancel_drawing()
        cam = None if not self._framed else self.plotter.camera_position
        z_label = ""
        try:
            from ..units import units_from_crs

            z_label = units_from_crs(surface.crs).z_name
        except Exception:  # noqa: BLE001
            pass
        self.origin = build_scene(self.plotter, surface, items, self.origin, style=self.style(), z_label=z_label)
        if not self._framed:
            self.reset_view(focus_bounds)
            self._framed = True
        else:
            self.plotter.camera_position = cam
            self._apply_tilt()
        self._draw_checkpoints()
        self._draw_draft()
        self.plotter.render()

    # ------------------------------------------------------------------ checkpoints
    def set_checkpoints(self, cps: list):
        """Surveyed checkpoints/GCPs: dicts with x, y, z (surveyed, or None), name, colour, control, label."""
        self._checkpoints = list(cps)
        self._update_style_controls()
        if self.ok and self.surface is not None and self.origin is not None:
            self._draw_checkpoints()
            self.plotter.render()

    def _draw_checkpoints(self):
        if not self.ok or self.surface is None or self.origin is None:
            return
        cps = self._checkpoints if self.chk_cps.isChecked() else []
        if cps:
            pts = []
            for c in cps:
                c = dict(c)
                if c.get("z") is None:  # horizontal-only point: put it on the surface
                    zs = self.surface.sample_fast([c["x"]], [c["y"]])[0]
                    c["z"] = float(zs) if np.isfinite(zs) else None
                pts.append(c)
            cps = pts
        add_checkpoints(self.plotter, cps, self.origin, checkpoint_size(self.surface),
                        labels=self.chk_cp_labels.isChecked())

    def _cps_toggled(self, *_):
        self._update_style_controls()
        if self.ok and self.surface is not None:
            self._draw_checkpoints()
            self.plotter.render()
        self.styleChanged.emit(self.style())

    def clear_scene(self):
        """Empty the view (the active site has no surface)."""
        if not self.ok:
            return
        self.cancel_drawing()
        self.plotter.clear_actors()
        self.surface = None
        self.origin = None
        self._framed = False
        self.plotter.render()

    # ------------------------------------------------------------------ picking
    def pick(self, x, y):
        """Map XYZ of the terrain under display pixel (x, y) by ray-marching the surface grid."""
        if self.surface is None:
            return None
        ren = self.plotter.renderer
        pts = []
        for depth in (0.0, 1.0):
            ren.SetDisplayPoint(x, y, depth)
            ren.DisplayToWorld()
            w = np.array(ren.GetWorldPoint())
            pts.append(w[:3] / (w[3] if w[3] else 1.0) + self.origin)
        a, b = pts
        ray = b - a
        # clip the ray to the surface's bounding box
        x0, y0, x1, y1 = self.surface.bounds
        z = self.surface.z
        lo = np.array([x0, y0, float(np.nanmin(z))])
        hi = np.array([x1, y1, float(np.nanmax(z))])
        t0, t1 = 0.0, 1.0
        for k in range(3):
            if abs(ray[k]) < 1e-12:
                if not (lo[k] <= a[k] <= hi[k]):
                    return None
                continue
            ta, tb = (lo[k] - a[k]) / ray[k], (hi[k] - a[k]) / ray[k]
            t0, t1 = max(t0, min(ta, tb)), min(t1, max(ta, tb))
        if t1 <= t0:
            return None
        t = np.linspace(t0, t1, 4000)
        p = a + t[:, None] * ray
        sz = self.surface.sample_fast(p[:, 0], p[:, 1])
        below = np.isfinite(sz) & (p[:, 2] <= sz)
        if not below.any():
            return None
        i = int(np.argmax(below))
        if i == 0:
            return np.array([p[0, 0], p[0, 1], sz[0]])
        ta, tb = t[i - 1], t[i]
        for _ in range(30):  # bisection between the last point above and first point below
            tm = 0.5 * (ta + tb)
            q = a + tm * ray
            zq = self.surface.sample_fast([q[0]], [q[1]])[0]
            if np.isfinite(zq) and q[2] <= zq:
                tb = tm
            else:
                ta = tm
        q = a + tb * ray
        zq = self.surface.sample_fast([q[0]], [q[1]])[0]
        return np.array([q[0], q[1], zq if np.isfinite(zq) else q[2]])

    # ------------------------------------------------------------------ drawing
    def start_drawing(self):
        if not self.ok or self.surface is None:
            return
        self.drawing = True
        self.draft = []
        self.btn_draw.setEnabled(False)
        self.hint.setText("Click points on the surface · double-click / right-click / Enter to finish · "
                          "Backspace undo · Esc cancel · drag to rotate")
        self.plotter.setFocus()
        self.plotter.setCursor(Qt.CrossCursor)
        self.drawingChanged.emit(True)

    def cancel_drawing(self):
        was = getattr(self, "drawing", False)
        self.drawing = False
        self.draft = []
        if not self.ok:
            return
        self.btn_draw.setEnabled(True)
        self.hint.setText("")
        self.plotter.unsetCursor()
        self._draw_draft()
        self.plotter.render()
        if was:
            self.drawingChanged.emit(False)

    def _finish(self):
        if len(self.draft) < 3:
            self.statusMessage.emit("A volume needs at least 3 points.")
            return
        xy = np.array([p[:2] for p in self.draft])
        self.cancel_drawing()
        self.polygonFinished.emit(xy)

    def undo_draft_point(self) -> bool:
        if self.drawing and self.draft:
            self.draft.pop()
            self._draw_draft()
            self.plotter.render()
            return True
        return False

    def _event_xy(self):
        return self.plotter.iren.interactor.GetEventPosition()

    def _on_left_press(self, iren, _evt):
        self._press = (self._event_xy(), "left")
        if self.drawing and iren.GetRepeatCount() >= 1:  # double-click
            self._press = None
            self._finish()

    def _on_right_press(self, _iren, _evt):
        self._press = (self._event_xy(), "right")

    def _on_release(self):
        if self._press is None:
            return
        (px, py), button = self._press
        self._press = None
        if not self.drawing:
            return
        x, y = self._event_xy()
        if abs(x - px) > CLICK_TOL_PX or abs(y - py) > CLICK_TOL_PX:
            return  # it was a drag (rotate / zoom), not a click
        if button == "right":
            self._finish()
            return
        pt = self.pick(x, y)
        if pt is None:
            self.statusMessage.emit("No surface under the cursor.")
            return
        self.draft.append(pt)
        self._draw_draft()
        self.plotter.render()

    def _on_move(self, _iren, _evt):
        if not self.drawing or not self.draft or self._press is not None:
            return
        now = time.perf_counter()
        if now - self._last_move < 0.03:  # ~30 Hz rubber band
            return
        self._last_move = now
        x, y = self._event_xy()
        pt = self.pick(x, y)
        if pt is not None:
            self._draw_draft(cursor=pt)
            self.plotter.render()

    def _on_key(self, iren, _evt):
        if not self.drawing:
            return
        key = iren.GetKeySym()
        if key in ("Return", "KP_Enter"):
            self._finish()
        elif key == "Escape":
            self.cancel_drawing()
            self.plotter.render()
        elif key == "BackSpace" and self.draft:
            self.draft.pop()
            self._draw_draft()
            self.plotter.render()

    def _drape(self, pts):
        """Densify a 3D polyline and lay it on the terrain (slightly lifted so it stays visible)."""
        s = self.surface
        z = s.z
        rng = float(np.nanmax(z) - np.nanmin(z)) if np.isfinite(z).any() else 1.0
        lift = max(0.15 * max(s.dx, s.dy), 0.004 * rng)
        out = []
        for a, b in zip(pts[:-1], pts[1:]):
            n = int(min(400, max(2, np.hypot(*(b[:2] - a[:2])) / max(s.dx, s.dy))))
            t = np.linspace(0, 1, n, endpoint=False)[:, None]
            seg = a + t * (b - a)
            zz = s.sample_fast(seg[:, 0], seg[:, 1])
            seg[:, 2] = np.where(np.isfinite(zz), zz, seg[:, 2])
            out.append(seg)
        out.append(pts[-1:])
        res = np.vstack(out)
        res[:, 2] += lift
        return res

    def _draw_draft(self, cursor=None):
        if not self.ok:
            return
        p = self.plotter
        for name in ("draft_line", "draft_pts"):
            p.remove_actor(name, render=False)
        if not self.drawing or not self.draft:
            return
        pts = list(self.draft) + ([cursor] if cursor is not None else [])
        if len(pts) >= 3 or (cursor is not None and len(pts) >= 3):
            pts = pts + [self.draft[0]]
        arr = np.array(pts)
        if len(arr) >= 2:
            line = pv.lines_from_points(self._drape(arr) - self.origin)
            p.add_mesh(line, color="#ffd400", line_width=3, name="draft_line", render=False, pickable=False)
        # the clicked points: small dots of a fixed size on screen (a world-sized sphere looked huge zoomed in)
        verts = pv.PolyData(np.array(self.draft) - self.origin)
        p.add_mesh(verts, color="#ffd400", point_size=DRAFT_POINT_PX, render_points_as_spheres=True, ambient=0.5,
                   name="draft_pts", render=False, pickable=False)
