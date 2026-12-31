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
from .flow import FlowLayout, group

LAST_ERROR = ""

DRAFT_POINT_PX = 9
PICK_PX = 9  # how near (pixels) a click must be to a vertex handle  # size on screen of the points clicked while drawing a volume in 3D


def _lines_forward(actor, units: float = -8.0):
    """Draw lines and points in front of the surfaces they lie on (the volumes' meshes are pulled forward too)."""
    try:
        m = actor.mapper
        m.SetResolveCoincidentTopologyToPolygonOffset()
        m.SetRelativeCoincidentTopologyLineOffsetParameters(units, units)
        m.SetRelativeCoincidentTopologyPointOffsetParameter(units)
    except Exception:  # noqa: BLE001
        pass


class _RefKey:
    """A list compared element by element: arrays and other objects by identity (an unchanged layer hands the
    same objects), plain values by equality."""

    __slots__ = ("items",)

    def __init__(self, items):
        self.items = list(items)

    def __eq__(self, other):
        return isinstance(other, _RefKey) and _same_seq(self.items, other.items)

    def __ne__(self, other):
        return not self.__eq__(other)


def _same(a, b) -> bool:
    if isinstance(a, (tuple, list)) and isinstance(b, (tuple, list)):
        return _same_seq(a, b)
    if isinstance(a, (str, int, float, bool, type(None))) and isinstance(b, (str, int, float, bool, type(None))):
        return a == b
    return a is b


def _same_seq(a, b) -> bool:
    return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))


def _volume_key(it):
    """What volume i's actors were drawn from: its outline and result (immutable, replaced when they change, so
    compared by identity), whether it is shown, and its display settings."""
    from dataclasses import astuple, is_dataclass

    d = it.display
    dk = astuple(d) if is_dataclass(d) else repr(vars(d) if hasattr(d, "__dict__") else d)
    return (it.polygon, it.result, bool(it.visible), dk)


def _same_volume(a, b) -> bool:
    return a is not None and b is not None and a[0] is b[0] and a[1] is b[1] and a[2] == b[2] and a[3] == b[3]


def _same_ctx(a, b) -> bool:
    return a is not None and b is not None and _same_seq(a, b)


def make_widget(parent=None):
    """QtInteractor for embedding, or None when 3D isn't available (reason in LAST_ERROR)."""
    global LAST_ERROR
    if os.environ.get("VOLCALC_NO_3D", "").strip() not in ("", "0"):
        LAST_ERROR = "The 3D engine is turned off (VOLCALC_NO_3D is set): the classic 2D map is used."
        return None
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

from PySide6.QtCore import Qt, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDialog, QDialogButtonBox,  # noqa: E402
                               QFormLayout, QLabel, QPushButton, QSizePolicy, QSpinBox, QToolButton, QVBoxLayout,
                               QWidget)

DEFAULT_TILT = 35  # degrees above the horizon
CLICK_TOL_PX = 4  # a left press/release closer than this is a click (vertex), farther is a rotate


