"""VolCalc desktop app (PySide6)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import traceback
from dataclasses import asdict, dataclass, field, replace
from typing import Optional

from PySide6.QtCore import QItemSelectionModel, QObject, QRunnable, QSettings, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox, QDockWidget, QFileDialog, QHBoxLayout,
                               QHeaderView, QInputDialog, QToolButton,
                               QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)
from shapely.geometry import Polygon

from ..base import BASE_LABELS, BaseMethod
from ..io_vector import read_polygons, write_results_csv, write_results_geojson
from .. import __version__
from ..cache import (cache_path_for, fingerprint, fingerprints_match, load_surface_cache, read_cache_meta,
                     save_surface_cache, usable_cache)
from ..accuracy import ROLE_CONTROL, AccuracySettings, CheckPoint, residuals
from ..project import (PROJECT_EXT, Project, ProjectVolume, Site, changed_since_save, load_project, new_cache_key,
                       result_record,
                       save_project)
from ..surface import POINT_CLOUD_EXT, load_surface
from ..units import DEFAULT_VOLUME_UNITS, VOLUME_UNITS, units_from_crs
from ..volume import VolumeResult, VolumeSettings, compute_volume, write_dz_geotiff
from . import view3d
from .accuracy_dialog import AccuracyDialog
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


@dataclass
class SiteState:
    """A site while the app runs: its surface (if loaded), volumes, undo history and map view.
    The window works on the active site through its own attributes (self.surface, self.items, ...);
    _stash() copies them back here and _activate() swaps another site in."""
    name: str
    cache_key: str = ""
    surface: object = None
    surface_path: Optional[str] = None  # file found on disk
    surface_kwargs: dict = field(default_factory=dict)
    surface_fp: Optional[dict] = None
    unresolved: Optional[str] = None  # surface path from the project file that wasn't found
    crs_wkt: Optional[str] = None
    items: list = field(default_factory=list)
    undo: list = field(default_factory=list)
    redo: list = field(default_factory=list)
    view: dict = field(default_factory=dict)  # map extent, selected volume
    notes: str = ""
    pending: Optional[dict] = None  # project information to check against on the first load
    auto_name: bool = False  # still a default name: take the surface file's name when one is loaded
    declined: bool = False  # the user chose not to locate a missing surface this session
    used: float = 0.0
    accuracy: dict = field(default_factory=dict)  # surveyed checkpoints, marks and settings

    @property
    def ref_path(self) -> Optional[str]:
        return self.surface_path or self.unresolved


MAX_RECENT = 8
MAX_UNDO = 100
KEEP_SURFACES = 3  # loaded surfaces kept in memory (the active site's + recently used); results are always kept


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
        self.sites: list[SiteState] = [SiteState("Site 1", auto_name=True)]
        self.active = 0
        self._loading = False
        self._load_mode = "user"  # how the surface being loaded is applied: user | project | reload
        self._removed_cache_keys: set = set()
        self.accuracy_dialog = None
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
        site_row = QHBoxLayout()
        site_lbl = QLabel("Site:")
        site_lbl.setToolTip("A project can hold several sites, each with its own surface and volumes.")
        site_row.addWidget(site_lbl)
        self.site_combo = QComboBox()
        self.site_combo.setToolTip("Switch site (Ctrl+PgUp / Ctrl+PgDown)")
        self.site_combo.activated.connect(self._site_chosen)
        site_row.addWidget(self.site_combo, 1)
        self.btn_site_add = QToolButton()
        self.btn_site_add.setText("+")
        self.btn_site_add.setToolTip("New site… (its own surface and volumes)")
        self.btn_site_add.clicked.connect(self.new_site)
        site_row.addWidget(self.btn_site_add)
        self.btn_site_menu = QToolButton()
        self.btn_site_menu.setText("⋯")
        self.btn_site_menu.setToolTip("Rename, change surface, remove…")
        self.btn_site_menu.setPopupMode(QToolButton.InstantPopup)
        site_row.addWidget(self.btn_site_menu)
        pl.addLayout(site_row)
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)  # Ctrl/Shift-click, Ctrl+A
        self.list.setToolTip("Ctrl-click or Shift-click to select several volumes, then delete, compute or "
                             "export just those (right-click for options).")
        self.list.currentRowChanged.connect(self._selection_changed)
        self.list.itemSelectionChanged.connect(self._multi_selection_changed)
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
        self.btn_compute.clicked.connect(self.compute_selected)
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
        self._sync_site_combo()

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
        ed.addSeparator()
        ed.addAction(QAction("Select &All Volumes", self, shortcut=QKeySequence.SelectAll,
                             triggered=self.select_all_volumes))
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
        v.addAction(QAction("Zoom to selected volumes", self, shortcut="Z", triggered=self._zoom_selected))
        v.addAction(QAction("Zoom to surface", self, shortcut="Home",
                            triggered=lambda: self.surface and self.map.zoom_to(self.surface.bounds, 0.0)))
        tm = self.menuBar().addMenu("&Tools")
        tm.addAction(QAction("&Accuracy Assessment (GCPs / Checkpoints)…", self, shortcut=QKeySequence("Ctrl+Shift+A"),
                             triggered=self.open_accuracy))
        self.act_show_cps = QAction("Show &Checkpoints on Map", self, checkable=True, checked=True,
                                    triggered=self._toggle_checkpoints)
        tm.addAction(self.act_show_cps)
        sm = self.menuBar().addMenu("&Site")
        site_actions = [
            QAction("&New Site…", self, shortcut=QKeySequence("Ctrl+Shift+N"), triggered=self.new_site),
            QAction("&Rename Site…", self, triggered=self.rename_site),
            QAction("Change Site &Surface…", self, triggered=lambda: self.open_surface(target="replace")),
            QAction("Re&move Site…", self, triggered=self.remove_site),
        ]
        for a in site_actions:
            sm.addAction(a)
        sm.addSeparator()
        sm.addAction(QAction("Ne&xt Site", self, shortcut=QKeySequence("Ctrl+PgDown"),
                             triggered=lambda: self._step_site(1)))
        sm.addAction(QAction("&Previous Site", self, shortcut=QKeySequence("Ctrl+PgUp"),
                             triggered=lambda: self._step_site(-1)))
        sm.addSeparator()
        self.site_list_menu = sm
        self._site_list_actions = []
        sm.aboutToShow.connect(self._rebuild_site_list_menu)
        tool_menu = QMenu(self)
        for a in site_actions[1:]:
            tool_menu.addAction(a)
        self.btn_site_menu.setMenu(tool_menu)
        vol = self.menuBar().addMenu("&Volume")
        vol.addAction(QAction("&New Volume", self, shortcut="N", triggered=self.new_volume))
        vol.addAction(QAction("&Compute Selected", self, shortcut="F5", triggered=self.compute_selected))
        vol.addAction(QAction("Compute &All", self, shortcut="Ctrl+F5", triggered=self.compute_all))
        vol.addAction(QAction("&Settings…", self, shortcut="Ctrl+E", triggered=self.edit_settings))
        vol.addAction(QAction("&Rename", self, shortcut="F2", triggered=self.rename_volume))
        vol.addAction(QAction("D&uplicate", self, shortcut="Ctrl+D", triggered=self.duplicate_volume))
        vol.addAction(QAction("&Delete", self, shortcut=QKeySequence.Delete, triggered=self.delete_volume))
        vol.addAction(QAction("Compare all &base methods (selected)", self, triggered=self.compare_bases))
        vol.addSeparator()
        self._add_selected_export_menu(vol.addMenu("&Export Selected Volumes"))

    # ------------------------------------------------------------------ surface
    def open_surface(self, path=None, kwargs: Optional[dict] = None, target: str = "ask"):
        """Load a surface into the active site. kwargs=None asks for point cloud options; a dict (from a
        project) is used as-is. target: 'ask' (if this site already has a surface, ask whether to start a
        new site or replace it), 'replace' or 'new'."""
        if self._loading:
            self.statusBar().showMessage("A surface is still loading.", 4000)
            return
        interactive = not path
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Open point cloud or DEM", self._last_dir(),
                                                  "Surfaces (*.las *.laz *.tif *.tiff *.img *.vrt *.asc);;All files (*)")
        if not path:
            return
        if target == "ask" and interactive and (self.surface is not None or self.items):
            target = self._ask_new_or_replace(path)
            if target is None:
                return
        if target == "new":
            stem = os.path.splitext(os.path.basename(path))[0]
            self._create_site(self._unique_site_name(stem or "Site"))
        is_pc = os.path.splitext(path)[1].lower() in POINT_CLOUD_EXT
        if kwargs is None or (is_pc and not kwargs):
            kwargs = {}
            if is_pc:
                dlg = PointCloudDialog(path, self)
                if dlg.exec() != PointCloudDialog.Accepted:
                    self._pending = None
                    self._load_mode = "user"
                    return
                kwargs = dlg.kwargs()
        if not is_pc:  # DEMs take no gridding options
            kwargs = {}
        fp = fingerprint(path, kwargs)  # taken before reading, so it describes exactly what was read
        self._start_load(LoadTask(path, kwargs), path, kwargs, fp)

    def _ask_new_or_replace(self, path) -> Optional[str]:
        site = self.sites[self.active].name
        n = len(self.items)
        box = QMessageBox(QMessageBox.Question, "Open surface",
                          f"Open {os.path.basename(path)} as a new site, or replace the surface of “{site}”?", parent=self)
        box.setInformativeText("A new site keeps its own volumes. Replacing recomputes this site's "
                               f"{n} volume{'s' if n != 1 else ''} on the new surface (e.g. a new survey of the same "
                               "site)." if n else "A new site has its own surface and volumes.")
        b_new = box.addButton("New Site", QMessageBox.AcceptRole)
        b_rep = box.addButton("Replace Surface", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(b_new)
        box.exec()
        return {b_new: "new", b_rep: "replace"}.get(box.clickedButton())

    def _start_load(self, task, path, kwargs, fp):
        self._loading = True
        self._sync_site_combo()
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
        self._loading = False
        self._load_mode = "user"
        self._sync_site_combo()
        QMessageBox.critical(self, "Load failed", msg)

    def _surface_loaded(self, surface, path: Optional[str] = None, kwargs: Optional[dict] = None,
                        fp: Optional[dict] = None):
        self.progress.setVisible(False)
        self._loading = False
        mode, self._load_mode = self._load_mode, "user"
        replaced = self.surface is not None
        self.surface = surface
        self.surface_path = os.path.abspath(path or surface.source)
        self.surface_kwargs = dict(kwargs or {})
        self.surface_fp = fp if fp is not None else fingerprint(self.surface_path, self.surface_kwargs)
        self._unresolved_surface = None
        self.units = units_from_crs(surface.crs)
        st = self.sites[self.active]
        st.surface, st.surface_path, st.surface_kwargs, st.surface_fp = (surface, self.surface_path,
                                                                        self.surface_kwargs, self.surface_fp)
        st.unresolved, st.declined, st.used = None, False, time.monotonic()
        st.crs_wkt = surface.crs.to_wkt() if surface.crs is not None else None
        if st.auto_name and mode == "user":  # a new site takes its surface file's name
            stem = os.path.splitext(os.path.basename(self.surface_path))[0]
            if stem:
                st.name = self._unique_site_name(stem, skip=self.active)
        st.auto_name = False
        self._redraw_surface()
        self._show_surface_info()
        if mode == "reload":  # a site's surface reloaded after being unloaded: results were kept
            for i, it in enumerate(self.items):
                if it.result is None:
                    self.compute(i, refresh=False, errors=[])
            self._apply_site_view(st.view)
            self._refresh_all()
            self._after_site_change()
            self.statusBar().showMessage(f"{st.name}: surface loaded.", 5000)
            return
        self.statusBar().showMessage("Surface loaded — click 'New Volume' and draw a perimeter.", 8000)
        for it in self.items:
            it.result = None
        if replaced:  # earlier results belong to the previous surface: they can't be restored by undo
            self._clear_undo()
            acc = st.accuracy
            if any(p.get("obs_x") is not None for p in acc.get("points", [])):
                for p in acc["points"]:  # target positions were measured in the previous surface
                    p["obs_x"] = p["obs_y"] = None
                    p["mark"] = ""
                self.statusBar().showMessage("New surface: the checkpoints' target marks were cleared — mark "
                                             "them again in Tools ▸ Accuracy Assessment.", 12000)
        pending, self._pending = self._pending, None
        if self.items:  # existing perimeters (project, or a new survey of the same site) are recomputed
            self.compute_all(quiet=True)
        else:
            self._refresh_all()
        if pending is not None:  # first load of a site from the project file
            self._apply_site_view(pending.get("view") or {})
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
            if pending.get("surface_relocated"):
                self._set_dirty(True)
        elif replaced or self.items or self.project_path or len(self.sites) > 1:
            self._set_dirty(True)
        self._after_site_change()

    def _show_surface_info(self):
        surface = self.surface
        if surface is None:
            st = self.sites[self.active]
            if st.unresolved:
                txt = (f"<b>Surface not found:</b> {st.unresolved}<br>Site ▸ Change Site Surface… to locate it.")
            else:
                txt = "No surface for this site yet. Site ▸ Change Site Surface… or File ▸ Open Point Cloud / DEM…"
            self.surface_info.setText(txt)
            return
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

    def _redraw_surface(self):
        if self.surface is not None:
            self.map.set_surface(self.surface, colour=self.act_colour.isChecked())
            self._set_map_items()

    # ------------------------------------------------------------------ sites
    def _unique_site_name(self, name: str, skip: int = -1) -> str:
        name = " ".join(str(name).split()) or "Site"
        taken = {s.name.casefold() for k, s in enumerate(self.sites) if k != skip}
        if name.casefold() not in taken:
            return name
        n = 2
        while f"{name} ({n})".casefold() in taken:
            n += 1
        return f"{name} ({n})"

    def _sync_site_combo(self):
        if not hasattr(self, "site_combo"):
            return
        self.site_combo.blockSignals(True)
        self.site_combo.clear()
        for k, st in enumerate(self.sites):
            n = len(self.items) if k == self.active else len(st.items)
            self.site_combo.addItem(f"{st.name}  ({n} volume{'s' if n != 1 else ''})")
            self.site_combo.setItemData(k, st.ref_path or "No surface yet", Qt.ToolTipRole)
        self.site_combo.setCurrentIndex(self.active)
        self.site_combo.blockSignals(False)
        self.site_combo.setEnabled(not self._loading)
        self.btn_site_add.setEnabled(not self._loading)
        self.btn_site_menu.setEnabled(not self._loading)

    def _rebuild_site_list_menu(self):
        for a in self._site_list_actions:
            self.site_list_menu.removeAction(a)
        self._site_list_actions = []
        for k, st in enumerate(self.sites):
            a = QAction(st.name, self, checkable=True)
            a.setChecked(k == self.active)
            a.setEnabled(not self._loading)
            a.triggered.connect(lambda _=False, k=k: self.switch_site(k))
            self.site_list_menu.addAction(a)
            self._site_list_actions.append(a)

    def _site_chosen(self, k: int):
        if k != self.active:
            self.switch_site(k)

    def _step_site(self, d: int):
        if len(self.sites) > 1:
            self.switch_site((self.active + d) % len(self.sites))

    def _stash(self):
        """Copy the window's working state back into the active site."""
        st = self.sites[self.active]
        st.surface, st.surface_path, st.surface_kwargs, st.surface_fp = (self.surface, self.surface_path,
                                                                        dict(self.surface_kwargs), self.surface_fp)
        st.unresolved = self._unresolved_surface
        st.items = list(self.items)
        st.undo, st.redo = self._undo, self._redo
        view = {"selected": self.list.currentRow()}
        if self.surface is not None:
            view["map_xlim"] = list(map(float, self.map.ax.get_xlim()))
            view["map_ylim"] = list(map(float, self.map.ax.get_ylim()))
        elif st.view.get("map_xlim"):
            view.update({k: st.view[k] for k in ("map_xlim", "map_ylim") if k in st.view})
        st.view = view

    def switch_site(self, k: int):
        if self._loading:
            self.statusBar().showMessage("Wait until the surface has loaded.", 4000)
            self._sync_site_combo()
            return
        if 0 <= k < len(self.sites) and k != self.active:
            self._activate(k)

    def _activate(self, k: int, stash: bool = True, load: bool = True):
        """Make site k the active one: its surface, volumes, undo history and map view."""
        if stash:
            self._stash()
        self.active = k
        st = self.sites[k]
        st.used = time.monotonic()
        self._clear_volumes()
        self.surface, self.surface_path, self.surface_kwargs, self.surface_fp = (st.surface, st.surface_path,
                                                                                dict(st.surface_kwargs), st.surface_fp)
        self._unresolved_surface = st.unresolved
        self._undo, self._redo = st.undo, st.redo
        for it in st.items:
            self._add_item(it, compute=False, mark_dirty=False)
        self.list.setCurrentRow(0 if self.items else -1)  # the site's saved selection is applied below
        self._update_undo_actions()
        if self.surface is not None and st.pending is not None:  # opened project reusing the loaded surface
            self._pending, st.pending = st.pending, None
            self._load_mode = "project"
            self._surface_loaded(self.surface, self.surface_path, self.surface_kwargs, self.surface_fp)
            return
        if self.surface is not None:
            self.units = units_from_crs(self.surface.crs)
            self._redraw_surface()
            self._show_surface_info()
            for i, it in enumerate(self.items):
                if it.result is None:
                    self.compute(i, refresh=False, errors=[])
            self._apply_site_view(st.view)
            self._refresh_all()
        else:
            self.map.clear_surface("Loading surface…" if (load and st.ref_path and not st.declined) else
                                   "No surface for this site")
            if self.view3d is not None:
                self.view3d.clear_scene()
            self._show_surface_info()
            self._apply_site_view(st.view)
            self._refresh_all()
            if load and st.ref_path and not st.declined:
                self._load_site_surface(st)
        self._after_site_change()

    def _after_site_change(self):
        self._evict_surfaces()
        self._sync_site_combo()
        self._update_title()
        self._update_buttons()
        if self.accuracy_dialog is not None and self.accuracy_dialog.isVisible():
            self.accuracy_dialog.reload()
        else:
            self._refresh_checkpoints()

    # ------------------------------------------------------------------ accuracy assessment
    def open_accuracy(self):
        if self.surface is None:
            QMessageBox.information(self, "Accuracy assessment", "Open this site's surface first.")
            return
        if self.accuracy_dialog is None:
            self.accuracy_dialog = AccuracyDialog(self)
        else:
            self.accuracy_dialog.reload()
        self.accuracy_dialog.show()
        self.accuracy_dialog.raise_()
        self.accuracy_dialog.activateWindow()

    def accuracy_data(self) -> dict:
        return self.sites[self.active].accuracy

    def set_accuracy_data(self, d: dict):
        self.sites[self.active].accuracy = d
        self._set_dirty(True)

    def _toggle_checkpoints(self, on):
        self.map.show_checkpoints = bool(on)
        self.map.refresh()

    def _refresh_checkpoints(self):
        d = self.accuracy_data()
        pts = [CheckPoint.from_dict(p) for p in d.get("points", [])]
        res = residuals(self.surface, pts) if (self.surface is not None and pts) else [None] * len(pts)
        self.update_checkpoint_overlay(pts, res)

    def update_checkpoint_overlay(self, pts, res):
        """Checkpoints on the map: triangles coloured by |Δz| (green / amber / red against the vertical target,
        or 5 and 10 cm without one); control points as grey squares."""
        st = AccuracySettings.from_dict(self.accuracy_data().get("settings"))
        z_to_m = getattr(getattr(self, "units", None), "z_to_m", 1.0) or 1.0
        good = st.target_v or 0.05 / z_to_m
        cps = []
        for p, r in zip(pts, res):
            if p.role == ROLE_CONTROL:
                colour = "#9aa3ad"
            elif r is None or r.dz is None:
                colour = "#ffd400"
            elif abs(r.dz) <= good:
                colour = "#2ecc71"
            elif abs(r.dz) <= 2 * good:
                colour = "#f39c12"
            else:
                colour = "#e74c3c"
            cps.append({"x": p.x, "y": p.y, "name": p.name, "colour": colour, "control": p.role == ROLE_CONTROL})
        self.map.set_checkpoints(cps)

    def _apply_site_view(self, v: dict):
        if "map_xlim" in v and "map_ylim" in v and self.surface is not None:
            self.map.ax.set_xlim(*v["map_xlim"])
            self.map.ax.set_ylim(*v["map_ylim"])
            self.map.canvas.draw_idle()
        sel = v.get("selected", -1)
        if isinstance(sel, int) and 0 <= sel < len(self.items):
            self.list.setCurrentRow(sel)

    def _reloadable(self, st: SiteState) -> bool:
        if st.surface_path and os.path.exists(st.surface_path):
            return True
        return bool(self.project_path and usable_cache(self.project_path, st.ref_path, st.surface_kwargs,
                                                       st.cache_key)[0])

    def _evict_surfaces(self):
        """Keep at most KEEP_SURFACES surfaces in memory: unload the least recently used other sites'."""
        others = sorted((s for k, s in enumerate(self.sites) if k != self.active and s.surface is not None),
                        key=lambda s: s.used, reverse=True)
        for st in others[KEEP_SURFACES - 1:]:
            if self._reloadable(st):
                st.surface = None

    def _load_site_surface(self, st: SiteState):
        """Load the active site's surface: from the project's processed-surface cache if usable, else the file
        (asking to locate it if it has moved)."""
        pending, st.pending = st.pending, None
        ref = st.ref_path
        if not ref:
            return
        self._pending = pending
        self._load_mode = "project" if pending is not None else "reload"
        if self.project_path:
            cp, reason = usable_cache(self.project_path, ref, st.surface_kwargs, st.cache_key)
            if cp:  # processed surface saved with the project: skip reading/gridding/gap filling
                meta = read_cache_meta(cp) or {}
                self.statusBar().showMessage(f"Opening processed surface from cache ({reason})…")
                self._start_load(LoadTask(ref, {}, loader=lambda prog, c=cp: (
                    prog("Loading processed surface", 0.3), load_surface_cache(c))[1]),
                    ref, dict(st.surface_kwargs), meta.get("fingerprint"))
                return
            if reason == "surface file changed":
                self.statusBar().showMessage("The surface file changed since the cache was saved — "
                                             "reprocessing it.", 10000)
        surf_path = st.surface_path
        if surf_path is None:
            ans = QMessageBox.question(
                self, "Surface not found",
                (f"Site “{st.name}”: " if len(self.sites) > 1 else "")
                + f"the surface file was not found:\n{ref}\n\nLocate it now?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
            if ans == QMessageBox.Yes:
                ext = os.path.splitext(ref)[1]
                surf_path, _ = QFileDialog.getOpenFileName(
                    self, f"Locate {os.path.basename(ref)}", os.path.dirname(self.project_path or ref),
                    f"Surface (*{ext});;All files (*)")
            if not surf_path:
                st.declined = True
                self._pending, self._load_mode = None, "user"
                self.map.clear_surface("Surface not found")
                self._show_surface_info()
                self.statusBar().showMessage("Opened without this site's surface — use Site ▸ Change Site "
                                             "Surface… to compute its volumes.", 12000)
                return
            if self._pending is not None:
                self._pending["surface_relocated"] = True
            else:
                self._set_dirty(True)
        self.open_surface(surf_path, kwargs=dict(st.surface_kwargs), target="replace")

    def _create_site(self, name: str, auto_name: bool = False) -> SiteState:
        """Add an empty site and make it active."""
        keys = {s.cache_key for s in self.sites} | self._removed_cache_keys
        st = SiteState(self._unique_site_name(name), cache_key=new_cache_key(keys), auto_name=auto_name)
        self._stash()
        self.sites.append(st)
        self._activate(len(self.sites) - 1, stash=False, load=False)
        self._set_dirty(True)
        return st

    def new_site(self):
        if self._loading:
            return
        default = self._unique_site_name(f"Site {len(self.sites) + 1}")
        name, ok = QInputDialog.getText(self, "New site", "Site name (you can rename it later):", text=default)
        if not ok:
            return
        name = name.strip() or default
        self._create_site(name, auto_name=(name == default))
        self.open_surface(target="replace")

    def rename_site(self):
        st = self.sites[self.active]
        name, ok = QInputDialog.getText(self, "Rename site", "Site name:", text=st.name)
        if ok and name.strip() and name.strip() != st.name:
            st.name = self._unique_site_name(name.strip(), skip=self.active)
            st.auto_name = False
            self._set_dirty(True)
            self._sync_site_combo()

    def remove_site(self):
        if self._loading:
            return
        if len(self.sites) == 1:
            QMessageBox.information(self, "Remove site", "A project needs at least one site. Use File ▸ New "
                                                         "Project to start over.")
            return
        st = self.sites[self.active]
        n = len(self.items)
        if QMessageBox.question(self, "Remove site", f"Remove site “{st.name}”"
                                + (f" and its {n} volume{'s' if n != 1 else ''}" if n else "")
                                + " from the project?\n\nThis can't be undone. The surface file itself is not "
                                "deleted.") != QMessageBox.Yes:
            return
        if st.cache_key:
            self._removed_cache_keys.add(st.cache_key)
        del self.sites[self.active]
        self._activate(min(self.active, len(self.sites) - 1), stash=False)
        self._set_dirty(True)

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
        """Delete every selected volume (one undo step)."""
        rows = self.selected_rows()
        if not rows or self.list.state() == QAbstractItemView.EditingState:
            return
        if len(rows) == 1:
            question = f"Delete “{self.items[rows[0]].name}”?"
        else:
            names = [self.items[r].name for r in rows]
            shown = "\n".join(f"  • {n}" for n in names[:12]) + (f"\n  … and {len(names) - 12} more" if len(names) > 12 else "")
            question = f"Delete these {len(rows)} volumes?\n\n{shown}"
        title = "Delete volume" if len(rows) == 1 else "Delete volumes"
        if QMessageBox.question(self, title, question) != QMessageBox.Yes:
            return
        self._checkpoint("Delete volume" if len(rows) == 1 else f"Delete {len(rows)} volumes")
        self.list.blockSignals(True)
        for r in sorted(rows, reverse=True):
            del self.items[r]
            self.list.takeItem(r)
        self.list.clearSelection()
        if self.items:
            self.list.setCurrentRow(min(rows[0], len(self.items) - 1))
        self.list.blockSignals(False)
        self._set_dirty(True)
        self._refresh_all()
        self._update_buttons()
        if len(rows) > 1:
            self.statusBar().showMessage(f"Deleted {len(rows)} volumes (Ctrl+Z to undo)", 6000)

    # ------------------------------------------------------------------ multiple selection
    def selected_rows(self) -> list:
        """Rows of the selected volumes, in list order (the current volume if nothing is highlighted)."""
        rows = sorted({ix.row() for ix in self.list.selectedIndexes()})
        if not rows and self.list.currentRow() >= 0 and self.list.currentItem() is not None \
                and self.list.currentItem().isSelected():
            rows = [self.list.currentRow()]
        return [r for r in rows if 0 <= r < len(self.items)]

    def select_all_volumes(self):
        if self.list.state() != QAbstractItemView.EditingState:
            self.list.selectAll()

    def _multi_selection_changed(self):
        self._set_map_items()
        self._update_buttons()
        self._show_result(self.list.currentRow())

    def _set_map_items(self):
        cur = self.list.currentRow()
        self.map.set_items(self.items, cur, [r for r in self.selected_rows() if r != cur])

    def compute_selected(self):
        rows = self.selected_rows()
        if len(rows) <= 1:
            self.compute(rows[0] if rows else self.list.currentRow())
            return
        errors = []
        for r in rows:
            self.compute(r, refresh=False, errors=errors)
        self._refresh_all()
        if errors:
            QMessageBox.warning(self, "Compute failed", "\n".join(errors))

    def _add_selected_export_menu(self, menu):
        menu.addAction("PDF &Report…", lambda: self.create_report(scope="selected"))
        menu.addAction("Results &CSV…", lambda: self.export("csv", scope="selected"))
        menu.addAction("&GeoJSON (with settings)…", lambda: self.export("geojson", scope="selected"))
        menu.addAction("&JSON report…", lambda: self.export("json", scope="selected"))
        menu.addAction("&Perimeters && Contours (DXF, KML, SHP, GPKG)…", lambda: self.export_vectors(scope="selected"))
        return menu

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
        if not li.isSelected():  # right-click outside the selection selects just that volume
            self.list.setCurrentItem(li)
        else:  # keep the selection; make the clicked volume the current one
            self.list.setCurrentItem(li, QItemSelectionModel.NoUpdate)
        n = len(self.selected_rows())
        menu = QMenu(self)
        if n == 1:
            menu.addAction("Rename\tF2", self.rename_volume)
            menu.addAction("Settings…\tCtrl+E", self.edit_settings)
            menu.addAction("Compute\tF5", self.compute_selected)
            menu.addAction("Zoom to\tZ", self._zoom_selected)
            menu.addAction("Duplicate\tCtrl+D", self.duplicate_volume)
        else:
            menu.addAction(f"Compute {n} volumes\tF5", self.compute_selected)
            menu.addAction(f"Zoom to {n} volumes\tZ", self._zoom_selected)
        exp = menu.addMenu("Export selected" if n > 1 else "Export this volume")
        self._add_selected_export_menu(exp)
        menu.addSeparator()
        menu.addAction("Select all\tCtrl+A", self.select_all_volumes)
        menu.addAction(f"Delete {n} volumes\tDel" if n > 1 else "Delete\tDel", self.delete_volume)
        menu.exec(self.list.viewport().mapToGlobal(pos))

    def _selection_changed(self, row):
        self._set_map_items()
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
        n = len(self.selected_rows())
        self.btn_settings.setEnabled(self.list.currentRow() >= 0 and n <= 1)
        self.btn_del.setEnabled(n > 0)
        self.btn_compute.setEnabled(n > 0)
        self.btn_del.setText(f"Delete ({n})" if n > 1 else "Delete")
        self.btn_compute.setText(f"Compute ({n})" if n > 1 else "Compute")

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
        self._set_map_items()
        self._show_result(self.list.currentRow())
        if self.tabs.currentIndex() == 1:
            self._update_3d()
        else:
            self._3d_ready = False

    def _selection_total(self) -> str:
        """' · 3 selected: net 1,234 yd³' when several volumes are selected."""
        rows = self.selected_rows()
        if len(rows) < 2:
            return ""
        res = [self.items[r].result for r in rows if self.items[r].result is not None]
        if not res:
            return f"<br>{len(rows)} selected (not computed)"
        uk = self.volume_units[0] if self.volume_units else None
        total = sum(x.net_conv[uk] for x in res) if uk else sum(x.net for x in res)
        label = VOLUME_UNITS[uk][0] if uk else res[0].units["volume_label"]
        missing = len(rows) - len(res)
        return (f"<br>{len(rows)} selected — total net {total:,.1f} {label}"
                + (f" ({missing} not computed)" if missing else ""))

    def _show_result(self, i):
        self.table.clearContents()
        self.table.clearSpans()
        self.warn.setText("")
        if i < 0 or i >= len(self.items) or self.items[i].result is None:
            self.result_title.setText("<b>Results</b>" + (" — not computed" if i >= 0 else ""))
            return
        r = self.items[i].result
        u = r.units
        self.result_title.setText(f"<b>Results — {r.name}</b> ({u['volume_label']})" + self._selection_total())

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
        rows = self.selected_rows() or ([self.list.currentRow()] if self.list.currentRow() >= 0 else [])
        if rows:
            b = [self.items[r].polygon.bounds for r in rows]
            bounds = (min(x[0] for x in b), min(x[1] for x in b), max(x[2] for x in b), max(x[3] for x in b))
            self.map.zoom_to(bounds)
            if self.tabs.currentIndex() == 1 and self.view3d is not None and self.view3d.ok:
                self.view3d.reset_view(bounds)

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
            if self.view3d is not None:
                self.view3d.clear_scene()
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
        site = f" — {self.sites[self.active].name}" if len(getattr(self, "sites", [])) > 1 else ""
        self.setWindowTitle(f"{name}{' *' if self.dirty else ''}{site} — VolCalc")

    def _last_dir(self) -> str:
        if self.project_path:
            return os.path.dirname(self.project_path)
        if self.surface_path:
            return os.path.dirname(self.surface_path)
        return ""

    def _maybe_save(self) -> bool:
        """Ask to save unsaved changes. False means the user cancelled."""
        if not self.dirty or not (self.items or self.surface is not None or len(self.sites) > 1
                                  or any(s.items for s in self.sites)):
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
        stem = os.path.splitext(os.path.basename(self.surface_path))[0] if self.surface_path else ""
        st = SiteState(stem or "Site 1", surface=self.surface, surface_path=self.surface_path,
                       surface_kwargs=dict(self.surface_kwargs), surface_fp=self.surface_fp,
                       auto_name=self.surface is None, used=time.monotonic())
        self.sites, self.active, self._removed_cache_keys = [st], 0, set()
        self._undo, self._redo = st.undo, st.redo
        self._update_undo_actions()
        self._set_dirty(False)
        self._refresh_all()
        self._after_site_change()
        self.statusBar().showMessage("New project — the current surface stays loaded.", 6000)

    def _collect_view(self) -> dict:
        """Project-wide view settings (each site keeps its own map extent and selection)."""
        v = {"colour_hillshade": self.act_colour.isChecked(), "volume_units": list(self.volume_units),
             "report": self.report_meta, "tab": self.tabs.currentIndex()}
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
        self._apply_site_view(v)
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
        self._stash()
        sites = []
        for st in self.sites:
            vols = []
            for it in st.items:
                rec = result_record(it.result) if it.result is not None else it.last_result
                it.last_result = rec
                vols.append(ProjectVolume(it.name, it.polygon, it.settings, asdict(it.display), it.visible, rec))
            crs = st.surface.crs.to_wkt() if st.surface is not None and st.surface.crs else st.crs_wkt
            # the reference is kept even if the file is missing
            sites.append(Site(name=st.name, surface_path=st.ref_path, surface_kwargs=st.surface_kwargs, crs_wkt=crs,
                              volumes=vols, view=dict(st.view), notes=st.notes, cache_key=st.cache_key,
                              accuracy=st.accuracy))
        proj = Project(sites=sites, view=self._collect_view(), active_site=self.active)
        old_path = self.project_path
        try:
            save_project(path, proj)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Save failed", f"Could not save {path}:\n{e}")
            return False
        if self.act_cache.isChecked():
            for st in self.sites:
                if st.surface is not None:
                    self._write_cache(path, st)
                elif old_path and os.path.abspath(old_path) != os.path.abspath(path):
                    # unloaded site, "Save As": take its cache along if it is still valid
                    cp, _ = usable_cache(old_path, st.ref_path, st.surface_kwargs, st.cache_key)
                    if cp:
                        try:
                            shutil.copy2(cp, cache_path_for(path, st.cache_key))
                        except OSError:
                            pass
        for key in self._removed_cache_keys:  # caches of removed sites
            cp = cache_path_for(path, key)
            if key not in {s.cache_key for s in self.sites} and os.path.exists(cp):
                try:
                    os.remove(cp)
                except OSError:
                    pass
        self.project_path = os.path.abspath(path)
        self._add_recent(self.project_path)
        self._set_dirty(False)
        self.statusBar().showMessage(f"Saved {self.project_path}", 6000)
        return True

    def _write_cache(self, project_path: str, st: SiteState):
        """Save a site's processed surface next to the project unless an identical cache is already there."""
        cp = cache_path_for(project_path, st.cache_key)
        meta = read_cache_meta(cp)
        if meta and fingerprints_match(meta.get("fingerprint"), st.surface_fp):
            return
        self.statusBar().showMessage(f"Saving processed surface ({st.name})…")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            size = save_surface_cache(cp, st.surface, st.surface_fp)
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
        self._stash()
        loaded = [st for st in self.sites if st.surface is not None]  # reuse a surface already in memory
        self._clear_volumes()
        self.project_path = os.path.abspath(path)
        self._add_recent(self.project_path)
        self.surface, self.surface_path, self.surface_kwargs, self.surface_fp = None, None, {}, None
        self._unresolved_surface = None
        self.sites, self._removed_cache_keys = [], set()
        for s_ in proj.sites:
            st = SiteState(s_.name, cache_key=s_.cache_key, surface_path=s_.surface_path,
                           surface_kwargs=dict(s_.surface_kwargs), crs_wkt=s_.crs_wkt, view=dict(s_.view),
                           notes=s_.notes, accuracy=dict(s_.accuracy))
            st.unresolved = s_.surface_stored_path if s_.surface_path is None else None
            st.items = [VolumeItem(v.name, v.polygon, v.settings, display_from_dict(v.display), None, v.visible,
                                   v.last_result) for v in s_.volumes]
            st.pending = {"view": dict(s_.view), "volumes": s_.volumes, "surface_relocated": False,
                          "saved_with": proj.saved_with}
            ref = s_.surface_path or s_.surface_stored_path
            for old in loaded:
                if (ref and old.surface_path
                        and os.path.normcase(os.path.abspath(ref)) == os.path.normcase(old.surface_path)
                        and old.surface_kwargs == st.surface_kwargs):
                    st.surface, st.surface_fp = old.surface, old.surface_fp
                    break
            self.sites.append(st)
        if not self.sites:
            self.sites = [SiteState("Site 1", auto_name=True)]
        self._apply_view(proj.view)  # project-wide: units, report details, tab, 3D tilt
        self._set_dirty(False)
        self._activate(proj.active_site if 0 <= proj.active_site < len(self.sites) else 0, stash=False)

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
        """Computed volumes for 'all', 'visible' or 'selected' (all selected volumes, in list order)."""
        sel = set(self.selected_rows()) if scope == "selected" else None
        out = []
        for j, it in enumerate(self.items):
            if it.result is None:
                continue
            if scope == "visible" and not it.visible:
                continue
            if sel is not None and j not in sel:
                continue
            out.append(it)
        return out

    def _load_surface_sync(self, st: SiteState) -> bool:
        """Load a site's surface now (for an all-sites report or export), with progress in the status bar."""
        ref = st.ref_path
        if not ref:
            return False

        def prog(msg, f):
            self._on_progress(f"{st.name}: {msg}", f)
            QApplication.processEvents()

        self.progress.setVisible(True)
        try:
            cp = usable_cache(self.project_path, ref, st.surface_kwargs, st.cache_key)[0] if self.project_path else None
            if cp:
                prog("loading processed surface", 0.3)
                st.surface = load_surface_cache(cp)
                st.surface_fp = (read_cache_meta(cp) or {}).get("fingerprint")
            elif st.surface_path and os.path.exists(st.surface_path):
                is_pc = os.path.splitext(st.surface_path)[1].lower() in POINT_CLOUD_EXT
                kwargs = dict(st.surface_kwargs) if is_pc else {}
                st.surface_fp = fingerprint(st.surface_path, kwargs)
                st.surface = load_surface(st.surface_path, progress=prog, **kwargs)
            else:
                return False
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(f"{st.name}: surface could not be loaded ({e})", 10000)
            return False
        finally:
            self.progress.setVisible(False)
        st.used = time.monotonic()
        return True

    def _all_sites(self, need_surface: bool):
        """[(site, computed volumes)] for every site, loading surfaces and computing volumes as needed.
        Sites whose surface can't be found are listed in the second return value."""
        self._stash()
        out, missing_sites = [], []
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for st in self.sites:
                if not st.items:
                    continue
                todo = [it for it in st.items if it.result is None]
                if (todo or need_surface) and st.surface is None and not self._load_surface_sync(st):
                    missing_sites.append(st.name)
                    continue
                for it in todo:
                    try:
                        it.result = compute_volume(st.surface, it.polygon, it.settings, name=it.name)
                    except Exception as e:  # noqa: BLE001
                        self.statusBar().showMessage(f"{st.name} / {it.name}: {e}", 8000)
                done = [it for it in st.items if it.result is not None]
                if done:
                    out.append((st, done))
        finally:
            QApplication.restoreOverrideCursor()
        return out, missing_sites

    def _n_all_sites(self) -> int:
        """Volumes in all sites (computed or not)."""
        return sum(len(self.items) if k == self.active else len(s.items) for k, s in enumerate(self.sites))

    def _same_crs_everywhere(self) -> bool:
        from pyproj import CRS

        self._stash()
        crs = []
        for st in self.sites:
            wkt = st.surface.crs.to_wkt() if st.surface is not None and st.surface.crs else st.crs_wkt
            if st.items:
                crs.append(CRS.from_wkt(wkt) if wkt else None)
        return bool(crs) and all(c is not None and c == crs[0] for c in crs)

    def _default_scope(self, requested: Optional[str]) -> str:
        """Use the selection by default when several (but not all) computed volumes are selected."""
        if requested:
            return requested
        n_sel, n_all = len(self._export_items("selected")), len(self._export_items("all"))
        return "selected" if 1 < n_sel < n_all else "all"

    def _export_base(self, scope: str, default: str) -> str:
        base = os.path.splitext(os.path.basename(self.project_path))[0] if self.project_path else default
        if len(self.sites) > 1 and scope != "all_sites":
            base = f"{base}_{_safe_name(self.sites[self.active].name)}"
        if scope == "selected":
            chosen = self._export_items("selected")
            base = f"{base}_{_safe_name(chosen[0].name)}" if len(chosen) == 1 else f"{base}_selected"
        return base

    def create_report(self, scope: Optional[str] = None):
        from ..report import ReportMeta, build_report
        from .report_dialog import ReportDialog

        multi = len(self.sites) > 1
        self._stash()
        n_cp = sum(len(st.accuracy.get("points", [])) for st in self.sites)
        if not any(it.result is not None for it in self.items) and not (multi and self._n_all_sites()) and not n_cp:
            QMessageBox.information(self, "Nothing to report", "Compute at least one volume first.")
            return
        qs = QSettings("VolCalc", "VolCalc")
        meta = ReportMeta.from_dict(self.report_meta)
        # who prepared it and the logo carry over between projects
        meta.prepared_by = meta.prepared_by or qs.value("report_prepared_by", "") or ""
        meta.organization = meta.organization or qs.value("report_organization", "") or ""
        meta.logo_path = meta.logo_path or qs.value("report_logo", "") or ""
        dlg = ReportDialog(meta, scope=self._default_scope(scope), n_selected=len(self._export_items("selected")),
                           n_sites=len(self.sites), n_checkpoints=n_cp if multi else
                           len(self.accuracy_data().get("points", [])), parent=self)
        if dlg.exec() != ReportDialog.Accepted:
            return
        meta, scope = dlg.values()
        qs.setValue("report_prepared_by", meta.prepared_by)
        qs.setValue("report_organization", meta.organization)
        qs.setValue("report_logo", meta.logo_path)
        if meta.to_dict() != (self.report_meta or {}):
            self.report_meta = meta.to_dict()
            self._set_dirty(True)
        if scope == "all_sites":
            groups, missing = self._all_sites(need_surface=True)
            if missing:
                QMessageBox.warning(self, "Sites left out", "These sites' surfaces could not be found, so they are "
                                    "not in the report:\n\n" + "\n".join(missing))
            from types import SimpleNamespace

            chosen = [SimpleNamespace(name=it.name, polygon=it.polygon, settings=it.settings, result=it.result,
                                      display=it.display, site=st.name, surface=st.surface)
                      for st, items in groups for it in items]
        else:
            chosen = self._export_items(scope)
        accuracy = []
        if meta.include_accuracy:
            for st in (self.sites if scope == "all_sites" else [self.sites[self.active]]):
                pts = st.accuracy.get("points") or []
                if not pts:
                    continue
                if st.surface is None and not self._load_surface_sync(st):
                    continue
                accuracy.append({"site": st.name if multi else "", "surface": st.surface,
                                 "points": [CheckPoint.from_dict(p) for p in pts],
                                 "settings": AccuracySettings.from_dict(st.accuracy.get("settings"))})
        if not chosen and not accuracy:
            QMessageBox.information(self, "Nothing to report", "No computed volumes match that choice.")
            return
        base = self._export_base(scope, "volume_report" if chosen else "accuracy_report")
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
            if not chosen and meta.title == ReportMeta().title:
                meta.title = "Positional Accuracy Report"
            info = build_report(path, self.surface, chosen, meta, units=self.volume_units, progress=prog,
                                accuracy=accuracy)
            if scope == "all_sites":
                self._evict_surfaces()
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

    def export_vectors(self, scope: Optional[str] = None):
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
                           contours=qs.value("export_contours", True) not in (False, "false"),
                           scope=self._default_scope(scope), n_selected=len(self._export_items("selected")), parent=self)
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
        base = self._export_base(v["scope"], "volumes")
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

    def export(self, kind, scope: Optional[str] = None):
        """scope: 'all', 'selected', or None to ask when several (but not all) volumes are selected."""
        if not any(it.result is not None for it in self.items):
            QMessageBox.information(self, "Nothing to export", "Compute at least one volume first.")
            return
        groups = None
        if kind != "tif":
            multi = len(self.sites) > 1
            can_all_sites = multi and (kind != "geojson" or self._same_crs_everywhere())
            if scope is None and (self._default_scope(None) == "selected" or can_all_sites):
                n_sel, n_all = len(self._export_items("selected")), len(self._export_items("all"))
                box = QMessageBox(QMessageBox.Question, "Export", "Which volumes do you want to export?", parent=self)
                if multi and kind == "geojson" and not can_all_sites:
                    box.setInformativeText("All sites can't go in one GeoJSON file: their coordinate systems "
                                           "differ.")
                buttons = {}
                if self._default_scope(None) == "selected":
                    buttons[box.addButton(f"Selected ({n_sel})", QMessageBox.AcceptRole)] = "selected"
                buttons[box.addButton(f"This site ({n_all})" if multi else f"All ({n_all})",
                                      QMessageBox.AcceptRole)] = "all"
                if can_all_sites:
                    buttons[box.addButton(f"All sites ({self._n_all_sites()})", QMessageBox.AcceptRole)] = "all_sites"
                box.addButton(QMessageBox.Cancel)
                box.setDefaultButton(next(iter(buttons)))
                box.exec()
                if box.clickedButton() not in buttons:
                    return
                scope = buttons[box.clickedButton()]
            scope = scope or "all"
            if scope == "all_sites":
                groups, missing = self._all_sites(need_surface=False)
                if missing:
                    QMessageBox.warning(self, "Sites left out", "Volumes in these sites have not been computed and "
                                        "their surfaces could not be found:\n\n" + "\n".join(missing))
                done = [it for _st, items in groups for it in items]
            else:
                done = self._export_items(scope)
            if not done:
                QMessageBox.information(self, "Nothing to export", "None of the selected volumes has been computed.")
                return
        else:
            scope, done = "all", [it for it in self.items if it.result is not None]
        filt = {"csv": "CSV (*.csv)", "geojson": "GeoJSON (*.geojson)", "json": "JSON (*.json)",
                "tif": "GeoTIFF (*.tif)"}[kind]
        path, _ = QFileDialog.getSaveFileName(self, "Export", os.path.join(
            self._last_dir(), f"{self._export_base(scope, 'volumes')}.{kind}"), filt)
        if not path:
            return
        def to_dict(it, site=None):
            d = it.result.to_dict()
            d["settings"] = {k: (v.value if hasattr(v, "value") else v) for k, v in vars(it.settings).items()}
            return {"site": site, **d} if site is not None else d

        if groups is not None:  # all sites: site name on every row
            dicts = [to_dict(it, st.name) for st, items in groups for it in items]
        else:
            dicts = [to_dict(it) for it in done]
        try:
            if kind == "csv":
                write_results_csv(path, dicts)
            elif kind == "geojson":
                crs = self.surface.crs if self.surface is not None else groups[0][0].surface.crs
                write_results_geojson(path, [(it.polygon, d) for it, d in zip(done, dicts)], crs)
            elif kind == "json":
                if groups is not None:
                    doc = {"sites": [{"site": st.name, "surface": st.ref_path,
                                      "surface_info": st.surface.info if st.surface is not None else None,
                                      "results": [d for d in dicts if d["site"] == st.name]} for st, _ in groups]}
                else:
                    doc = {"surface": self.surface.source, "surface_info": self.surface.info, "results": dicts}
                with open(path, "w") as f:
                    json.dump(doc, f, indent=2, default=float)
            else:
                i = self.list.currentRow()
                it = self.items[i] if i >= 0 else done[0]
                if it.result is None:
                    raise ValueError("Selected volume has no result.")
                write_dz_geotiff(it.result, path, self.surface.crs)
            what = "" if kind == "tif" else f" ({len(done)} volume{'s' if len(done) != 1 else ''})"
            self.statusBar().showMessage(f"Saved {path}{what}", 6000)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "Export failed", str(e))


def _safe_name(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip().replace(" ", "_")
    return keep[:40] or "volume"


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
