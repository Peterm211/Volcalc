"""VolCalc desktop app (PySide6)."""
from __future__ import annotations

import json
import os
import sys
import traceback
from dataclasses import asdict, dataclass, field, replace
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, QSettings, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDockWidget, QFileDialog, QHBoxLayout, QHeaderView,
                               QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)
from shapely.geometry import Polygon

from ..base import BASE_LABELS, BaseMethod
from ..io_vector import read_polygons, write_results_csv, write_results_geojson
from .. import __version__
from ..cache import (cache_path_for, fingerprint, fingerprints_match, load_surface_cache, read_cache_meta,
                     save_surface_cache, usable_cache)
from ..project import (PROJECT_EXT, Project, ProjectVolume, changed_since_save, load_project, result_record,
                       save_project)
from ..surface import POINT_CLOUD_EXT, load_surface
from ..units import DEFAULT_VOLUME_UNITS, VOLUME_UNITS, units_from_crs
from ..volume import VolumeResult, VolumeSettings, compute_volume, write_dz_geotiff
from . import view3d
from .load_dialog import PointCloudDialog
from .map_view import MapView
from ..display import DisplaySettings, display_from_dict
from .settings_dialog import VolumeSettingsDialog


@dataclass
class VolumeItem:
    name: str
    polygon: Polygon
    settings: VolumeSettings = field(default_factory=VolumeSettings)
    display: DisplaySettings = field(default_factory=DisplaySettings)
    result: Optional[VolumeResult] = None
    visible: bool = True
    last_result: Optional[dict] = None  # record from the project file (kept if never recomputed)


MAX_RECENT = 8
MAX_UNDO = 100


class _Signals(QObject):
    progress = Signal(str, float)
    done = Signal(object)
    failed = Signal(str)


class LoadTask(QRunnable):
    def __init__(self, path, kwargs, loader=None):
        super().__init__()
        self.path, self.kwargs, self.loader = path, kwargs, loader
        self.sig = _Signals()

    @Slot()
    def run(self):
        try:
            prog = lambda m, f: self.sig.progress.emit(m, f)  # noqa: E731
            s = self.loader(prog) if self.loader else load_surface(self.path, progress=prog, **self.kwargs)
            self.sig.done.emit(s)
        except Exception as e:  # noqa: BLE001
            self.sig.failed.emit(f"{e}\n\n{traceback.format_exc()}")