class View3DPanel(QWidget):
    """3D tab: toolbar + VTK view. Upright camera with lockable tilt; click-to-draw perimeters."""

    polygonFinished = Signal(object)  # (N, 2) ndarray of map XY
    drawingChanged = Signal(bool)
    statusMessage = Signal(str)
    styleChanged = Signal(dict)  # point size / colours / surface layer changed (the scene was redrawn)
    drawFinished = Signal(str, object)  # kind (exclusion, section, measure_*, select, select_box), (N, 2) map XY
    measureChanged = Signal(str, object, bool)  # kind, (N, 2) points, finished? (as the 2D map's)
    measureEnded = Signal()  # left the measure tool (Esc)
    cursorMoved = Signal(float, float)  # map x, y of the terrain under the mouse
    lassoFinished = Signal(object)  # pcedit.ScreenRegion: a polygon drawn on the screen (Edit Points)
    contextRequested = Signal()  # right-click (not drawing, not on a vertex handle or exclusion area)
    keyPressed = Signal(str)  # Delete / Escape while not drawing
    volumeClicked = Signal(int)  # a click on a volume (not while drawing)

    def __init__(self, parent=None):
        super().__init__(parent)
        # renders asked for in quick succession (a vertex dragged, a scene and its overlays) are drawn once
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(0)
        self._render_timer.timeout.connect(self._render_now)
        self._zcache = (None, None, None)  # (surface, its z grid, (zmin, zmax, zmean)): see _zstats
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        # the viewer's bar: extent, image, and (3D) the tilt; the legend of the surface's colours at the right
        bar = QWidget()
        bl = FlowLayout(bar, hspacing=12, vspacing=3)
        bl.setContentsMargins(6, 3, 6, 3)
        self.btn_draw = QPushButton("Draw Volume")  # kept for compatibility: the toolbar's New Volume does this
        self.btn_draw.setToolTip("Click points on the surface. Double-click, right-click or Enter to finish.\n"
                                 "Backspace removes the last point, Esc cancels. Drag still rotates.")
        self.btn_draw.clicked.connect(self.start_drawing)
        self.btn_draw.hide()
        self.btn_full = QToolButton()
        self.btn_full.setText("Full Extent")
        self.btn_full.setToolTip("Show the whole site")
        self.btn_full.clicked.connect(lambda: self.reset_view())
        self.btn_save = QToolButton()
        self.btn_save.setText("Save Image…")
        self.btn_save.setToolTip("Save the view as a PNG image")
        self.btn_save.clicked.connect(self.save_image)
        self.chk_lock = QCheckBox("Lock tilt")
        self.chk_lock.setChecked(True)
        self.chk_lock.setToolTip("Keep the viewing angle fixed: dragging only spins around the scene.\n"
                                 "Unlocked, you can also tilt up and down. The horizon always stays level.")
        self.spin_tilt = QSpinBox()
        self.spin_tilt.setRange(5, 89)
        self.spin_tilt.setSuffix("°")
        self.spin_tilt.setValue(DEFAULT_TILT)
        self.spin_tilt.setToolTip("Tilt angle above the horizon (89° = looking straight down)")
        self.btn_top = QPushButton("Top")  # the 2D button does this now
        self.btn_top.hide()
        self.btn_reset = QPushButton("Reset View")
        self.hint = QLabel("")
        self.hint.setStyleSheet("color:#c77700")
        self.lbl_lo, self.lbl_ramp, self.lbl_hi = QLabel(), QLabel(), QLabel()
        self.legend = group(self.lbl_lo, self.lbl_ramp, self.lbl_hi, spacing=3)
        self.legend.hide()
        self.tilt_box = group(self.chk_lock, QLabel("Tilt"), self.spin_tilt, self.btn_reset)
        bl.addWidget(group(self.btn_full, self.btn_save))
        bl.addWidget(self.tilt_box)
        bl.addWidget(self.legend)
        lay.addWidget(bar)

        # how the points are drawn: the Point cloud layer's ⚙ (Display dialog)
        self.display_dialog = QDialog(self)
        self.display_dialog.setWindowTitle("Point Cloud Display")
        dl = QFormLayout(self.display_dialog)
        bar2 = self.display_dialog
        self.chk_points = QCheckBox("Points")  # the Point cloud layer's tick
        self.chk_points.setChecked(True)
        self.chk_points.setToolTip("Show the point cloud (a sample of up to 1.5 million points)")
        self.chk_points.hide()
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
        self.cmb_surface = QComboBox(self)  # the surface is drawn with the 2D symbology now (Surface layer ⚙)
        self.cmb_surface.addItem("Automatic", "auto")
        for k, label in SURFACE_LAYERS:
            self.cmb_surface.addItem(label, k)
        self.cmb_surface.hide()
        self.chk_cps = QCheckBox("Checkpoints")  # the Checkpoints layer's tick
        self.chk_cps.setChecked(True)
        self.chk_cps.hide()
        self.chk_cp_labels = QCheckBox("Checkpoint names and Δz")
        self.chk_cp_labels.setChecked(True)
        dl.addRow("Point size", group(self.spin_size, self.chk_round))
        dl.addRow("Colour by", group(self.cmb_colour, self.btn_single))
        dl.addRow("Palette", self.cmb_palette)
        dl.addRow("Checkpoints", self.chk_cp_labels)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.display_dialog.hide)
        dl.addRow(bb)
        # what to click while drawing (its own row, only while drawing)
        self.hint.setContentsMargins(8, 0, 8, 3)
        self.hint.setWordWrap(True)
        self.hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.hint.hide()
        lay.addWidget(self.hint)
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
        self.draw_kind = "volume"
        self.continuous = False
        self._overlays = []
        self._overlay_names = []
        self._images = []
        self._image_names = []
        self._datasets = []
        self._dataset_names = []
        self._labels = []
        self._legend = None
        self._drape_mesh = None
        self.editor = None  # the 2D map: it holds the outlines and their editing rules
        self.ortho_points = False  # colour the points from the orthophoto (on screen only)
        self._lasso = []
        self._lasso_actor = None
        self._vdrag = None
        self._style_backup = None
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
        self.chk_points.toggled.connect(self.set_points_visible)
        for w in (self.cmb_colour, self.cmb_palette):
            w.currentIndexChanged.connect(self._style_changed)
        self.spin_tilt.valueChanged.connect(lambda _v: self._apply_tilt(force=True))
        self.btn_top.clicked.connect(lambda: self.spin_tilt.setValue(89))
        self.btn_reset.clicked.connect(self.reset_view)

    @property
    def ok(self) -> bool:
        return self.plotter is not None

    # ------------------------------------------------------------------ camera
    def _setup_interaction(self):
        p = self.plotter
        self.view_mode = "3d"
        self._cam3d = None
        self._use_style("3d")
        iren = p.iren.interactor
        # Presses: observed on the interactor (we see them before the style does).
        # Releases: once a button is down the style grabs focus and the interactor stops passing
        # events to other observers, so the release is detected through the style's
        # EndInteractionEvent instead (plain release observers stay as a fallback).
        iren.AddObserver("LeftButtonPressEvent", self._on_left_press, 10.0)
        iren.AddObserver("RightButtonPressEvent", self._on_right_press, 10.0)
        iren.AddObserver("LeftButtonReleaseEvent", lambda *_: self._on_release(), 10.0)
        iren.AddObserver("RightButtonReleaseEvent", lambda *_: self._on_release(), 10.0)
        iren.AddObserver("MouseMoveEvent", self._on_move, 10.0)
        iren.AddObserver("KeyPressEvent", self._on_key, 10.0)

    def _use_style(self, mode: str):
        """3D: terrain style (Z always up, no rolling); left-drag orbits, middle/shift-drag pans, wheel zooms.
        2D: a map's handling; left- or middle-drag pans, the wheel and right-drag zoom, no rotation."""
        p = self.plotter
        if mode == "2d":
            p.enable_custom_trackball_style(left="pan", shift_left="pan", control_left="pan", middle="pan",
                                            shift_middle="pan", control_middle="pan", right="dolly",
                                            shift_right="dolly", control_right="dolly")
        else:
            p.enable_terrain_style(mouse_wheel_zooms=True, shift_pans=True)
        style = p.iren.interactor.GetInteractorStyle()
        if mode == "3d":
            style.AddObserver("InteractionEvent", lambda *_: self._apply_tilt())
            # Rotation is done here rather than by the style: the style draws each frame before telling us,
            # so with Lock tilt every mouse move was drawn at the dragged tilt and then again snapped back -
            # the view bounced up and down while dragging. Here the tilt rule is applied first, then one frame
            # is drawn. Other states (pan, zoom) keep the style's own handling.
            style.AddObserver("MouseMoveEvent", self._on_style_move)
        style.AddObserver("EndInteractionEvent", lambda *_: self._on_release())

    # ------------------------------------------------------------------ 2D / 3D
    def set_view_mode(self, mode: str):
        """2D: the same scene seen straight down without perspective, panned and zoomed like a map. 3D: the
        perspective view, rotated as before. Only the camera changes: nothing is rebuilt."""
        if not self.ok:
            self.view_mode = mode
            return
        self.tilt_box.setVisible(mode == "3d")
        if mode == self.view_mode:
            return
        cam = self.plotter.renderer.GetActiveCamera()
        fp = np.array(cam.GetFocalPoint())
        pos = np.array(cam.GetPosition())
        half = math.tan(math.radians(cam.GetViewAngle() / 2))
        if mode == "2d":
            d = float(np.linalg.norm(pos - fp)) or 1.0
            if self._framed:  # a real 3D view to come back to (not the default camera before any scene)
                self._cam3d = (pos - fp, d)
            scale = d * half
            top = self._top_z()
            cam.ParallelProjectionOn()
            cam.SetParallelScale(scale)
            cam.SetFocalPoint(*fp)
            cam.SetPosition(fp[0], fp[1], max(top, fp[2]) + max(scale * 4, 10.0))
            cam.SetViewUp(0, 1, 0)
        else:
            scale = cam.GetParallelScale() or 1.0
            cam.ParallelProjectionOff()
            d = 0.65 * scale / max(half, 1e-6)  # a little closer than the map's extent: seen at an angle
            if self._cam3d is not None:
                v = self._cam3d[0] / (np.linalg.norm(self._cam3d[0]) or 1.0)
            else:
                el, az = math.radians(self.spin_tilt.value()), math.radians(-135)
                v = np.array([math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)])
            ground = self._ground_z(fp[0], fp[1])
            f = np.array([fp[0], fp[1], ground])
            cam.SetFocalPoint(*f)
            cam.SetPosition(*(f + v * d))
            cam.SetViewUp(0, 0, 1)
        self.view_mode = mode
        self._use_style(mode)
        if mode == "3d":
            self._apply_tilt()
        self.plotter.renderer.ResetCameraClippingRange()
        self.plotter.render()

    def _zstats(self, surface=None):
        """(zmin, zmax, zmean) of the whole surface grid, or None when it has no data. Kept per surface: the
        mouse handlers need them on every move, and a 0.1 m grid has millions of cells (tens of ms each)."""
        s = self.surface if surface is None else surface
        if s is None:
            return None
        c = self._zcache
        if c[0] is not s or c[1] is not s.z:
            z = s.z
            ok = np.isfinite(z)
            st = (float(np.min(z[ok])), float(np.max(z[ok])), float(np.mean(z[ok]))) if ok.any() else None
            self._zcache = c = (s, z, st)
        return c[2]

    def _zmean(self) -> float:
        st = self._zstats()
        return st[2] if st is not None else np.nan

    def _lift(self) -> float:
        """How far lines and handles are lifted off the terrain (clear of the meshes on steep faces)."""
        s = self.surface
        st = self._zstats()
        rng = (st[1] - st[0]) if st is not None else 1.0
        return max(0.6 * max(s.dx, s.dy), 0.01 * rng)

    def _top_z(self) -> float:
        st = self._zstats() if self.surface is not None else None
        if st is None or self.origin is None:
            return 0.0
        return st[1] - self.origin[2]

    def _ground_z(self, x, y) -> float:
        """Scene z of the terrain at scene x, y (the middle of its range where there is none)."""
        if self.surface is None or self.origin is None:
            return 0.0
        v = self.surface.sample_fast([x + self.origin[0]], [y + self.origin[1]])[0]
        if np.isfinite(v):
            return float(v) - self.origin[2]
        st = self._zstats()
        return st[2] - self.origin[2] if st is not None else 0.0

    def save_image(self):
        from PySide6.QtWidgets import QFileDialog

        if not self.ok:
            return
        path, _ = QFileDialog.getSaveFileName(self, "Save the view as an image", "view.png", "PNG image (*.png)")
        if path:
            self.plotter.screenshot(path if path.lower().endswith(".png") else path + ".png")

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
        if not self.ok or getattr(self, "view_mode", "3d") == "2d":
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
        """Frame `bounds` (map coords; default whole surface) from the south-west at the tilt angle (2D: from
        straight above)."""
        if not self.ok or self.surface is None:
            return
        o = self.origin
        b = bounds or self.surface.bounds
        if getattr(self, "view_mode", "3d") == "2d":
            cam = self.plotter.renderer.GetActiveCamera()
            w, h = self.plotter.renderer.GetSize() if hasattr(self.plotter.renderer, "GetSize") else (1, 1)
            aspect = (w / h) if h else 1.0
            cx, cy = (b[0] + b[2]) / 2 - o[0], (b[1] + b[3]) / 2 - o[1]
            scale = max((b[3] - b[1]) / 2, (b[2] - b[0]) / 2 / max(aspect, 1e-6), 1e-3) * 1.08
            cam.ParallelProjectionOn()
            cam.SetParallelScale(scale)
            cam.SetFocalPoint(cx, cy, self._ground_z(cx, cy))
            cam.SetPosition(cx, cy, self._top_z() + max(scale * 4, 10.0))
            cam.SetViewUp(0, 1, 0)
            self.plotter.renderer.ResetCameraClippingRange()
            self.plotter.render()
            return
        zst = self._zstats()
        zmin = zst[0] - o[2] if zst is not None else 0.0
        zmax = zst[1] - o[2] if zst is not None else 1.0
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
                "checkpoints": self.chk_cps.isChecked(), "checkpoint_labels": self.chk_cp_labels.isChecked(),
                "ortho_points": bool(getattr(self, "ortho_points", False))}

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
        if self.ok and self.surface is not None:
            self._show_points()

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
                      or (k == "rgb" and (s is None or getattr(s, "rgb", None) is None))
                      or (k == "ortho" and (s is None or getattr(s, "ortho", None) is None)))
            ms.item(i).setEnabled(ok)
            tip = ("No intensity grid for this surface" if k == "intensity" else
                   "No orthophoto for this site: Site ▸ Add Orthophoto…" if k == "ortho" else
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

    def render_soon(self):
        """Draw the scene once the events already waiting are handled (several requests: one render)."""
        if self.ok and not self._render_timer.isActive():
            self._render_timer.start()

    def _render_now(self):
        if self.ok:
            try:
                self.plotter.render()
            except RuntimeError:  # closed
                pass

    # ------------------------------------------------------------------ scene
    def update_volume(self, items, i: int) -> bool:
        """Redraw volume i alone after it changed (moved vertex, new result): the terrain, points and images
        are kept. False when the scene must be rebuilt instead (call set_scene)."""
        if not self.ok or self.surface is None or self.origin is None or self._items is None:
            return False
        if not (0 <= i < len(items)) or len(items) != len(self._items):
            return False
        from ..render3d import update_volume

        self._items = items
        update_volume(self.plotter, self.surface, items[i], i, self.origin)
        keys = list(getattr(self, "_vol_keys", []))
        if len(keys) == len(items):
            keys[i] = _volume_key(items[i])
            self._vol_keys = keys
        else:
            self._vol_keys = []
        # the points inside the computed outlines are hidden: their set changed
        self._sync_context(self.surface, items, lazy=True)
        self._draw_handles()
        self.render_soon()
        return True

    # -- what the scene was built from, so set_scene only replaces what changed (rebuilding the points, the
    # images and every volume on each change is most of a rebuild's time, and re-sends them to the graphics card)
    def _scene_style(self):
        return dict(self.style(), points=True, surface="none")

    def _context_key(self, surface, items, st, z_label):
        return (surface, tuple(it.polygon for it in items if it.visible and it.result is not None),
                tuple(st.get(k) for k in ("point_size", "round_points", "point_colour", "palette", "single_colour",
                                          "ortho_points")),
                getattr(surface, "ortho", None) if st.get("ortho_points") else None, z_label,
                getattr(surface, "display_xyz", None), getattr(surface, "display_class", None),
                getattr(surface, "display_rgb", None), getattr(surface, "display_intensity", None))

    def _sync_context(self, surface, items, lazy: bool = False, force: bool = False):
        """The point cloud actor ('context'): rebuilt only when what it shows changed (lazy: while the points
        are hidden it is only marked out of date, and rebuilt when they are shown)."""
        if not self.ok or surface is None or self.origin is None:
            return
        from ..render3d import _add_points, no_render

        st = self._scene_style()
        z_label = getattr(self, "_z_label", "")
        key = self._context_key(surface, items, st, z_label)
        if not force and _same_ctx(getattr(self, "_ctx_key", None), key):
            return
        has = surface.display_xyz is not None and len(surface.display_xyz)
        if lazy and has and not self.chk_points.isChecked():
            self._ctx_key = None  # out of date: rebuilt when the points are shown
            return
        p = self.plotter
        with no_render(p):
            p.remove_actor("context", render=False)
            if has:
                cache = getattr(self, "_pts_cache", None)
                if cache is None or getattr(self, "_pts_cache_for", None) is not surface:
                    cache = self._pts_cache = {}
                    self._pts_cache_for = surface
                _add_points(p, surface, items, self.origin, st, 1_500_000, z_label,
                            ortho=surface if st.get("ortho_points") else None, cache=cache)
        self._ctx_key = key
        self._show_points()

    def _sync_volumes(self, surface, items):
        from ..render3d import add_volume, no_render, remove_volume

        p = self.plotter
        old = list(getattr(self, "_vol_keys", []))
        new = [_volume_key(it) for it in items]
        with no_render(p):
            for i, it in enumerate(items):
                if i < len(old) and _same_volume(old[i], new[i]):
                    continue
                remove_volume(p, i)
                add_volume(p, surface, it, i, self.origin)
            for i in range(len(items), len(old)):
                remove_volume(p, i)
        self._vol_keys = new

    def set_scene(self, surface, items, focus_bounds=None, render: bool = True):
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
            self._drape_mesh = None
            self.cancel_drawing()
        cam = None if not self._framed else self.plotter.camera_position
        z_label = ""
        try:
            from ..units import units_from_crs

            z_label = units_from_crs(surface.crs).z_name
        except Exception:  # noqa: BLE001
            pass
        # The points are always built (their layer's tick just shows or hides them); the surface is drawn here
        # with the 2D symbology (set_image_layers), not by build_scene.
        st = self._scene_style()
        full = new_surface or self.origin is None or z_label != getattr(self, "_z_label", None)
        self._z_label = z_label
        if full:  # a new surface: an empty scene (background, lights), then everything is added below
            self.origin = build_scene(self.plotter, surface, [], self.origin, style=st, z_label=z_label,
                                      render=False, show_context=False)
            self._ctx_key, self._vol_keys, self._img_key, self._ds_key = None, [], None, None
            self._image_names, self._dataset_names, self._overlay_names = [], [], []
        # only what changed is replaced: the points (when the outlines hiding them or their style changed) and
        # each volume whose outline, result or display changed
        self._sync_context(surface, items)
        self._sync_volumes(surface, items)
        if new_surface or self._drape_mesh is None:
            self._drape_mesh = None
            try:
                from ..render3d import drape_mesh

                self._drape_mesh = drape_mesh(surface, self.origin)
            except Exception:  # noqa: BLE001
                self._drape_mesh = None
        self._show_points()
        if not self._framed:
            self.reset_view(focus_bounds)
            self._framed = True
        else:
            self.plotter.camera_position = cam
            self._apply_tilt()
        self._draw_checkpoints()
        if self._images_key() != getattr(self, "_img_key", None):
            self._draw_images()
        if self._datasets_key() != getattr(self, "_ds_key", None):
            self._draw_datasets()
        self._draw_overlays()
        self._draw_labels()
        self._draw_handles()
        self._draw_draft()
        if render:
            self.plotter.render()

    # ------------------------------------------------------------------ layers laid on the terrain
    def _show_points(self):
        a = self.plotter.actors.get("context") if self.ok else None
        if a is not None and self.surface is not None and self.surface.display_xyz is not None:
            a.SetVisibility(bool(self.chk_points.isChecked()))

    def set_ortho_points(self, on: bool):
        """Colour every point cloud from the site's orthophoto while it is shown (nothing is written to the
        points)."""
        on = bool(on)
        if on == self.ortho_points:
            return
        self.ortho_points = on
        if self.ok and getattr(self, "_ready", True):
            self.refresh_points()

    def refresh_points(self):
        """Draw the point clouds again (after a point edit: deleted points gone, new classes; or the
        orthophoto colouring turned on or off)."""
        if not self.ok or self.surface is None or self.origin is None:
            return
        p = self.plotter
        if self._items is not None:
            try:
                self._sync_context(self.surface, self._items, force=True)
            except Exception:  # noqa: BLE001
                pass
        self._draw_datasets()
        p.render()

    def set_points_visible(self, on: bool):
        """The Point cloud layer's tick: no rebuild."""
        self.chk_points.blockSignals(True)
        self.chk_points.setChecked(bool(on))
        self.chk_points.blockSignals(False)
        if self.ok and self.surface is not None:
            if on and getattr(self, "_ctx_key", None) is None and self._items is not None:
                self._sync_context(self.surface, self._items)  # out of date while hidden
            self._show_points()
            self._update_style_controls()
            self.plotter.render()
        self.styleChanged.emit(self.style())

    def set_image_layers(self, layers: list, render: bool = True):
        """Images laid on the terrain, bottom first: dicts of key, rgba (row 0 at the top), transform. The 2D
        symbology of the surface, what the cleanup removed, surface models, changes (as on the 2D map)."""
        self._images = list(layers)
        if self.ok and self.surface is not None and self.origin is not None:
            self._draw_images()
            if render:
                self.plotter.render()

    def _images_key(self):
        """What the draped images were built from (compared by identity: the app hands the same arrays while an
        image is unchanged)."""
        return _RefKey([self._drape_mesh, tuple(self.origin) if self.origin is not None else None]
                       + [(im.get("key"), im["rgba"], tuple(im["transform"])[:6]) for im in getattr(self, "_images", [])])

    def _draw_images(self):
        from ..render3d import drape_image

        self._img_key = self._images_key()
        p = self.plotter
        for name in getattr(self, "_image_names", []):
            p.remove_actor(name, render=False)
        self._image_names = []
        for k, im in enumerate(getattr(self, "_images", [])):
            name = f"image_{k}"
            try:
                a = drape_image(p, self._drape_mesh, self.origin, im["rgba"], im["transform"], name, offset=-1.0 - 0.5 * k)
            except Exception:  # noqa: BLE001
                a = None
            if a is not None:
                self._image_names.append(name)
        legend = getattr(self, "_legend", None)
        self.legend.setVisible(legend is not None)

    def set_datasets(self, datasets: list, render: bool = True):
        """The site's other datasets, each at its own heights: dicts of key, surface, points (show its points),
        image ((rgba, transform) of its surface drawn with the symbology, or None: no surface)."""
        self._datasets = list(datasets)
        if self.ok and self.surface is not None and self.origin is not None:
            self._draw_datasets()
            if render:
                self.plotter.render()

    def _datasets_key(self):
        st = self.style()
        return _RefKey([tuple(self.origin) if self.origin is not None else None, bool(self.ortho_points),
                        getattr(self.surface, "ortho", None) if self.ortho_points else None,
                        tuple(st.get(k) for k in ("point_size", "round_points", "point_colour", "palette",
                                                  "single_colour"))]
                       + [(ds.get("key"), ds["surface"], bool(ds.get("points")),
                           None if ds.get("image") is None else ds["image"][0],
                           None if ds.get("image") is None else tuple(ds["image"][1])[:6])
                          for ds in getattr(self, "_datasets", [])]
                       + [getattr(ds["surface"], "display_xyz", None) for ds in getattr(self, "_datasets", [])])

    def _draw_datasets(self):
        from ..render3d import _add_points, drape_image, drape_mesh

        self._ds_key = self._datasets_key()
        p = self.plotter
        for name in getattr(self, "_dataset_names", []):
            p.remove_actor(name, render=False)
        self._dataset_names = []
        cache = getattr(self, "_dataset_meshes", {})
        keep = {}
        st = dict(self.style(), points=True)
        for k, ds in enumerate(getattr(self, "_datasets", [])):
            surf = ds["surface"]
            if ds.get("image") is not None:
                key = (id(surf), tuple(self.origin))
                mesh = cache.get(key)
                if mesh is None:
                    try:
                        mesh = drape_mesh(surf, self.origin)
                    except Exception:  # noqa: BLE001
                        mesh = None
                keep[key] = mesh
                name = f"dataset_{k}_surface"
                rgba, tr = ds["image"]
                # behind the ★ surface where they coincide (offset > 0 pushes back)
                if drape_image(p, mesh, self.origin, rgba, tr, name, offset=2.0 + k) is not None:
                    self._dataset_names.append(name)
            if ds.get("points") and getattr(surf, "display_xyz", None) is not None and len(surf.display_xyz):
                name = f"dataset_{k}_points"
                try:
                    _add_points(p, surf, [], self.origin, st, 1_500_000, name=name, bar=False,
                                ortho=self.surface if self.ortho_points else None)
                    self._dataset_names.append(name)
                except Exception:  # noqa: BLE001
                    pass
        self._dataset_meshes = keep

    def set_legend(self, legend, z_unit: str = ""):
        """The colour ramp of the surface's symbology ({label, vmin, vmax, palette}) or None."""
        self._legend = legend
        if legend is None:
            self.legend.hide()
            return
        from PySide6.QtGui import QImage, QPixmap

        from ..symbology import palette_strip

        fmt = "{:,.0f}" if legend["label"] == "Intensity" or abs(legend["vmax"]) >= 1000 else "{:,.1f}"
        unit = f" {z_unit}" if legend["label"] == "Elevation" and z_unit else ""
        self.lbl_lo.setText(fmt.format(legend["vmin"]))
        self.lbl_hi.setText(fmt.format(legend["vmax"]) + unit)
        strip = palette_strip(legend["palette"], 110, 12)
        img = QImage(strip.data, strip.shape[1], strip.shape[0], strip.shape[1] * 3, QImage.Format_RGB888).copy()
        self.lbl_ramp.setPixmap(QPixmap.fromImage(img))
        self.lbl_ramp.setToolTip(legend["label"])
        self.legend.show()

    def set_labels(self, labels: list, render: bool = True):
        """Text laid over the terrain, as on the 2D map: [(key, x, y, text)]."""
        self._labels = list(labels)
        if self.ok and self.surface is not None and self.origin is not None:
            self._draw_labels()
            if render:
                self.plotter.render()

    def _draw_labels(self):
        p = self.plotter
        p.remove_actor("labels", render=False)
        labs = getattr(self, "_labels", [])
        if not labs:
            return
        s = self.surface
        xs = np.array([b[1] for b in labs], float)
        ys = np.array([b[2] for b in labs], float)
        zs = s.sample_fast(xs, ys)
        zs = np.where(np.isfinite(zs), zs, self._zmean())
        pts = np.c_[xs, ys, zs] - self.origin
        try:
            p.add_point_labels(pts, [b[3] for b in labs], name="labels", font_size=11, text_color="white",
                               shape_color="black", shape_opacity=0.55, show_points=False, always_visible=True,
                               render=False, pickable=False)
        except TypeError:  # older PyVista
            p.add_point_labels(pts, [b[3] for b in labs], name="labels", font_size=11, text_color="white",
                               shape_color="black", shape_opacity=0.55, show_points=False, always_visible=True)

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
        self._ctx_key, self._vol_keys, self._img_key, self._ds_key = None, [], None, None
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
        zst = self._zstats()  # the whole grid's range: once per surface, not per mouse move
        if zst is None:
            return None
        zmin, zmax = zst[0], zst[1]
        lo = np.array([x0, y0, zmin])
        hi = np.array([x1, y1, zmax])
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
    # The same tools as the 2D map: kind -> (colour, closed?, minimum points)
    DRAW_KINDS = {"volume": ("#ffd400", True, 3), "exclusion": ("#c77dff", True, 3),
                  "measure_line": ("#4fd1ff", False, 2), "measure_area": ("#4fd1ff", True, 3),
                  "measure_point": ("#4fd1ff", False, 1), "section": ("#ff9f43", False, 2),
                  "select": ("#ff4fa3", True, 3), "select_box": ("#ff4fa3", True, 2),
                  "lasso": ("#ff4fa3", True, 3)}
    HINTS = {
        "volume": "Volume: click points on the surface",
        "exclusion": "Exclusion area: click around the vehicle or object, a little outside it",
        "section": "Cross-section: click points along the line",
        "measure_line": "Measure distance: click points",
        "measure_area": "Measure area: click corners",
        "measure_point": "Spot elevations: click points · Enter or Esc when done",
        "select": "Edit points: click around the points",
        "select_box": "Edit points: click two opposite corners of the box",
        "lasso": "Select points: click corners anywhere on the screen (every point inside is taken, through the "
                 "whole depth)",
    }

    def start_drawing(self, kind: str = "volume", continuous: bool = False):
        """Click points on the surface. continuous: start again after each one is finished (measuring)."""
        if not self.ok or self.surface is None:
            return
        if not isinstance(kind, str) or kind not in self.DRAW_KINDS:  # the button's clicked(bool)
            kind = "volume"
        self.draw_kind = kind
        self.continuous = continuous
        self.drawing = True
        self.draft = []
        self.btn_draw.setEnabled(False)
        tail = "" if kind in ("measure_point", "select_box") else \
            " · double-click / right-click / Enter to finish · Backspace undo"
        self.hint.setText(self.HINTS[kind] + tail + " · Esc cancel · drag to rotate")
        self.hint.show()
        self.plotter.setFocus()
        self.plotter.setCursor(Qt.CrossCursor)
        self._draw_draft()
        self.plotter.render()
        self.drawingChanged.emit(True)

    def cancel_drawing(self):
        was = getattr(self, "drawing", False)
        kind = getattr(self, "draw_kind", "volume")
        self.drawing = False
        self.draft = []
        self._lasso = []
        if not self.ok:
            return
        self._draw_lasso()
        self.btn_draw.setEnabled(True)
        self.hint.setText("")
        self.hint.hide()
        self.plotter.unsetCursor()
        self._draw_draft()
        self.plotter.render()
        if was:
            self.drawingChanged.emit(False)
            if kind.startswith("measure"):
                self.measureEnded.emit()

    def _finish(self):
        kind = getattr(self, "draw_kind", "volume")
        need = self.DRAW_KINDS[kind][2]
        if kind == "lasso":
            if len(self._lasso) < 3:
                return
            region = self.screen_region(np.array(self._lasso))
            self._lasso = []
            self.cancel_drawing()
            self.lassoFinished.emit(region)
            return
        if len(self.draft) < need:
            if kind == "volume":
                self.statusMessage.emit("A volume needs at least 3 points.")
            return
        xy = np.array([p[:2] for p in self.draft])
        if kind == "select_box":
            (x0, y0), (x1, y1) = xy[0], xy[-1]
            if abs(x1 - x0) < 1e-9 or abs(y1 - y0) < 1e-9:
                self.draft = self.draft[:1]
                return
            xy = np.array([[min(x0, x1), min(y0, y1)], [max(x0, x1), min(y0, y1)],
                           [max(x0, x1), max(y0, y1)], [min(x0, x1), max(y0, y1)]])
        if self.continuous:  # stay in the tool for the next one
            self.draft = []
            self._draw_draft()
            self.plotter.render()
        else:
            self.drawing = False  # leave the tool, then hand over the result
            self.draft = []
            self.btn_draw.setEnabled(True)
            self.hint.setText("")
            self.plotter.unsetCursor()
            self._draw_draft()
            self.plotter.render()
            self.drawingChanged.emit(False)
        if kind.startswith("measure"):
            self.measureChanged.emit(kind, xy, True)
        if kind == "volume":
            self.polygonFinished.emit(xy)
        else:
            self.drawFinished.emit(kind, xy)

    def undo_draft_point(self) -> bool:
        if self.drawing and self.draw_kind == "lasso" and self._lasso:
            self._lasso.pop()
            self._draw_lasso()
            self.plotter.render()
            return True
        if self.drawing and self.draft:
            self.draft.pop()
            self._draft_changed()
            return True
        return False

    def _draft_changed(self, cursor=None):
        self._draw_draft(cursor)
        self.plotter.render()
        kind = getattr(self, "draw_kind", "volume")
        if kind.startswith("measure") and self.draft:
            pts = [p[:2] for p in self.draft] + ([cursor[:2]] if cursor is not None and kind != "measure_point"
                                                  else [])
            self.measureChanged.emit(kind, np.array(pts), False)

    def _event_xy(self):
        return self.plotter.iren.interactor.GetEventPosition()

    def _on_left_press(self, iren, _evt):
        double = iren.GetRepeatCount() >= 1
        self._press = (self._event_xy(), "left", double)
        if self.drawing and double:
            self._press = None
            if self.draw_kind not in ("measure_point", "select_box"):
                self._finish()
            return
        if not self.drawing and not double and self._start_vertex_drag(*self._event_xy()):
            self._press = None

    def _on_right_press(self, _iren, _evt):
        self._press = (self._event_xy(), "right", False)

    def _on_release(self):
        if self._vdrag is not None:
            self._end_vertex_drag()
            return
        if self._press is None:
            return
        (px, py), button, double = self._press
        self._press = None
        x, y = self._event_xy()
        if abs(x - px) > CLICK_TOL_PX or abs(y - py) > CLICK_TOL_PX:
            return  # it was a drag (rotate / pan / zoom), not a click
        if self.drawing:
            self.click(x, y, button)
        else:
            self._plain_click(x, y, button, double)

    # ------------------------------------------------------------------ editing outlines
    # The outlines (volumes, exclusion areas) live in the 2D map, which holds the editing rules (undo, recompute);
    # here they are edited on the terrain: drag a vertex, drag a midpoint handle to add one, Ctrl / Alt+click or
    # right-click a vertex to delete it, double-click an edge to add a vertex there.
    def _to_display(self, xy):
        """Display pixels (N, 2) of map points laid on the terrain."""
        xy = np.asarray(xy, float).reshape(-1, 2)
        s = self.surface
        z = s.sample_fast(xy[:, 0], xy[:, 1])
        z = np.where(np.isfinite(z), z, self._zmean())
        pts = np.c_[xy - self.origin[:2], z - self.origin[2], np.ones(len(xy))]
        ren = self.plotter.renderer
        cam = ren.GetActiveCamera()
        m = cam.GetCompositeProjectionTransformMatrix(ren.GetTiledAspectRatio(), -1, 1)
        mat = np.array([[m.GetElement(i, j) for j in range(4)] for i in range(4)])
        q = pts @ mat.T
        q = q[:, :3] / np.where(np.abs(q[:, 3:4]) > 1e-12, q[:, 3:4], 1e-12)
        (w, h), (ox, oy) = self._viewport()
        return np.c_[(q[:, 0] + 1) / 2 * w + ox, (q[:, 1] + 1) / 2 * h + oy]

    def _handle_at(self, x, y):
        """("vertex", k) or ("mid", edge) of the editable outline under display pixel x, y, or None."""
        ed = self.editor
        h = ed.edit_handles() if ed is not None and self.surface is not None and self.origin is not None else None
        if h is None:
            return None
        xy = h["xy"]
        d = np.hypot(*(self._to_display(xy) - [x, y]).T)
        k = int(np.argmin(d))
        if d[k] <= PICK_PX:
            return "vertex", k
        mids = (xy + np.roll(xy, -1, axis=0)) / 2
        d = np.hypot(*(self._to_display(mids) - [x, y]).T)
        k = int(np.argmin(d))
        return ("mid", k) if d[k] <= PICK_PX else None

    def _edge_at(self, x, y):
        """Edge index of the editable outline under display pixel x, y, or None."""
        ed = self.editor
        h = ed.edit_handles() if ed is not None else None
        if h is None:
            return None
        a = self._to_display(h["xy"])
        b = np.roll(a, -1, axis=0)
        ab = b - a
        t = np.clip(((x - a[:, 0]) * ab[:, 0] + (y - a[:, 1]) * ab[:, 1]) / np.maximum((ab ** 2).sum(1), 1e-9), 0, 1)
        q = a + t[:, None] * ab
        d = np.hypot(q[:, 0] - x, q[:, 1] - y)
        k = int(np.argmin(d))
        return k if d[k] <= PICK_PX else None

    def _start_vertex_drag(self, x, y) -> bool:
        hit = self._handle_at(x, y)
        if hit is None:
            return False
        ed = self.editor
        target = ed._target()
        what, k = hit
        if what == "mid":
            xy = ed.edit_handles()["xy"]
            mid = tuple((xy[k] + xy[(k + 1) % len(xy)]) / 2)
            ed._edit_started(target, "Insert vertex")
            k = ed.insert_vertex(k, mid, notify_start=False)
        self._vdrag = [target, k, what == "mid"]
        from vtkmodules.vtkInteractionStyle import vtkInteractorStyleUser

        self._style_backup = self.plotter.iren.interactor.GetInteractorStyle()
        self.plotter.iren.interactor.SetInteractorStyle(vtkInteractorStyleUser())  # no camera move while dragging
        return True

    def _drag_vertex_to(self, x, y):
        pt = self.pick(x, y)
        if pt is None:
            return
        ed = self.editor
        target, k, started = self._vdrag
        if not started:
            ed._edit_started(target, "Move vertex")
            self._vdrag[2] = True
        xy = ed.edit_handles()["xy"].copy()
        xy[k] = pt[:2]
        ed._set_polygon(target, xy)
        self._draw_handles(outline=True)
        self.render_soon()  # mouse moves that arrived meanwhile are drawn together

    def _end_vertex_drag(self):
        target, _k, started = self._vdrag
        self._vdrag = None
        self.plotter.iren.interactor.SetInteractorStyle(self._style_backup)
        self._style_backup = None
        if started:
            self.editor.refresh()
            self.editor._edited(target)  # the app recomputes the volume (or the exclusion)

    def _plain_click(self, x, y, button, double):
        """A click while not drawing: select a volume; vertex, edge and exclusion actions as on the map."""
        ed = self.editor
        pt = self.pick(x, y)
        if ed is None or pt is None:
            if button == "right":
                self.contextRequested.emit()
            return
        mx, my = float(pt[0]), float(pt[1])
        hit = self._handle_at(x, y)
        vk = hit[1] if hit is not None and hit[0] == "vertex" else None
        if button == "right":
            if vk is not None:
                ed._vertex_menu(vk)
            else:
                e = ed.exclusion_at(mx, my)
                if e is not None:
                    ed._exclusion_menu(e)
                else:
                    self.contextRequested.emit()
            return
        from PySide6.QtWidgets import QApplication

        mods = QApplication.keyboardModifiers()
        if vk is not None and mods & (Qt.ControlModifier | Qt.AltModifier):
            ed.delete_vertex(vk)
            return
        if double:
            edge = self._edge_at(x, y)
            if edge is not None and vk is None:
                target = ed._target()
                ed.insert_vertex(edge, (mx, my))
                ed.refresh()
                ed._edited(target)
                return
            e = ed.exclusion_at(mx, my)
            if e is not None and e != ed.edit_excl:
                ed.edit_exclusion(e)
            return
        if ed.edit_excl >= 0 and hit is None and self._edge_at(x, y) is None and ed.exclusion_at(mx, my) != \
                ed.edit_excl:
            ed.stop_exclusion_edit()  # a click away from the outline being edited ends the edit
            return
        i = ed.volume_at(mx, my)
        if i >= 0:
            self.volumeClicked.emit(i)

    def _draw_handles(self, outline: bool = False):
        """The editable outline's vertex handles (and, while dragging, the outline itself)."""
        if not self.ok:
            return
        p = self.plotter
        ed = self.editor
        h = ed.edit_handles() if ed is not None and self.surface is not None and self.origin is not None else None
        keep = h is not None and getattr(self, "_handle_colour", None) == h["colour"]
        for name in ("edit_vertices", "edit_mids") if not keep else ():
            p.remove_actor(name, render=False)
        p.remove_actor("edit_outline", render=False)
        if h is None:
            return
        s = self.surface
        xy = h["xy"]
        mids = (xy + np.roll(xy, -1, axis=0)) / 2
        lift = self._lift()
        zmean = self._zmean()

        def on_terrain(q):
            z = s.sample_fast(q[:, 0], q[:, 1])
            z = np.where(np.isfinite(z), z, zmean)
            return np.c_[q, z + lift] - self.origin

        pv_, pm = on_terrain(xy), on_terrain(mids)
        # while a vertex is dragged the handles keep their count: move the points of the actors already there
        # instead of building new ones on every mouse move
        if not (self._move_points("edit_vertices", pv_) and self._move_points("edit_mids", pm)):
            for name in ("edit_vertices", "edit_mids"):
                p.remove_actor(name, render=False)
            _lines_forward(p.add_mesh(pv.PolyData(pv_), color=h["colour"], point_size=DRAFT_POINT_PX + 2,
                                      render_points_as_spheres=True, ambient=0.6, name="edit_vertices", render=False,
                                      pickable=False), -10.0)
            _lines_forward(p.add_mesh(pv.PolyData(pm), color="#ffffff", point_size=DRAFT_POINT_PX - 2,
                                      render_points_as_spheres=True, ambient=0.6, opacity=0.8, name="edit_mids",
                                      render=False, pickable=False), -10.0)
            self._handle_colour = h["colour"]
        if outline:
            ring = np.vstack([xy, xy[:1]])
            line = pv.lines_from_points(self._drape(on_terrain(ring) + self.origin - [0, 0, lift]) - self.origin)
            _lines_forward(p.add_mesh(line, color="#ffffff", line_width=4, name="edit_outline", render=False,
                                      pickable=False), -10.0)

    def _move_points(self, name: str, pts) -> bool:
        """Give the points-only actor `name` new positions (the same number of points). False when it isn't
        there or has another number of points (then it is built anew)."""
        a = self.plotter.actors.get(name)
        if a is None:
            return False
        try:
            ds = a.mapper.dataset
        except AttributeError:
            return False
        if ds is None or ds.n_points != len(pts):
            return False
        ds.points = np.asarray(pts, dtype=ds.points.dtype)
        return True

    def screen_region(self, polygon_px):
        """The camera now and a polygon in display pixels, as a pcedit.ScreenRegion."""
        from ..pcedit import ScreenRegion

        ren = self.plotter.renderer
        cam = ren.GetActiveCamera()
        m = cam.GetCompositeProjectionTransformMatrix(ren.GetTiledAspectRatio(), -1, 1)
        mat = np.array([[m.GetElement(i, j) for j in range(4)] for i in range(4)])
        size, offset = self._viewport()
        return ScreenRegion(mat, np.array(self.origin, float), size, offset, np.asarray(polygon_px, float))

    def _viewport(self):
        """The scene's viewport in display pixels: (width, height), (x, y) of its corner."""
        ren = self.plotter.renderer
        size, offset = tuple(ren.GetSize()), tuple(ren.GetOrigin())
        if not size[0] or not size[1]:  # no window drawn yet (e.g. off screen): the widget's size
            vp = ren.GetViewport()
            ws = self.plotter.window_size
            size = (max(1, int(ws[0] * (vp[2] - vp[0]))), max(1, int(ws[1] * (vp[3] - vp[1]))))
        return size, offset

    def _draw_lasso(self, cursor=None):
        """The polygon being drawn on the screen (a flat outline in front of everything)."""
        if not self.ok:
            return
        import vtk

        ren = self.plotter.renderer
        old = getattr(self, "_lasso_actor", None)
        if old is not None:
            ren.RemoveViewProp(old)
            self._lasso_actor = None
        pts = list(getattr(self, "_lasso", []))
        if not pts:
            return
        if cursor is not None:
            pts.append(tuple(cursor))
        pts.append(pts[0])
        vp = vtk.vtkPoints()
        for x, y in pts:
            vp.InsertNextPoint(float(x), float(y), 0.0)
        line = vtk.vtkPolyLine()
        line.GetPointIds().SetNumberOfIds(len(pts))
        for i in range(len(pts)):
            line.GetPointIds().SetId(i, i)
        cells = vtk.vtkCellArray()
        cells.InsertNextCell(line)
        verts = vtk.vtkCellArray()
        for i in range(len(pts) - 1):
            verts.InsertNextCell(1)
            verts.InsertCellPoint(i)
        poly = vtk.vtkPolyData()
        poly.SetPoints(vp)
        poly.SetLines(cells)
        poly.SetVerts(verts)
        mapper = vtk.vtkPolyDataMapper2D()
        mapper.SetInputData(poly)
        actor = vtk.vtkActor2D()
        actor.SetMapper(mapper)
        prop = actor.GetProperty()
        prop.SetColor(1.0, 0.31, 0.64)
        prop.SetLineWidth(2.5)
        prop.SetPointSize(7)
        ren.AddViewProp(actor)
        self._lasso_actor = actor

    def set_highlight(self, xyz):
        """Selected points (map XYZ, N x 3), drawn pink and a little larger; None to clear."""
        if not self.ok:
            return
        p = self.plotter
        p.remove_actor("selected_points", render=False)
        if xyz is not None and len(xyz) and self.origin is not None:
            size = float(self.spin_size.value()) + 2
            _lines_forward(p.add_mesh(pv.PolyData(np.asarray(xyz, float) - self.origin), color="#ff4fa3",
                                      point_size=size, render_points_as_spheres=False, lighting=False,
                                      name="selected_points", render=False, pickable=False), -10.0)
        p.render()

    def set_marker(self, xy):
        """The cross-section profile's cursor position on the terrain (None: hide)."""
        if not self.ok or self.surface is None or self.origin is None:
            return
        p = self.plotter
        p.remove_actor("section_marker", render=False)
        if xy is not None:
            z = self.surface.sample_fast([xy[0]], [xy[1]])[0]
            if np.isfinite(z):
                pt = np.array([[xy[0], xy[1], z]]) - self.origin
                _lines_forward(p.add_mesh(pv.PolyData(pt), color="#ff9f43", point_size=DRAFT_POINT_PX + 5,
                                          render_points_as_spheres=True, ambient=0.6, name="section_marker",
                                          render=False, pickable=False), -10.0)
        p.render()

    def refresh_handles(self):
        if self.ok and self.surface is not None and self.origin is not None:
            self._draw_handles()
            self.plotter.render()

    def click(self, x, y, button: str = "left"):
        """A click at display pixel (x, y) while drawing."""
        if button == "right":
            self._finish()
            return
        if self.draw_kind == "lasso":  # anywhere on the screen
            self._lasso.append((float(x), float(y)))
            self._draw_lasso()
            self.plotter.render()
            return
        pt = self.pick(x, y)
        if pt is None:
            self.statusMessage.emit("No surface under the cursor.")
            return
        self.add_point(pt)

    def add_point(self, pt):
        """Add a clicked surface point (x, y, z) to what is being drawn."""
        self.draft.append(np.asarray(pt, float))
        self._draft_changed()
        if self.draw_kind == "select_box" and len(self.draft) >= 2:
            self._finish()

    def _on_move(self, _iren, _evt):
        if self._vdrag is not None:
            self._drag_vertex_to(*self._event_xy())
            return
        if self.drawing and self.draw_kind == "lasso" and self._lasso and self._press is None:
            self._draw_lasso(self._event_xy())
            self.plotter.render()
        if self._press is not None or self.surface is None:
            return
        now = time.perf_counter()
        if now - self._last_move < 0.03:  # ~30 Hz rubber band / readout
            return
        self._last_move = now
        x, y = self._event_xy()
        pt = self.pick(x, y)
        if pt is not None:
            self.cursorMoved.emit(float(pt[0]), float(pt[1]))
        if self.drawing and self.draft and pt is not None and self.draw_kind != "measure_point":
            self._draft_changed(cursor=pt)
        elif not self.drawing and self.editor is not None:
            hit = self._handle_at(x, y)
            shape = None if hit is None else (Qt.SizeAllCursor if hit[0] == "vertex" else Qt.PointingHandCursor)
            if shape != getattr(self, "_hover_shape", None):
                self._hover_shape = shape
                if shape is None:
                    self.plotter.unsetCursor()
                else:
                    self.plotter.setCursor(shape)

    def _on_key(self, iren, _evt):
        if not self.drawing:
            ed = self.editor
            key = iren.GetKeySym()
            if ed is not None and ed.edit_excl >= 0 and key in ("Escape", "Return", "KP_Enter"):
                ed.stop_exclusion_edit()
            elif key in ("Delete", "Escape"):
                self.keyPressed.emit(key)
            return
        key = iren.GetKeySym()
        if key in ("Return", "KP_Enter"):
            if self.draw_kind == "measure_point":
                self.continuous = False
                self.cancel_drawing()
            else:
                self._finish()
        elif key == "Escape":
            self.continuous = False
            self.cancel_drawing()
            self.plotter.render()
        elif key == "BackSpace" and self.draw_kind == "lasso" and self._lasso:
            self.undo_draft_point()
        elif key == "BackSpace" and self.draft:
            self.draft.pop()
            self._draft_changed()

    def _drape(self, pts):
        """Densify a 3D polyline and lay it on the terrain (slightly lifted so it stays visible)."""
        s = self.surface
        lift = self._lift()  # clear of the triangulated meshes on steep faces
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
        if not self.drawing or not self.draft or self.origin is None:
            return
        kind = getattr(self, "draw_kind", "volume")
        colour, closed, _n = self.DRAW_KINDS[kind]
        if kind == "select_box":
            a = self.draft[0]
            b = cursor if cursor is not None else (self.draft[1] if len(self.draft) > 1 else None)
            pts = [] if b is None else [a, np.array([b[0], a[1], a[2]]), b, np.array([a[0], b[1], a[2]]), a]
        elif kind == "measure_point":
            pts = []
        else:
            pts = list(self.draft) + ([cursor] if cursor is not None else [])
            if closed and len(pts) >= 3:
                pts = pts + [self.draft[0]]
        if len(pts) >= 2:
            line = pv.lines_from_points(self._drape(np.array(pts, float)) - self.origin)
            _lines_forward(p.add_mesh(line, color=colour, line_width=3, name="draft_line", render=False,
                                      pickable=False), -8.0)
        # the clicked points: small dots of a fixed size on screen (a world-sized sphere looked huge zoomed in)
        verts = pv.PolyData(np.array(self.draft) - self.origin)
        p.add_mesh(verts, color=colour, point_size=DRAFT_POINT_PX + (3 if kind == "measure_point" else 0),
                   render_points_as_spheres=True, ambient=0.5, name="draft_pts", render=False, pickable=False)

    # ------------------------------------------------------------------ overlays
    def set_overlays(self, overlays: list, render: bool = True):
        """Lines laid on the terrain, the same as on the 2D map: exclusion areas, cross-sections, the measurement,
        the point selection, contours. Each: dict(key, xy (N, 2) or a list of them, closed, colour, width,
        points (draw dots), z (a fixed elevation instead of the terrain)), or dict(key, xyz [list of (N, 3)],
        colour, width) for lines that carry their own elevations (contours)."""
        self._overlays = list(overlays)
        if self.ok and self.surface is not None and self.origin is not None:
            self._draw_overlays()
            if render:
                self.plotter.render()

    def _draw_overlays(self):
        p = self.plotter
        for name in getattr(self, "_overlay_names", []):
            p.remove_actor(name, render=False)
        self._overlay_names = []
        s = self.surface
        lift = self._lift()  # clear of the triangulated meshes on steep faces
        zmean = self._zmean()
        for k, ov in enumerate(getattr(self, "_overlays", [])):
            if "xyz" in ov:  # lines with their own elevations (contours)
                polys = [np.asarray(q, float) + np.array([0, 0, lift]) - self.origin for q in ov["xyz"] if len(q) >= 2]
                ov = dict(ov, xy=[])
            else:
                polys = []
            parts = ov["xy"] if isinstance(ov["xy"], (list, tuple)) else [ov["xy"]]
            for xy in parts:
                xy = np.asarray(xy, float)
                if len(xy) < 1:
                    continue
                if ov.get("closed") and len(xy) >= 3 and not np.allclose(xy[0], xy[-1]):
                    xy = np.vstack([xy, xy[:1]])
                if ov.get("z") is not None:
                    pts3 = np.c_[xy, np.full(len(xy), float(ov["z"]) + lift)]
                else:
                    zz = s.sample_fast(xy[:, 0], xy[:, 1])
                    pts3 = np.c_[xy, np.where(np.isfinite(zz), zz, zmean)]
                    if len(pts3) >= 2:
                        pts3 = self._drape(pts3)
                    else:
                        pts3[:, 2] += lift
                polys.append(pts3 - self.origin)
            if not polys:
                continue
            name = f"overlay_{k}"
            if ov.get("points"):  # spot elevations: dots
                act = p.add_mesh(pv.PolyData(np.vstack(polys)), color=ov["colour"], point_size=DRAFT_POINT_PX + 3,
                                 render_points_as_spheres=True, ambient=0.5, name=name, render=False, pickable=False)
            else:
                mesh = pv.MultiBlock([pv.lines_from_points(q) for q in polys if len(q) >= 2]).combine()
                if mesh is None or mesh.n_points == 0:
                    continue
                act = p.add_mesh(mesh, color=ov["colour"], line_width=ov.get("width", 2.5), name=name, render=False,
                                 pickable=False)
            _lines_forward(act, -8.0)  # in front of the volumes' cut / fill meshes it lies on
            self._overlay_names.append(name)

    # ------------------------------------------------------------------ one viewer with the 2D map
    def focus_xy(self):
        """Map x/y the camera looks at."""
        if not self.ok or self.origin is None:
            return None
        cam = self.plotter.renderer.GetActiveCamera()
        f = np.array(cam.GetFocalPoint()) + self.origin
        return float(f[0]), float(f[1])

    def center_on(self, x, y):
        """Slide the camera (same angle and distance) to look at map x/y."""
        if not self.ok or self.origin is None:
            return
        cam = self.plotter.renderer.GetActiveCamera()
        f = np.array(cam.GetFocalPoint())
        d = np.array([x - self.origin[0] - f[0], y - self.origin[1] - f[1], 0.0])
        cam.SetFocalPoint(*(f + d))
        cam.SetPosition(*(np.array(cam.GetPosition()) + d))
        self.plotter.renderer.ResetCameraClippingRange()
        self.plotter.render()
