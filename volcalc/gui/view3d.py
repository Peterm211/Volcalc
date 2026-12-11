"""3D view tab (Qt): an interactive VTK view of the scene built by volcalc.render3d."""
from __future__ import annotations

import os
import platform
import traceback

import numpy as np

# pyvistaqt goes through qtpy, which picks the *first* Qt binding it finds. If PyQt5/PyQt6 is
# also installed it can pick that one, and the 3D widget then can't live in our PySide6 window.
os.environ.setdefault("QT_API", "pyside6")

from ..render3d import (IMPORT_ERROR, _base_mesh, _grid_mesh, _pull_forward, _sample_grid,  # noqa: E402,F401
                        _with_normals, build_scene, pv, scene_origin)

LAST_ERROR = ""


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
        w = QtInteractor(parent)
        w.enable_trackball_style()
        w.add_axes()
        return w
    except Exception as e:  # noqa: BLE001 - usually no usable OpenGL context
        LAST_ERROR = f"creating the OpenGL view failed: {e!r}\n\n{traceback.format_exc(limit=3)}"
        return None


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
from PySide6.QtWidgets import (QCheckBox, QHBoxLayout, QLabel, QPushButton, QSpinBox,  # noqa: E402
                               QVBoxLayout, QWidget)

DEFAULT_TILT = 35  # degrees above the horizon
CLICK_TOL_PX = 4  # a left press/release closer than this is a click (vertex), farther is a rotate


class View3DPanel(QWidget):
    """3D tab: toolbar + VTK view. Upright camera with lockable tilt; click-to-draw perimeters."""

    polygonFinished = Signal(object)  # (N, 2) ndarray of map XY
    drawingChanged = Signal(bool)
    statusMessage = Signal(str)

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
            return
        lay.addWidget(self.plotter, 1)
        self.surface = None
        self.origin = None
        self.drawing = False
        self.draft: list[np.ndarray] = []  # absolute XYZ
        self._press = None
        self._last_move = 0.0
        self._framed = False
        self._setup_interaction()
        self.chk_lock.toggled.connect(lambda on: (self.spin_tilt.setEnabled(True), self._apply_tilt(force=on)))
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

    # ------------------------------------------------------------------ scene
    def set_scene(self, surface, items, focus_bounds=None):
        if not self.ok:
            return
        new_surface = surface is not self.surface
        self.surface = surface
        if new_surface:
            self.origin = None
            self._framed = False
            self.cancel_drawing()
        cam = None if not self._framed else self.plotter.camera_position
        self.origin = build_scene(self.plotter, surface, items, self.origin)
        if not self._framed:
            self.reset_view(focus_bounds)
            self._framed = True
        else:
            self.plotter.camera_position = cam
            self._apply_tilt()
        self._draw_draft()
        self.plotter.render()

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
        span = max(self.surface.bounds[2] - self.surface.bounds[0], self.surface.bounds[3] - self.surface.bounds[1])
        verts = pv.PolyData(np.array(self.draft) - self.origin)
        p.add_mesh(verts.glyph(geom=pv.Sphere(radius=span * 0.006), scale=False, orient=False),
                   color="#ffd400", name="draft_pts", render=False, pickable=False)