RESULT_ROWS = ["Cut volume (above base)", "Fill volume (below base)", "Total volume (cut − fill)",
               "2D area", "Base surface", "Base elevation (min / mean / max)", "Perimeter misfit (mean / RMSE)",
               "Sensitivity per unit base shift", "Uncertainty (σz)", "Voids interpolated", "Cell size"]


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("VolCalc — LiDAR / DEM Volume Estimation")
        self.resize(1500, 900)
        self.surface = None
        self.items: list[VolumeItem] = []
        self.pool = QThreadPool.globalInstance()
        self._3d_ready = False
        self.project_path: Optional[str] = None
        self.dirty = False
        self.surface_path: Optional[str] = None
        self.surface_kwargs: dict = {}
        self._pending: Optional[dict] = None  # project state to apply once its surface has loaded
        self._view3d_state: Optional[dict] = None
        self.report_meta: Optional[dict] = None  # report fields saved with the project
        self._unresolved_surface: Optional[str] = None  # project surface that could not be found
        self.surface_fp: Optional[dict] = None  # identity of the loaded surface file + options (for the cache)
        self._undo: list = []  # [(label, snapshot)]
        self._redo: list = []
        saved = QSettings("VolCalc", "VolCalc").value("volume_units", None)
        if isinstance(saved, str):
            saved = [saved] if saved else []
        self.volume_units = [k for k in (saved if saved is not None else DEFAULT_VOLUME_UNITS) if k in VOLUME_UNITS]

        # central tabs: 2D map + 3D view
        self.tabs = QTabWidget()
        self.map = MapView()
        self.tabs.addTab(self.map, "2D Map")
        self.view3d_host = QWidget()
        QVBoxLayout(self.view3d_host).setContentsMargins(0, 0, 0, 0)
        self.view3d = None  # View3DPanel, created the first time the tab is shown
        self.tabs.addTab(self.view3d_host, "3D View")
        self.tabs.currentChanged.connect(self._tab_changed)
        self.setCentralWidget(self.tabs)

        # right dock: volumes + results
        dock = QDockWidget("Volumes", self)
        dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        panel = QWidget()
        pl = QVBoxLayout(panel)
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.currentRowChanged.connect(self._selection_changed)
        self.list.itemChanged.connect(self._item_changed)
        self.list.itemDoubleClicked.connect(lambda *_: self.edit_settings())
        # rename: F2, or click the name of the already-selected volume (double-click opens Settings)
        self.list.setEditTriggers(QAbstractItemView.EditKeyPressed | QAbstractItemView.SelectedClicked)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self._list_menu)
        pl.addWidget(self.list, 2)
        row1 = QHBoxLayout()
        self.btn_new = QPushButton("New Volume")
        self.btn_new.setToolTip("Click vertices on the map; double-click, right-click or Enter to close.\n"
                                "Backspace removes the last vertex, Esc cancels.")
        self.btn_new.clicked.connect(self.new_volume)
        self.btn_settings = QPushButton("Settings…")
        self.btn_settings.clicked.connect(self.edit_settings)
        self.btn_del = QPushButton("Delete")
        self.btn_del.clicked.connect(self.delete_volume)
        for b in (self.btn_new, self.btn_settings, self.btn_del):
            row1.addWidget(b)
        pl.addLayout(row1)
        row2 = QHBoxLayout()
        self.btn_compute = QPushButton("Compute")
        self.btn_compute.clicked.connect(lambda: self.compute(self.list.currentRow()))
        self.btn_all = QPushButton("Compute All")
        self.btn_all.clicked.connect(self.compute_all)
        row2.addWidget(self.btn_compute)
        row2.addWidget(self.btn_all)
        pl.addLayout(row2)
        self.result_title = QLabel("<b>Results</b>")
        pl.addWidget(self.result_title)
        self.table = QTableWidget(len(RESULT_ROWS), 3)
        self._set_table_columns()
        self.table.setVerticalHeaderLabels(RESULT_ROWS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        pl.addWidget(self.table, 3)
        self.warn = QLabel("")
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("color:#c77700")
        pl.addWidget(self.warn)
        self.surface_info = QLabel("No surface loaded. File ▸ Open Point Cloud / DEM… or File ▸ Open Project…")
        self.surface_info.setWordWrap(True)
        self.surface_info.setStyleSheet("color:#666")
        pl.addWidget(self.surface_info)
        panel.setMinimumWidth(470)
        dock.setWidget(panel)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)

        # status bar
        self.cursor_label = QLabel("")
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.cursor_label)
        self.statusBar().addPermanentWidget(self.progress)
        self.map.cursorInfo.connect(self.cursor_label.setText)
        self.map.polygonFinished.connect(self._polygon_drawn)
        self.map.vertexMoved.connect(self._vertex_moved)
        self.map.editStarted.connect(lambda _i, label: self._checkpoint(label))
        self.map.drawingChanged.connect(self._drawing_changed)

        self._build_menu()
        self._update_buttons()
        self._update_title()

    # ------------------------------------------------------------------ menus
    def _build_menu(self):
        m = self.menuBar().addMenu("&File")
        m.addAction(QAction("&New Project", self, shortcut=QKeySequence.New, triggered=self.new_project))
        m.addAction(QAction("&Open Project…", self, shortcut=QKeySequence.Open, triggered=lambda: self.open_project()))
        self.recent_menu = m.addMenu("Open &Recent")
        self.recent_menu.aboutToShow.connect(self._rebuild_recent_menu)
        m.addAction(QAction("&Save Project", self, shortcut=QKeySequence.Save, triggered=self.save_project))
        m.addAction(QAction("Save Project &As…", self, shortcut=QKeySequence("Ctrl+Shift+S"),
                            triggered=self.save_project_as))
        self.act_cache = QAction("Save Processed Surface With Project (faster opening)", self, checkable=True)
        self.act_cache.setToolTip("Writes <project>.vccache next to the project: the gridded, gap-filled surface. "
                                  "Reopening then skips reading and processing the point cloud.")
        cache_on = QSettings("VolCalc", "VolCalc").value("save_surface_cache", True)
        self.act_cache.setChecked(cache_on not in (False, "false", "0", 0))
        self.act_cache.toggled.connect(lambda on: QSettings("VolCalc", "VolCalc").setValue("save_surface_cache", on))
        m.addAction(self.act_cache)
        m.addSeparator()
        m.addAction(QAction("Open &Point Cloud / DEM…", self, shortcut=QKeySequence("Ctrl+Shift+O"),
                            triggered=lambda: self.open_surface()))
        m.addAction(QAction("&Import Perimeters (GeoJSON/SHP/GPKG/CSV)…", self, triggered=self.import_polygons))
        m.addSeparator()
        m.addAction(QAction("Create PDF &Report…", self, shortcut=QKeySequence("Ctrl+P"), triggered=self.create_report))
        m.addSeparator()
        m.addAction(QAction("Export Results &CSV…", self, triggered=lambda: self.export("csv")))
        m.addAction(QAction("Export Volumes &GeoJSON (with settings)…", self, triggered=lambda: self.export("geojson")))
        m.addAction(QAction("Export &JSON report…", self, triggered=lambda: self.export("json")))
        m.addAction(QAction("Export Cut/Fill &GeoTIFF (selected)…", self, triggered=lambda: self.export("tif")))
        m.addAction(QAction("Export Perimeters && &Contours (DXF, KML, SHP, GPKG)…", self,
                            shortcut=QKeySequence("Ctrl+Shift+E"), triggered=self.export_vectors))
        m.addSeparator()
        m.addAction(QAction("&Quit", self, shortcut=QKeySequence.Quit, triggered=self.close))
        ed = self.menuBar().addMenu("&Edit")
        self.act_undo = QAction("&Undo", self, shortcut=QKeySequence.Undo, triggered=self.undo)
        self.act_redo = QAction("&Redo", self, triggered=self.redo)
        self.act_redo.setShortcuts([QKeySequence("Ctrl+Y"), QKeySequence("Ctrl+Shift+Z")])
        ed.addAction(self.act_undo)
        ed.addAction(self.act_redo)
        self._update_undo_actions()
        v = self.menuBar().addMenu("&View")
        self.act_colour = QAction("Colour hillshade", self, checkable=True, triggered=self._redraw_surface)
        v.addAction(self.act_colour)
        um = v.addMenu("Volume &Units")
        self.unit_actions = {}
        for key, (short, long, _per) in VOLUME_UNITS.items():
            act = QAction(f"{short}  —  {long}", self, checkable=True)
            act.setChecked(key in self.volume_units)
            act.toggled.connect(lambda on, k=key: self._toggle_unit(k, on))
            um.addAction(act)
            self.unit_actions[key] = act
        um.addSeparator()
        note = um.addAction("The native unit (from the CRS) is always shown first")
        note.setEnabled(False)
        v.addAction(QAction("Zoom to selected volume", self, shortcut="Z", triggered=self._zoom_selected))
        v.addAction(QAction("Zoom to surface", self, shortcut="Home",
                            triggered=lambda: self.surface and self.map.zoom_to(self.surface.bounds, 0.0)))
        vol = self.menuBar().addMenu("&Volume")
        vol.addAction(QAction("&New Volume", self, shortcut="N", triggered=self.new_volume))
        vol.addAction(QAction("&Compute", self, shortcut="F5", triggered=lambda: self.compute(self.list.currentRow())))
        vol.addAction(QAction("Compute &All", self, shortcut="Ctrl+F5", triggered=self.compute_all))
        vol.addAction(QAction("&Settings…", self, shortcut="Ctrl+E", triggered=self.edit_settings))
        vol.addAction(QAction("&Rename", self, shortcut="F2", triggered=self.rename_volume))
        vol.addAction(QAction("D&uplicate", self, shortcut="Ctrl+D", triggered=self.duplicate_volume))
        vol.addAction(QAction("&Delete", self, shortcut=QKeySequence.Delete, triggered=self.delete_volume))
        vol.addAction(QAction("Compare all &base methods (selected)", self, triggered=self.compare_bases))

    # ------------------------------------------------------------------ surface
    def open_surface(self, path=None, kwargs: Optional[dict] = None):
        """Load a surface. kwargs=None asks for point cloud options; a dict (from a project) is used as-is."""
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Open point cloud or DEM", self._last_dir(),
                                                  "Surfaces (*.las *.laz *.tif *.tiff *.img *.vrt *.asc);;All files (*)")
        if not path:
            return
        is_pc = os.path.splitext(path)[1].lower() in POINT_CLOUD_EXT
        if kwargs is None or (is_pc and not kwargs):
            kwargs = {}
            if is_pc:
                dlg = PointCloudDialog(path, self)
                if dlg.exec() != PointCloudDialog.Accepted:
                    self._pending = None
                    return
                kwargs = dlg.kwargs()
        if not is_pc:  # DEMs take no gridding options
            kwargs = {}
        fp = fingerprint(path, kwargs)  # taken before reading, so it describes exactly what was read
        self._start_load(LoadTask(path, kwargs), path, kwargs, fp)

    def _start_load(self, task, path, kwargs, fp):
        task.sig.progress.connect(self._on_progress)
        task.sig.done.connect(lambda surf, p=path, k=dict(kwargs), f=fp: self._surface_loaded(surf, p, k, f))
        task.sig.failed.connect(self._surface_failed)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self._task = task  # keep a reference
        self.pool.start(task)

    def _on_progress(self, msg, frac):
        self.statusBar().showMessage(msg)
        self.progress.setValue(int(frac * 100))

    def _surface_failed(self, msg):
        self.progress.setVisible(False)
        self._pending = None
        QMessageBox.critical(self, "Load failed", msg)

    def _surface_loaded(self, surface, path: Optional[str] = None, kwargs: Optional[dict] = None,
                        fp: Optional[dict] = None):
        self.progress.setVisible(False)
        replaced = self.surface is not None
        self.surface = surface
        self.surface_path = os.path.abspath(path or surface.source)
        self.surface_kwargs = dict(kwargs or {})
        self.surface_fp = fp if fp is not None else fingerprint(self.surface_path, self.surface_kwargs)
        self._unresolved_surface = None
        self.units = units_from_crs(surface.crs)
        self._redraw_surface()
        info = surface.info
        crs = surface.crs.name if surface.crs is not None else "no CRS"
        if surface.kind == "pointcloud":
            txt = (f"<b>{os.path.basename(surface.source)}</b> — {info['points_used']:,} of {info['points_total']:,} pts, "
                   f"grid {surface.dx:g} {self.units.xy_name} ({info['statistic']}), "
                   f"{info['filled_cells']:,} gap cells filled<br>{crs}<br>classes: {info['class_counts']}")
        else:
            txt = f"<b>{os.path.basename(surface.source)}</b> — DEM {surface.shape[1]}×{surface.shape[0]}, " \
                  f"cell {surface.dx:g} {self.units.xy_name}<br>{crs}"
        if info.get("from_cache"):
            txt += f"<br><i>Loaded from processed-surface cache ({info['from_cache']})</i>"
        self.surface_info.setText(txt)
        self.statusBar().showMessage("Surface loaded — click 'New Volume' and draw a perimeter.", 8000)
        for it in self.items:
            it.result = None
        if replaced:  # earlier results belong to the previous surface: they can't be restored by undo
            self._clear_undo()
        pending, self._pending = self._pending, None
        if self.items:  # existing perimeters (project, or a new survey of the same site) are recomputed
            self.compute_all(quiet=True)
        else:
            self._refresh_all()
        if pending is not None:  # finishing a project open
            self._apply_view(pending.get("view") or {})
            changes = [m for m in (changed_since_save(pv, it.result) for pv, it in zip(pending["volumes"], self.items))
                       if m]
            if changes:
                why = "the surface file or load options may have changed"
                sw = pending.get("saved_with")
                if sw != __version__:
                    why = (f"the project was saved with VolCalc {sw or '0.1'} and this is {__version__}, whose "
                           f"processing differs slightly; or {why}")
                QMessageBox.information(self, "Volumes changed since the project was saved",
                                        f"The recomputed volumes differ from the saved ones ({why}):\n\n"
                                        + "\n".join(changes) + "\n\nSave the project to store the new values.")
            self._set_dirty(bool(pending.get("surface_relocated")))
        elif replaced or self.items or self.project_path:
            self._set_dirty(True)

    def _redraw_surface(self):
        if self.surface is not None:
            self.map.set_surface(self.surface, colour=self.act_colour.isChecked())
            self.map.set_items(self.items, self.list.currentRow())

    # ------------------------------------------------------------------ volumes
    def new_volume(self):
        if self.surface is None:
            QMessageBox.information(self, "No surface", "Open a point cloud or DEM first.")
            return
        if self.tabs.currentIndex() == 1 and self.view3d is not None and self.view3d.ok:
            self.view3d.start_drawing()
            return
        self.tabs.setCurrentIndex(0)
        self.map.start_drawing()
        self.statusBar().showMessage("Click to add vertices · double-click / right-click / Enter to finish · "
                                     "Backspace undo · Esc cancel")

    def _drawing_changed(self, on):
        self.btn_new.setEnabled(not on)
        if not on:
            self.statusBar().clearMessage()

    def _next_name(self):
        n = 1
        names = {it.name for it in self.items}
        while f"Volume {n}" in names:
            n += 1
        return f"Volume {n}"

    def _polygon_drawn(self, pts):
        self._checkpoint("Add volume")
        poly = Polygon(pts)
        if not poly.is_valid:
            QMessageBox.warning(self, "Invalid polygon", "The perimeter crosses itself; it will be repaired.")
        self._add_item(VolumeItem(self._next_name(), poly), compute=True)

    def _add_item(self, item, compute=False, mark_dirty=True):
        item.name = self._unique_name(item.name)
        self.items.append(item)
        li = QListWidgetItem(item.name)
        li.setFlags(li.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEditable)
        li.setCheckState(Qt.Checked if item.visible else Qt.Unchecked)
        self.list.blockSignals(True)
        self.list.addItem(li)
        self.list.blockSignals(False)
        self.list.setCurrentRow(len(self.items) - 1)
        if mark_dirty:
            self._set_dirty(True)
        if compute:
            self.compute(len(self.items) - 1)

    def import_polygons(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import perimeters", "",
                                              "Vector (*.geojson *.json *.shp *.gpkg *.csv);;All files (*)")
        if not path:
            return
        try:
            feats = read_polygons(path, target_crs=self.surface.crs if self.surface else None)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Import failed", str(e))
            return
        self._checkpoint("Import perimeters")
        for name, poly, props in feats:
            s = VolumeSettings()
            if props.get("base_method") in [m.value for m in BaseMethod]:
                s.base = BaseMethod(props["base_method"])
                for k in ("custom_z", "densify_spacing", "vertex_z_radius", "sigma_z"):
                    if props.get(f"settings_{k}") not in (None, ""):
                        setattr(s, k, float(props[f"settings_{k}"]))
                if props.get("settings_perimeter_sampling"):
                    s.perimeter_sampling = props["settings_perimeter_sampling"]
            self._add_item(VolumeItem(name, poly, s), compute=False)
        if self.surface is not None:
            self.compute_all()

    def delete_volume(self):
        i = self.list.currentRow()
        if i < 0 or self.list.state() == QAbstractItemView.EditingState:
            return
        if QMessageBox.question(self, "Delete volume", f"Delete “{self.items[i].name}”?") != QMessageBox.Yes:
            return
        self._checkpoint("Delete volume")
        del self.items[i]
        self.list.takeItem(i)
        self._set_dirty(True)
        self._refresh_all()

    def duplicate_volume(self):
        i = self.list.currentRow()
        if i < 0:
            return
        src = self.items[i]
        self._checkpoint("Duplicate volume")
        self._add_item(VolumeItem(f"{src.name} copy", src.polygon, replace(src.settings), replace(src.display)),
                       compute=True)

    def rename_volume(self):
        li = self.list.currentItem()
        if li is not None:
            self.list.setFocus()
            self.list.editItem(li)

    def _unique_name(self, name: str, skip: int = -1) -> str:
        name = " ".join(str(name).split()) or self._next_name()
        taken = {it.name.lower() for j, it in enumerate(self.items) if j != skip}
        if name.lower() not in taken:
            return name
        n = 2
        while f"{name} ({n})".lower() in taken:
            n += 1
        return f"{name} ({n})"

    def _apply_rename(self, i: int, new: str) -> str:
        it = self.items[i]
        new = " ".join(str(new or "").split())
        new = self._unique_name(new, skip=i) if new else it.name  # blank -> keep the current name
        if new != it.name:
            self._checkpoint("Rename volume")
            it.name = new
            if it.result is not None:
                it.result.name = new
            self._set_dirty(True)
        li = self.list.item(i)
        if li is not None and li.text() != new:
            self.list.blockSignals(True)
            li.setText(new)
            self.list.blockSignals(False)
        self._refresh_all()
        return new

    def _list_menu(self, pos):
        li = self.list.itemAt(pos)
        if li is None:
            return
        self.list.setCurrentItem(li)
        menu = QMenu(self)
        menu.addAction("Rename\tF2", self.rename_volume)
        menu.addAction("Settings…\tCtrl+E", self.edit_settings)
        menu.addAction("Compute\tF5", lambda: self.compute(self.list.currentRow()))
        menu.addAction("Zoom to\tZ", self._zoom_selected)
        menu.addAction("Duplicate\tCtrl+D", self.duplicate_volume)
        menu.addSeparator()
        menu.addAction("Delete\tDel", self.delete_volume)
        menu.exec(self.list.viewport().mapToGlobal(pos))

    def _selection_changed(self, row):
        self.map.set_items(self.items, row)
        self._show_result(row)
        self._update_buttons()

    def _item_changed(self, li):
        """Fires for both the visibility checkbox and an in-place rename."""
        i = self.list.row(li)
        if not 0 <= i < len(self.items):
            return
        it = self.items[i]
        if li.text() != it.name:
            self._apply_rename(i, li.text())
            return
        vis = li.checkState() == Qt.Checked
        if vis != it.visible:
            self._checkpoint("Show volume" if vis else "Hide volume")
            it.visible = vis
            self._set_dirty(True)
            self._refresh_all()

    def _vertex_moved(self, idx):
        self._set_dirty(True)
        self.compute(idx)

    def _update_buttons(self):
        has = self.list.currentRow() >= 0
        for b in (self.btn_settings, self.btn_del, self.btn_compute):
            b.setEnabled(has)

    def edit_settings(self):
        i = self.list.currentRow()
        if i < 0:
            return
        it = self.items[i]
        u = units_from_crs(self.surface.crs if self.surface else None)
        default_z = it.result.base_stats["perimeter_z_mean"] if it.result else 0.0
        z_label = {"US ft": "US survey foot", "ft": "foot", "m": "meter"}.get(u.z_name, u.z_name)
        dlg = VolumeSettingsDialog(it.name, it.settings, it.display, z_label, u.xy_name, default_z,
                                   self.surface.dx if self.surface else 1.0, self)
        if dlg.exec() == VolumeSettingsDialog.Accepted:
            new_s, new_d = dlg.values()
            changed = new_s != it.settings
            if changed or new_d != it.display:
                self._checkpoint("Change volume settings")
                self._set_dirty(True)
            it.settings, it.display = new_s, new_d
            if dlg.name() and dlg.name() != it.name:
                self._apply_rename(i, dlg.name())
            if changed:
                self.compute(i)
            else:
                self._refresh_all()

    def compute(self, i, refresh=True, errors=None):
        if self.surface is None or i is None or i < 0 or i >= len(self.items):
            return
        it = self.items[i]
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            it.result = compute_volume(self.surface, it.polygon, it.settings, name=it.name)
        except Exception as e:  # noqa: BLE001
            it.result = None
            if errors is None:
                QMessageBox.warning(self, "Compute failed", f"{it.name}: {e}")
            else:
                errors.append(f"{it.name}: {e}")
        finally:
            QApplication.restoreOverrideCursor()
        if refresh:
            self._refresh_all()

    def compute_all(self, quiet=False):
        errors = []
        for i in range(len(self.items)):
            self.compute(i, refresh=False, errors=errors)
        self._refresh_all()
        if errors and not quiet:
            QMessageBox.warning(self, "Compute failed", "\n".join(errors))
        elif errors:
            self.statusBar().showMessage(f"{len(errors)} volume(s) could not be computed: {errors[0]}", 10000)

    def compare_bases(self):
        i = self.list.currentRow()
        if self.surface is None or i < 0:
            return
        it = self.items[i]
        rows = []
        uk = self.volume_units[0] if self.volume_units else None
        ul = VOLUME_UNITS[uk][0] if uk else "(native)"
        for m in BaseMethod:
            if m == BaseMethod.CUSTOM:
                continue
            for samp in ("vertices", "densified"):
                s = replace(it.settings, base=m, perimeter_sampling=samp)
                r = compute_volume(self.surface, it.polygon, s, name=it.name)
                rows.append(f"<tr><td>{BASE_LABELS[m]}</td><td>{samp}</td><td align=right>{r.net:,.1f}</td>"
                            f"<td align=right>{(r.net_conv[uk] if uk else r.net):,.1f}</td>"
                            f"<td align=right>{r.perimeter_misfit_rmse:.3f}</td></tr>")
        vl = r.units["volume_label"]
        html = (f"<b>{it.name}</b> — net volume by base method<br><table cellspacing=6>"
                f"<tr><th>Base</th><th>Perimeter</th><th>{vl}</th><th>{ul}</th><th>misfit RMSE</th></tr>"
                + "".join(rows) + "</table><br>Lower misfit = base follows the toe of the pile better.")
        QMessageBox.information(self, "Base method comparison", html)

    # ------------------------------------------------------------------ display
    def _refresh_all(self):
        self.map.set_items(self.items, self.list.currentRow())
        self._show_result(self.list.currentRow())
        if self.tabs.currentIndex() == 1:
            self._update_3d()
        else:
            self._3d_ready = False

    def _show_result(self, i):
        self.table.clearContents()
        self.table.clearSpans()
        self.warn.setText("")
        if i < 0 or i >= len(self.items) or self.items[i].result is None:
            self.result_title.setText("<b>Results</b>" + (" — not computed" if i >= 0 else ""))
            return
        r = self.items[i].result
        u = r.units
        self.result_title.setText(f"<b>Results — {r.name}</b> ({u['volume_label']})")

        ncol = self.table.columnCount()

        def put(row, *vals):
            if len(vals) == 1 and ncol > 1:
                self.table.setSpan(row, 0, 1, ncol)
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(row, c, item)

        units = self.volume_units
        put(0, f"{r.cut:,.2f}", *[f"{r.cut_conv[k]:,.2f}" for k in units])
        put(1, f"{r.fill:,.2f}", *[f"{r.fill_conv[k]:,.2f}" for k in units])
        put(2, f"{r.net:,.2f}", *[f"{r.net_conv[k]:,.2f}" for k in units])
        a_m2 = r.polygon_area * u["xy_to_m"] ** 2
        put(3, f"{r.polygon_area:,.2f} {u['area_label']}  ({a_m2:,.2f} m²)")
        put(4, r.base_label)
        bs = r.base_stats
        if r.base_method == "custom":
            put(5, f"{r.base_surface.constant:,.3f}")
        else:
            put(5, f"{bs['perimeter_z_min']:,.2f} / {bs['perimeter_z_mean']:,.2f} / {bs['perimeter_z_max']:,.2f}")
        put(6, f"{r.perimeter_misfit_mean:+.3f} / {r.perimeter_misfit_rmse:.3f} {u['z']}")
        conv = r.volume_per_unit_base_shift * u["xy_to_m"] ** 2 * u["z_to_m"]
        if units:
            k = units[0]
            extra_u = f" ({conv / VOLUME_UNITS[k][2]:,.1f} {VOLUME_UNITS[k][0]})"
        else:
            extra_u = ""
        put(7, f"{r.volume_per_unit_base_shift:,.1f} {u['volume_label']}{extra_u} per 1 {u['z']}")
        if r.uncertainty_systematic is not None:
            put(8, f"±{r.uncertainty_systematic:,.1f} sys / ±{r.uncertainty_random:,.2f} rnd")
        else:
            put(8, "set σz in Settings ▸ Advanced")
        put(9, f"{r.void_pct:.2f} %")
        put(10, f"{r.cell_size:g} {u['xy']}")
        extra = []
        if u.get("z_assumed"):
            extra.append(f"Vertical unit assumed = {u['z']} (change in Settings ▸ Advanced)")
        if "plane_rmse" in bs:
            extra.append(f"Plane fit RMSE {bs['plane_rmse']:.3f} {u['z']}, slope {bs['plane_slope_pct']:.1f}%")
        self.warn.setText("<br>".join(extra + [f"⚠ {w}" for w in r.warnings]))

    def _zoom_selected(self):
        i = self.list.currentRow()
        if 0 <= i < len(self.items):
            self.map.zoom_to(self.items[i].polygon.bounds)
            if self.tabs.currentIndex() == 1 and self.view3d is not None and self.view3d.ok:
                self.view3d.reset_view(self.items[i].polygon.bounds)

    def _tab_changed(self, idx):
        if idx == 1:
            self._update_3d()

    def _ensure_3d(self):
        if self.view3d is None:
            self.view3d = view3d.View3DPanel(self.view3d_host)
            self.view3d_host.layout().addWidget(self.view3d)
            self.view3d.polygonFinished.connect(self._polygon_drawn)
            self.view3d.drawingChanged.connect(self._drawing_changed)
            self.view3d.statusMessage.connect(lambda m: self.statusBar().showMessage(m, 5000))
            if self.view3d.ok and self._view3d_state:
                self.view3d.chk_lock.setChecked(bool(self._view3d_state.get("tilt_locked", True)))
                self.view3d.spin_tilt.setValue(int(self._view3d_state.get("tilt", view3d.DEFAULT_TILT)))
        return self.view3d

    def _update_3d(self):
        if self.surface is None:
            return
        panel = self._ensure_3d()
        if not panel.ok:
            return
        i = self.list.currentRow()
        focus = self.items[i].polygon.bounds if 0 <= i < len(self.items) else None
        try:
            panel.set_scene(self.surface, self.items, focus_bounds=focus)
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(f"3D view error: {e}", 8000)
            return
        self._3d_ready = True

    # ------------------------------------------------------------------ undo / redo
    # Snapshots hold the volumes' state *and* their computed results (results are never modified in
    # place), so undo/redo restores instantly without recomputing.
    def _snapshot(self):
        return ([(it.name, it.polygon, replace(it.settings), replace(it.display), it.visible, it.result,
                  it.last_result) for it in self.items], self.list.currentRow())

    def _checkpoint(self, label: str):
        self._undo.append((label, self._snapshot()))
        del self._undo[:-MAX_UNDO]
        self._redo.clear()
        self._update_undo_actions()

    def _clear_undo(self):
        self._undo.clear()
        self._redo.clear()
        self._update_undo_actions()

    def _update_undo_actions(self):
        if not hasattr(self, "act_undo"):
            return
        self.act_undo.setEnabled(bool(self._undo))
        self.act_redo.setEnabled(bool(self._redo))
        self.act_undo.setText(f"&Undo {self._undo[-1][0]}" if self._undo else "&Undo")
        self.act_redo.setText(f"&Redo {self._redo[-1][0]}" if self._redo else "&Redo")

    def _restore(self, snap):
        state, sel = snap
        self._clear_volumes()
        for name, poly, st, disp, vis, res, last in state:
            self._add_item(VolumeItem(name, poly, replace(st), replace(disp), res, vis, last), compute=False,
                           mark_dirty=False)
        self.list.setCurrentRow(sel if 0 <= sel < len(self.items) else len(self.items) - 1)
        for i, it in enumerate(self.items):  # e.g. undoing an edit made before a surface was loaded
            if it.result is None and self.surface is not None:
                self.compute(i, refresh=False, errors=[])
        self._set_dirty(True)
        self._refresh_all()

    def _step(self, src: list, dst: list, verb: str):
        if self.list.state() == QAbstractItemView.EditingState:
            return  # the rename editor has its own undo
        if not src:
            return
        label, snap = src.pop()
        dst.append((label, self._snapshot()))
        self._restore(snap)
        self._update_undo_actions()
        self.statusBar().showMessage(f"{verb} {label.lower()}", 4000)

    def undo(self):
        if self.map.undo_draft_point():
            return
        if self.view3d is not None and self.view3d.ok and self.view3d.undo_draft_point():
            return
        self._step(self._undo, self._redo, "Undid")

    def redo(self):
        self._step(self._redo, self._undo, "Redid")

    # ------------------------------------------------------------------ volume units
    def _set_table_columns(self):
        self.table.clearSpans()
        self.table.setColumnCount(1 + len(self.volume_units))
        self.table.setHorizontalHeaderLabels(["Native"] + [VOLUME_UNITS[k][0] for k in self.volume_units])
        for c, k in enumerate(self.volume_units, 1):
            self.table.horizontalHeaderItem(c).setToolTip(VOLUME_UNITS[k][1])
        self.map.label_unit = self.volume_units[0] if self.volume_units else None

    def _toggle_unit(self, key: str, on: bool):
        units = [k for k in VOLUME_UNITS if (k == key and on) or (k != key and k in self.volume_units)]
        # keep the user's order for existing units and append newly ticked ones
        order = [k for k in self.volume_units if k in units] + [k for k in units if k not in self.volume_units]
        self._set_units(order)

    def _set_units(self, units: list, remember: bool = True):
        self.volume_units = list(units)
        for k, act in getattr(self, "unit_actions", {}).items():
            act.blockSignals(True)
            act.setChecked(k in self.volume_units)
            act.blockSignals(False)
        if remember:
            QSettings("VolCalc", "VolCalc").setValue("volume_units", list(self.volume_units))
        self._set_table_columns()
        self.map.refresh()
        self._show_result(self.list.currentRow())

    # ------------------------------------------------------------------ project
    def _set_dirty(self, dirty: bool = True):
        self.dirty = dirty
        self._update_title()

    def _update_title(self):
        name = os.path.basename(self.project_path) if self.project_path else "Untitled"
        self.setWindowTitle(f"{name}{' *' if self.dirty else ''} — VolCalc")

    def _last_dir(self) -> str:
        if self.project_path:
            return os.path.dirname(self.project_path)
        if self.surface_path:
            return os.path.dirname(self.surface_path)
        return ""

    def _maybe_save(self) -> bool:
        """Ask to save unsaved changes. False means the user cancelled."""
        if not self.dirty or not (self.items or self.surface is not None):
            return True
        name = os.path.basename(self.project_path) if self.project_path else "this project"
        ans = QMessageBox.question(self, "Unsaved changes", f"Save changes to {name}?",
                                   QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Save)
        if ans == QMessageBox.Save:
            return self.save_project()
        return ans == QMessageBox.Discard

    def closeEvent(self, e):  # noqa: N802 - Qt override
        if self._maybe_save():
            e.accept()
        else:
            e.ignore()

    def _clear_volumes(self):
        if self.view3d is not None and self.view3d.ok:
            self.view3d.cancel_drawing()
        if self.map.drawing:
            self.map.cancel_drawing()
        self.items = []
        self.list.blockSignals(True)
        self.list.clear()
        self.list.blockSignals(False)

    def new_project(self):
        if not self._maybe_save():
            return
        self.report_meta = None
        self._clear_undo()
        self._clear_volumes()
        self.project_path = None
        self._set_dirty(False)
        self._refresh_all()
        self.statusBar().showMessage("New project — the current surface stays loaded.", 6000)

    def _collect_view(self) -> dict:
        v = {"colour_hillshade": self.act_colour.isChecked(), "selected": self.list.currentRow(),
             "volume_units": list(self.volume_units), "report": self.report_meta,
             "tab": self.tabs.currentIndex()}
        if self.surface is not None:
            v["map_xlim"] = list(map(float, self.map.ax.get_xlim()))
            v["map_ylim"] = list(map(float, self.map.ax.get_ylim()))
        if self.view3d is not None and self.view3d.ok:
            v["tilt_locked"] = self.view3d.chk_lock.isChecked()
            v["tilt"] = self.view3d.spin_tilt.value()
        elif self._view3d_state:
            v.update(self._view3d_state)
        return v

    def _apply_view(self, v: dict):
        if v.get("colour_hillshade") is not None and v["colour_hillshade"] != self.act_colour.isChecked():
            self.act_colour.setChecked(bool(v["colour_hillshade"]))
            self._redraw_surface()
        if "map_xlim" in v and "map_ylim" in v and self.surface is not None:
            self.map.ax.set_xlim(*v["map_xlim"])
            self.map.ax.set_ylim(*v["map_ylim"])
            self.map.canvas.draw_idle()
        sel = v.get("selected", -1)
        if isinstance(sel, int) and 0 <= sel < len(self.items):
            self.list.setCurrentRow(sel)
        if "tilt" in v or "tilt_locked" in v:
            self._view3d_state = {"tilt": v.get("tilt", view3d.DEFAULT_TILT), "tilt_locked": v.get("tilt_locked", True)}
            if self.view3d is not None and self.view3d.ok:
                self.view3d.chk_lock.setChecked(bool(self._view3d_state["tilt_locked"]))
                self.view3d.spin_tilt.setValue(int(self._view3d_state["tilt"]))
        if isinstance(v.get("report"), dict):
            self.report_meta = v["report"]
        if isinstance(v.get("volume_units"), list):
            self._set_units([k for k in v["volume_units"] if k in VOLUME_UNITS], remember=False)
        if v.get("tab") in (0, 1):
            self.tabs.setCurrentIndex(v["tab"])

    def save_project(self) -> bool:
        if not self.project_path:
            return self.save_project_as()
        return self._write_project(self.project_path)

    def save_project_as(self) -> bool:
        start = self.project_path or os.path.join(self._last_dir(), "volumes" + PROJECT_EXT)
        path, _ = QFileDialog.getSaveFileName(self, "Save project", start, f"VolCalc project (*{PROJECT_EXT})")
        if not path:
            return False
        if not path.lower().endswith(PROJECT_EXT):
            path += PROJECT_EXT
        return self._write_project(path)

    def _write_project(self, path: str) -> bool:
        vols = []
        for it in self.items:
            rec = result_record(it.result) if it.result is not None else it.last_result
            it.last_result = rec
            vols.append(ProjectVolume(it.name, it.polygon, it.settings, asdict(it.display), it.visible, rec))
        proj = Project(surface_path=self.surface_path, surface_kwargs=self.surface_kwargs,
                       crs_wkt=self.surface.crs.to_wkt() if self.surface is not None and self.surface.crs else None,
                       volumes=vols, view=self._collect_view())
        if self.surface is None and self._unresolved_surface:
            proj.surface_path = self._unresolved_surface  # keep the reference even if the file is missing
        try:
            save_project(path, proj)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Save failed", f"Could not save {path}:\n{e}")
            return False
        if self.act_cache.isChecked() and self.surface is not None:
            self._write_cache(path)
        self.project_path = os.path.abspath(path)
        self._add_recent(self.project_path)
        self._set_dirty(False)
        self.statusBar().showMessage(f"Saved {self.project_path}", 6000)
        return True

    def _write_cache(self, project_path: str):
        """Save the processed surface next to the project unless an identical cache is already there."""
        cp = cache_path_for(project_path)
        meta = read_cache_meta(cp)
        if meta and fingerprints_match(meta.get("fingerprint"), self.surface_fp):
            return
        self.statusBar().showMessage("Saving processed surface…")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            size = save_surface_cache(cp, self.surface, self.surface_fp)
            self.statusBar().showMessage(f"Saved processed surface ({size / 1e6:,.0f} MB)", 6000)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Cache not saved", f"The project was saved, but the processed surface "
                                f"could not be written to {cp}:\n{e}")
        finally:
            QApplication.restoreOverrideCursor()

    def open_project(self, path: Optional[str] = None):
        if not self._maybe_save():
            return
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Open project", self._last_dir(),
                                                  f"VolCalc project (*{PROJECT_EXT});;All files (*)")
        if not path:
            return
        try:
            proj = load_project(path)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Open failed", f"Could not open {path}:\n{e}")
            return
        self._clear_undo()
        self._clear_volumes()
        self.project_path = os.path.abspath(path)
        self._unresolved_surface = None
        self._add_recent(self.project_path)
        for v in proj.volumes:
            it = VolumeItem(v.name, v.polygon, v.settings, display_from_dict(v.display), None, v.visible,
                            v.last_result)
            self._add_item(it, compute=False, mark_dirty=False)
        self._set_dirty(False)
        pending = {"view": proj.view, "volumes": proj.volumes, "surface_relocated": False,
                   "saved_with": proj.saved_with}
        surf_path = proj.surface_path
        ref_path = proj.surface_path or proj.surface_stored_path
        same_loaded = (self.surface is not None and self.surface_path and ref_path
                       and os.path.normcase(os.path.abspath(ref_path)) == os.path.normcase(self.surface_path)
                       and self.surface_kwargs == proj.surface_kwargs)
        if same_loaded:  # this surface (from file or cache) is already loaded with the same options
            self._pending = pending
            self._surface_loaded(self.surface, self.surface_path, self.surface_kwargs, self.surface_fp)
            return
        if ref_path:
            cp, reason = usable_cache(path, ref_path, proj.surface_kwargs)
            if cp:  # processed surface saved with the project: skip reading/gridding/gap filling
                meta = read_cache_meta(cp) or {}
                self._pending = pending
                self.statusBar().showMessage(f"Opening processed surface from cache ({reason})…")
                self._start_load(LoadTask(ref_path, {}, loader=lambda prog, c=cp: (
                    prog("Loading processed surface", 0.3), load_surface_cache(c))[1]),
                    ref_path, dict(proj.surface_kwargs), meta.get("fingerprint"))
                return
            if reason == "surface file changed":
                self.statusBar().showMessage("The surface file changed since the cache was saved — "
                                             "reprocessing it.", 10000)
        if proj.surface_stored_path and surf_path is None:
            ans = QMessageBox.question(
                self, "Surface not found",
                f"The project's surface file was not found:\n{proj.surface_stored_path}\n\nLocate it now?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ans == QMessageBox.Yes:
                ext = os.path.splitext(proj.surface_stored_path)[1]
                surf_path, _ = QFileDialog.getOpenFileName(
                    self, f"Locate {os.path.basename(proj.surface_stored_path)}", os.path.dirname(path),
                    f"Surface (*{ext});;All files (*)")
                pending["surface_relocated"] = bool(surf_path)
            if not surf_path:
                self._unresolved_surface = proj.surface_stored_path
                self.surface_kwargs = dict(proj.surface_kwargs)
                self._refresh_all()
                self.statusBar().showMessage("Project opened without its surface — open one with "
                                             "File ▸ Open Point Cloud / DEM to compute the volumes.", 12000)
                return
        if not surf_path:  # project saved without a surface
            self._refresh_all()
            return
        self._pending = pending
        self.open_surface(surf_path, kwargs=dict(proj.surface_kwargs))

    def _recent(self) -> list:
        val = QSettings("VolCalc", "VolCalc").value("recent_projects", [])
        if isinstance(val, str):
            val = [val]
        return [p for p in (val or []) if isinstance(p, str)]

    def _add_recent(self, path: str):
        rec = [p for p in self._recent() if os.path.normcase(p) != os.path.normcase(path)]
        QSettings("VolCalc", "VolCalc").setValue("recent_projects", [path] + rec[:MAX_RECENT - 1])

    def _rebuild_recent_menu(self):
        self.recent_menu.clear()
        rec = self._recent()
        if not rec:
            a = self.recent_menu.addAction("(none)")
            a.setEnabled(False)
            return
        for i, p in enumerate(rec, 1):
            a = self.recent_menu.addAction(f"&{i}  {os.path.basename(p)}", lambda p=p: self.open_project(p))
            a.setToolTip(p)
            a.setEnabled(os.path.exists(p))
        self.recent_menu.addSeparator()
        self.recent_menu.addAction("Clear list",
                                   lambda: QSettings("VolCalc", "VolCalc").setValue("recent_projects", []))

    # ------------------------------------------------------------------ export
    def _export_items(self, scope: str):
        i = self.list.currentRow()
        out = []
        for j, it in enumerate(self.items):
            if it.result is None:
                continue
            if scope == "visible" and not it.visible:
                continue
            if scope == "selected" and j != i:
                continue
            out.append(it)
        return out

    def create_report(self):
        from ..report import ReportMeta, build_report
        from .report_dialog import ReportDialog

        if not any(it.result is not None for it in self.items):
            QMessageBox.information(self, "Nothing to report", "Compute at least one volume first.")
            return
        qs = QSettings("VolCalc", "VolCalc")
        meta = ReportMeta.from_dict(self.report_meta)
        # who prepared it and the logo carry over between projects
        meta.prepared_by = meta.prepared_by or qs.value("report_prepared_by", "") or ""
        meta.organization = meta.organization or qs.value("report_organization", "") or ""
        meta.logo_path = meta.logo_path or qs.value("report_logo", "") or ""
        dlg = ReportDialog(meta, parent=self)
        if dlg.exec() != ReportDialog.Accepted:
            return
        meta, scope = dlg.values()
        qs.setValue("report_prepared_by", meta.prepared_by)
        qs.setValue("report_organization", meta.organization)
        qs.setValue("report_logo", meta.logo_path)
        if meta.to_dict() != (self.report_meta or {}):
            self.report_meta = meta.to_dict()
            self._set_dirty(True)
        chosen = self._export_items(scope)
        base = os.path.splitext(os.path.basename(self.project_path))[0] if self.project_path else "volume_report"
        path, _ = QFileDialog.getSaveFileName(self, "Save PDF report", os.path.join(self._last_dir(), base + ".pdf"),
                                              "PDF (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        self.progress.setVisible(True)
        QApplication.setOverrideCursor(Qt.WaitCursor)

        def prog(msg, f):
            self._on_progress(msg, f)
            QApplication.processEvents()

        try:
            info = build_report(path, self.surface, chosen, meta, units=self.volume_units, progress=prog)
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            self.progress.setVisible(False)
            QMessageBox.critical(self, "Report failed", f"{e}\n\n{traceback.format_exc(limit=4)}")
            return
        QApplication.restoreOverrideCursor()
        self.progress.setVisible(False)
        note = "" if not meta.include_3d or not meta.include_volume_pages or info["views_3d"] else \
            " (3D views skipped: no OpenGL available)"
        self.statusBar().showMessage(f"Report saved: {path} — {info['pages']} pages{note}", 10000)
        if QMessageBox.question(self, "Report created", f"Saved {os.path.basename(path)} ({info['pages']} pages)."
                                f"{note}\n\nOpen it now?") == QMessageBox.Yes:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices

            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def export_vectors(self):
        from ..exports import FORMATS, export, nice_interval
        from .export_dialog import ExportDialog

        done = [it for it in self.items if it.result is not None]
        if not done:
            QMessageBox.information(self, "Nothing to export", "Compute at least one volume first.")
            return
        qs = QSettings("VolCalc", "VolCalc")
        z_unit = done[0].result.units["z"]
        dlg = ExportDialog(nice_interval([it.result for it in done]), z_unit,
                           fmt=qs.value("export_format", "dxf"),
                           contours=qs.value("export_contours", True) not in (False, "false"), parent=self)
        if dlg.exec() != ExportDialog.Accepted:
            return
        v = dlg.values()
        qs.setValue("export_format", v["format"])
        qs.setValue("export_contours", v["contours"])
        chosen = self._export_items(v["scope"])
        if not chosen:
            QMessageBox.information(self, "Nothing to export", "No computed volumes match that choice.")
            return
        label, ext = FORMATS[v["format"]]
        base = os.path.splitext(os.path.basename(self.project_path))[0] if self.project_path else "volumes"
        path, _ = QFileDialog.getSaveFileName(self, f"Export {label}", os.path.join(self._last_dir(), base + ext),
                                              f"{label} (*{ext})")
        if not path:
            return
        if not path.lower().endswith(ext):
            path += ext
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            info = export(path, v["format"], [(it.name, it.polygon, it.result) for it in chosen], self.surface,
                          contour_interval=v["contour_interval"], colors=[it.display.line_color for it in chosen],
                          units=self.volume_units)
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Export failed", f"{e}")
            return
        QApplication.restoreOverrideCursor()
        extra = f" and {info['contours']} contour lines" if info.get("contours") else ""
        self.statusBar().showMessage(f"Exported {info['volumes']} volume(s){extra} to {path}", 8000)

    def export(self, kind):
        done = [it for it in self.items if it.result is not None]
        if not done:
            QMessageBox.information(self, "Nothing to export", "Compute at least one volume first.")
            return
        filt = {"csv": "CSV (*.csv)", "geojson": "GeoJSON (*.geojson)", "json": "JSON (*.json)",
                "tif": "GeoTIFF (*.tif)"}[kind]
        path, _ = QFileDialog.getSaveFileName(self, "Export", f"volumes.{kind}", filt)
        if not path:
            return
        dicts = []
        for it in done:
            d = it.result.to_dict()
            d["settings"] = {k: (v.value if hasattr(v, "value") else v) for k, v in vars(it.settings).items()}
            dicts.append(d)
        try:
            if kind == "csv":
                write_results_csv(path, dicts)
            elif kind == "geojson":
                write_results_geojson(path, [(it.polygon, d) for it, d in zip(done, dicts)], self.surface.crs)
            elif kind == "json":
                with open(path, "w") as f:
                    json.dump({"surface": self.surface.source, "surface_info": self.surface.info,
                               "results": dicts}, f, indent=2, default=float)
            else:
                i = self.list.currentRow()
                it = self.items[i] if i >= 0 else done[0]
                if it.result is None:
                    raise ValueError("Selected volume has no result.")
                write_dz_geotiff(it.result, path, self.surface.crs)
            self.statusBar().showMessage(f"Saved {path}", 6000)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Export failed", str(e))


def run_app(path: Optional[str] = None, screenshot: Optional[str] = None):
    """Start the GUI. `screenshot` (testing): load `path` as a DEM, save a window grab, quit."""
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("VolCalc")
    icon = os.path.join(os.path.dirname(__file__), "volcalc.png")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))
    w = MainWindow()
    w.show()
    if screenshot:
        w._surface_loaded(load_surface(path))
        w.tabs.setCurrentIndex(1)

        def _grab():
            if w.view3d is not None and w.view3d.ok:
                w.view3d.plotter.screenshot(os.path.splitext(screenshot)[0] + "_3d.png")
            else:
                with open(os.path.splitext(screenshot)[0] + "_3d.txt", "w") as f:
                    f.write(view3d.LAST_ERROR + "\n" + view3d.diagnostics())
            w.tabs.setCurrentIndex(0)
            app.processEvents()
            w.grab().save(screenshot)
            app.quit()

        QTimer.singleShot(1500, _grab)
    elif path and path.lower().endswith(PROJECT_EXT):
        w.open_project(path)
    elif path:
        w.open_surface(path)
    sys.exit(app.exec())
