"""VolCalc desktop app (PySide6)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import traceback

import numpy as np
from dataclasses import asdict, dataclass, field, replace
from typing import Optional

from PySide6.QtCore import QItemSelectionModel, QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QIcon, QKeySequence
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDockWidget,
                               QFileDialog, QHBoxLayout, QLineEdit,
                               QHeaderView, QInputDialog, QToolButton,
                               QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QTableWidget, QTableWidgetItem, QToolBar, QVBoxLayout,
                               QWidget)
from shapely.geometry import Polygon

from ..base import BASE_LABELS, BaseMethod
from ..io_vector import read_polygons, write_results_csv, write_results_geojson
from .. import __version__
from ..cache import (cache_path_for, fingerprint, fingerprints_match, load_surface_cache, read_cache_meta,
                     save_surface_cache, usable_cache)
from ..cancel import Cancelled
from ..accuracy import ROLE_CONTROL, AccuracySettings, CheckPoint, residuals, site_sigma_z
from ..materials import MASS_UNITS, mass, mass_label
from ..sections import Section, next_name
from ..project import (PROJECT_EXT, Project, ProjectVolume, Site, changed_since_save, load_project, new_cache_key,
                       result_record,
                       save_project)
from ..surface import POINT_CLOUD_EXT, load_surface
from ..models import is_point_cloud
from .viewer import HOME, VIEW_2D, VIEW_3D, CentralTabs
from ..units import DEFAULT_VOLUME_UNITS, VOLUME_UNITS, units_from_crs
from ..volume import VolumeResult, VolumeSettings, compute_volume, write_dz_geotiff
from . import view3d
from .accuracy_dialog import AccuracyDialog
from .load_dialog import PointCloudDialog
from .home import HomePage
from .progress_window import ProgressWindow
from .layers import Layer, LayersPanel
from .map_view import MapView
from ..display import DisplaySettings, display_from_dict
from ..contours import FORMATS as CONTOUR_FORMATS, ContourSettings, export_contours, generate as generate_contours
from ..exclusions import ExclusionArea, apply_exclusions, raw_of, read_areas
from .info import info_label, with_info
from .tools import ContourDialog, MeasurePanel
from ..project_folder import (copy_files, human_size, is_project_folder, make_folder, outside_files,
                              project_files)
from .sections_panel import SectionPanel
from .settings_dialog import MaterialDialog, VolumeSettingsDialog
from .icons import layer_icon, tool_icon
from .prefs import settings as _prefs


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
    exclusions: list = field(default_factory=list)  # ExclusionArea: removed from the surface and interpolated
    sections: list = field(default_factory=list)  # Section: cross-section lines
    ortho_path: Optional[str] = None  # orthophoto draped on the map, the 3D view and the report
    ortho_options: dict = field(default_factory=dict)  # OrthoOptions.to_dict(): defined CRS, shift, appearance
    surface_models: list = field(default_factory=list)  # models.SurfaceModel: extra DEMs / DSMs
    model_surfaces: dict = field(default_factory=dict)  # name -> Surface matched to the site surface (runtime)
    volume_surface: str = ""  # the model volumes are computed from ("" = the site surface)
    changes: list = field(default_factory=list)  # models.Change
    change_results: dict = field(default_factory=dict)  # Change.label -> ChangeResult (runtime)
    surface_name: str = ""  # the ★ dataset's name ("" = its file name)
    surface_outdated: bool = False  # the ★ point cloud was edited after its surface was made (see _outdated)
    point_edits: dict = field(default_factory=dict)  # abs point cloud path -> pcedit.PointEdits (the project's)

    @property
    def ortho_key(self) -> Optional[str]:
        """What the loaded orthophoto must match: its file and how it is read."""
        import json

        return f"{self.ortho_path}|{json.dumps(self.ortho_options or {}, sort_keys=True)}" if self.ortho_path \
            else None

    @property
    def ref_path(self) -> Optional[str]:
        return self.surface_path or self.unresolved


MAX_RECENT = 8
_NO_EDITS = (None, np.zeros(0, np.int64), np.zeros(0, np.uint8), ())  # PointEdits.state() of no edits
TAB_HOME, TAB_MAP, TAB_3D = HOME, VIEW_2D, VIEW_3D  # central pages: Home, the viewer in 2D, in 3D
MAX_UNDO = 100
KEEP_SURFACES = 3  # loaded surfaces kept in memory (the active site's + recently used); results are always kept


class _Signals(QObject):
    progress = Signal(str, float)
    done = Signal(object)
    failed = Signal(str)
    cancelled = Signal()


class _Task(QRunnable):
    """A background job that can be cancelled: work(progress) gets a progress callback that raises Cancelled
    once cancel() was called (at the job's next progress report)."""

    def __init__(self):
        super().__init__()
        self.sig = _Signals()
        self.is_cancelled = False

    def cancel(self):
        self.is_cancelled = True

    def _prog(self, m, f):
        if self.is_cancelled:
            raise Cancelled()
        self.sig.progress.emit(m, f)

    def work(self, prog):  # pragma: no cover - overridden
        raise NotImplementedError

    @Slot()
    def run(self):
        try:
            res = self.work(self._prog)
            if self.is_cancelled:
                raise Cancelled()
            self.sig.done.emit(res)
        except Cancelled:
            self.sig.cancelled.emit()
        except Exception as e:  # noqa: BLE001
            if self.is_cancelled:
                self.sig.cancelled.emit()
            else:
                self.sig.failed.emit(self._message(e))

    @staticmethod
    def _message(e) -> str:
        return str(e)


class LoadTask(_Task):
    def __init__(self, path, kwargs, loader=None):
        super().__init__()
        self.path, self.kwargs, self.loader = path, kwargs, loader

    def work(self, prog):
        return self.loader(prog) if self.loader else load_surface(self.path, progress=prog, **self.kwargs)

    @staticmethod
    def _message(e) -> str:
        return f"{e}\n\n{traceback.format_exc()}"


class FuncTask(_Task):
    """Run fn(progress) in the background; progress(message, fraction)."""

    def __init__(self, fn):
        super().__init__()
        self.fn = fn

    def work(self, prog):
        return self.fn(prog)


class OrthoTask(_Task):
    """Read an orthophoto over a surface's area in the background (cancelling discards it)."""

    def __init__(self, path, surface, options=None):
        super().__init__()
        self.path, self.surface, self.options = path, surface, options

    def work(self, prog):
        from ..ortho import OrthoOptions, read_ortho

        return read_ortho(self.path, self.surface, options=OrthoOptions.from_dict(self.options))


class ModelTask(_Task):
    """Load a surface model and match it to the site surface (coordinate system, vertical unit)."""

    def __init__(self, path, kwargs, target):
        super().__init__()
        self.path, self.kwargs, self.target = path, dict(kwargs or {}), target

    def work(self, prog):
        from ..models import match_surface

        surf = load_surface(self.path, progress=lambda m, f: prog(m, 0.9 * f), **self.kwargs)
        prog("Matching it to the site", 0.95)
        return match_surface(surf, self.target)


RESULT_ROWS = ["Cut volume (above base)", "Fill volume (below base)", "Total volume (cut − fill)",
               "Uncertainty (±1σ)", "Tonnage (net)", "2D area", "Base surface",
               "Base elevation (min / mean / max)", "Perimeter misfit (mean / RMSE)",
               "Sensitivity per unit base shift", "Voids interpolated", "Method", "Cross-check"]
# shown when the pointer is over a row's name in the Results panel (same order as RESULT_ROWS)
RESULT_HELP = [
    "Material above the base surface inside the polygon: the pile itself.",
    "Space below the base surface inside the polygon, where the ground dips under it (a hollow or pit, or a base "
    "drawn above the ground). Usually small for a stockpile.",
    "The net volume, cut minus fill: the figure to report for a stockpile.",
    "How far the total volume could be off (one standard deviation), from the surface's vertical accuracy σz "
    "(Volume Settings ▸ Advanced, or the accuracy assessment) over the polygon's area, combined with how well "
    "the base fits the ground at the toe. Hover over a value for the 95% figure. Blank without a σz.",
    "Total volume × the material's bulk density (Volume Settings ▸ Material). Blank without a density.",
    "The polygon's footprint seen from above (plan area).",
    "The surface the volume is measured from (Volume Settings ▸ Base Surface).",
    "The lowest, average and highest elevation of the base surface inside the polygon.",
    "Ground minus base along the polygon's outline. Near 0: the base meets the ground at the toe. A large mean or "
    "RMSE means the outline crosses the pile or a hollow, or the base doesn't follow the ground there.",
    "How much the total volume changes if the base is one elevation unit higher or lower (equal to the area): "
    "shows how much a small base error matters.",
    "Share of the polygon that had no data (laser shadows, water) and was filled by interpolation. Over 10% "
    "gets a warning.",
    "How the volume was measured (Volume Settings ▸ Method). Grid: the surface's cells (size shown). TIN: "
    "triangles joining the point cloud's points themselves, clipped to the outline: no cell size, no gap filling.",
    "With Method TIN: the grid's total volume for the same outline and base, and how far the TIN differs from "
    "it. A difference of more than a few percent points to stray points, an outline running past the data or a "
    "grid that's too coarse.",
]


class _Panel(QWidget):
    """A dock's contents with a preferred size: Qt shares out a dock area's height by these, so the results
    get the room and the volume list doesn't."""

    def __init__(self, hint: QSize, parent=None):
        super().__init__(parent)
        self._hint = hint

    def sizeHint(self):  # noqa: N802 - Qt override
        return self._hint


def _remove_partial(path: str, since: float = 0.0):
    """Remove a file a cancelled or failed export left half written (only if written since `since`, a
    time.time(): a file of the same name from before is kept)."""
    try:
        if path and os.path.exists(path) and os.path.getmtime(path) >= since - 1:
            os.remove(path)
    except OSError:
        pass


def _unless_busy(fn):
    """An editing handler that waits while a job that changes the project runs (the viewer stays usable)."""
    import functools

    @functools.wraps(fn)
    def wrapped(self, *a, **k):
        if self._editing_locked():
            return None
        return fn(self, *a, **k)

    return wrapped


class MainWindow(QMainWindow):
    @property
    def surface(self):
        return self.__dict__.get("_surface")

    @surface.setter
    def surface(self, value):
        self.__dict__["_surface"] = value
        if "toolbar" in self.__dict__:
            self._update_tool_actions()

    def __init__(self):
        super().__init__()
        self.setWindowTitle("VolCalc — LiDAR / DEM Volume Estimation")
        self.resize(1500, 900)
        self.surface = None
        self.items: list[VolumeItem] = []
        self.pool = QThreadPool.globalInstance()
        self.jobs = ProgressWindow(self)  # running jobs: step, progress, time and Cancel
        self._job_tasks: dict = {}  # key -> running task
        self._locks: dict = {}  # key -> title of a running job that changes the project
        self._3d_ready = False
        self.show_models = True  # the Surface Models group's tick
        self.show_changes = True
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
        saved = _prefs().value("volume_units", None)
        if isinstance(saved, str):
            saved = [saved] if saved else []
        self.volume_units = [k for k in (saved if saved is not None else DEFAULT_VOLUME_UNITS) if k in VOLUME_UNITS]
        self.mass_unit = _prefs().value("mass_unit", "t")
        if self.mass_unit not in MASS_UNITS:
            self.mass_unit = "t"
        self._unc_timer = QTimer(self, singleShot=True, interval=250, timeout=self._update_uncertainty)

        # central area: Home, and one viewer showing the site in 2D (map) or 3D
        self.home = HomePage()
        self.home.newProject.connect(lambda: self.new_project())
        self.home.openProject.connect(lambda p: self.open_project(p or None))
        self.home.openSurface.connect(lambda: self.open_surface())
        self.home.current.linkActivated.connect(lambda _l: self.tabs.show_viewer())
        self.map = MapView()
        self.view3d_host = QWidget()
        QVBoxLayout(self.view3d_host).setContentsMargins(0, 0, 0, 0)
        self.view3d = None  # View3DPanel, created the first time 3D is shown
        self.tabs = CentralTabs(self.home, self.map, self.view3d_host)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.tabs.modeChanged.connect(self._view_mode_changed)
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
        self.btn_site_menu = QToolButton()
        self.btn_site_menu.setText("⋯")
        self.btn_site_menu.setToolTip("Rename, change surface, remove…")
        self.btn_site_menu.setPopupMode(QToolButton.InstantPopup)
        site_row.addWidget(self.btn_site_menu)
        # (the site row goes at the top of the Layers panel, below)
        self.list = QListWidget()  # the volumes: shown as the Layers panel's Volumes group, kept as the model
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
        self.list.setMinimumHeight(64)
        pl.addWidget(self.list, 1)
        row1 = QHBoxLayout()
        row1.setSpacing(4)
        self.btn_new = QPushButton("New Volume")
        self.btn_new.setToolTip("Click vertices on the map; double-click, right-click or Enter to close.\n"
                                "Backspace removes the last vertex, Esc cancels.")
        self.btn_new.clicked.connect(self.new_volume)
        self.btn_settings = QPushButton("Settings…")
        self.btn_settings.clicked.connect(self.edit_settings)
        self.btn_del = QPushButton("Delete")
        self.btn_del.clicked.connect(self.delete_volume)
        self.btn_compute = QPushButton("Compute")
        self.btn_compute.setToolTip("Compute the selected volumes (F5)")
        self.btn_compute.clicked.connect(self.compute_selected)
        self.btn_all = QPushButton("Compute All")
        self.btn_all.setToolTip("Compute every volume on this site (Ctrl+F5)")
        self.btn_all.clicked.connect(self.compute_all)
        for b in (self.btn_new, self.btn_settings, self.btn_del, self.btn_compute, self.btn_all):
            b.setMinimumWidth(0)
            row1.addWidget(b)
        pl.addLayout(row1)
        panel.setMinimumWidth(470)

        # results of the selected volume, and the surface's details: a panel of their own under the volumes
        rpanel = _Panel(QSize(470, 560))
        rl = QVBoxLayout(rpanel)
        rl.setContentsMargins(9, 4, 9, 9)
        self.result_title = QLabel("<b>Results</b>")
        self.result_title.setWordWrap(True)
        rl.addWidget(self.result_title)
        self.table = QTableWidget(len(RESULT_ROWS), 3)
        self._set_table_columns()
        self.table.setVerticalHeaderLabels(RESULT_ROWS)
        from .info import tip_html

        for i, text in enumerate(RESULT_HELP):
            self.table.verticalHeaderItem(i).setToolTip(tip_html(text))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        row_h = self.table.fontMetrics().height() + 8
        self.table.verticalHeader().setDefaultSectionSize(row_h)
        self.table.setMinimumHeight(row_h * 6 + 6)  # header + 5 rows whatever the docks around it do
        rl.addWidget(self.table, 1)
        self.warn = QLabel("")
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("color:#c77700")
        rl.addWidget(self.warn)
        self.surface_info = QLabel("No surface loaded. File ▸ Open Point Cloud / DEM… or File ▸ Open Project…")
        self.surface_info.setWordWrap(True)
        self.surface_info.setStyleSheet("color:#666")
        rl.addWidget(self.surface_info)
        # layers on top, the volumes of the active site below
        # left dock: the layers (contents) of the map
        self.layers = LayersPanel(fill=True)
        self.layers.toggled.connect(self._layer_toggled)
        self.layers.activated.connect(self._layer_activated)
        self.layers.menuRequested.connect(self._layer_menu)
        self.layers.removeRequested.connect(self._layer_remove)
        self.layers.propertiesRequested.connect(self._layer_properties)
        self.layers.selectionChanged.connect(self._layers_selection)
        self.layers.renamed.connect(self._layer_renamed)
        self.layers.actionRequested.connect(self._layer_action)
        holder = _Panel(QSize(290, 400))
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(9, 6, 9, 9)
        hl.addLayout(site_row)
        hl.addWidget(self.layers)
        self.layers_dock = QDockWidget("Layers", self)
        self.layers_dock.setObjectName("layers")
        self.layers_dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable |
                                     QDockWidget.DockWidgetClosable)
        self.layers_dock.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self.layers_dock.setWidget(holder)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.layers_dock)
        pl.setContentsMargins(9, 2, 9, 9)
        dock_body = _Panel(QSize(470, 300))
        dl = QVBoxLayout(dock_body)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(0)
        dl.addWidget(panel, 1)
        dock.setWidget(dock_body)
        dock.setObjectName("volumes")
        dock.setVisible(False)  # its list and buttons live on as the volumes' model; the Layers panel shows them
        self.volumes_dock = dock
        self.results_dock = QDockWidget("Results", self)
        self.results_dock.setObjectName("results")
        self.results_dock.setFeatures(QDockWidget.DockWidgetMovable | QDockWidget.DockWidgetFloatable)
        self.results_dock.setWidget(rpanel)
        self.addDockWidget(Qt.RightDockWidgetArea, self.results_dock)
        # the side panels run the full height; the cross-section panel goes under the map only
        self.setCorner(Qt.BottomRightCorner, Qt.RightDockWidgetArea)
        self.setCorner(Qt.BottomLeftCorner, Qt.LeftDockWidgetArea)

        # status bar
        self.cursor_label = QLabel("")
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setVisible(False)
        self.statusBar().addPermanentWidget(self.cursor_label)
        self.statusBar().addPermanentWidget(self.progress)
        self.map.cursorInfo.connect(self.cursor_label.setText)
        self.map.polygonFinished.connect(self._polygon_drawn)
        self.map.selectionFinished.connect(self._points_selected)
        self.map.vertexMoved.connect(self._vertex_moved)
        self.map.editStarted.connect(lambda _i, label: self._checkpoint(label))
        self.map.drawingChanged.connect(self._drawing_changed)
        self.map.symbologyChanged.connect(self._map_symbology_changed)
        self.map.symbologyChanged.connect(lambda *_: self._overlays_changed())
        self.map.exclusionFinished.connect(self._exclusion_drawn)
        self.map.exclusionAction.connect(self._exclusion_action)
        self.map.exclusionEditStarted.connect(lambda _k, label: self._checkpoint(label))
        self.map.exclusionEdited.connect(self._exclusion_edited)
        self.map.exclusionEditMode.connect(self._exclusion_edit_mode)
        self._cp_overlay = []  # checkpoints as drawn on the map, also shown in 3D

        # measure tool (docked under the volumes panel, hidden until used)
        self.measure_panel = MeasurePanel()
        self.measure_dock = QDockWidget("Measure", self)
        self.measure_dock.setObjectName("measure")
        self.measure_dock.setWidget(self.measure_panel)
        self.addDockWidget(Qt.RightDockWidgetArea, self.measure_dock)
        self.measure_dock.hide()
        self.measure_dock.visibilityChanged.connect(self._measure_dock_visibility)
        self.measure_panel.kindChosen.connect(self._measure_kind_chosen)
        self.measure_panel.clearRequested.connect(self.map.clear_measurement)
        self.map.measureChanged.connect(self.measure_panel.update_measure)

        # cross-sections (docked at the bottom, hidden until used)
        self.section_panel = SectionPanel(self)
        self.section_dock = QDockWidget("Cross-Section", self)
        self.section_dock.setObjectName("sections")
        self.section_dock.setWidget(self.section_panel)
        self.addDockWidget(Qt.BottomDockWidgetArea, self.section_dock)
        self.section_dock.hide()
        self.section_dock.visibilityChanged.connect(self._section_dock_visibility)
        self.section_panel.hovered.connect(self.map.set_section_marker)
        self.section_panel.hovered.connect(lambda xy: self.view3d.set_marker(xy) if self._in_3d() else None)
        self.section_panel.currentChanged.connect(self._section_current)
        self.map.sectionFinished.connect(self._section_drawn)
        self.map.measureEnded.connect(lambda: self.measure_panel.set_kind(""))
        self.map.measurementChanged.connect(self._refresh_layers_soon)
        self._overlay_timer = QTimer(self, singleShot=True, interval=40, timeout=self._push_overlays)
        self.map.overlaysChanged.connect(self._overlays_changed)
        self._layers_timer = QTimer(self)
        self._layers_timer.setSingleShot(True)
        self._layers_timer.timeout.connect(self._refresh_layers)

        # contours (project-wide settings; lines are generated per surface when shown)
        self.contour_settings = ContourSettings()
        self.contours_shown = False
        self.contour_layer = False  # contours added as a layer (shown or not); removing it takes it off the list
        self._contour_cache = None  # (surface id, settings dict, (lines, interval))
        self.contour_dialog = None

        self._build_menu()
        self._build_toolbar()
        if self.act_dark.isChecked():
            self.map.set_dark(True)
            self.section_panel.set_dark(True)
        self._tab_changed(self.tabs.currentIndex())
        self._init_map_symbology()
        self._update_buttons()
        self._update_title()
        self._sync_site_combo()

    # ------------------------------------------------------------------ menus
    def _build_menu(self):
        m = self.menuBar().addMenu("&File")
        m.addAction(QAction("&New Project…", self, shortcut=QKeySequence.New, triggered=self.new_project))
        self.act_open_project = QAction(tool_icon("open"), "&Open Project…", self, shortcut=QKeySequence.Open,
                                        triggered=lambda: self.open_project())
        m.addAction(self.act_open_project)
        self.recent_menu = m.addMenu("Open &Recent")
        self.recent_menu.aboutToShow.connect(self._rebuild_recent_menu)
        self.act_save = QAction(tool_icon("save"), "&Save Project", self, shortcut=QKeySequence.Save,
                                triggered=self.save_project)
        m.addAction(self.act_save)
        m.addAction(QAction("Save Project &As…", self, shortcut=QKeySequence("Ctrl+Shift+S"),
                            triggered=self.save_project_as))
        gather = QAction("&Gather Data Files into Project Folder…", self, triggered=self.gather_data_files)
        gather.setToolTip("Copy the surfaces, orthophotos and report logo the project uses into its data folder")
        m.addAction(gather)
        self.act_cache = QAction("Save Processed Surface With Project (faster opening)", self, checkable=True)
        self.act_cache.setToolTip("Writes <project>.vccache next to the project: the gridded, gap-filled surface. "
                                  "Reopening then skips reading and processing the point cloud.")
        cache_on = _prefs().value("save_surface_cache", True)
        self.act_cache.setChecked(cache_on not in (False, "false", "0", 0))
        self.act_cache.toggled.connect(lambda on: _prefs().setValue("save_surface_cache", on))
        m.addAction(self.act_cache)
        m.addSeparator()
        m.addAction(QAction("Open &Point Cloud / DEM…", self, shortcut=QKeySequence("Ctrl+Shift+O"),
                            triggered=lambda: self.open_surface()))
        m.addAction(QAction("&Add Data to This Site…", self, triggered=lambda: self.add_data()))
        m.addAction(QAction("&Import Perimeters (GeoJSON/SHP/GPKG/CSV)…", self, triggered=self.import_polygons))
        m.addSeparator()
        self.act_report = QAction(tool_icon("report"), "Create PDF &Report…", self, shortcut=QKeySequence("Ctrl+P"),
                                  triggered=self.create_report)
        m.addAction(self.act_report)
        xm = m.addMenu("&Export")
        self.export_menu = xm
        xm.addAction(QAction("Results &CSV…", self, triggered=lambda: self.export("csv")))
        xm.addAction(QAction("Volumes &GeoJSON (with settings)…", self, triggered=lambda: self.export("geojson")))
        xm.addAction(QAction("&JSON Report…", self, triggered=lambda: self.export("json")))
        xm.addAction(QAction("Cut/Fill G&eoTIFF (selected)…", self, triggered=lambda: self.export("tif")))
        xm.addSeparator()
        xm.addAction(QAction("&Perimeters && Contours (DXF, KML, SHP, GPKG)…", self,
                             shortcut=QKeySequence("Ctrl+Shift+E"), triggered=self.export_vectors))
        xm.addAction(QAction("C&ontours Only…", self, triggered=lambda: self.export_contours()))
        xm.addAction(QAction("E&xclusion Areas (GeoJSON, SHP, GPKG)…", self, triggered=self.export_exclusions))
        xm.addSeparator()
        xm.addAction(QAction("★ &Surface as GeoTIFF…", self, triggered=lambda: self.export_surface_geotiff()))
        xm.addAction(QAction("Ort&hophoto as GeoTIFF…", self, triggered=self._export_site_ortho))
        xm.addSeparator()
        xm.addAction(QAction("Point &Cloud with Its Edits (LAS/LAZ)…", self,
                             triggered=lambda: self.export_point_cloud()))
        xm.addAction(QAction("Point Cloud Colori&zed from the Orthophoto (LAS/LAZ)…", self,
                             triggered=lambda: self.colorize_point_cloud()))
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
        self._view_menu = v
        v.addAction(QAction("&Home", self, shortcut=QKeySequence("Ctrl+Shift+H"),
                            triggered=lambda: self.tabs.setCurrentIndex(TAB_HOME)))
        v.addAction(QAction("&2D View", self, shortcut=QKeySequence("Ctrl+2"),
                            triggered=lambda: self.tabs.setCurrentIndex(TAB_MAP)))
        v.addAction(QAction("&3D View", self, shortcut=QKeySequence("Ctrl+3"),
                            triggered=lambda: self.tabs.setCurrentIndex(TAB_3D)))
        v.addAction(QAction("S&witch 2D / 3D", self, shortcut=QKeySequence("F3"), triggered=self.tabs.toggle_mode))
        self.act_classic = QAction("Classic 2D Map", self, checkable=True)
        self.act_classic.setToolTip("Show 2D with the older map instead of the 3D scene seen from above (for "
                                    "computers whose graphics struggle with the 3D scene). Every tool works on it, "
                                    "and outlines are edited there the same way.")
        self.act_classic.setChecked(_prefs().value("classic_map", False) in (True, "true", 1, "1"))
        self.tabs.use_3d_for_2d = not self.act_classic.isChecked()
        self.act_classic.toggled.connect(self._toggle_classic_map)
        v.addAction(self.act_classic)
        v.addSeparator()
        self.act_gl = QAction("Hardware-accelerated Classic Map (OpenGL)", self, checkable=True)
        self.act_gl.setToolTip("Draw the 2D map on the graphics card. Smoother on big screens; turn it off if the "
                               "map looks wrong or flickers with your graphics driver.")
        self.act_gl.setChecked(_prefs().value("map_opengl", False) in (True, "true", 1, "1"))
        self.act_gl.toggled.connect(self._toggle_gl)
        v.addAction(self.act_gl)
        if self.act_gl.isChecked() and not self.map.use_opengl(True):
            self.act_gl.blockSignals(True)  # no OpenGL here: keep the setting for other sessions, show it off
            self.act_gl.setChecked(False)
            self.act_gl.blockSignals(False)
        self.act_dark = QAction("Dark Map Background", self, checkable=True)
        self.act_dark.setToolTip("A dark frame around the surface on the map and behind cross-section profiles "
                                 "(the old look). Off: light, like the rest of the window.")
        self.act_dark.setChecked(_prefs().value("dark_plots", False) in (True, "true", 1, "1"))
        self.act_dark.toggled.connect(self._set_dark_plots)
        v.addAction(self.act_dark)
        self._classic_actions()
        v.addSeparator()
        self.act_colour = QAction("Colour hillshade", self, checkable=True, triggered=self._colour_hillshade_toggled)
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
        mm = v.addMenu("&Mass Unit (tonnage)")
        grp = QActionGroup(self)
        self.mass_actions = {}
        for key, (label, _t) in MASS_UNITS.items():
            act = QAction({"t": "Tonnes (metric, t)", "ton": "US tons (short, 2000 lb)"}.get(key, label), self,
                          checkable=True, checked=key == self.mass_unit)
            act.triggered.connect(lambda _c=False, k=key: self._set_mass_unit(k))
            grp.addAction(act)
            mm.addAction(act)
            self.mass_actions[key] = act
        self.act_contours = QAction("&Contours", self, checkable=True, shortcut=QKeySequence("Ctrl+Shift+C"),
                                    triggered=self._toggle_contours)
        self.act_contours.setToolTip("Show contour lines on the map (Tools ▸ Contours… sets the interval)")
        v.addAction(self.act_contours)
        self.act_show_excl = QAction("&Exclusion Areas", self, checkable=True, checked=True,
                                     triggered=self._toggle_exclusions_shown)
        v.addAction(self.act_show_excl)
        v.addSeparator()
        v.addAction(QAction("Zoom to selected volumes", self, shortcut="Z", triggered=self._zoom_selected))
        v.addAction(QAction("Zoom to surface", self, shortcut="Home",
                            triggered=lambda: self.surface and self.map.zoom_to(self.surface.bounds, 0.0)))
        tm = self.menuBar().addMenu("&Tools")
        self.act_accuracy = QAction(tool_icon("accuracy"), "&Accuracy Assessment (GCPs / Checkpoints)…", self,
                                    shortcut=QKeySequence("Ctrl+Shift+A"), triggered=self.open_accuracy)
        tm.addAction(self.act_accuracy)
        self.act_show_cps = QAction("Show &Checkpoints on Map", self, checkable=True, checked=True,
                                    triggered=self._toggle_checkpoints)
        tm.addAction(self.act_show_cps)
        tm.addSeparator()
        self.act_measure = QAction(tool_icon("measure"), "&Measure", self, checkable=True, shortcut="M",
                                   triggered=self._toggle_measure)
        self.act_measure.setToolTip("Distances, areas, elevations and slopes on the surface")
        tm.addAction(self.act_measure)
        self.act_sections = QAction("Cross-&Sections", self, checkable=True, shortcut=QKeySequence("Ctrl+Shift+X"),
                                    triggered=self._toggle_sections)
        self.act_sections.setToolTip("Profiles of the surface and the volumes' bases along section lines")
        tm.addAction(self.act_sections)
        self.act_draw_section = QAction(tool_icon("section"), "&Draw Cross-Section", self, shortcut="S",
                                        triggered=self.new_section)
        self.act_draw_section.setToolTip("Draw a section line on the map; its profile opens below the map")
        tm.addAction(self.act_draw_section)
        tm.addAction(QAction("C&ontours…", self, triggered=self.open_contours))
        tm.addSeparator()
        pm = tm.addMenu(tool_icon("edit_points"), "Edit &Points")
        self.act_edit_points = QAction(tool_icon("edit_points"), "&Select Points…", self, shortcut="P",
                                       triggered=self.select_points)
        self.act_edit_points.setToolTip("Draw a shape anywhere on the screen: the shown points inside it are "
                                        "selected, through the whole depth of the view. Then delete, keep or "
                                        "reclassify them (Delete key, right-click). The edits are kept with the "
                                        "project; the file is never changed")
        self.act_edit_points_vol = QAction("Select Points Inside the Selected &Volume", self,
                                           triggered=self.edit_points_in_volume)
        self.act_clear_points = QAction("&Clear the Point Selection", self, triggered=self.clear_point_selection)
        self.act_export_points = QAction("&Export a Point Cloud with Its Edits…", self,
                                         triggered=lambda: self.export_point_cloud())
        for a in (self.act_edit_points, self.act_edit_points_vol, self.act_clear_points):
            pm.addAction(a)
        pm.addSeparator()
        pm.addAction(self.act_export_points)
        self._edit_points_menu = pm
        em = tm.addMenu("&Exclusion Areas")
        self.act_new_exclusion = QAction(tool_icon("exclusion"), "&Draw Exclusion Area", self, shortcut="X",
                                         triggered=self.new_exclusion)
        self.act_new_exclusion.setToolTip("Draw an area to leave out of the surface (vehicles, buildings…)")
        em.addAction(self.act_new_exclusion)
        em.addAction(QAction("&Import Exclusion Areas (GeoJSON/SHP/GPKG/CSV)…", self, triggered=self.import_exclusions))
        em.addAction(QAction("&Remove All Exclusion Areas…", self, triggered=self.remove_all_exclusions))
        em.addSeparator()
        self._excl_menu = em
        self._excl_menu_fixed = len(em.actions())
        em.aboutToShow.connect(self._rebuild_exclusion_menu)
        sm = self.menuBar().addMenu("&Site")
        site_actions = [
            QAction("&New Site…", self, shortcut=QKeySequence("Ctrl+Shift+N"), triggered=self.new_site),
            QAction("&Rename Site…", self, triggered=self.rename_site),
            QAction("Replace the ★ &Surface…", self, triggered=lambda: self.open_surface(target="replace")),
            QAction("Re&load the ★ Surface", self, triggered=self.reload_site_surface),
            QAction("Surface &Cleanup…", self, triggered=self.edit_cleanup),
            QAction("&Define Coordinate System…", self, triggered=self.define_surface_crs),
            QAction("&Add Data (Point Cloud, DEM, DSM)…", self, shortcut=QKeySequence("Ctrl+Shift+D"),
                    triggered=lambda: self.add_data()),
            QAction("Add &Orthophoto…", self, triggered=self.add_ortho),
            QAction("Orthophoto &Properties…", self, triggered=self.ortho_properties),
            QAction("Remove Ort&hophoto", self, triggered=self.remove_ortho),
            QAction("Re&move Site…", self, triggered=self.remove_site),
        ]
        self.act_remove_ortho = site_actions[9]
        self.act_ortho_props = site_actions[8]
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
        for i, a in enumerate(site_actions):
            tool_menu.addAction(a)
            if i == 0:
                tool_menu.addSeparator()
        self.btn_site_menu.setMenu(tool_menu)
        vol = self.menuBar().addMenu("&Volume")
        self.act_new_volume = QAction(tool_icon("volume"), "&New Volume", self, shortcut="N", triggered=self.new_volume)
        self.act_new_volume.setToolTip("Draw a stockpile perimeter on the map")
        self.act_compute = QAction(tool_icon("compute"), "&Compute Selected", self, shortcut="F5",
                                   triggered=self.compute_selected)
        self.act_compute_all = QAction(tool_icon("compute_all"), "Compute &All", self, shortcut="Ctrl+F5",
                                       triggered=self.compute_all)
        vol.addAction(self.act_new_volume)
        vol.addAction(self.act_compute)
        vol.addAction(self.act_compute_all)
        vol.addAction(QAction("&Settings…", self, shortcut="Ctrl+E", triggered=self.edit_settings))
        vol.addAction(QAction("&Material && Density…", self, shortcut="Ctrl+M", triggered=self.edit_material))
        vol.addAction(QAction("&Rename", self, shortcut="F2", triggered=self.rename_volume))
        vol.addAction(QAction("D&uplicate", self, shortcut="Ctrl+D", triggered=self.duplicate_volume))
        vol.addAction(QAction("&Delete", self, shortcut=QKeySequence.Delete, triggered=self.delete_volume))
        vol.addAction(QAction("Compare all &base methods (selected)", self, triggered=self.compare_bases))
        vol.addSeparator()
        self._add_selected_export_menu(vol.addMenu("&Export Selected Volumes"))
        hm = self.menuBar().addMenu("&Help")
        a_doc = QAction("&User Guide (PDF)", self, shortcut=QKeySequence.HelpContents, triggered=self.home.open_docs)
        a_doc.setEnabled(self.home.doc_path is not None)
        hm.addAction(a_doc)
        a_log = QAction("&Changelog", self, triggered=self.home.show_changelog)
        a_log.setEnabled(self.home.changelog_path is not None)
        hm.addAction(a_log)
        hm.addSeparator()
        hm.addAction(QAction("&About VolCalc", self, triggered=lambda: QMessageBox.about(
            self, "About VolCalc", f"<b>VolCalc {__version__}</b><br>Stockpile and cut/fill volumes from LiDAR point "
            "clouds and DEMs.<br><br>MIT License. Third-party licences: THIRD_PARTY_NOTICES.md.")))

    # ------------------------------------------------------------------ surface
    def open_surface(self, path=None, kwargs: Optional[dict] = None, target: str = "ask"):
        """Load a surface into the active site. kwargs=None asks for point cloud options; a dict (from a
        project) is used as-is. target: 'ask' (the default: the site's first dataset becomes ★; otherwise the file
        is added to the site, as a point cloud editor loads another model), 'add', 'replace' (the ★ one) or 'new'
        (a new site)."""
        if self._loading or self._editing_locked(quiet=True):
            QMessageBox.information(self, "Open", (self.jobs.title_of("load") or "A surface is loading")
                                    + " — wait for it to finish, or cancel it in the progress window, then open "
                                    "the file again.")
            return
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Open point cloud or DEM", self._last_dir(),
                                                  "Surfaces (*.las *.laz *.tif *.tiff *.img *.vrt *.asc);;All files (*)")
        if not path:
            return
        if target == "ask" and self.surface is not None:
            target = "add"  # like loading a model in a point cloud editor: it joins the open site
        if target == "add" and self.surface is not None:
            self.add_data(path)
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
        if not is_pc:  # DEMs take no gridding options, only the cleanup and a defined coordinate system
            kwargs = {k: v for k, v in kwargs.items() if k in ("cleanup", "crs")}
        kwargs, task_kw = self._load_kwargs(self.sites[self.active], path, kwargs)
        fp = fingerprint(path, kwargs)  # taken before reading, so it describes exactly what was read
        self._start_load(LoadTask(path, task_kw), path, kwargs, fp)

    @staticmethod
    def _load_kwargs(st, path, kwargs) -> tuple:
        """(kwargs to keep, kwargs to read with): a point cloud is read with the project's edits of it; the kept
        options name them by their digest (so a processed-surface cache made before an edit isn't used)."""
        kw = {k: v for k, v in (kwargs or {}).items() if k != "edits"}
        pe = st.point_edits.get(os.path.abspath(path)) if path and is_point_cloud(path) else None
        if pe is None or pe.empty:
            return kw, kw
        kw["edits"] = pe.digest()
        return kw, dict(kw, edits=pe)

    @staticmethod
    def _outdated(st, path, kwargs) -> bool:
        """A point cloud edited since its surface was made from it."""
        if not path or not is_point_cloud(path):
            return False
        pe = st.point_edits.get(os.path.abspath(path))
        cur = pe.digest() if pe is not None and not pe.empty else None
        return cur != (kwargs or {}).get("edits")

    def export_surface_geotiff(self, k: Optional[int] = None):
        """Write a surface (the ★ one, or the site's dataset k) as an elevation GeoTIFF, in the site's system or
        another one."""
        from ..reproject import write_elevation_geotiff

        st = self.sites[self.active]
        if k is None:
            surf, name = self.surface, self._star_name(st)
        else:
            mod = st.surface_models[k]
            surf, name = st.model_surfaces.get(mod.name), mod.name
        if surf is None:
            QMessageBox.information(self, "Export surface", "That surface isn't loaded yet.")
            return
        ok, rp = self._ask_export_crs("the surface", raster=True)
        if not ok:
            return
        out, _ = QFileDialog.getSaveFileName(self, "Export the surface as a GeoTIFF", os.path.join(
            self._out_dir("exports"), f"{_safe_name(os.path.splitext(name)[0])}_surface.tif"), "GeoTIFF (*.tif)")
        if not out:
            return
        if not out.lower().endswith((".tif", ".tiff")):
            out += ".tif"
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            rows, cols = write_elevation_geotiff(out, surf.z, surf.transform, surf.crs, rp,
                                                 description="elevation")
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Export surface", str(e))
            return
        QApplication.restoreOverrideCursor()
        self.statusBar().showMessage(f"Saved {out} ({cols:,} × {rows:,} cells"
                                     + (f", {rp.dst.name}" if rp is not None else "") + ")", 10000)

    def export_exclusions(self):
        """The site's exclusion areas as GeoJSON / Shapefile / GeoPackage."""
        from ..exports import export_polygons

        st = self.sites[self.active]
        if not st.exclusions:
            QMessageBox.information(self, "Export exclusion areas", "The site has no exclusion areas.")
            return
        ok, rp = self._ask_export_crs("the exclusion areas")
        if not ok:
            return
        out, flt = QFileDialog.getSaveFileName(
            self, "Export exclusion areas", os.path.join(self._out_dir("exports"),
                                                         f"{_safe_name(st.name or 'site')}_exclusions.geojson"),
            "GeoJSON (*.geojson);;Shapefile (*.shp);;GeoPackage (*.gpkg)")
        if not out:
            return
        ext = os.path.splitext(out)[1].lower()
        fmt = {".geojson": "geojson", ".json": "geojson", ".shp": "shp", ".gpkg": "gpkg"}.get(ext)
        if fmt is None:
            fmt = "shp" if flt.startswith("Shapefile") else "gpkg" if flt.startswith("GeoPackage") else "geojson"
            out += {"geojson": ".geojson", "shp": ".shp", "gpkg": ".gpkg"}[fmt]
        try:
            n = export_polygons(out, fmt, [a.polygon for a in st.exclusions],
                                [{"name": a.name, "enabled": "yes" if a.enabled else "no"} for a in st.exclusions],
                                self.surface.crs if self.surface is not None else None, rp, layer="exclusions")
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Export exclusion areas", str(e))
            return
        self.statusBar().showMessage(f"Exported {n} exclusion area(s) to {out}"
                                     + (f" in {rp.dst.name}" if rp is not None else ""), 8000)

    def _export_site_ortho(self):
        from ..ortho import OrthoOptions

        st = self.sites[self.active]
        if not st.ortho_path or self.surface is None:
            QMessageBox.information(self, "Export orthophoto", "The site has no orthophoto.")
            return
        self._export_ortho(st.ortho_path, OrthoOptions.from_dict(st.ortho_options))

    def _ask_export_crs(self, what: str, raster: bool = False):
        """(True, Reprojection or None) — the coordinate system to export in; (False, None) when cancelled."""
        from .export_crs import ask_export_crs

        crs = self.surface.crs if self.surface is not None else None
        return ask_export_crs(self, crs, what, raster=raster)

    # ------------------------------------------------------------------ jobs (progress window, cancel, lock)
    def _editing_locked(self, quiet: bool = False) -> bool:
        """True while a job that changes the project runs; says so in the status bar."""
        if not self._locks:
            return False
        if not quiet:
            title = next(iter(self._locks.values()))
            self.statusBar().showMessage(f"{title} is running: wait for it to finish, or cancel it in the "
                                         "progress window.", 5000)
        return True

    def _set_locked(self, key, title: Optional[str]):
        """Lock editing while the job runs (title) or unlock it (None). Panning, zooming and rotating the
        viewer keep working; the menus, toolbar and panels wait."""
        if title is None:
            self._locks.pop(key, None)
        else:
            self._locks[key] = title
        on = not self._locks
        self.menuBar().setEnabled(on)
        for w in [getattr(self, "toolbar", None)] + [d.widget() for d in (
                getattr(self, "volumes_dock", None), getattr(self, "layers_dock", None),
                getattr(self, "measure_dock", None), getattr(self, "section_dock", None)) if d is not None]:
            if w is not None:
                w.setEnabled(on)
        self.map.locked = not on
        if self.view3d is not None and self.view3d.ok and not on and getattr(self.view3d, "drawing", False):
            self.view3d.cancel_drawing()  # (only while drawing: it renders the scene)
        if self.map.drawing and not on:
            self.map.cancel_drawing()

    def _run_job(self, key: str, title: str, task, done, failed=None, cancelled=None, lock: bool = True,
                 status: bool = True):
        """Start a background task with a row in the progress window (step, %, time, Cancel).
        done(result) / failed(message) / cancelled() run on the UI thread once it ends."""
        prior = self._job_tasks.get(key)
        if prior is not None:  # the same job started again (e.g. the orthophoto's options changed): drop the old one
            try:
                for sig in (prior.sig.done, prior.sig.failed, prior.sig.cancelled):
                    sig.disconnect()
            except (RuntimeError, TypeError):
                pass
            prior.cancel()
            self._set_locked(key, None)
        self._job_tasks[key] = task
        self.jobs.add(key, title, cancel=task.cancel)

        def prog(m, f):
            self.jobs.progress(key, m, f)
            if status:
                self._on_progress(m, f)

        def end():
            if self._job_tasks.get(key) is task:
                self._job_tasks.pop(key, None)
                self.jobs.finish(key)
                if lock:
                    self._set_locked(key, None)
            if status:
                self.progress.setVisible(False)

        task.sig.progress.connect(prog)
        task.sig.done.connect(lambda res: (end(), done(res)))
        task.sig.failed.connect(lambda msg: (end(), failed(msg) if failed else
                                             QMessageBox.critical(self, title, msg)))
        task.sig.cancelled.connect(lambda: (end(), cancelled() if cancelled else
                                            self.statusBar().showMessage(f"{title}: cancelled.", 6000)))
        if lock:
            self._set_locked(key, title)
        if status:
            self.progress.setVisible(True)
            self.progress.setValue(0)
        self.pool.start(task)
        return task

    def _sync_job(self, key: str, title: str, lock: bool = True):
        """A job run on the UI thread (it calls processEvents between steps): its progress callback for the
        progress window, which raises Cancelled once Cancel was pressed. Call self._end_sync_job(key) after."""
        state = {"cancel": False}
        self._sync_cancels = getattr(self, "_sync_cancels", {})
        self._sync_cancels[key] = lambda: state.update(cancel=True)
        self.jobs.add(key, title, cancel=self._sync_cancels[key])
        self.jobs._show_timer.stop()
        self.jobs._show()  # the job blocks the event loop between reports: show the window now
        if lock:
            self._set_locked(key, title)
        self.progress.setVisible(True)
        self.progress.setValue(0)

        def prog(msg, f):
            if state["cancel"]:
                raise Cancelled()
            self.jobs.progress(key, msg, f)
            self._on_progress(msg, f)
            QApplication.processEvents()
            if state["cancel"]:
                raise Cancelled()

        return prog

    def _end_sync_job(self, key: str):
        getattr(self, "_sync_cancels", {}).pop(key, None)
        self.jobs.finish(key)
        self._set_locked(key, None)
        self.progress.setVisible(False)

    def _cancel_jobs(self, wait_ms: int = 15000) -> bool:
        """Cancel every running job and wait for them to stop (closing the window)."""
        for t in list(self._job_tasks.values()) + list(getattr(self, "_ortho_tasks", []) or []):
            if t is not None and hasattr(t, "cancel"):
                t.cancel()
        for c in list(getattr(self, "_sync_cancels", {}).values()):
            c()
        return self.pool.waitForDone(wait_ms)

    def _start_load(self, task, path, kwargs, fp):
        self._loading = True
        self._sync_site_combo()
        self._task = task  # keep a reference
        self._run_job("load", f"Loading {os.path.basename(path or '') or 'the surface'}", task,
                      lambda surf, p=path, k=dict(kwargs), f=fp: self._surface_loaded(surf, p, k, f),
                      failed=self._surface_failed, cancelled=self._surface_cancelled)

    def _surface_cancelled(self):
        """Loading was cancelled: the site keeps what it had (a project's site opens without its surface)."""
        self.progress.setVisible(False)
        self._loading = False
        mode, self._load_mode = self._load_mode, "user"
        pending, self._pending = self._pending, None
        st = self.sites[self.active]
        if mode in ("project", "reload") and self.surface is None:
            st.pending = pending  # applied when the surface is loaded later
            st.declined = True
            self.map.clear_surface("Loading cancelled")
            self._show_surface_info()
            self.statusBar().showMessage("Loading cancelled — the site is open without its surface. Use Site ▸ "
                                         "Reload the ★ Surface to load it.", 12000)
        else:
            self.statusBar().showMessage("Loading cancelled.", 6000)
        self._sync_site_combo()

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

    def _reprojected_notice(self, surf, name: str = ""):
        """Point out that a lat/long file is measured in the local UTM zone."""
        info = getattr(surf, "info", None) or {}
        if not info.get("reprojected_from"):
            return
        QTimer.singleShot(0, lambda: QMessageBox.information(
            self, "Latitude / longitude data",
            f"{name or os.path.basename(surf.source or '')} is in latitude / longitude "
            f"({info['reprojected_from']}).\n\nVolCalc reprojected it to {info.get('reprojected_to')} so distances, "
            "areas and volumes are in metres. The file itself is unchanged, and exports can be reprojected "
            "back to latitude / longitude (the Coordinate system choice when exporting)."))

    def _surface_loaded(self, surface, path: Optional[str] = None, kwargs: Optional[dict] = None,
                        fp: Optional[dict] = None):
        self.progress.setVisible(False)
        self._loading = False
        mode, self._load_mode = self._load_mode, "user"
        self._leave_home()
        replaced = self.surface is not None
        surface = self._effective(surface)  # the site's exclusion areas
        self.surface = surface
        self.surface_path = os.path.abspath(path or surface.source)
        self.surface_kwargs = dict(kwargs or {})
        self.surface_fp = fp if fp is not None else fingerprint(self.surface_path, self.surface_kwargs)
        self._unresolved_surface = None
        if mode == "user":
            self._reprojected_notice(raw_of(surface))
        self.units = units_from_crs(surface.crs)
        st = self.sites[self.active]
        st.surface, st.surface_path, st.surface_kwargs, st.surface_fp = (surface, self.surface_path,
                                                                        self.surface_kwargs, self.surface_fp)
        st.unresolved, st.declined, st.used = None, False, time.monotonic()
        self._edit_display(st)
        st.surface_outdated = self._outdated(st, self.surface_path, self.surface_kwargs)
        st.crs_wkt = surface.crs.to_wkt() if surface.crs is not None else None
        if st.auto_name and mode == "user":  # a new site takes its surface file's name
            stem = os.path.splitext(os.path.basename(self.surface_path))[0]
            if stem:
                st.name = self._unique_site_name(stem, skip=self.active)
        st.auto_name = False
        self._redraw_surface()
        self._show_surface_info()
        self._read_site_ortho(st)
        self._rematch_models(st, surface)
        st.change_results = {}
        self._load_models(st)
        self._update_changes(st)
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
                txt = (f"<b>Surface not found:</b> {st.unresolved}<br>Site ▸ Reload the ★ Surface to locate it.")
            else:
                txt = "No surface for this site yet. Site ▸ Add Data… or File ▸ Open Point Cloud / DEM…"
            self.surface_info.setText(txt)
            return
        info = surface.info
        crs = surface.crs.name if surface.crs is not None else "no coordinate system"
        if info.get("crs_defined"):
            crs += (f" <i>(defined in VolCalc; the file says {info['file_crs']})</i>" if info.get("file_crs") else
                    " <i>(defined in VolCalc; the file has none)</i>")
        elif surface.crs is None:
            crs += " (Site ▸ Define Coordinate System…)"
        if surface.kind == "pointcloud":
            txt = (f"<b>{os.path.basename(surface.source)}</b> — {info['points_used']:,} of {info['points_total']:,} pts, "
                   f"grid {surface.dx:g} {self.units.xy_name} ({info['statistic']}), "
                   f"{info['filled_cells']:,} gap cells filled<br>{crs}<br>classes: {info['class_counts']}")
        else:
            txt = f"<b>{os.path.basename(surface.source)}</b> — DEM {surface.shape[1]}×{surface.shape[0]}, " \
                  f"cell {surface.dx:g} {self.units.xy_name}<br>{crs}"
        if info.get("cleanup"):
            from ..cleanup import summary

            txt += (f"<br>Cleanup: {summary(info['cleanup'], self.units.z_name, self.units.area_label)} "
                    "(Site ▸ Surface Cleanup…)")
        if info.get("from_cache"):
            txt += f"<br><i>Loaded from processed-surface cache ({info['from_cache']})</i>"
        self.surface_info.setText(txt)

    def _redraw_surface(self):
        self.map.exclusions = list(self.sites[self.active].exclusions)
        if self.surface is not None:
            self.map.z_unit = getattr(getattr(self, "units", None), "z_name", "") or ""
            self.map.set_surface(self.surface)
            self._set_map_items()
        self.measure_panel.set_context(self.surface, getattr(self, "units", None))
        self._update_contours()
        if self.view3d is not None and self.view3d.ok:  # the 3D hillshade layer follows the 2D map
            self.view3d.set_hillshade_colour(self.act_colour.isChecked())

    # ------------------------------------------------------------------ layers panel
    def _refresh_layers_soon(self):
        if hasattr(self, "_layers_timer"):
            self._layers_timer.start(0)

    def _refresh_layers(self):
        """Rebuild the layers list from the current state."""
        from ..symbology import MAP_MODES

        st = self.sites[self.active]
        clouds, surfaces, images, vectors, analysis = [], [], [], [], []
        xyu = getattr(getattr(self, "units", None), "xy_name", "")
        regen_tip = "Regenerate the surface from the edited point cloud"
        if self.surface is not None:
            mode = dict(MAP_MODES).get(self.map.effective_mode(), "")
            star = self._star_name(st)
            fname = os.path.basename(self.surface_path or "")
            if self.surface.kind == "pointcloud":
                info = self.surface.info
                pe = st.point_edits.get(os.path.abspath(self.surface_path or ""))
                clouds.append(Layer("pointcloud", star, self._cloud_detail(info, pe), self._points_shown(),
                                    f"{fname}. Tick: show the points. ⚙: point size and colours. Edit Points (P) "
                                    "selects points on the screen to delete, keep or reclassify. Right-click: "
                                    "regenerate its surface, export the edited points." + self._edits_tip(pe),
                                    icon="pointcloud", props=True))
                outdated = st.surface_outdated
                surfaces.append(Layer("surface", "★ " + star + (" (out of date)" if outdated else ""),
                                      f"from the point cloud · {self.surface.dx:g} {xyu} grid · {mode}",
                                      self.map.show_surface, "★ The surface the volumes are measured on, made from "
                                      "the point cloud. ⚙: symbology. Right-click: regenerate, replace.",
                                      props=True, action=regen_tip if outdated else "", icon="surface"))
            else:
                surfaces.append(Layer("surface", "★ " + star, f"{self.surface.kind.upper()} · {mode}",
                                      self.map.show_surface, f"★ {fname}: the volumes are measured on it. ⚙: "
                                      "symbology. Right-click: replace it.", props=True, icon="surface"))
        rinfo = (raw_of(self.surface).info or {}) if self.surface is not None else {}
        if rinfo.get("reprojected_from") and surfaces:
            note = (f"\n\nIn latitude / longitude in its file ({rinfo['reprojected_from']}): measured in "
                    f"{rinfo.get('reprojected_to')}, so distances, areas and volumes are in metres.")
            surfaces[0].detail += " · reprojected from lat/long"
            surfaces[0].tooltip += note
            if clouds:
                clouds[0].tooltip += note
        for k, m in enumerate(st.surface_models):  # the site's other datasets
            loaded = st.model_surfaces.get(m.name)
            nb = sum(1 for it in self.items if it.settings.base == BaseMethod.SURFACE and
                     it.settings.base_surface == m.name)
            use = f" · base of {nb} volume{'s' if nb != 1 else ''}" if nb else ""
            state = "" if loaded is not None else (" · loading…" if m.path else " · file not found")
            tip = (f"{os.path.basename(m.path or m.stored_path or '')}. Right-click: ★ Use for Volumes, compare "
                   "with another surface, zoom to, remove. ⚙: name, kind.")
            if m.point_cloud:
                pe = st.point_edits.get(os.path.abspath(m.path)) if m.path else None
                info = loaded.info if loaded is not None else {}
                clouds.append(Layer(f"model:{k}", m.name, (self._cloud_detail(info, pe) if loaded is not None
                                                          else "point cloud") + state, m.visible,
                                    "Tick: show the points. " + tip + self._edits_tip(pe), removable=True,
                                    props=True, icon="pointcloud"))
                old = loaded is not None and self._outdated(st, m.path, m.kwargs)
                surfaces.append(Layer(f"modelsurf:{k}", m.name + (" (out of date)" if old else ""),
                                      ("from the point cloud" + (f" · {loaded.dx:g} {xyu} grid" if loaded is not None
                                                                 else "") + use + state),
                                      m.surface_visible, "The surface made from this point cloud, at its own "
                                      "heights. " + tip, removable=True, props=True, icon="surface",
                                      action=regen_tip if old else ""))
            else:
                surfaces.append(Layer(f"model:{k}", m.name, m.kind + use + state, m.visible,
                                      "Tick: show it (at its own heights). " + tip, removable=True, props=True,
                                      icon="surface"))
        if st.ortho_path:
            have = self.surface is not None and getattr(self.surface, "ortho", None) is not None
            images.append(Layer("ortho", "Orthophoto", os.path.basename(st.ortho_path) + ("" if have else (
                " (reading…)" if os.path.exists(st.ortho_path) else " (file not found)")),
                self.map.effective_mode() == "ortho" if have else False,
                "Tick: drape it over the surface. Double-click for its properties (coordinate system, shift, "
                "black edges, contrast); right-click to remove it", removable=True, props=True))
        n = len(self.items)
        hidden = sum(1 for it in self.items if not it.visible)
        uk = self.volume_units[0] if self.volume_units else None
        vkids = []
        for it in self.items:
            r = it.result
            det = ("not computed" if r is None else
                   f"{r.net_conv[uk]:,.1f} {VOLUME_UNITS[uk][0]}" if uk else f"{r.net:,.1f} {r.units['volume_label']}")
            vkids.append(Layer("volume", it.name, det, it.visible, "Click to select (Ctrl / Shift for several), "
                               "double-click for its settings, F2 to rename, right-click for more.",
                               removable=True, props=True, editable=True, icon="volumes"))
        if self.surface is not None or n:
            vectors.append(Layer("volumes", "Volumes", f"{n}" + (f" ({hidden} hidden)" if hidden else ""),
                                 self.map.show_volumes, "All volume outlines and cut/fill; each volume below has its "
                                 "own tick", children=vkids))
        if st.exclusions:
            off = sum(1 for a in st.exclusions if not a.enabled)
            kids = [Layer("exclusion", a.name, f"{a.polygon.area:,.1f} {getattr(getattr(self, 'units', None), 'area_label', '')}",
                          a.enabled, "Tick: in use (the surface is interpolated across it). Right-click to rename, "
                          "zoom to or delete it.", removable=True) for a in st.exclusions]
            vectors.append(Layer("exclusions", "Exclusion areas", f"{len(st.exclusions)}" + (f" ({off} off)" if off else ""),
                                 self.map.show_exclusions, "Tick: show them", removable=True, children=kids))
        if st.sections:
            kids = [Layer("section", x.name, f"{x.length:,.1f} {xyu}", None,
                          "Double-click to show its profile; right-click to rename or delete it", removable=True,
                          props=True)
                    for x in st.sections]
            vectors.append(Layer("sections", "Cross-sections", f"{len(st.sections)}", self.map.show_sections,
                                 "Tick: show the section lines (Tools ▸ Cross-Sections shows the profiles)",
                                 removable=True, children=kids))
        if self.contour_layer:
            if self.contour_settings.interval:
                iv = f"every {self.contour_settings.interval:g} {getattr(getattr(self, 'units', None), 'z_name', '')}"
            elif self.map.contours is not None:
                iv = f"every {self.map.contours[1]:g} {getattr(getattr(self, 'units', None), 'z_name', '')} (auto)"
            else:
                iv = "automatic interval"
            lines = f" · {len(self.map.contours[0]):,} lines" if self.map.contours is not None else ""
            vectors.append(Layer("contours", "Contours", iv + lines, self.contours_shown,
                                 "Double-click for the contour settings; right-click to export or remove",
                                 removable=True, props=True))
        if self.map.measurement is not None:
            kind = {"measure_line": "distance", "measure_area": "area", "measure_point": "points"}[
                self.map.measurement[0]]
            vectors.append(Layer("measurement", "Measurement", kind, self.map.show_measurement,
                                 "The last measurement; remove it to clear it", removable=True))
        if st.changes:
            kids = []
            for c in st.changes:
                r = st.change_results.get(c.label)
                det = ("not computed yet" if r is None else
                       f"net {r.net_conv[uk]:+,.0f} {VOLUME_UNITS[uk][0]}" if uk else f"net {r.net:+,.0f}")
                kids.append(Layer("change", self._change_label(st, c), det, c.visible, "Blue: the first surface is "
                                  "higher; red: lower. Double-click or ⚙ for the totals; right-click to remove.",
                                  removable=True, props=True))
            analysis.append(Layer("changes", "Changes", f"{len(st.changes)}", self.show_changes,
                                  "Cut / fill differences between two surfaces (right-click a surface: Compare "
                                  "with…)", children=kids))
        npts = len(self.accuracy_data().get("points", []))
        if npts:
            analysis.append(Layer("checkpoints", "Checkpoints", f"{npts} points", self.map.show_checkpoints,
                                  "Surveyed checkpoints / GCPs. ⚙: Tools ▸ Accuracy Assessment", props=True))
        rm = getattr(self.surface, "removed_mask", None) if self.surface is not None else None
        if rm is not None and rm.any():
            u = getattr(self, "units", None)
            area = float(rm.sum()) * abs(self.surface.transform.a * self.surface.transform.e)
            analysis.append(Layer("removed", "Removed by cleanup", f"{area:,.0f} {getattr(u, 'area_label', '')}",
                                  self.map.show_removed, "Orange: where the surface cleanup removed objects or "
                                  "noise; the surface there is interpolated. ⚙: the cleanup settings (Site ▸ "
                                  "Surface Cleanup…)", props=True))
        groups = [("pointclouds", "Point Clouds", clouds, "pointcloud",
                   "The site's point clouds (LAS / LAZ). + ▸ Point Cloud… adds one; right-click for more."),
                  ("surfaces", "Surfaces", surfaces, "surface",
                   "Surfaces made from the point clouds, and DEMs / DSMs. ★: the one the volumes are measured on."),
                  ("images", "Images", images, "ortho", "Orthophotos draped over the surface"),
                  ("vectors", "Vectors", vectors, "volumes",
                   "Volume outlines, exclusion areas, cross-sections, contours and measurements"),
                  ("analysis", "Analysis", analysis, "changes", "Changes between surfaces, checkpoints, cleanup")]
        out = [Layer(f"group:{key}", name, f"{len(kids)}" if key in ("pointclouds", "surfaces") else "", True, tip,
                     children=kids, icon=icon, group=True)
               for key, name, kids, icon, tip in groups if kids]
        self.layers.set_layers(out)
        self._sync_ortho_points()
        self._sync_layer_selection()
        self.layers.set_title("")
        self.layers.btn_add.setMenu(self._layer_add_menu())

    def _layer_add_menu(self) -> QMenu:
        """The one + in the Layers panel: data, drawn layers and a new site."""
        m = QMenu(self)
        have = self.surface is not None
        busy = self._loading
        m.addSection("Data")
        m.addAction(layer_icon("pointcloud"), "Point Cloud…", lambda: self.add_data(kind="pointcloud")) \
            .setEnabled(not busy)
        m.addAction(layer_icon("surface"), "DEM / DSM…", lambda: self.add_data(kind="dem")).setEnabled(not busy)
        m.addAction(layer_icon("ortho"), "Orthophoto…", self.add_ortho).setEnabled(have)
        m.addSection("Vectors")
        m.addAction(layer_icon("volumes"), "Volume (draw)", self.new_volume).setEnabled(have)
        m.addAction(layer_icon("exclusions"), "Exclusion area (draw)", self.new_exclusion).setEnabled(have)
        m.addAction("Exclusion areas from a file…", self.import_exclusions).setEnabled(have)
        m.addAction(layer_icon("sections"), "Cross-section (draw)", self.new_section).setEnabled(have)
        m.addAction(layer_icon("contours"), "Contours…", self._add_contour_layer).setEnabled(have)
        m.addAction(layer_icon("measurement"), "Measurement",
                    lambda: self.act_measure.isChecked() or self.act_measure.trigger()).setEnabled(have)
        m.addSection("Analysis")
        m.addAction(layer_icon("checkpoints"), "Checkpoints (accuracy assessment)…",
                    self.open_accuracy).setEnabled(have)
        m.addSeparator()
        m.addAction("New Site…", self.new_site).setEnabled(not busy)
        return m

    def _add_contour_layer(self):
        self.contour_layer = True
        self.contours_shown = True
        self.act_contours.setChecked(True)
        self._update_contours()
        self.open_contours()
        if self.contour_dialog is not None:
            self.contour_dialog.chk_show.setChecked(True)
        self._set_dirty(True)

    def _layer_toggled(self, key: str, k: int, on: bool):
        key, k = self._norm_layer(key, k)
        if key == "pointcloud":
            self._set_points_shown(on)
            return
        if key == "volumes" and k >= 0:
            if k < self.list.count():
                self.list.item(k).setCheckState(Qt.Checked if on else Qt.Unchecked)  # -> _item_changed
            return
        if key == "modelsurf":
            st = self.sites[self.active]
            if k < len(st.surface_models):
                st.surface_models[k].surface_visible = bool(on)
                self._set_dirty(True)
            self._update_model_images()
            return
        if key in ("models", "changes"):
            st = self.sites[self.active]
            if k < 0:
                setattr(self, "show_" + key, bool(on))
            elif key == "models" and k < len(st.surface_models):
                st.surface_models[k].visible = bool(on)
                self._set_dirty(True)
            elif key == "changes" and k < len(st.changes):
                st.changes[k].visible = bool(on)
                self._set_dirty(True)
            self._update_model_images()
            return
        if key == "ortho":
            self._show_ortho(on)
        elif key in ("surface", "volumes", "measurement", "removed") or (key == "sections" and k < 0):
            self.map.set_layer_visible(key, on)
        elif key == "contours":
            self.act_contours.setChecked(on)
            self._toggle_contours(on)
        elif key == "exclusions" and k < 0:
            self.act_show_excl.setChecked(on)
            self._toggle_exclusions_shown(on)
        elif key == "exclusions":
            a = self.sites[self.active].exclusions[k]
            if a.enabled != on:
                self._exclusion_action(k, "toggle")
        elif key == "checkpoints":
            self.act_show_cps.setChecked(on)
            self._toggle_checkpoints(on)
        if key == "volumes" and k < 0:
            self._redo_3d()  # the volumes in 3D follow the layer too

    def _layer_activated(self, key: str, k: int):
        if key == "sections" and k >= 0:
            self._show_section_dock()
            self.section_panel.refresh()
            self.section_panel.set_current(k)
            return
        key, k = self._norm_layer(key, k)
        if key == "volumes" and k >= 0:
            self._select_row(k)
            self.edit_settings()
            return
        if key == "ortho":
            self.ortho_properties()
            return
        if key == "models" and k >= 0:
            m = self.sites[self.active].model_surfaces.get(self.sites[self.active].surface_models[k].name)
            if m is not None:
                self.map.zoom_to(m.bounds, 0)
            return
        if key == "changes" and k >= 0:
            self.change_details(k)
            return
        if key == "contours":
            self.open_contours()
        elif key == "exclusions" and k >= 0:
            self._zoom_to_geom(self.sites[self.active].exclusions[k].polygon)
        elif key == "checkpoints":
            self.open_accuracy()
        elif key == "surface" and self.surface is not None:
            self.map.zoom_to(self.surface.bounds, 0.0)

    def _zoom_to_geom(self, geom):
        self.map.zoom_to(geom.bounds, pad=0.6)
        if self.tabs.currentIndex() == TAB_HOME:
            self.tabs.show_viewer()
        if self._in_3d():
            x0, y0, x1, y1 = geom.bounds
            px, py = (x1 - x0) * 0.6, (y1 - y0) * 0.6
            self.view3d.reset_view((x0 - px, y0 - py, x1 + px, y1 + py))

    @_unless_busy
    def _layer_remove(self, key: str, k: int):
        key, k = self._norm_layer(key, k)
        if key == "volumes" and k >= 0:
            if k not in self.selected_rows():
                self._select_row(k)
            self.delete_volume()
        elif key == "models" and k >= 0:
            self.remove_model(k)
        elif key == "changes" and k >= 0:
            self.remove_change(k)
        elif key == "ortho":
            self.remove_ortho()
        elif key == "contours":
            self.contour_layer = False
            self.contours_shown = False
            self.act_contours.setChecked(False)
            self._update_contours()
            self._set_dirty(True)
            self.statusBar().showMessage("Contours removed (add them again with + ▸ Contours… or View ▸ Contours).", 6000)
        elif key == "exclusions" and k >= 0:
            self._exclusion_action(k, "delete")
        elif key == "exclusions":
            self.remove_all_exclusions()
        elif key == "measurement":
            self.map.clear_measurement()
            self.measure_panel.show_rows([])
        elif key == "sections" and k >= 0:
            self.delete_section(k)
        elif key == "sections" and self.section_list():
            if QMessageBox.question(self, "Cross-sections", f"Remove all {len(self.section_list())} "
                                    "cross-sections of this site?") == QMessageBox.Yes:
                self._checkpoint("Remove cross-sections")
                self.section_list().clear()
                self._sections_changed()

    # ------------------------------------------------------------------ Layers panel <-> volumes, point cloud
    @staticmethod
    def _norm_layer(key: str, k: int):
        """Layer keys -> (kind, index): model:k is dataset k (its points, or a DEM), modelsurf:k the surface made
        from dataset k's points."""
        if key.startswith("modelsurf:"):
            return "modelsurf", int(key.split(":", 1)[1])
        if key.startswith("model:"):  # a dataset row (and, for a point cloud, its Surface under it)
            i = int(key.split(":", 1)[1])
            return ("models", i) if k < 0 else ("modelsurf", i)
        return key, k

    def surface_symbology(self):
        """The Surface layer's ⚙: hillshade / elevation / intensity / RGB / orthophoto, palette, relief."""
        from .symbology_dialog import SymbologyDialog

        if getattr(self, "_sym_dialog", None) is None:
            self._sym_dialog = SymbologyDialog(self.map, self)
            self.map.symbologyChanged.connect(lambda *_: self._sym_dialog.sync())
        self._sym_dialog.sync()
        self._sym_dialog.show()
        self._sym_dialog.raise_()

    def _point_display(self):
        """The Point cloud layer's ⚙: point size and colours."""
        panel = self._ensure_3d()
        if not panel.ok:
            QMessageBox.information(self, "Point Cloud Display", "The points are shown by the 3D engine, which "
                                    "can't start on this computer.")
            return
        panel.display_dialog.show()
        panel.display_dialog.raise_()

    def _points_shown(self) -> bool:
        st3 = (self.view3d.style() if self.view3d is not None and self.view3d.ok else
               (self._view3d_state or {}).get("style3d") or self._saved_3d_style())
        return bool(st3.get("points", True))

    def _set_points_shown(self, on: bool):
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_points_visible(bool(on))  # no rebuild: the points are already in the scene
        else:
            st3 = dict((self._view3d_state or {}).get("style3d") or self._saved_3d_style(), points=bool(on))
            self._view3d_state = dict(self._view3d_state or {}, style3d=st3)

    def _select_row(self, k: int):
        """Make volume k the one selected volume (-1: none). QListWidget.setCurrentRow alone adds to the
        selection in extended-selection mode, so new and picked volumes used to pile up as "2 selected"."""
        if k is None or k < 0:
            self.list.setCurrentRow(-1)
            self.list.clearSelection()
        else:
            self.list.setCurrentRow(k, QItemSelectionModel.ClearAndSelect)

    def _sync_layer_selection(self):
        """Show the selected volumes as selected in the Layers panel."""
        rows = self.selected_rows()
        cur = self.list.currentRow()
        if not rows and not any(key == "volumes" for key, _k in self.layers.selected()):
            return
        self.layers.select([("volumes", r) for r in rows], ("volumes", cur) if cur >= 0 else None)

    def _layers_selection(self, idents: list):
        """Volumes picked in the Layers panel select them (map, results, Compute)."""
        rows = sorted(k for key, k in idents if key == "volumes" and k >= 0)
        if not rows:
            return
        self.list.blockSignals(True)
        self.list.clearSelection()
        cur_ident = self.layers._ident(self.layers.tree.currentItem())
        cur = cur_ident[1] if cur_ident[0] == "volumes" and cur_ident[1] in rows else rows[0]
        self.list.setCurrentRow(cur, QItemSelectionModel.NoUpdate)
        for r in rows:
            self.list.item(r).setSelected(True)
        self.list.blockSignals(False)
        self._selection_changed(cur)
        self._multi_selection_changed()

    def _layer_renamed(self, key: str, k: int, text: str):
        if key == "volumes" and 0 <= k < len(self.items):
            self._apply_rename(k, text)
            self._refresh_layers_soon()

    @_unless_busy
    def _layer_action(self, key: str, k: int):
        key, k = self._norm_layer(key, k)
        if key == "surface":
            self.regenerate_surface()
        elif key == "modelsurf" and k >= 0:
            self.regenerate_dataset(k)

    @staticmethod
    def _cloud_detail(info: dict, pe) -> str:
        n = info.get("points_total", 0)
        if pe is None or pe.empty:
            return f"point cloud · {n:,} pts"
        return f"point cloud · {n:,} pts · edited ({pe.describe()})"

    @staticmethod
    def _edits_tip(pe) -> str:
        if pe is None or pe.empty:
            return ""
        log = pe.log[-12:]
        more = len(pe.log) - len(log)
        return ("\n\nPoint edits (kept with the project; the file itself is unchanged — File ▸ Export ▸ Point "
                "Cloud writes a copy with them):\n" + ("…\n" if more else "") + "\n".join(f"• {e}" for e in log))

    def regenerate_dataset(self, k: int):
        """Grid a dataset's point cloud again, with its edits."""
        st = self.sites[self.active]
        if not 0 <= k < len(st.surface_models):
            return
        m = st.surface_models[k]
        if not m.path or not os.path.exists(m.path):
            QMessageBox.information(self, "Regenerate surface", f"{m.name}: the point cloud file isn't available.")
            return
        st.model_surfaces.pop(m.name, None)
        st.change_results = {}
        self._load_models(st, user=True)
        self._refresh_layers_soon()

    def regenerate_surface(self):
        """Grid the site's point cloud again (after it was edited), with the same settings."""
        if not self.surface_path or not os.path.exists(self.surface_path):
            QMessageBox.information(self, "Regenerate surface", "The point cloud file isn't available.")
            return
        self.open_surface(self.surface_path, kwargs=dict(self.surface_kwargs or {}), target="replace")

    def _layer_properties(self, key: str, k: int):
        """The ⚙ button: each layer's own settings window (symbology for the surface)."""
        key, k = self._norm_layer(key, k)
        if key == "pointcloud":
            self._point_display()
        elif key == "volumes" and k >= 0:
            self._select_row(k)
            self.edit_settings()
        elif key in ("models", "modelsurf") and k >= 0:
            self.model_properties(k)
        elif key == "changes" and k >= 0:
            self.change_details(k)
        elif key == "surface":
            self.surface_symbology()
        elif key == "ortho":
            self.ortho_properties()
        elif key == "removed":
            self.edit_cleanup()
        elif key == "volumes":
            self.edit_settings()
        elif key == "contours":
            self.open_contours()
        elif key == "checkpoints":
            self.open_accuracy()
        elif key == "sections" and k >= 0:
            self._layer_activated("sections", k)

    def _show_layers_panel(self, on: bool):
        self._layers_wanted = bool(on)
        if self.tabs.currentIndex() != TAB_HOME or not on:
            self.layers_dock.setVisible(on)
        elif on:
            self.tabs.show_viewer()

    def _layers_visibility(self, visible: bool):
        """The dock's own close button counts as hiding the panel (not the tab switches that hide it)."""
        if getattr(self, "_layers_auto", False):
            return
        if not visible and self.tabs.currentIndex() != TAB_HOME and not self.isMinimized() and self.isVisible():
            self._layers_wanted = False
        elif visible:
            self._layers_wanted = True
        if "act_layers_panel" in self.__dict__:
            self.act_layers_panel.setChecked(getattr(self, "_layers_wanted", True))

    @_unless_busy
    def _layer_menu(self, key: str, k: int, pos):
        from ..symbology import MAP_MODES, available_map_modes

        key, k = self._norm_layer(key, k)
        if key == "volumes" and k >= 0:
            if k not in self.selected_rows():
                self._select_row(k)
            self._volume_menu(pos)
            return
        m = QMenu(self)
        if key.startswith("group:"):
            self._group_menu(m, key[6:])
        if key == "pointcloud":
            m.addAction("Regenerate the surface", self.regenerate_surface)
            m.addAction("Export the point cloud with its edits…",
                        lambda: self.export_point_cloud(self.surface_path))
            a = m.addAction("Colorize from the Orthophoto (write a copy)…",
                            lambda: self.colorize_point_cloud(self.surface_path))
            a.setEnabled(getattr(self.surface, "ortho", None) is not None)
            m.addAction("Show the points" if not self._points_shown() else "Hide the points",
                        lambda: self._set_points_shown(not self._points_shown()) or self._refresh_layers_soon())
            m.addAction("Display…", self._point_display)
        if key == "surface":
            m.addAction("Symbology…", self.surface_symbology)
            sm = m.addMenu("Show")
            avail = available_map_modes(self.surface)
            for mode, label in MAP_MODES:
                a = sm.addAction(label, lambda mode=mode: self._set_map_mode(mode))
                a.setCheckable(True)
                a.setChecked(self.map.effective_mode() == mode)
                a.setEnabled(mode in avail)
            m.addAction("Zoom to surface", lambda: self._layer_activated("surface", -1))
            m.addAction("Export as GeoTIFF…", lambda: self.export_surface_geotiff())
            if self.surface is not None and self.surface.kind == "pointcloud":
                m.addAction("Regenerate from the point cloud", self.regenerate_surface)
            m.addSeparator()
            m.addAction("Replace the ★ Surface…", lambda: self.open_surface(target="replace"))
        elif key in ("models", "modelsurf") and k >= 0:
            st = self.sites[self.active]
            mod = st.surface_models[k]
            a = m.addAction("★ Use for Volumes", lambda: self.use_for_volumes(k))
            a.setToolTip("Measure the site's volumes on this surface (the current ★ one stays in the site)")
            a.setEnabled(mod.name in st.model_surfaces)
            m.addSeparator()
            m.addAction("Properties…", lambda: self.model_properties(k))
            m.addAction("Zoom to", lambda: self._layer_activated("models", k))
            if key == "modelsurf" or not mod.point_cloud:
                a = m.addAction("Export as GeoTIFF…", lambda: self.export_surface_geotiff(k))
                a.setEnabled(mod.name in st.model_surfaces)
            cm = m.addMenu("Compare with (change)")
            cm.addAction(f"★ {self._star_name(st)}", lambda: self.add_change(mod.name, ""))
            for other in st.surface_models:
                if other is not mod:
                    cm.addAction(other.name, lambda o=other.name: self.add_change(mod.name, o))
            if mod.point_cloud:
                m.addAction("Regenerate its surface", lambda: self.regenerate_dataset(k))
                if key == "models":
                    m.addAction("Point Cloud Display…", self._point_display)
                    m.addAction("Export the point cloud with its edits…", lambda: self.export_point_cloud(mod.path))
                    a = m.addAction("Colorize from the Orthophoto (write a copy)…",
                                    lambda: self.colorize_point_cloud(mod.path))
                    a.setEnabled(getattr(self.surface, "ortho", None) is not None)
            m.addSeparator()
            m.addAction("Remove from the Site" if not mod.point_cloud else
                        "Remove from the Site (the point cloud and its surface)", lambda: self.remove_model(k))
        elif key == "changes" and k >= 0:
            m.addAction("Totals…", lambda: self.change_details(k))
            m.addSeparator()
            m.addAction("Remove", lambda: self.remove_change(k))
        elif key == "ortho":
            m.addAction("Properties…", self.ortho_properties)
            m.addAction("Export as GeoTIFF…", self._export_site_ortho)
            a = m.addAction("Colorize a Point Cloud (write its colours into a copy)…", self.colorize_point_cloud)
            a.setEnabled(bool(self._edit_targets(every=True)) and getattr(self.surface, "ortho", None) is not None)
            m.addSeparator()
            m.addAction("Remove Orthophoto", self.remove_ortho)
        elif key == "volumes":
            m.addAction("New Volume", self.new_volume)
            m.addAction("Compute All", self.compute_all)
            m.addSeparator()
            m.addAction("Export (DXF, KML, SHP, GPKG, GeoJSON)…", lambda: self.export_vectors())
        elif key == "sections" and k >= 0:
            m.addAction("Show profile", lambda: self._layer_activated("sections", k))
            m.addAction("Rename…", lambda: self.rename_section(k))
            m.addSeparator()
            m.addAction("Delete", lambda: self.delete_section(k))
        elif key == "sections":
            m.addAction("Draw Cross-Section", self.new_section)
            m.addAction("Show the profiles", lambda: self.act_sections.isChecked() or self.act_sections.trigger())
            m.addSeparator()
            m.addAction("Remove All Cross-Sections…", lambda: self._layer_remove("sections", -1))
        elif key == "contours":
            m.addAction("Contour settings…", self.open_contours)
            m.addAction("Export contours…", lambda: self.export_contours())
            m.addSeparator()
            m.addAction("Remove contours", lambda: self._layer_remove("contours", -1))
        elif key == "exclusions" and k >= 0:
            a = self.sites[self.active].exclusions[k]
            m.addAction("Zoom to", lambda: self._layer_activated("exclusions", k))
            m.addAction("Turn off (keep the outline)" if a.enabled else "Turn on",
                        lambda: self._exclusion_action(k, "toggle"))
            ed = m.addAction("Edit Outline", lambda: self._exclusion_action(k, "edit"))
            if a.polygon.geom_type != "Polygon":
                ed.setEnabled(False)
            m.addAction("Rename…", lambda: self._exclusion_action(k, "rename"))
            m.addSeparator()
            m.addAction("Delete", lambda: self._exclusion_action(k, "delete"))
        elif key == "exclusions":
            m.addAction("Draw Exclusion Area", self.new_exclusion)
            m.addAction("Import Exclusion Areas…", self.import_exclusions)
            m.addAction("Export Exclusion Areas…", self.export_exclusions)
            m.addSeparator()
            m.addAction("Remove All Exclusion Areas…", self.remove_all_exclusions)
        elif key == "checkpoints":
            m.addAction("Accuracy Assessment…", self.open_accuracy)
        elif key == "measurement":
            m.addAction("Open the Measure panel", lambda: self.act_measure.isChecked() or self.act_measure.trigger())
            m.addAction("Remove measurement", lambda: self._layer_remove("measurement", -1))
        if not m.isEmpty():
            m.exec(pos)

    def _group_menu(self, m: QMenu, group: str):
        """Right-click on a heading: add what goes in it."""
        have = self.surface is not None
        if group == "pointclouds":
            m.addAction("Add Point Cloud…", lambda: self.add_data(kind="pointcloud"))
            if self._edit_targets(every=True):
                m.addAction("Edit Points", self.select_points)
        elif group == "surfaces":
            m.addAction("Add DEM / DSM…", lambda: self.add_data(kind="dem"))
            if have:
                m.addAction("Symbology…", self.surface_symbology)
                m.addAction("Replace the ★ Surface…", lambda: self.open_surface(target="replace"))
        elif group == "images":
            m.addAction("Add Orthophoto…", self.add_ortho).setEnabled(have)
        elif group == "vectors":
            for label, fn in (("New Volume", self.new_volume), ("Draw Exclusion Area", self.new_exclusion),
                              ("Import Exclusion Areas…", self.import_exclusions),
                              ("Draw Cross-Section", self.new_section), ("Contours…", self._add_contour_layer)):
                m.addAction(label, fn).setEnabled(have)
        elif group == "analysis":
            m.addAction("Checkpoints (Accuracy Assessment)…", self.open_accuracy).setEnabled(have)

    def _set_map_mode(self, mode: str):
        st = self.map.symbology()
        st["mode"] = mode
        self.map.set_symbology(st)
        self._map_symbology_changed(self.map.symbology())

    # ------------------------------------------------------------------ measure tool
    def _toggle_measure(self, on):
        if on:
            self.measure_dock.show()
            self.measure_dock.raise_()
            if self.surface is None:
                self.statusBar().showMessage("Open a point cloud or DEM to measure on.", 5000)
                return
            kind = self.measure_panel.current_kind() or "measure_line"
            self.measure_panel.set_kind(kind)
            self._measure_kind_chosen(kind)
        else:
            self.measure_dock.hide()

    def _measure_dock_visibility(self, visible):
        self.act_measure.blockSignals(True)
        self.act_measure.setChecked(visible)
        self.act_measure.blockSignals(False)
        if not visible:  # closing the panel leaves the tool and clears the measurement
            self.map.stop_measuring(clear=True)
            if self.view3d is not None and self.view3d.ok and self.view3d.drawing and \
                    self.view3d.draw_kind.startswith("measure"):
                self.view3d.continuous = False
                self.view3d.cancel_drawing()
            self.measure_panel.set_kind("")

    def _measure_kind_chosen(self, kind):
        if not kind:
            self.map.stop_measuring()
            if self.view3d is not None and self.view3d.ok and self.view3d.drawing and \
                    self.view3d.draw_kind.startswith("measure"):
                self.view3d.continuous = False
                self.view3d.cancel_drawing()
            return
        if self.surface is None:
            self.measure_panel.set_kind("")
            self.statusBar().showMessage("Open a point cloud or DEM to measure on.", 5000)
            return
        self.measure_panel.set_context(self.surface, getattr(self, "units", None))
        self._start_tool(kind, continuous=True)
        self.statusBar().showMessage({"measure_line": "Measure distance: click points · double-click, right-click or "
                                                      "Enter to finish · Esc to stop",
                                      "measure_area": "Measure area: click corners · double-click, right-click or "
                                                      "Enter to finish · Esc to stop",
                                      "measure_point": "Spot elevations: click points · Backspace removes the last · "
                                                       "Enter or Esc when done"}[kind])

    # ------------------------------------------------------------------ exclusion areas
    def _effective(self, surface):
        """The surface with the active site's (enabled) exclusion areas interpolated across."""
        if surface is None:
            return None
        ex = self.sites[self.active].exclusions
        if not any(a.enabled for a in ex):
            return raw_of(surface)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            out = apply_exclusions(surface, ex)
        finally:
            QApplication.restoreOverrideCursor()
        pe = self.sites[self.active].point_edits.get(os.path.abspath(out.source or "")) if out.source else None
        if pe is not None and out is not raw_of(surface):
            from ..pcedit import apply_display

            apply_display(out, pe)
        return out

    def _apply_exclusion_surface(self):
        """Rebuild the working surface after the exclusion areas changed (results are not touched)."""
        self._refresh_layers_soon()
        st = self.sites[self.active]
        self.map.set_exclusions(st.exclusions)
        if self.surface is None:
            return
        self.surface = self._effective(self.surface)
        st.surface = self.surface
        self.map.set_surface(self.surface, keep_view=True)
        self._set_map_items()
        self.measure_panel.set_context(self.surface, getattr(self, "units", None))
        self._update_contours()
        self._refresh_checkpoints()

    def _exclusions_changed(self, label: str, change_geom=None, before=None):
        """After adding / removing / switching areas: new surface, then recompute the volumes they touch."""
        self._apply_exclusion_surface()
        if self.surface is not None:
            for i, it in enumerate(self.items):
                if change_geom is None or it.polygon.intersects(change_geom):
                    self.compute(i, refresh=False, errors=[])
        self._set_dirty(True)
        self._refresh_all()
        self.statusBar().showMessage(label, 5000)

    # -- one viewer: the tools work in 2D and in 3D
    def _in_3d(self) -> bool:
        """The viewer is showing the 3D scene (in 2D or 3D): the drawing tools work there."""
        i = self.tabs.currentIndex()
        return (i == TAB_3D or (i == TAB_MAP and self.tabs.use_3d_for_2d)) and self.view3d is not None and \
            self.view3d.ok

    def _toggle_classic_map(self, on: bool):
        _prefs().setValue("classic_map", bool(on))
        self.tabs.use_3d_for_2d = not on
        self._classic_actions()
        if self.view3d is not None and self.view3d.ok and self.view3d.drawing:
            self.view3d.continuous = False
            self.view3d.cancel_drawing()
        if self.map.drawing:
            self.map.cancel_drawing()
        if self.tabs.currentIndex() == TAB_MAP:
            self.tabs._place()
            self._show_scene()

    def _classic_actions(self):
        """The classic map's own options only matter while it is the 2D view."""
        classic = not self.tabs.use_3d_for_2d
        self.act_gl.setVisible(classic)

    def _start_tool(self, kind: str, continuous: bool = False) -> str:
        """Start a drawing tool (volume, exclusion, section, measure_*, select, select_box) in the view that is
        showing: the 3D view if it is, else the 2D map. Returns "3d" or "2d"."""
        if self.tabs.currentIndex() == TAB_HOME:
            self.tabs.show_viewer()
        if self._in_3d():
            if self.map.drawing:
                self.map.cancel_drawing()
            self.view3d.start_drawing(kind, continuous=continuous or kind.startswith("measure"))
            return "3d"
        if self.view3d is not None and self.view3d.ok and self.view3d.drawing:
            self.view3d.continuous = False
            self.view3d.cancel_drawing()
        self.tabs.setCurrentIndex(TAB_MAP)
        if kind.startswith("measure"):
            self.map.start_measuring(kind)
        else:
            self.map.start_drawing(kind)
        return "2d"

    def _drawn_in_3d(self, kind: str, xy):
        """Something other than a volume was drawn in the 3D view: handled as if drawn on the map."""
        if kind == "exclusion":
            self._exclusion_drawn(xy)
        elif kind == "section":
            self._section_drawn(xy)
        elif kind in ("select", "select_box"):
            self._points_selected(xy)
        elif kind.startswith("measure"):
            self.map.put_measurement(kind, xy)

    def _measured_in_3d(self, kind: str, pts, finished: bool):
        self.measure_panel.update_measure(kind, pts, finished)
        if kind == "measure_point":
            self.map.put_measurement(kind, pts)

    def _overlays_changed(self):
        self._overlays_dirty = True
        if not self._overlay_timer.isActive():
            self._overlay_timer.start()

    def _scene_images(self):
        """The images laid on the ★ terrain: its symbology, cleanup, changes (not the other datasets: they are
        drawn as surfaces of their own)."""
        return [im for im in self.map.image_layers() if not im["key"].startswith("model:")]

    def _scene_datasets(self):
        """The site's other datasets for the viewer (with their key, to redraw them only when they change)."""
        from ..symbology import map_rgb

        st = self.sites[self.active]
        style = self.map.symbology()
        cache = getattr(self, "_ds_img_cache", {})
        oimg = getattr(self.surface, "ortho", None) if self.surface is not None else None
        out, key, keep = [], [], {}
        for m in st.surface_models:
            surf = st.model_surfaces.get(m.name)
            if surf is None:
                continue
            pts = m.point_cloud and m.visible
            show = (m.surface_visible if m.point_cloud else m.visible)
            img = None
            if show:
                if getattr(surf, "ortho", None) is not oimg:  # the site's orthophoto, on screen only
                    surf.ortho = oimg
                    surf.ortho_transform = getattr(self.surface, "ortho_transform", None) if oimg is not None \
                        else None
                ck = (id(surf), json.dumps(style, sort_keys=True), id(oimg))
                img = cache.get(ck)
                if img is None:
                    try:
                        rgb, valid, tr, _lg = map_rgb(surf, style, 1_500_000)
                        rgba = np.empty(rgb.shape[:2] + (4,), np.uint8)
                        rgba[..., :3] = (np.clip(rgb, 0, 1) * 255).astype(np.uint8)
                        rgba[..., 3] = np.where(valid, 255, 0)
                        img = (rgba, tr)
                    except Exception:  # noqa: BLE001
                        img = None
                keep[ck] = img
            out.append({"key": m.name, "surface": surf, "points": pts, "image": img})
            key.append((m.name, id(surf), pts, img is not None and id(img[0])))
        self._ds_img_cache = keep
        return out, key

    def _scene_layers(self, panel):
        """Hand the viewer what the layers say is visible (without drawing it yet)."""
        panel._overlays = self.map.overlay_lines()
        panel._labels = self.map.label_points()
        panel._images = self._scene_images()
        self._images_key = [(im["key"], id(im["rgba"])) for im in panel._images]
        panel._datasets, self._datasets_key = self._scene_datasets()
        panel.chk_points.blockSignals(True)
        panel.chk_points.setChecked(self._points_shown())
        panel.chk_points.blockSignals(False)
        panel.set_legend(self.map._legend if self.map.show_surface else None, getattr(self.map, "z_unit", ""))

    def _push_overlays(self):
        if not self._in_3d() or self.view3d.surface is None:
            return
        v = self.view3d
        self._overlays_dirty = False
        v.set_overlays(self.map.overlay_lines(), render=False)
        v.set_labels(self.map.label_points(), render=False)
        ims = self._scene_images()
        key = [(im["key"], id(im["rgba"])) for im in ims]
        if key != getattr(self, "_images_key", None):  # re-drape only when an image changed
            self._images_key = key
            v.set_image_layers(ims, render=False)
        ds, dkey = self._scene_datasets()
        if dkey != getattr(self, "_datasets_key", None):
            self._datasets_key = dkey
            v.set_datasets(ds, render=False)
        v.set_legend(self.map._legend if self.map.show_surface else None, getattr(self.map, "z_unit", ""))
        v._draw_handles()
        v.render_soon()

    def _view_mode_changed(self, mode: str):
        """2D <-> 3D: the same scene, only the camera changes (in _show_scene); a tool in use carries on."""

    def _after_3d_shown(self):  # kept for callers from before the single scene
        pass

    # -- point cloud editing: select points on the screen, then delete / keep / reclassify them. The edits are
    # kept with the project (pcedit.PointEdits); the files are never changed; File ▸ Export writes a copy.
    def _site_is_point_cloud(self) -> bool:
        return bool(self.surface_path) and os.path.splitext(self.surface_path)[1].lower() in POINT_CLOUD_EXT

    def _edit_targets(self, every: bool = False) -> list:
        """The active site's point clouds that are shown (every=True: all that are loaded): dicts of key
        ("" = ★, else the dataset's name), name, path, surface."""
        st = self.sites[self.active]
        out = []
        if self.surface is not None and self._site_is_point_cloud() and (every or self._points_shown()) \
                and os.path.exists(self.surface_path):
            out.append({"key": "", "name": self._star_name(st), "path": self.surface_path, "surface": self.surface})
        for m in st.surface_models:
            surf = st.model_surfaces.get(m.name)
            if m.point_cloud and surf is not None and m.path and os.path.exists(m.path) and (every or m.visible):
                out.append({"key": m.name, "name": m.name, "path": m.path, "surface": surf})
        return out

    def select_points(self, kind: str = "lasso"):
        """Edit Points (P): draw a shape anywhere on the screen; every shown point inside it is selected,
        through the whole depth of the view (on the classic map: an outline, every point in the column)."""
        if self.surface is None:
            return
        if not self._edit_targets():
            every = self._edit_targets(every=True)
            QMessageBox.information(self, "Edit Points", "Show a point cloud first: tick it in the Layers panel."
                                    if every else "Editing points needs a point cloud (LAS/LAZ) in the site.")
            return
        if self.tabs.currentIndex() == TAB_HOME:
            self.tabs.show_viewer()
        kind = "lasso" if self._in_3d() else "select"
        self._start_tool(kind)
        self.statusBar().showMessage(
            "Select points: click corners anywhere on the screen · double-click / right-click / Enter to finish · "
            "Esc cancels" if kind == "lasso" else
            "Select points: click around them · double-click / right-click / Enter to finish · Esc cancels")

    def edit_points_in_volume(self):
        i = self.list.currentRow()
        if i < 0:
            return
        it = self.items[i]
        xy = np.asarray(it.polygon.exterior.coords)[:-1, :2]
        self._points_selected(xy, how=f"outline of {it.name}")

    @_unless_busy
    def _points_selected(self, pts, how: str = "outline"):
        """An outline on the map (or a volume's): every point in the column."""
        from ..pcedit import Selection

        self._set_point_selection(Selection(polygon=np.asarray(pts, float)[:, :2]), how)

    @_unless_busy
    def _lasso_done(self, region):
        from ..pcedit import Selection

        self._set_point_selection(Selection(region=region), "shape drawn on the screen")

    def _set_point_selection(self, sel, how: str = ""):
        targets = self._edit_targets()
        if not targets:
            return
        self._psel, self._psel_how = sel, how
        parts, n = [], 0
        for t in targets:
            d = getattr(t["surface"], "display_xyz", None)
            if d is None or not len(d):
                continue
            cls = t["surface"].display_class
            m = sel.mask(d[:, 0], d[:, 1], d[:, 2], cls if cls is not None else np.zeros(len(d), np.uint8))
            if m.any():
                parts.append(d[m])
                n += int(m.sum())
        xyz = np.vstack(parts) if parts else None
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_highlight(xyz)
        if sel.polygon is not None:
            self.map.set_selection(sel.polygon)
        names = ", ".join(t["name"] for t in targets)
        self.statusBar().showMessage(
            (f"{n:,} of the points shown are selected ({names}; the view shows a sample, the edit takes every point "
             "of the files inside)" if n else f"No shown points inside — the files may still hold some ({names})")
            + " · Delete: delete them · right-click: keep only, set class, Edit Points… · Esc: clear", 20000)

    def clear_point_selection(self):
        if getattr(self, "_psel", None) is None:
            return
        self._psel = None
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_highlight(None)
        self.map.set_selection(None)
        self.statusBar().clearMessage()

    @_unless_busy
    def _point_menu(self):
        """Right-click in the viewer while points are selected."""
        if getattr(self, "_psel", None) is None:
            return
        from PySide6.QtGui import QCursor

        from ..pcedit import CLASS_NAMES

        m = QMenu(self)
        m.addAction("Delete the Selected Points\tDel", lambda: self.point_action("cut"))
        m.addAction("Keep Only the Selected Points", lambda: self.point_action("crop"))
        cm = m.addMenu("Set Class")
        for c, name in CLASS_NAMES.items():
            cm.addAction(f"{c} – {name}", lambda c=c: self.point_action("classify", c))
        m.addAction("Edit Points…", self.edit_points_dialog)
        m.addSeparator()
        m.addAction("Clear the Selection\tEsc", self.clear_point_selection)
        m.exec(QCursor.pos())

    @_unless_busy
    def _viewer_key(self, key: str):
        if key == "Delete" and getattr(self, "_psel", None) is not None:
            self.point_action("cut")
        elif key == "Escape":
            self.clear_point_selection()

    def edit_points_dialog(self):
        """The selection's points counted by class, narrowed by class / elevation, and an action."""
        from .pcedit_dialog import PointEditDialog

        sel = getattr(self, "_psel", None)
        targets = self._edit_targets()
        if sel is None or not targets:
            return
        st = self.sites[self.active]
        jobs = [(t["name"], t["path"], st.point_edits.get(os.path.abspath(t["path"])),
                 getattr(t["surface"], "file_to_site", None)) for t in targets]
        dlg = PointEditDialog(jobs, sel, units_from_crs(self.surface.crs), self, how=self._psel_how)
        if dlg.exec() == QDialog.Accepted:
            v = dlg.values()
            self.point_action(v["action"], v["new_class"], v["selection"])

    def point_action(self, action: str, new_class: int = 7, selection=None):
        """cut (delete), crop (keep only) or classify the selected points of every shown point cloud, in the
        background; one undo step."""
        from dataclasses import replace as dc_replace

        from ..pcedit import ACTION_LABELS, point_count, select_indices

        sel = selection if selection is not None else getattr(self, "_psel", None)
        if sel is None:
            return
        if getattr(self, "_pe_task", None) is not None:
            self.statusBar().showMessage("Still editing points…", 4000)
            return
        targets = self._edit_targets()
        if not targets:
            return
        if action == "crop" and QMessageBox.question(
                self, "Keep only the selected points",
                "Delete every point outside the selection, in " + ", ".join(t["name"] for t in targets)
                + "?\n\nUndo brings them back; the files themselves are never changed.") != QMessageBox.Yes:
            return
        st = self.sites[self.active]
        jobs = [(t, dc_replace(sel, to_scene=getattr(t["surface"], "file_to_site", None)),
                 st.point_edits.get(os.path.abspath(t["path"]))) for t in targets]

        def work(prog, jobs=jobs):
            out = []
            for i, (t, s_, pe) in enumerate(jobs):
                def sub(msg, f, i=i, name=t["name"]):
                    prog(f"{name}: {msg}", (i + f) / len(jobs))

                n = pe.n if pe is not None else point_count(t["path"])
                out.append((t, n, select_indices(t["path"], s_, pe, progress=sub)))
            return out

        task = FuncTask(work)
        self._pe_task = task
        self.statusBar().showMessage(f"{ACTION_LABELS.get(action, action)}…")
        self._run_job("points", f"Edit points: {ACTION_LABELS.get(action, action)}", task,
                      lambda res, s_=st, a=action, c=new_class: self._point_action_done(s_, a, c, res),
                      failed=self._point_action_failed,
                      cancelled=lambda: (setattr(self, "_pe_task", None), self.statusBar().showMessage(
                          "Edit points cancelled: nothing was changed.", 6000)))

    def _point_action_failed(self, msg):
        self._pe_task = None
        self.progress.setVisible(False)
        self.statusBar().clearMessage()
        QMessageBox.critical(self, "Edit Points", msg)

    def _point_action_done(self, st, action, new_class, res):
        from ..pcedit import PointEdits, class_name

        self._pe_task = None
        self.progress.setVisible(False)
        if st is not self.sites[self.active]:
            self.statusBar().showMessage("The site changed while the points were being selected: nothing was "
                                         "edited.", 8000)
            return
        total = sum(len(idx) for _t, _n, idx in res)
        if total == 0 and action != "crop":
            self.statusBar().showMessage("The selection holds no points: nothing edited.", 8000)
            return
        label = {"cut": "Delete points", "crop": "Keep only selected points",
                 "classify": f"Set class {new_class}"}[action]
        self._checkpoint(label)
        done = []
        for t, n, idx in res:
            key = os.path.abspath(t["path"])
            pe = st.point_edits.get(key)
            if pe is None:
                pe = st.point_edits[key] = PointEdits(key, n)
            before = pe.n_deleted
            if action == "cut":
                pe.delete(idx)
                what = f"{pe.n_deleted - before:,} points deleted"
            elif action == "crop":
                pe.keep_only(idx)
                what = f"kept {len(idx):,} points ({pe.n_deleted - before:,} deleted)"
            else:
                pe.set_class(idx, new_class)
                what = f"{len(idx):,} points set to class {new_class} ({class_name(new_class)})"
            pe.log.append(what)
            pe.version += 1
            done.append(f"{t['name']}: {what}")
        self.clear_point_selection()
        self._after_point_edit(st)
        self.statusBar().showMessage("; ".join(done) + ". The surface is out of date until you click ⟳ beside it "
                                     "in the Layers panel.", 15000)

    def _edit_display(self, st):
        """Show the active site's point clouds with their edits (deleted points hidden, new classes)."""
        from ..pcedit import apply_display

        ok = True
        if self.surface is not None and self.surface_path:
            pe = st.point_edits.get(os.path.abspath(self.surface_path))
            for surf in {id(x): x for x in (raw_of(self.surface), self.surface)}.values():
                ok &= apply_display(surf, pe)
        for m in st.surface_models:
            surf = st.model_surfaces.get(m.name)
            if surf is not None and m.path:
                ok &= apply_display(surf, st.point_edits.get(os.path.abspath(m.path)))
        return ok

    def _after_point_edit(self, st):
        if not self._edit_display(st):
            self.statusBar().showMessage("Edited. The points on screen come from an older processed-surface cache "
                                         "and can't show the edit: ⟳ regenerate the surface to see it.", 15000)
        st.surface_outdated = self._outdated(st, self.surface_path, self.surface_kwargs)
        if self.view3d is not None and self.view3d.ok and self._in_3d():
            self.view3d.refresh_points()
        self._set_dirty(True)
        self._refresh_layers()
        self._update_buttons()

    def colorize_point_cloud(self, path: Optional[str] = None):
        """Write a copy of a point cloud with the orthophoto's colours in its RGB (and its edits). On screen the
        orthophoto only colours the points while it is shown; this is what writes them."""
        if self.surface is None or getattr(self.surface, "ortho", None) is None:
            QMessageBox.information(self, "Colorize point cloud", "Add an orthophoto to the site first (+ ▸ "
                                    "Orthophoto…).")
            return
        self.export_point_cloud(path, colorize=True)

    def export_point_cloud(self, path: Optional[str] = None, colorize: bool = False):
        """Write a point cloud with its edits to a new LAS/LAZ file (colorize: with the orthophoto's colours)."""
        from PySide6.QtWidgets import QInputDialog

        from ..pcedit import export_point_cloud

        st = self.sites[self.active]
        targets = self._edit_targets(every=True)
        if not targets:
            QMessageBox.information(self, "Export point cloud", "The site has no point cloud loaded.")
            return
        if path is None:
            if len(targets) == 1:
                path = targets[0]["path"]
            else:
                names = [t["name"] + (" (edited)" if st.point_edits.get(os.path.abspath(t["path"])) is not None
                                      and not st.point_edits[os.path.abspath(t["path"])].empty else "")
                         for t in targets]
                name, ok = QInputDialog.getItem(self, "Colorize point cloud" if colorize else "Export point cloud",
                                                "Point cloud:", names, 0, False)
                if not ok:
                    return
                path = targets[names.index(name)]["path"]
        pe = st.point_edits.get(os.path.abspath(path))
        colour = None
        surf = next((t["surface"] for t in targets if os.path.abspath(t["path"]) == os.path.abspath(path)), None)
        to_site = getattr(surf, "file_to_site", None)
        ok, rp = self._ask_export_crs("the point cloud")
        if not ok:
            return
        transform = None
        if rp is not None:
            def transform(x, y, z, to_site=to_site, rp=rp):
                if to_site is not None:
                    x, y, z = to_site(x, y, z)
                return rp.xyz(x, y, z)
        if colorize:
            from ..ortho import sample_points

            img, otr = self.surface.ortho, self.surface.ortho_transform

            def colour(x, y, z, img=img, otr=otr, to_site=to_site):
                if to_site is not None:
                    x, y, _z = to_site(x, y, z)
                return sample_points(img, otr, x, y)
        stem, ext = os.path.splitext(path)
        out, _ = QFileDialog.getSaveFileName(
            self, "Write a colorized copy of the point cloud" if colorize else "Export the point cloud with its edits",
            stem + ("_rgb" if colorize else "_edited") + ext, "Point clouds (*.laz *.las);;All files (*)")
        if not out:
            return
        if not os.path.splitext(out)[1]:
            out += ext or ".laz"
        if os.path.splitext(out)[1].lower() not in (".las", ".laz"):
            QMessageBox.warning(self, "Export point cloud", "Save as a .las or .laz file.")
            return
        if os.path.abspath(out) == os.path.abspath(path):
            QMessageBox.warning(self, "Export point cloud", "Export to a new file: the original is kept unchanged.")
            return
        task = FuncTask(lambda prog, s_=path, d=out, e=pe, c=colour, t=transform: export_point_cloud(
            s_, d, e, progress=prog, colour=c, transform=t, crs=rp.dst if rp is not None else None,
            z_changes=rp is not None and rp.changes_z))
        self._export_task = task
        self._run_job(f"pcexport:{out}", f"{'Colorizing' if colorize else 'Exporting'} {os.path.basename(out)}",
                      task, lambda n, d=out: self.statusBar().showMessage(
                          f"{'Colorized and exported' if colorize else 'Exported'} {n:,} points to "
                          f"{os.path.basename(d)}" + (f" ({rp.dst.name})" if rp is not None else "") + ".", 10000),
                      failed=lambda msg: QMessageBox.critical(self, "Export point cloud", msg),
                      cancelled=lambda: self.statusBar().showMessage(
                          "Export cancelled: the partly written file was removed.", 6000),
                      lock=False)

    def new_exclusion(self):
        if self.surface is None:
            QMessageBox.information(self, "No surface", "Open a point cloud or DEM first.")
            return
        self._start_tool("exclusion")
        self.statusBar().showMessage("Exclusion area: click around the vehicle or object, a little outside it · "
                                     "double-click / right-click / Enter to finish · Esc cancels")

    def _next_exclusion_name(self):
        names = {a.name for a in self.sites[self.active].exclusions}
        n = 1
        while f"Exclusion {n}" in names:
            n += 1
        return f"Exclusion {n}"

    @_unless_busy
    def _exclusion_drawn(self, pts):
        poly = Polygon(pts)
        if not poly.is_valid:
            import shapely

            poly = shapely.make_valid(poly)
            if poly.geom_type != "Polygon":
                poly = max(shapely.get_parts(poly), key=lambda g: g.area)
        if poly.is_empty or poly.area <= 0:
            return
        self._checkpoint("Add exclusion area")
        area = ExclusionArea(self._next_exclusion_name(), poly)
        self.sites[self.active].exclusions.append(area)
        self._exclusions_changed(f"{area.name} added: the surface inside it is interpolated from the ground around it.",
                                 poly)

    def _exclusion_edit_mode(self, k: int):
        ex = self.sites[self.active].exclusions
        if 0 <= k < len(ex):
            if self.tabs.currentIndex() == TAB_HOME:
                self.tabs.show_viewer()
            self.statusBar().showMessage(
                f"Editing {ex[k].name}: drag a vertex · drag a hollow handle (or double-click an edge) to add one · "
                "right-click or Ctrl+click a vertex to delete it · Esc, Enter or click outside when done")
        else:
            self.statusBar().clearMessage()

    def _exclusion_edited(self, k: int, before):
        """An exclusion outline was edited on the map: tidy it, rebuild the surface, recompute what it touches."""
        import shapely

        ex = self.sites[self.active].exclusions
        if not 0 <= k < len(ex):
            return
        a = ex[k]
        poly = a.polygon
        if not poly.is_valid:  # e.g. an edge dragged across another
            fixed = shapely.make_valid(poly)
            parts = [g for g in shapely.get_parts(fixed) if g.geom_type == "Polygon" and g.area > 0]
            if parts:
                a.polygon = max(parts, key=lambda g: g.area)
        changed = a.polygon if before is None else a.polygon.union(before)
        self._exclusions_changed(f"{a.name} outline changed.", changed)
        self._refresh_layers_soon()

    @_unless_busy
    def _exclusion_action(self, k: int, action: str):
        ex = self.sites[self.active].exclusions
        if not 0 <= k < len(ex):
            return
        a = ex[k]
        if action == "rename":
            name, ok = QInputDialog.getText(self, "Rename exclusion area", "Name:", text=a.name)
            if ok and name.strip() and name.strip() != a.name:
                self._checkpoint("Rename exclusion area")
                a.name = name.strip()
                self.map.set_exclusions(ex)
                self._set_dirty(True)
                self._refresh_layers_soon()
            return
        if action == "edit":
            if self.tabs.currentIndex() == TAB_HOME:
                self.tabs.show_viewer()
            self.map.edit_exclusion(k)
            return
        if action == "toggle":
            self._checkpoint("Turn exclusion area " + ("off" if a.enabled else "on"))
            ex[k] = replace(a, enabled=not a.enabled)
            self._exclusions_changed(f"{a.name} turned {'off' if a.enabled else 'on'}.", a.polygon)
        elif action == "delete":
            self._checkpoint("Delete exclusion area")
            del ex[k]
            self._exclusions_changed(f"{a.name} deleted.", a.polygon)

    def import_exclusions(self):
        if self.surface is None:
            QMessageBox.information(self, "No surface", "Open a point cloud or DEM first.")
            return
        path, _ = QFileDialog.getOpenFileName(self, "Import exclusion areas", self._last_dir(),
                                              "Vector (*.geojson *.json *.shp *.gpkg *.csv);;All files (*)")
        if not path:
            return
        try:
            areas = read_areas(path, crs=self.surface.crs)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Import failed", f"Could not read {path}:\n{e}")
            return
        if not areas:
            QMessageBox.information(self, "Import", "No polygons found in the file.")
            return
        self._checkpoint("Import exclusion areas")
        ex = self.sites[self.active].exclusions
        names = {a.name for a in ex}
        for a in areas:
            base, n = a.name, 2
            while a.name in names:
                a.name = f"{base} ({n})"
                n += 1
            names.add(a.name)
            ex.append(a)
        from shapely.ops import unary_union

        self._exclusions_changed(f"Imported {len(areas)} exclusion area(s).", unary_union([a.polygon for a in areas]))

    def remove_all_exclusions(self):
        ex = self.sites[self.active].exclusions
        if not ex:
            self.statusBar().showMessage("This site has no exclusion areas.", 4000)
            return
        if QMessageBox.question(self, "Remove exclusion areas",
                                f"Remove all {len(ex)} exclusion areas of this site? (Ctrl+Z undoes it.)") \
                != QMessageBox.Yes:
            return
        self._checkpoint("Remove exclusion areas")
        from shapely.ops import unary_union

        geom = unary_union([a.polygon for a in ex])
        ex.clear()
        self._exclusions_changed("Exclusion areas removed.", geom)

    def _rebuild_exclusion_menu(self):
        em = self._excl_menu
        for act in em.actions()[self._excl_menu_fixed:]:
            em.removeAction(act)
        ex = self.sites[self.active].exclusions
        if not ex:
            em.addAction("(no exclusion areas on this site)").setEnabled(False)
            return
        for k, a in enumerate(ex):
            act = em.addAction(f"{a.name}  ({a.polygon.area:,.1f} {getattr(getattr(self, 'units', None), 'area_label', '')})")
            act.setCheckable(True)
            act.setChecked(a.enabled)
            act.setToolTip("Tick to use the area; on the map, double-click it to edit its outline, or right-click "
                           "it to rename or delete it")
            act.triggered.connect(lambda _on, k=k: self._exclusion_action(k, "toggle"))

    def _toggle_exclusions_shown(self, on):
        self.map.show_exclusions = bool(on)
        if not on:
            self.map.stop_exclusion_edit()
        self.map.refresh()
        self._refresh_layers_soon()

    # ------------------------------------------------------------------ contours
    def _toggle_gl(self, on):
        if not self.map.use_opengl(on):
            self.act_gl.blockSignals(True)
            self.act_gl.setChecked(False)
            self.act_gl.blockSignals(False)
            on = False
            self.statusBar().showMessage("OpenGL isn't available on this computer; the 2D map stays on the "
                                         "standard renderer.", 8000)
        _prefs().setValue("map_opengl", bool(on))

    def _toggle_contours(self, on):
        self.contours_shown = bool(on)
        if on:
            self.contour_layer = True
        self._update_contours()
        if self.project_path or self.items:
            self._set_dirty(True)

    def _contour_lines(self, settings=None):
        """(lines, interval) for the current surface, cached."""
        settings = settings or self.contour_settings
        if self.surface is None:
            return [], 0.0
        key = json.dumps(settings.to_dict(), sort_keys=True)
        c = self._contour_cache
        if c is not None and c[0] is self.surface and c[1] == key:
            return c[2]
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            res = generate_contours(self.surface, settings)
        finally:
            QApplication.restoreOverrideCursor()
        self._contour_cache = (self.surface, key, res)
        return res

    def _update_contours(self):
        self._refresh_layers_soon()
        if not self.contours_shown or self.surface is None:
            self.map.set_contours(None, False)
            return
        try:
            lines, iv = self._contour_lines()
        except ValueError as e:
            self.statusBar().showMessage(f"Contours: {e}", 8000)
            self.map.set_contours(None, False)
            return
        self.map.set_contours((lines, iv, self.contour_settings), True)
        zn = getattr(getattr(self, "units", None), "z_name", "")
        auto = " (automatic)" if not self.contour_settings.interval else ""
        self.statusBar().showMessage(f"Contours every {iv:g} {zn}{auto}: {len(lines):,} lines", 5000)
        if self.contour_dialog is not None and self.contour_dialog.isVisible():
            self.contour_dialog.set_info(f"Shown: every {iv:g} {zn}{auto}, {len(lines):,} lines.")

    def open_contours(self):
        if self.contour_dialog is None:
            zn = getattr(getattr(self, "units", None), "z_name", "")
            self.contour_dialog = ContourDialog(self.contour_settings, self.contours_shown or True, zn, self)
            self.contour_dialog.applied.connect(self._contours_applied)
            self.contour_dialog.exportRequested.connect(lambda st: self.export_contours(st))
        self.contour_dialog.show()
        self.contour_dialog.raise_()
        if self.surface is None:
            self.contour_dialog.set_info("Open a surface to make contours.")

    def _contours_applied(self, settings, show):
        changed = settings.to_dict() != self.contour_settings.to_dict() or show != self.contours_shown
        self.contour_settings = settings
        self.contours_shown = show
        self.contour_layer = True
        self.act_contours.setChecked(show)
        self._update_contours()
        if not show and self.surface is not None and self.contour_dialog is not None:
            try:
                lines, iv = self._contour_lines()
                self.contour_dialog.set_info(f"Every {iv:g}: {len(lines):,} lines (not shown on the map).")
            except ValueError as e:
                self.contour_dialog.set_info(str(e))
        if changed and (self.project_path or self.items):
            self._set_dirty(True)

    def export_contours(self, settings=None):
        if self.surface is None:
            QMessageBox.information(self, "No surface", "Open a point cloud or DEM first.")
            return
        settings = settings or self.contour_settings
        ok, rp = self._ask_export_crs("the contours")
        if not ok:
            return
        filters = ";;".join(f"{label} (*{ext})" for label, ext in CONTOUR_FORMATS.values())
        stem = self.sites[self.active].name or "site"
        path, flt = QFileDialog.getSaveFileName(self, "Export contours",
                                                os.path.join(self._out_dir("exports"), f"{_safe_name(stem)}_contours.dxf"),
                                                filters)
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in [e for _l, e in CONTOUR_FORMATS.values()]:
            ext = next(e for label, e in CONTOUR_FORMATS.values() if flt.startswith(label))
            path += ext
        try:
            lines, iv = self._contour_lines(settings)
            info = export_contours(path, lines, iv, self.surface.crs, labels=settings.labels,
                                   z_unit=getattr(getattr(self, 'units', None), "z_name", ""), rp=rp)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, "Export failed", f"Could not export contours:\n{e}")
            return
        self.statusBar().showMessage(f"Exported {info['lines']:,} contour lines (every {iv:g}) to {path}", 8000)

    # ------------------------------------------------------------------ 2D map symbology
    def _init_map_symbology(self):
        """Start with the last-used map symbology."""
        try:
            st = json.loads(_prefs().value("map_style", "{}"))
        except (TypeError, ValueError):
            st = {}
        self.map.set_symbology(st)
        self._sync_colour_action()

    def _sync_colour_action(self):
        mode = self.map.symbology()["mode"]
        if mode in ("hillshade", "hillshade_colour"):
            self.act_colour.blockSignals(True)
            self.act_colour.setChecked(mode == "hillshade_colour")
            self.act_colour.blockSignals(False)

    def _colour_hillshade_toggled(self, on):
        """View ▸ Colour hillshade: show the (grey or colour) hillshade on the map; the 3D hillshade follows."""
        st = self.map.symbology()
        st["mode"] = "hillshade_colour" if on else "hillshade"
        self.map.set_symbology(st)
        self._map_symbology_changed(self.map.symbology())

    def _map_symbology_changed(self, style: dict):
        self._sync_colour_action()
        self._refresh_layers_soon()
        _prefs().setValue("map_style", json.dumps(style))
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_hillshade_colour(self.act_colour.isChecked())
        if self.project_path or self.items:
            self._set_dirty(True)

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
            xl, yl = self.map.view_range()
            view["map_xlim"] = list(map(float, xl))
            view["map_ylim"] = list(map(float, yl))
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
        with self._quiet_list():
            for it in st.items:
                self._add_item(it, compute=False, mark_dirty=False)
        self._select_row(0 if self.items else -1)  # the site's saved selection is applied below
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
                                   "Empty site: add a point cloud or a DEM / DSM with + in the Layers panel "
                                   "(or File ▸ Open)")
            if self.view3d is not None:
                self.view3d.clear_scene()
            self._show_surface_info()
            self._apply_site_view(st.view)
            self._refresh_all()
            if load and st.ref_path and not st.declined:
                self._load_site_surface(st)
        self._after_site_change()

    def _after_site_change(self):
        st = self.sites[self.active]
        if self.surface is not None:
            self._load_models(st)  # (an evicted site's models are loaded again)
        self._update_model_images()
        self.map.set_exclusions(self.sites[self.active].exclusions)
        self.section_panel.refresh(keep=False)
        self.map.set_sections(self.section_list(), self.section_panel.current())
        self._refresh_layers_soon()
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
        self._unc_timer.start()  # volume uncertainties follow the site's RMSEV

    # ------------------------------------------------------------------ cross-sections
    def section_list(self) -> list:
        return self.sites[self.active].sections

    def _show_section_dock(self):
        first = not self.section_dock.isVisible() and not getattr(self, "_section_dock_sized", False)
        self.section_dock.show()
        self.section_dock.raise_()
        if first:  # a third of the window, leaving the map the larger part
            self._section_dock_sized = True
            self.resizeDocks([self.section_dock], [max(220, self.height() // 3)], Qt.Vertical)

    def _toggle_sections(self, on):
        if on:
            self._show_section_dock()
            self.section_panel.refresh()
            if not self.section_list() and self.surface is not None:
                self.new_section()
        else:
            self.section_dock.hide()

    def _section_dock_visibility(self, visible):
        self.act_sections.blockSignals(True)
        self.act_sections.setChecked(visible)
        self.act_sections.blockSignals(False)
        if not visible:
            self.map.set_section_marker(None)
            if self._in_3d():
                self.view3d.set_marker(None)

    def new_section(self):
        if self.surface is None:
            self.statusBar().showMessage("Load a surface first.", 4000)
            return
        if not self.section_dock.isVisible():
            self._show_section_dock()
            self.section_panel.refresh()
        self._start_tool("section")
        self.statusBar().showMessage("Cross-section: click points along the line, double-click or Enter to finish, "
                                     "Esc to cancel.", 8000)

    @_unless_busy
    def _section_drawn(self, pts):
        secs = self.section_list()
        self._checkpoint("Draw cross-section")
        secs.append(Section(next_name(s_.name for s_ in secs), [list(map(float, p)) for p in pts]))
        self._sections_changed(select=len(secs) - 1)
        self.statusBar().showMessage(f"Cross-section {secs[-1].name} added.", 4000)

    def rename_section(self, i: int):
        secs = self.section_list()
        if not 0 <= i < len(secs):
            return
        from PySide6.QtWidgets import QInputDialog

        name, ok = QInputDialog.getText(self, "Rename cross-section", "Name (e.g. A–A′):", text=secs[i].name)
        name = name.strip()
        if not ok or not name or name == secs[i].name:
            return
        self._checkpoint("Rename cross-section")
        secs[i] = Section(name, secs[i].coords)
        self._sections_changed(select=i)

    def delete_section(self, i: int):
        secs = self.section_list()
        if not 0 <= i < len(secs):
            return
        self._checkpoint("Delete cross-section")
        del secs[i]
        self._sections_changed(select=min(i, len(secs) - 1))

    def _sections_changed(self, select: int = -1):
        self._set_dirty(True)
        self.section_panel.refresh()
        if select >= 0:
            self.section_panel.set_current(select)
        self.map.set_sections(self.section_list(), self.section_panel.current())
        self._refresh_layers_soon()

    def _section_current(self, i: int):
        if self.map.current_section != i:
            self.map.set_sections(self.section_list(), i)

    # ------------------------------------------------------------------ uncertainty / tonnage
    def _site_sigma(self, st=None):
        """(RMSEV, n) of the site's open-terrain checkpoints, or None."""
        st = st or self.sites[self.active]
        return site_sigma_z(st.surface if st is not self.sites[self.active] else self.surface, st.accuracy)

    @staticmethod
    def _sigma_source(sig) -> str:
        return f"accuracy assessment, RMSEV of {sig[1]} checkpoint{'s' if sig[1] != 1 else ''}" if sig else ""

    def _update_uncertainty(self):
        """Re-apply the site's RMSEV to volumes without their own σz (no recompute needed)."""
        sig = self._site_sigma()
        changed = False
        for it in self.items:
            r = it.result
            if r is None or it.settings.sigma_z:
                continue
            old = (r.uncertainty or {}).get("total")
            r.set_uncertainty(sig[0] if sig else None, self._sigma_source(sig))
            changed |= old != (r.uncertainty or {}).get("total")
        if changed:
            self._show_result(self.list.currentRow())

    def _set_mass_unit(self, key: str, remember: bool = True):
        self.mass_unit = key if key in MASS_UNITS else "t"
        for k, a in getattr(self, "mass_actions", {}).items():
            a.blockSignals(True)
            a.setChecked(k == self.mass_unit)
            a.blockSignals(False)
        if remember:
            _prefs().setValue("mass_unit", self.mass_unit)
        self._show_result(self.list.currentRow())

    def _fmt_mass(self, tonnes) -> str:
        return f"{mass(tonnes, self.mass_unit):,.1f} {mass_label(self.mass_unit)}"

    def edit_material(self):
        rows = self.selected_rows() or ([self.list.currentRow()] if self.list.currentRow() >= 0 else [])
        if not rows:
            return
        first = self.items[rows[0]].settings
        dlg = MaterialDialog(len(rows), first.material, first.density, self)
        if dlg.exec() != QDialog.Accepted:
            return
        material, density = dlg.values()
        if all(self.items[r].settings.material == material and self.items[r].settings.density == density
               for r in rows):
            return
        self._checkpoint("Set material")
        for r in rows:
            it = self.items[r]
            it.settings = replace(it.settings, material=material, density=density)
            if it.result is not None:  # tonnage needs no recompute
                it.result.set_density(density, material)
        self._set_dirty(True)
        self._refresh_volumes(rows, geometry=False)  # the tonnage changes, not the scene

    def _toggle_checkpoints(self, on):
        self.map.show_checkpoints = bool(on)
        self.map.refresh()
        if self.view3d is not None and self.view3d.ok and self.view3d.chk_cps.isChecked() != bool(on):
            self.view3d.chk_cps.setChecked(bool(on))  # the 3D view follows the layer
        self._refresh_layers_soon()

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
            label = p.name
            if p.role != ROLE_CONTROL and r is not None and r.dz is not None:
                zn = getattr(getattr(self, "units", None), "z_name", "") or ""
                label += (f"  Δz {r.dz * z_to_m * 100:+.1f} cm" if abs(z_to_m - 1.0) < 1e-9
                          else f"  Δz {r.dz:+.3f} {zn}")
            z = p.z if p.z is not None else (r.z_surface if r is not None else None)
            cps.append({"x": p.x, "y": p.y, "z": z, "name": p.name, "label": label, "colour": colour,
                        "control": p.role == ROLE_CONTROL})
        self.map.set_checkpoints(cps)
        self._cp_overlay = cps
        self._refresh_layers_soon()
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_checkpoints(cps)

    def _apply_site_view(self, v: dict):
        if "map_xlim" in v and "map_ylim" in v and self.surface is not None:
            self.map.set_view_range(tuple(v["map_xlim"]), tuple(v["map_ylim"]))
        sel = v.get("selected", -1)
        if isinstance(sel, int) and 0 <= sel < len(self.items):
            self._select_row(sel)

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
                st.model_surfaces, st.change_results, st._top_cache = {}, {}, None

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
                self.statusBar().showMessage("Opened without this site's surface — use Site ▸ Reload the ★ "
                                             "Surface to compute its volumes.", 12000)
                return
            if self._pending is not None:
                self._pending["surface_relocated"] = True
            else:
                self._set_dirty(True)
        self.open_surface(surf_path, kwargs=dict(st.surface_kwargs), target="replace")

    def reload_site_surface(self):
        """Load the active site's ★ surface again from its file (or the project's cache), asking to locate a
        file that has moved: after a cancelled load, a surface that wasn't found, or a file changed on disk."""
        if self._editing_locked() or self._loading:
            return
        if self.surface is not None:
            self._stash()  # the site's record of its loaded surface (path, options)
        st = self.sites[self.active]
        if not st.ref_path:
            QMessageBox.information(self, "Reload the ★ surface", "This site has no surface yet: use Site ▸ Add "
                                                                  "Data… to add one.")
            return
        st.declined = False
        if self.surface is not None:
            st.pending = None
        self._load_site_surface(st)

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
        if self._loading or self._editing_locked():
            if self._loading and not self._locks:
                self.statusBar().showMessage("Wait until the surface has loaded (or cancel it).", 5000)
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
        if self._loading or self._editing_locked():
            if self._loading and not self._locks:
                self.statusBar().showMessage("Wait until the surface has loaded (or cancel it).", 5000)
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
        if self.map.measuring or (self.view3d is not None and self.view3d.ok and self.view3d.drawing
                                  and self.view3d.draw_kind.startswith("measure")):
            self.measure_panel.set_kind("")
        self._start_tool("volume")
        self.statusBar().showMessage("Click to add vertices · double-click / right-click / Enter to finish · "
                                     "Backspace undo · Esc cancel")

    # ------------------------------------------------------------------ surface cleanup
    def define_surface_crs(self):
        """Say which coordinate system the site surface's coordinates are in; the surface is rebuilt with it."""
        from .. import crs as C
        from .crs_dialog import define_crs

        if self.surface is None or not self.surface_path or not os.path.exists(self.surface_path):
            QMessageBox.information(self, "Define Coordinate System", "Open a surface first (its file must be "
                                    "available).")
            return
        try:
            file_crs = C.from_file(self.surface_path)
        except Exception:  # noqa: BLE001
            file_crs = None
        ok, new = define_crs(self, os.path.basename(self.surface_path), self.surface.crs, file_crs,
                             self.surface.bounds, vertical=True, what="the surface")
        if not ok:
            return
        kw = {k: v for k, v in (self.surface_kwargs or {}).items() if k != "crs"}
        if new is None and file_crs is not None:
            kw["crs"] = C.NONE
        elif new is not None and not C.same(new, file_crs):
            kw["crs"] = C.to_text(new)
        if kw == (self.surface_kwargs or {}):
            return
        self.open_surface(self.surface_path, kwargs=kw, target="replace")

    def edit_cleanup(self):
        """Change the active site's surface cleanup: the surface is rebuilt from its file, volumes recomputed."""
        from ..cleanup import CleanupSettings
        from .cleanup_dialog import CleanupDialog

        if self.surface is None or not self.surface_path or not os.path.exists(self.surface_path):
            QMessageBox.information(self, "Surface Cleanup", "Open a surface first (its file must be available).")
            return
        is_pc = os.path.splitext(self.surface_path)[1].lower() in POINT_CLOUD_EXT
        current = CleanupSettings.from_dict((self.surface_kwargs or {}).get("cleanup"))
        z_range = None
        if is_pc:
            try:
                import laspy

                with laspy.open(self.surface_path) as f:
                    z_range = (float(f.header.mins[2]), float(f.header.maxs[2]))
            except Exception:  # noqa: BLE001
                z_range = None
        dlg = CleanupDialog(current, is_pc, z_range, getattr(self.units, "z_name", ""), self)
        if dlg.exec() != QDialog.Accepted:
            return
        kw = {k: v for k, v in (self.surface_kwargs or {}).items() if k != "cleanup"}
        c = dlg.cleanup()
        if c:
            kw["cleanup"] = c
        if kw == (self.surface_kwargs or {}):
            return
        self.open_surface(self.surface_path, kwargs=kw, target="replace")

    # ------------------------------------------------------------------ orthophoto
    def add_ortho(self):
        """Drape an orthophoto (GeoTIFF etc.) over the active site's surface: map, 3D view and report."""
        from ..ortho import ORTHO_EXT

        if self.surface is None:
            QMessageBox.information(self, "Orthophoto", "Open the site's surface first.")
            return
        pat = " ".join(f"*{e}" for e in ORTHO_EXT)
        p, _ = QFileDialog.getOpenFileName(self, "Add orthophoto", self._last_dir(),
                                           f"Orthophotos ({pat});;All files (*)")
        if not p:
            return
        self._set_ortho(os.path.abspath(p))

    def _set_ortho(self, path: str, show: bool = True):
        st = self.sites[self.active]
        st.ortho_path = path
        st.ortho_options = {}
        self._ortho_show = show
        self._read_site_ortho(st, user=True)
        self._set_dirty(True)
        self._refresh_layers_soon()

    def _read_site_ortho(self, st, user: bool = False):
        """Read the site's orthophoto for its loaded surface (in the background)."""
        surf = st.surface if st is not self.sites[self.active] else self.surface
        if surf is None or not st.ortho_path:
            return
        if getattr(surf, "ortho", None) is not None and getattr(surf, "ortho_key", None) == st.ortho_key:
            return
        if not os.path.exists(st.ortho_path):
            if user:
                QMessageBox.warning(self, "Orthophoto", f"File not found:\n{st.ortho_path}")
            else:
                self.statusBar().showMessage(f"Orthophoto not found: {st.ortho_path}", 10000)
            return
        task = OrthoTask(st.ortho_path, surf, dict(st.ortho_options or {}))
        self._ortho_tasks = [t for t in getattr(self, "_ortho_tasks", []) if t is not None] + [task]
        self.statusBar().showMessage(f"Reading orthophoto {os.path.basename(st.ortho_path)}…")
        self._run_job(f"ortho:{st.cache_key}", f"Reading orthophoto {os.path.basename(st.ortho_path)}", task,
                      lambda res, s=st, sf=surf, p=st.ortho_key, u=user: self._ortho_read(s, sf, p, res, u),
                      failed=lambda msg, u=user: (QMessageBox.warning(self, "Orthophoto", msg) if u else
                                                  self.statusBar().showMessage(f"Orthophoto: {msg}", 10000)),
                      cancelled=lambda: self.statusBar().showMessage(
                          "Orthophoto not read (cancelled): Site ▸ Orthophoto Properties… ▸ OK reads it again.", 8000),
                      lock=False, status=False)
        self.jobs.progress(f"ortho:{st.cache_key}", "Reading the image over the surface", None)

    def _ortho_read(self, st, surf, path, res, user):
        from ..exclusions import raw_of
        from ..ortho import attach

        if st.ortho_key != path:  # changed or removed meanwhile (path: the file and options it was read with)
            return
        rgba, tr = res
        cur = st.surface if st is not self.sites[self.active] else self.surface
        if cur is None or raw_of(cur) is not raw_of(surf):  # surface replaced meanwhile: it reads its own
            return
        attach(cur, rgba, tr)
        for s in (cur, raw_of(cur)):
            s.ortho_path, s.ortho_key = st.ortho_path, path
        if st is not self.sites[self.active]:
            return
        self.statusBar().showMessage(f"Orthophoto {os.path.basename(st.ortho_path)}: {rgba.shape[1]:,} × "
                                     f"{rgba.shape[0]:,} pixels of {abs(tr.a):.3g} {self.units.xy_name}.", 8000)
        show = getattr(self, "_ortho_show", True)
        if user and show:
            if self.map.map_style["mode"] != "ortho":
                self._mode_before_ortho = self.map.map_style["mode"]
            self.map.map_style["mode"] = "ortho"
        self.map.set_surface(self.surface, keep_view=True)
        self._set_map_items()
        self._redo_3d()
        self._refresh_layers_soon()

    def _set_3d_layer(self, layer: str):
        """Pick the 3D view's surface layer (also before the 3D view has been opened). The orthophoto drape
        turns the points off: they would hide it."""
        extra = {"points": False} if layer == "ortho" else {}
        if self.view3d is not None and self.view3d.ok:
            st = dict(self.view3d.style(), surface=layer, **extra)
            self.view3d.set_style(st)
            self._style3d_changed(st)
        else:
            st = dict((self._view3d_state or {}).get("style3d") or self._saved_3d_style(), surface=layer, **extra)
            self._view3d_state = dict(self._view3d_state or {}, style3d=st)

    def _redo_3d(self):
        if self._in_3d():
            self._update_3d()
        else:
            self._3d_ready = False

    # ------------------------------------------------------------------ surface models and changes
    def _change_label(self, st, c) -> str:
        star = "★ " + self._star_name(st)
        return f"{c.a or star} − {c.b or star}"

    def _star_name(self, st=None) -> str:
        """The name of the ★ dataset (the one the volumes are measured on)."""
        from ..project import dataset_name

        st = st or self.sites[self.active]
        return st.surface_name or dataset_name(st.surface_path or st.unresolved)

    def _rematch_models(self, st, surface):
        """The site's other datasets, matched to its (new) ★ surface: reused when already loaded."""
        from ..models import match_surface

        target = raw_of(surface)
        names = {m.name for m in st.surface_models}
        out = {}
        for n, sf in (st.model_surfaces or {}).items():
            if n in names:
                try:
                    out[n] = match_surface(sf, target)
                except Exception:  # noqa: BLE001
                    pass  # loaded again from its file
        st.model_surfaces = out
        st._top_cache = None

    DATA_FILTERS = {"pointcloud": "Point clouds (*.las *.laz)", "dem": "DEMs / DSMs (*.tif *.tiff *.img *.vrt *.asc)",
                    "": "Point clouds and DEMs (*.las *.laz *.tif *.tiff *.img *.vrt *.asc)"}

    def add_data(self, path: Optional[str] = None, kwargs: Optional[dict] = None, kind: str = ""):
        """Add a point cloud or a DEM / DSM to the active site (the first one becomes ★: what volumes are measured
        on). Point clouds take the usual import options and get a surface of their own."""
        from ..models import SurfaceModel, guess_kind, is_point_cloud, unique_name
        from ..project import dataset_name

        if not path:
            title = {"pointcloud": "Add a point cloud", "dem": "Add a DEM or DSM"}.get(kind, "Add data to the site")
            path, _ = QFileDialog.getOpenFileName(self, title, self._last_dir(),
                                                  self.DATA_FILTERS.get(kind, self.DATA_FILTERS[""])
                                                  + ";;All files (*)")
            if not path:
                return
        if self.surface is None:  # the site's first dataset: the ★ one
            self.open_surface(path, kwargs=kwargs, target="replace")
            return
        if kwargs is None:
            kwargs = {}
            if is_point_cloud(path):
                dlg = PointCloudDialog(path, self)
                if dlg.exec() != PointCloudDialog.Accepted:
                    return
                kwargs = dlg.kwargs()
        if not is_point_cloud(path):
            kwargs = {k: v for k, v in kwargs.items() if k in ("cleanup", "crs")}
        st = self.sites[self.active]
        taken = [m.name for m in st.surface_models] + [self._star_name(st)]
        name = unique_name(dataset_name(path), taken)
        st.surface_models.append(SurfaceModel(name, os.path.abspath(path), guess_kind(path), kwargs=dict(kwargs)))
        self._load_models(st, user=True)
        self._set_dirty(True)
        self._refresh_layers_soon()

    def add_surface_model(self, path: Optional[str] = None):
        """Kept for older callers: Add Data."""
        self.add_data(path)

    def use_for_volumes(self, k: int):
        """Make dataset k the ★ one: the site's volumes, contours, profiles and measurements use it. The current ★
        dataset becomes one of the others (nothing is reloaded)."""
        from ..models import SurfaceModel, guess_kind, unique_name

        st = self.sites[self.active]
        if not 0 <= k < len(st.surface_models) or self.surface is None:
            return
        m = st.surface_models[k]
        surf = st.model_surfaces.get(m.name)
        if surf is None:
            QMessageBox.information(self, "Use for volumes", f"{m.name} isn't loaded yet"
                                    + ("." if m.path and os.path.exists(m.path) else ": its file wasn't found."))
            return
        old_name = unique_name(self._star_name(st), [x.name for x in st.surface_models if x is not m])
        old = SurfaceModel(old_name, self.surface_path or "", guess_kind(self.surface_path or ""),
                           kwargs=dict(self.surface_kwargs or {}))
        old_raw = raw_of(self.surface)

        def swap(n):
            return old_name if n == "" else ("" if n == m.name else n)

        for c in st.changes:
            c.a, c.b = swap(c.a), swap(c.b)
        for it in self.items:
            if it.settings.base_surface:
                it.settings.base_surface = swap(it.settings.base_surface)
        st.surface_models[k] = old
        st.model_surfaces.pop(m.name, None)
        st.model_surfaces[old_name] = old_raw
        st.surface_name = m.name
        st.volume_surface = ""
        self._load_mode = "user"
        self._surface_loaded(raw_of(surf), m.path, dict(m.kwargs or {}))
        self.statusBar().showMessage(f"★ {m.name}: the volumes are measured on it now ({old_name} stays in the "
                                     "site).", 8000)
        self._set_dirty(True)
        self._refresh_layers_soon()

    def _model_by_name(self, st, name):
        return next((m for m in st.surface_models if m.name == name), None)

    def _load_models(self, st, user: bool = False):
        """Load (in the background) the site's surface models that aren't loaded yet."""
        target = raw_of(st.surface if st is not self.sites[self.active] else self.surface) \
            if (st.surface if st is not self.sites[self.active] else self.surface) is not None else None
        if target is None:
            return
        for m in st.surface_models:
            if m.name in st.model_surfaces or not m.path or not os.path.exists(m.path):
                continue
            key = f"model:{st.cache_key}:{m.name}"
            if key in self._job_tasks:
                continue  # already loading
            m.kwargs, task_kw = self._load_kwargs(st, m.path, m.kwargs)
            task = ModelTask(m.path, task_kw, target)
            self._model_tasks = [t for t in getattr(self, "_model_tasks", [])] + [task]
            self.statusBar().showMessage(f"Loading surface model {m.name}…")
            self._run_job(key, f"Loading {m.name}", task,
                          lambda surf, s=st, n=m.name, t=target, u=user: (
                              self._model_loaded(s, n, surf, t), u and self._reprojected_notice(surf, n)),
                          failed=lambda msg, n=m.name, u=user: (
                              QMessageBox.warning(self, "Surface model", f"{n}: {msg}") if u else
                              self.statusBar().showMessage(f"Surface model {n}: {msg}", 10000)),
                          cancelled=lambda n=m.name: self.statusBar().showMessage(
                              f"Loading {n} cancelled: Layers ▸ right-click it ▸ Regenerate to load it again.",
                              8000),
                          lock=False, status=False)

    def _load_models_sync(self, st):
        """Load the models a site's volumes need, now (report of another site, which isn't on screen)."""
        from ..models import match_surface

        target = raw_of(st.surface) if st.surface is not None else None
        if target is None:
            return
        for m in st.surface_models:
            if m.name not in st.model_surfaces and m.path and os.path.exists(m.path):
                try:
                    m.kwargs, task_kw = self._load_kwargs(st, m.path, m.kwargs)
                    st.model_surfaces[m.name] = match_surface(load_surface(m.path, **task_kw), target)
                except Exception as e:  # noqa: BLE001
                    self.statusBar().showMessage(f"Surface model {m.name}: {e}", 8000)

    def _model_loaded(self, st, name, surf, target):
        cur = st.surface if st is not self.sites[self.active] else self.surface
        if cur is None or raw_of(cur) is not target or self._model_by_name(st, name) is None:
            return  # surface replaced or model removed meanwhile
        st.model_surfaces[name] = surf
        st._top_cache = None
        pe = st.point_edits.get(os.path.abspath(surf.source or "")) if surf.source else None
        if pe is not None:
            from ..pcedit import apply_display

            apply_display(surf, pe)
        notes = surf.info.get("matched")
        self.statusBar().showMessage(f"Surface model {name} loaded" + (f" ({'; '.join(notes)})" if notes else "")
                                     + ".", 8000)
        self._update_changes(st, name)
        self._recompute_model_users(st, name)
        if st is self.sites[self.active]:
            self._update_model_images()
            self._refresh_layers_soon()

    def _volume_top(self, st):
        """The surface volumes are computed from: a surface model (with the site's exclusion areas) or the site
        surface. A model that hasn't loaded yet raises, so the volume shows as not computed."""
        surf = self.surface if st is self.sites[self.active] else st.surface
        name = st.volume_surface
        if not name:
            return surf
        m = st.model_surfaces.get(name)
        if m is None:
            raise ValueError(f"The surface model “{name}” (used for volumes) isn't loaded"
                             + (": file not found." if not getattr(self._model_by_name(st, name), "path", "") else
                                " yet."))
        ex = [a for a in st.exclusions if a.enabled]
        key = (id(m), tuple((a.name, a.polygon.wkb) for a in ex))
        cache = getattr(st, "_top_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        out = apply_exclusions(m, ex) if ex else m
        st._top_cache = (key, out)
        return out

    def _base_model(self, st, settings):
        if settings.base != BaseMethod.SURFACE:
            return None
        m = st.model_surfaces.get(settings.base_surface or "")
        if m is None:
            raise ValueError(f"The base surface model “{settings.base_surface or '(none)'}” isn't loaded"
                             + (" (file not found)." if not getattr(self._model_by_name(st, settings.base_surface or ""),
                                                                  "path", "") else " yet."))
        return m

    def _recompute_model_users(self, st, name):
        """Recompute the volumes that use a model (as their top surface or base) once it is available."""
        if st is not self.sites[self.active]:
            for it in st.items:
                if st.volume_surface == name or it.settings.base_surface == name:
                    it.result = None
            return
        errs = []
        for i, it in enumerate(self.items):
            if st.volume_surface == name or (it.settings.base == BaseMethod.SURFACE and
                                             it.settings.base_surface == name):
                self.compute(i, refresh=False, errors=errs)
        self._refresh_all()

    def _change_surfaces(self, st, c):
        def get(n):
            if n == "":
                return raw_of(self.surface if st is self.sites[self.active] else st.surface)
            return st.model_surfaces.get(n)
        return get(c.a), get(c.b)

    def _update_changes(self, st, name=None):
        """Compute the change layers (all, or those involving one model) whose surfaces are available."""
        from ..models import compute_change

        for c in st.changes:
            if name is not None and name not in (c.a, c.b):
                continue
            a, b = self._change_surfaces(st, c)
            if a is None or b is None:
                continue
            try:
                st.change_results[c.label] = compute_change(a, b, label=c.label)
            except ValueError as e:
                st.change_results.pop(c.label, None)
                self.statusBar().showMessage(f"{c.label}: {e}", 8000)

    def _update_model_images(self):
        """The map's images for the visible surface models (hillshade) and change layers."""
        from ..models import change_rgba
        from ..symbology import map_rgb

        st = self.sites[self.active]
        cache = getattr(self, "_model_img_cache", {})
        imgs, keep = [], {}
        for m in st.surface_models:
            surf = st.model_surfaces.get(m.name)
            if surf is None or not m.visible or not self.show_models:
                continue
            key = ("model", id(surf))
            if key not in cache:
                rgb, valid, tr, _legend = map_rgb(surf, {"mode": "hillshade"}, 2_000_000)
                rgba = np.empty(rgb.shape[:2] + (4,), np.uint8)
                rgba[..., :3] = (np.clip(rgb, 0, 1) * 255).astype(np.uint8)
                rgba[..., 3] = np.where(valid, 235, 0)
                cache[key] = (rgba, tr)
            keep[key] = cache[key]
            imgs.append((f"model:{m.name}", *cache[key], 1.5))
        for c in st.changes:
            r = st.change_results.get(c.label)
            if r is None or not c.visible or not self.show_changes:
                continue
            key = ("change", id(r))
            if key not in cache:
                rgba, _lim = change_rgba(r.dz, threshold=r.threshold)
                cache[key] = (rgba, r.transform)
            keep[key] = cache[key]
            imgs.append((f"change:{c.label}", *cache[key], 2.5))
        self._model_img_cache = keep
        self.map.set_extra_images(imgs)

    def set_volume_surface(self, name: str):
        """Compute the site's volumes from this surface model ("" = the site surface)."""
        st = self.sites[self.active]
        if st.volume_surface == name:
            return
        self._checkpoint("Change the volume surface")
        st.volume_surface = name
        st._top_cache = None
        self._set_dirty(True)
        self.compute_all(quiet=True)
        self._refresh_layers_soon()
        self.statusBar().showMessage(f"Volumes are computed from {name or 'the site surface'}.", 6000)

    def add_change(self, a: str, b: str):
        from ..models import Change

        st = self.sites[self.active]
        if a == b or any(c.a == a and c.b == b for c in st.changes):
            return
        c = Change(a, b)
        st.changes.append(c)
        self._update_changes(st)
        self._update_model_images()
        self._set_dirty(True)
        self._refresh_layers_soon()
        if c.label in st.change_results:
            self.change_details(len(st.changes) - 1)

    def change_details(self, k: int):
        """A change layer's totals, threshold and export."""
        st = self.sites[self.active]
        if not 0 <= k < len(st.changes):
            return
        c = st.changes[k]
        r = st.change_results.get(c.label)
        if r is None:
            QMessageBox.information(self, "Change", f"{self._change_label(st, c)}: its surfaces aren't loaded yet.")
            return
        u = r.units
        units = self.volume_units or []
        rows = []
        for label, v, cv in (("Gain (A above B)", r.gain, r.gain_conv), ("Loss (A below B)", r.loss, r.loss_conv),
                             ("Net change", r.net, r.net_conv)):
            extra = "".join(f"<td align=right>{cv[k_]:,.1f} {VOLUME_UNITS[k_][0]}</td>" for k_ in units)
            rows.append(f"<tr><td>{label}</td><td align=right>{v:,.2f} {u['volume_label']}</td>{extra}</tr>")
        html = (f"<b>{self._change_label(st, c)}</b><br><table cellspacing=6>" + "".join(rows) + "</table>"
                f"Area compared: {r.area:,.1f} {u['area_label']} (changed: {r.changed_area:,.1f})<br>"
                f"Change: {r.dz_min:+.3f} to {r.dz_max:+.3f} {u['z']} (mean {r.dz_mean:+.3f})<br>"
                f"<span style='color:#666'>Blue: A higher than B (material added); red: A lower (removed). "
                f"Differences under {r.threshold:g} {u['z']} count as no change.</span>")
        box = QMessageBox(self)
        box.setWindowTitle("Change between surfaces")
        box.setTextFormat(Qt.RichText)
        box.setText(html)
        b_thr = box.addButton("Threshold…", QMessageBox.ActionRole)
        b_tif = box.addButton("Export GeoTIFF…", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is b_thr:
            from PySide6.QtWidgets import QInputDialog

            v, ok = QInputDialog.getDouble(self, "Change threshold", f"Ignore differences smaller than ({u['z']}):",
                                           r.threshold, 0.0, 1000.0, 3)
            if ok:
                from ..models import compute_change

                a, b = self._change_surfaces(st, c)
                st.change_results[c.label] = compute_change(a, b, threshold=v, label=c.label)
                self._update_model_images()
                self.change_details(k)
        elif box.clickedButton() is b_tif:
            out, _ = QFileDialog.getSaveFileName(self, "Export the change raster", self._last_dir(),
                                                 "GeoTIFF (*.tif)")
            if out:
                import rasterio

                with rasterio.open(out, "w", driver="GTiff", width=r.dz.shape[1], height=r.dz.shape[0], count=1,
                                   dtype="float32", crs=self.surface.crs.to_wkt() if self.surface.crs else None,
                                   transform=r.transform, nodata=-9999, compress="deflate") as ds:
                    ds.write(np.where(np.isfinite(r.dz), r.dz, -9999).astype("float32"), 1)
                self.statusBar().showMessage(f"Saved {out}", 6000)

    def model_properties(self, k: int):
        """Rename a surface model, set its kind, and how it is used."""
        from PySide6.QtWidgets import QDialog as _D, QDialogButtonBox as _BB, QFormLayout as _F

        from ..models import KINDS, unique_name

        st = self.sites[self.active]
        if not 0 <= k < len(st.surface_models):
            return
        m = st.surface_models[k]
        d = _D(self)
        d.setWindowTitle(f"{m.name} — Properties")
        f = _F(d)
        ed = QLineEdit(m.name)
        kind = QComboBox()
        kind.addItems(KINDS)
        kind.setCurrentText(m.kind)
        top = QCheckBox("★ Use for volumes (the volumes, contours and profiles use this surface)")
        top.setChecked(False)
        top.setEnabled(m.name in st.model_surfaces)
        surf = st.model_surfaces.get(m.name)
        info = QLabel(os.path.basename(m.path or m.stored_path or "") + (
            f" — {surf.z.shape[1]}×{surf.z.shape[0]} cells of {surf.dx:g}" if surf is not None else
            (" — loading…" if m.path else " — file not found")))
        info.setStyleSheet("color:#666")
        notes = (surf.info.get("matched") or []) if surf is not None else []
        f.addRow("File", info)
        if notes:
            f.addRow("", QLabel("<i>" + "; ".join(notes) + "</i>"))
        f.addRow("Name", ed)
        f.addRow(info_label("Kind", "A label: Point cloud, DEM (bare ground), DSM (top of everything: piles, "
                            "machines, vegetation), Design (planned grades), Other."), kind)
        f.addRow(with_info(top, f"Make it the ★ dataset instead of {self._star_name(st)} (which stays in the site). "
                           "Exclusion areas apply to the ★ surface. To measure volumes DOWN to this surface instead, "
                           "pick it as the base in Volume Settings ▸ Base Surface ▸ Surface Model."))
        bb = _BB(_BB.Ok | _BB.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        f.addRow(bb)
        if d.exec() != _D.Accepted:
            return
        new = ed.text().strip() or m.name
        if new != m.name:
            new = unique_name(new, [x.name for x in st.surface_models if x is not m] + [self._star_name(st)])
            old = m.name
            m.name = new
            if old in st.model_surfaces:
                st.model_surfaces[new] = st.model_surfaces.pop(old)
            if st.volume_surface == old:
                st.volume_surface = new
            for c in st.changes:
                c.a, c.b = (new if c.a == old else c.a), (new if c.b == old else c.b)
            st.change_results = {}
            self._update_changes(st)
            for it in self.items:
                if it.settings.base_surface == old:
                    it.settings.base_surface = new
        m.kind = kind.currentText()
        self._set_dirty(True)
        if top.isChecked():
            self.use_for_volumes(k)
            return
        self._update_model_images()
        self._refresh_layers_soon()

    def remove_model(self, k: int):
        st = self.sites[self.active]
        if not 0 <= k < len(st.surface_models):
            return
        m = st.surface_models[k]
        users = [it.name for it in self.items if it.settings.base == BaseMethod.SURFACE and
                 it.settings.base_surface == m.name]
        msg = f"Remove “{m.name}” from the site? (Its file is not deleted.)"
        if st.volume_surface == m.name:
            msg += "\n\nThe site's volumes are computed from it: they go back to the site surface."
        if users:
            msg += f"\n\n{len(users)} volume(s) measure down to it ({', '.join(users[:4])}): they lose their base."
        if QMessageBox.question(self, "Remove from the site", msg) != QMessageBox.Yes:
            return
        st.surface_models.pop(k)
        st.model_surfaces.pop(m.name, None)
        st.changes = [c for c in st.changes if m.name not in (c.a, c.b)]
        st.change_results = {c.label: r for c, r in ((c, st.change_results.get(c.label)) for c in st.changes) if r}
        if st.volume_surface == m.name:
            st.volume_surface = ""
            st._top_cache = None
            self.compute_all(quiet=True)
        for i, it in enumerate(self.items):
            if it.settings.base_surface == m.name and it.settings.base == BaseMethod.SURFACE:
                it.result = None
        self._update_model_images()
        self._set_dirty(True)
        self._refresh_all()

    def remove_change(self, k: int):
        st = self.sites[self.active]
        if 0 <= k < len(st.changes):
            c = st.changes.pop(k)
            st.change_results.pop(c.label, None)
            self._update_model_images()
            self._set_dirty(True)
            self._refresh_layers_soon()

    def ortho_properties(self):
        """Orthophoto Properties: its coordinate system, a registration shift, black edges and contrast."""
        from ..ortho import OrthoOptions
        from .ortho_dialog import OrthoDialog

        st = self.sites[self.active]
        if not st.ortho_path:
            if QMessageBox.question(self, "Orthophoto Properties", "This site has no orthophoto. Add one?") == \
                    QMessageBox.Yes:
                self.add_ortho()
            return
        if not os.path.exists(st.ortho_path):
            QMessageBox.warning(self, "Orthophoto Properties", f"File not found:\n{st.ortho_path}")
            return
        d = OrthoDialog(st.ortho_path, OrthoOptions.from_dict(st.ortho_options), self.surface, self.units,
                        apply_cb=self._apply_ortho, export_cb=self._export_ortho, parent=self)
        d.exec()

    def _apply_ortho(self, path: str, options):
        st = self.sites[self.active]
        new = options.to_dict()
        if path == st.ortho_path and new == (st.ortho_options or {}):
            return
        st.ortho_path, st.ortho_options = os.path.abspath(path), new
        self._ortho_show = "map"
        self._read_site_ortho(st, user=True)
        self._set_dirty(True)
        self._refresh_layers_soon()

    def _export_ortho(self, path: str, options):
        """The orthophoto as VolCalc shows it, as a GeoTIFF (read again with the dialog's settings)."""
        from ..ortho import read_ortho, write_geotiff

        if self.surface is None:
            return
        ok, rp = self._ask_export_crs("the orthophoto", raster=True)
        if not ok:
            return
        out, _ = QFileDialog.getSaveFileName(self, "Export orthophoto as GeoTIFF",
                                             os.path.splitext(path)[0] + "_volcalc.tif", "GeoTIFF (*.tif)")
        if not out:
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            rgba, tr = read_ortho(path, self.surface, options=options)
            crs = self.surface.crs
            if rp is not None:
                from ..reproject import reproject_rgba

                from ..vdatum import horizontal_part

                (rgba, tr), crs = reproject_rgba(rgba, tr, rp), horizontal_part(rp.dst)
            write_geotiff(out, rgba, tr, crs)
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Export orthophoto", str(e))
            return
        QApplication.restoreOverrideCursor()
        self.statusBar().showMessage(f"Saved {out}", 8000)

    def _ortho_shown(self) -> bool:
        return self.surface is not None and getattr(self.surface, "ortho", None) is not None and \
            self.map.effective_mode() == "ortho"

    def _sync_ortho_points(self):
        """While the Orthophoto layer is ticked, every point cloud is coloured from it (on screen only: the points'
        own colours are kept; Colorize Point Cloud writes them into a copy)."""
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_ortho_points(self._ortho_shown())

    def _show_ortho(self, on: bool):
        if on and getattr(self.surface, "ortho", None) is not None:
            if self.map.map_style["mode"] != "ortho":
                self._mode_before_ortho = self.map.map_style["mode"]
            self.map.map_style["mode"] = "ortho"
        elif not on and self.map.map_style["mode"] == "ortho":
            self.map.map_style["mode"] = getattr(self, "_mode_before_ortho", "hillshade")
        else:
            return
        self.map.set_surface(self.surface, keep_view=True)
        self._set_map_items()
        self._refresh_layers_soon()

    def remove_ortho(self):
        from ..ortho import attach

        st = self.sites[self.active]
        if not st.ortho_path:
            return
        st.ortho_path = None
        st.ortho_options = {}
        if self.surface is not None:
            attach(self.surface, None, None)
            if self.map.map_style["mode"] == "ortho":
                self.map.map_style["mode"] = getattr(self, "_mode_before_ortho", "hillshade")
            self.map.set_surface(self.surface, keep_view=True)
            self._set_map_items()
            st3 = (self.view3d.style() if self.view3d is not None and self.view3d.ok else
                   (self._view3d_state or {}).get("style3d") or {})
            if st3.get("surface") == "ortho":
                self._set_3d_layer("auto")
            self._redo_3d()
        self._set_dirty(True)
        self._refresh_layers_soon()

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

    @_unless_busy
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
        self._select_row(len(self.items) - 1)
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
        with self._quiet_list():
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
        else:
            self._refresh_all()

    def delete_volume(self):
        """Delete every selected volume (one undo step); while points are selected, delete those."""
        if getattr(self, "_psel", None) is not None:
            self.point_action("cut")
            return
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
            self._select_row(min(rows[0], len(self.items) - 1))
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

    def _quiet_list(self):
        """While many volumes are added at once: the selection handlers wait (each added volume is selected in
        turn, which redrew the map and the results every time); one refresh follows."""
        from contextlib import contextmanager

        @contextmanager
        def quiet():
            self._quiet_sel = getattr(self, "_quiet_sel", 0) + 1
            try:
                yield
            finally:
                self._quiet_sel -= 1
                if not self._quiet_sel:
                    self._update_buttons()
                    self._sync_layer_selection()
        return quiet()

    def _sel_key(self):
        cur = self.list.currentRow()
        res = self.items[cur].result if 0 <= cur < len(self.items) else None
        return (cur, tuple(self.selected_rows()), len(self.items), id(res))

    def _multi_selection_changed(self):
        if getattr(self, "_quiet_sel", 0):
            return
        key = self._sel_key()
        if key != getattr(self, "_shown_sel", None):  # one click fires both selection signals: draw once
            self._shown_sel = key
            self._set_map_items()
            self._show_result(self.list.currentRow())
        self._update_buttons()
        self._sync_layer_selection()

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
        self._refresh_volumes(rows)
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
        i = self.list.currentRow()
        if i < 0:
            return
        if self.layers_dock.isVisible():  # in place in the Layers panel
            self._refresh_layers()
            self.layers.edit("volumes", i)
        else:
            self.list.setFocus()
            self.list.editItem(self.list.currentItem())

    def _unique_name(self, name: str, skip: int = -1) -> str:
        name = " ".join(str(name).split()) or self._next_name()
        taken = {it.name.lower() for j, it in enumerate(self.items) if j != skip}
        if name.lower() not in taken:
            return name
        n = 2
        while f"{name} ({n})".lower() in taken:
            n += 1
        return f"{name} ({n})"

    def _apply_rename(self, i: int, new: str, refresh: bool = True) -> str:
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
        if refresh:
            self._refresh_volume(i)
        return new

    @_unless_busy
    def _list_menu(self, pos):
        li = self.list.itemAt(pos)
        if li is None:
            return
        if not li.isSelected():  # right-click outside the selection selects just that volume
            self.list.setCurrentItem(li)
        else:  # keep the selection; make the clicked volume the current one
            self.list.setCurrentItem(li, QItemSelectionModel.NoUpdate)
        self._volume_menu(self.list.viewport().mapToGlobal(pos))

    def _volume_menu(self, global_pos):
        """The selected volumes' menu (from the Layers panel or the list)."""
        n = len(self.selected_rows())
        menu = QMenu(self)
        if n == 1:
            menu.addAction("Rename\tF2", self.rename_volume)
            menu.addAction("Settings…\tCtrl+E", self.edit_settings)
            menu.addAction("Compute\tF5", self.compute_selected)
            menu.addAction("Zoom to\tZ", self._zoom_selected)
            menu.addAction("Duplicate\tCtrl+D", self.duplicate_volume)
            if self._edit_targets(every=True):
                menu.addAction("Select the Points Inside", self.edit_points_in_volume)
        else:
            menu.addAction(f"Compute {n} volumes\tF5", self.compute_selected)
            menu.addAction(f"Zoom to {n} volumes\tZ", self._zoom_selected)
        menu.addAction("Material && Density…\tCtrl+M", self.edit_material)
        exp = menu.addMenu("Export selected" if n > 1 else "Export this volume")
        self._add_selected_export_menu(exp)
        menu.addSeparator()
        menu.addAction("Select all\tCtrl+A", self.select_all_volumes)
        menu.addAction(f"Delete {n} volumes\tDel" if n > 1 else "Delete\tDel", self.delete_volume)
        menu.exec(global_pos)

    def _selection_changed(self, row):
        if getattr(self, "_quiet_sel", 0):
            return
        key = self._sel_key()
        if key != getattr(self, "_shown_sel", None):
            self._shown_sel = key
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
            self._refresh_volume(i)

    def _vertex_moved(self, idx):
        self._set_dirty(True)
        self.compute(idx, refresh=False)
        self._refresh_volume(idx)

    def _refresh_volume(self, i: int):
        """After one volume changed (an outline edited): the panels, and in the viewer that volume alone (the
        terrain, points and images stay as they are)."""
        self._refresh_volumes([i])

    def _can_update_volumes(self) -> bool:
        """The viewer's scene is current and holds the same volumes: one can be redrawn without a rebuild."""
        v = self.view3d
        return (self._in_3d() and v is not None and v.ok and getattr(self, "_3d_ready", False)
                and self.map.show_volumes and v.surface is self.surface and v.origin is not None
                and getattr(self, "_scene_ids", None) == [id(it) for it in self.items])

    def _refresh_volumes(self, rows, geometry: bool = True):
        """After some volumes changed (outline, settings, display, name, visibility): the panels, and in the viewer
        those volumes alone. geometry=False: nothing drawn in the scene changed (e.g. the material), only the
        labels and panels. Falls back to the full refresh when the scene must be rebuilt."""
        rows = sorted({r for r in rows if 0 <= r < len(self.items)})
        if not self._can_update_volumes():
            self._refresh_all()
            return
        self._refresh_layers_soon()
        self._set_map_items()
        self._show_result(self.list.currentRow())
        if self.section_dock.isVisible():
            self.section_panel.refresh()
        if geometry:
            for r in rows:
                if not self.view3d.update_volume(self.items, r):
                    self._update_3d()  # the scene changed under us: rebuild it
                    return
        # labels and overlays now, so their render and the volumes' are the same one
        self._overlay_timer.stop()
        self._push_overlays()

    def _set_dark_plots(self, dark: bool):
        _prefs().setValue("dark_plots", bool(dark))
        self.map.set_dark(dark)
        self.section_panel.set_dark(dark)

    def _build_toolbar(self):
        """The main tools, above the map and panels (View ▸ Toolbar hides it)."""
        tb = QToolBar("Toolbar", self)
        tb.setObjectName("toolbar")
        tb.setMovable(False)
        tb.setIconSize(QSize(22, 22))
        tb.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        labels = {self.act_open_project: "Open", self.act_save: "Save", self.act_new_volume: "New Volume",
                  self.act_new_exclusion: "Exclusion", self.act_measure: "Measure",
                  self.act_draw_section: "Cross-Section", self.act_edit_points: "Edit Points",
                  self.act_compute: "Compute",
                  self.act_compute_all: "Compute All", self.act_accuracy: "Accuracy", self.act_report: "Report"}
        groups = [(self.act_open_project, self.act_save),
                  (self.act_new_volume, self.act_new_exclusion, self.act_measure, self.act_draw_section,
                   self.act_edit_points),
                  (self.act_compute, self.act_compute_all),
                  (self.act_accuracy, self.act_report)]
        for g, acts in enumerate(groups):
            if g:
                tb.addSeparator()
            for a in acts:
                plain = a.text().replace("&&", "\0").replace("&", "").replace("\0", "&").rstrip("…")
                tip = a.toolTip() if a.toolTip() and a.toolTip() != a.text().replace("&", "") else plain
                keys = a.shortcut().toString(QKeySequence.NativeText)
                a.setIconText(labels[a])  # the toolbar's short label; menus keep the full name
                a.setToolTip(f"{tip} ({keys})" if keys else tip)
                tb.addAction(a)
                if a is self.act_edit_points:  # the arrow beside it offers the box and the volume outline
                    btn = tb.widgetForAction(a)
                    btn.setMenu(self._edit_points_menu)
                    btn.setPopupMode(QToolButton.MenuButtonPopup)
        self.addToolBar(Qt.TopToolBarArea, tb)
        self.toolbar = tb
        act = tb.toggleViewAction()
        act.setText("&Toolbar")
        self._view_menu.insertAction(self._view_menu.actions()[1], act)
        self.act_layers_panel = QAction("&Layers Panel", self, checkable=True, checked=True,
                                        shortcut=QKeySequence("Ctrl+L"), triggered=self._show_layers_panel)
        self._view_menu.insertAction(self._view_menu.actions()[2], self.act_layers_panel)
        self.layers_dock.visibilityChanged.connect(self._layers_visibility)
        self._update_tool_actions()

    def _update_tool_actions(self):
        """Tools that work on the surface are greyed out until there is one; Compute needs a selection."""
        has = self.surface is not None
        for a in (self.act_new_volume, self.act_new_exclusion, self.act_measure, self.act_draw_section,
                  self.act_compute_all, self.act_accuracy):
            a.setEnabled(has)
        self.act_compute.setEnabled(has and len(self.selected_rows()) > 0)
        pc = has and bool(self._edit_targets(every=True))
        self.act_edit_points.setEnabled(pc)
        self.act_export_points.setEnabled(pc)
        self.act_edit_points_vol.setEnabled(pc and self.list.currentRow() >= 0)

    def _update_buttons(self):
        if "toolbar" in self.__dict__:
            self._update_tool_actions()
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
                                   self.surface.dx if self.surface else 1.0, self,
                                   models=[m.name for m in self.sites[self.active].surface_models],
                                   tin_ok=self._site_is_point_cloud())
        if dlg.exec() == VolumeSettingsDialog.Accepted:
            new_s, new_d = dlg.values()
            changed = new_s != it.settings
            if changed or new_d != it.display:
                self._checkpoint("Change volume settings")
                self._set_dirty(True)
            it.settings, it.display = new_s, new_d
            if dlg.name() and dlg.name() != it.name:
                self._apply_rename(i, dlg.name(), refresh=False)
            if changed:
                self.compute(i, refresh=False)
            self._refresh_volume(i)

    def compute(self, i, refresh=True, errors=None, sigma=None):
        if self.surface is None or i is None or i < 0 or i >= len(self.items):
            return
        it = self.items[i]
        if it.settings.method == "tin" and "compute" not in self._locks:  # reads the points: progress + Cancel
            if self._editing_locked():
                return
            prog = self._sync_job("compute", f"Computing {it.name} (TIN)")
            self._compute_prog = prog
            try:
                self._compute_one(it, errors, sigma)
            except Cancelled:
                it.result = None
                self.statusBar().showMessage(f"{it.name}: compute cancelled.", 6000)
            finally:
                self._compute_prog = None
                self._end_sync_job("compute")
            if refresh:
                self._refresh_volume(i)
            return
        self._compute_one(it, errors, sigma)
        if refresh:
            self._refresh_volume(i)

    def _compute_one(self, it, errors=None, sigma=None):
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            sig = self._site_sigma() if sigma is None else sigma
            st = self.sites[self.active]
            it.result = compute_volume(self._volume_top(st), it.polygon, it.settings, name=it.name,
                                       site_sigma_z=sig[0] if sig else None, sigma_source=self._sigma_source(sig),
                                       base_model=self._base_model(st, it.settings))
            self._apply_tin(st, it)
        except Cancelled:
            it.result = None
            raise
        except Exception as e:  # noqa: BLE001
            it.result = None
            if errors is None:
                QMessageBox.warning(self, "Compute failed", f"{it.name}: {e}")
            else:
                errors.append(f"{it.name}: {e}")
        finally:
            QApplication.restoreOverrideCursor()

    def _apply_tin(self, st, it):
        """Method TIN: measure the volume on a TIN of the ★ point cloud's points (the grid's figures are kept as a
        cross-check). Without a point cloud the grid is used, with a warning."""
        r = it.result
        if r is None or it.settings.method != "tin":
            return
        from ..tin import tin_for_volume
        from ..volume import apply_tin

        active = st is self.sites[self.active]
        path = self.surface_path if active else st.surface_path
        kw = self.surface_kwargs if active else st.surface_kwargs
        top = self._volume_top(st)
        if not path or not is_point_cloud(path) or not os.path.exists(path):
            r.warnings.append("Method TIN needs the ★ surface to be a point cloud (LAS / LAZ) that can be found; "
                              "the grid was used.")
            return
        self.statusBar().showMessage(f"{it.name}: measuring on a TIN of the points…")
        QApplication.processEvents()
        raw = raw_of(top)
        pe = st.point_edits.get(os.path.abspath(path))
        exg = getattr(top, "exclusion_geom", None)
        pts = self._tin_points(st, path, kw, raw, pe, exg, it.polygon)
        t = tin_for_volume(r, path, it.polygon, kw, surface=raw, edits=pe, exclusion_geom=exg,
                           max_points=it.settings.tin_max_points, points=pts)
        apply_tin(r, t)
        self.statusBar().clearMessage()

    def _tin_points(self, st, path, kw, raw, pe, exg, polygon):
        """The point cloud's points around every TIN volume of the site, read once and kept while nothing they
        depend on changes (the file, its options, edits, cleanup, exclusion areas), so Compute All reads the
        file once instead of once per volume."""
        from shapely.geometry import box as _box

        from ..tin import read_for, tin_pad

        key = (os.path.abspath(path), os.path.getmtime(path), json.dumps(kw or {}, sort_keys=True, default=str),
               id(raw), getattr(pe, "version", -1), id(pe), exg.wkb if exg is not None else None)
        pad = tin_pad(polygon, raw)
        need = polygon.buffer(pad, join_style=2).bounds
        cache = getattr(self, "_tin_cache", None)
        if cache is not None and cache[0] == key:
            b = cache[1]
            if b[0] <= need[0] and b[1] <= need[1] and b[2] >= need[2] and b[3] >= need[3]:
                return cache[2]
        items = st.items if st is not self.sites[self.active] else self.items
        bounds = [x.polygon.buffer(tin_pad(x.polygon, raw), join_style=2).bounds for x in items
                  if x.settings.method == "tin"] + [need]
        area = (min(b[0] for b in bounds), min(b[1] for b in bounds), max(b[2] for b in bounds),
                max(b[3] for b in bounds))
        # a margin round it, so moving a vertex outwards uses the points already read (reading is the slow part)
        m = max(0.2 * max(area[2] - area[0], area[3] - area[1]), 20 * abs(raw.transform.a))
        area = (area[0] - m, area[1] - m, area[2] + m, area[3] + m)
        pts = read_for(path, _box(*area), kw, raw, pe, exg, 0.0, progress=getattr(self, "_compute_prog", None))
        self._tin_cache = (key, area, pts)
        return pts

    def compute_all(self, quiet=False):
        if "compute" in self._locks or (self._locks and not quiet and self._editing_locked()):
            return
        errors = []
        sig = self._site_sigma() or ()
        n = len(self.items)
        # a few grid volumes take a moment; many volumes or a TIN get the progress window (with Cancel)
        slow = n > 8 or any(it.settings.method == "tin" for it in self.items)
        prog = self._sync_job("compute", f"Computing {n} volumes") if slow and n else None
        done = 0
        try:
            for i in range(n):
                it = self.items[i]
                if prog is not None:
                    prog(f"{it.name} ({i + 1} of {n})", i / n)
                    self._compute_prog = lambda m, f, i=i, nm=it.name: prog(f"{nm} ({i + 1} of {n}): {m}",
                                                                            (i + f) / n)
                self.compute(i, refresh=False, errors=errors, sigma=sig)
                done = i + 1
        except Cancelled:
            for it in self.items[done:]:
                it.result = None  # not computed (its earlier figures may belong to an older surface)
            self.statusBar().showMessage(f"Compute cancelled: {done} of {n} volumes computed; the rest show "
                                         "“not computed”.", 10000)
        finally:
            self._compute_prog = None
            if prog is not None:
                self._end_sync_job("compute")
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
            if m in (BaseMethod.CUSTOM, BaseMethod.SURFACE):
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
        self._refresh_layers_soon()
        n = len(self.items)
        if self.site_combo.count() > self.active and not self.site_combo.itemText(self.active).endswith(
                f"({n} volume{'s' if n != 1 else ''})"):
            self._sync_site_combo()  # volume count in the site list
        self._set_map_items()
        self._show_result(self.list.currentRow())
        if self.section_dock.isVisible():  # bases changed: redraw the profile (cached when nothing changed)
            self.section_panel.refresh()
        if self._in_3d():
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
        tons = [x.tonnage for x in res if x.tonnage is not None]
        return (f"<br>{len(rows)} selected — total net {total:,.1f} {label}"
                + (f", {self._fmt_mass(sum(tons))}" + (f" ({len(res) - len(tons)} without density)"
                                                         if len(tons) < len(res) else "") if tons else "")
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
        un = r.uncertainty
        if un:
            put(3, f"±{un['total']:,.1f}", *[f"±{un['total'] * r.net_conv[k] / r.net:,.1f}" if r.net else ""
                                               for k in units])
            for c in range(1 + len(units)):
                cell = self.table.item(3, c)
                if cell is not None:
                    cell.setToolTip(f"1σ; 95 %: ±{un['total_95']:,.1f} {u['volume_label']}")
        else:
            put(3, "—  needs checkpoints or σz")
            self.table.item(3, 0).setToolTip("Load surveyed checkpoints (Tools ▸ Accuracy Assessment) or set σz "
                                             "(Volume ▸ Settings ▸ Advanced)")
        if r.tonnage is not None:
            t = self._fmt_mass(r.tonnage)
            if un and un.get("tonnage") is not None:
                t += f" ± {mass(un['tonnage'], self.mass_unit):,.1f}"
            put(4, t + f"   ({r.material + ', ' if r.material else ''}{r.density:g} t/m³)")
        else:
            put(4, "—  no density (Ctrl+M)")
            self.table.item(4, 0).setToolTip("Volume ▸ Material & Density… (Ctrl+M)")
        a_m2 = r.polygon_area * u["xy_to_m"] ** 2
        put(5, f"{r.polygon_area:,.2f} {u['area_label']}  ({a_m2:,.2f} m²)")
        put(6, r.base_label)
        bs = r.base_stats
        if r.base_method == "custom":
            put(7, f"{r.base_surface.constant:,.3f}")
        else:
            put(7, f"{bs['perimeter_z_min']:,.2f} / {bs['perimeter_z_mean']:,.2f} / {bs['perimeter_z_max']:,.2f}")
        put(8, f"{r.perimeter_misfit_mean:+.3f} / {r.perimeter_misfit_rmse:.3f} {u['z']}")
        conv = r.volume_per_unit_base_shift * u["xy_to_m"] ** 2 * u["z_to_m"]
        if units:
            k = units[0]
            extra_u = f" ({conv / VOLUME_UNITS[k][2]:,.1f} {VOLUME_UNITS[k][0]})"
        else:
            extra_u = ""
        put(9, f"{r.volume_per_unit_base_shift:,.1f} {u['volume_label']}{extra_u} per 1 {u['z']}")
        put(10, f"{r.void_pct:.2f} %")
        if r.method == "tin" and r.tin:
            tn = r.tin
            put(11, f"TIN of {tn['points_used']:,} points (spacing {tn['spacing']:.2g} {u['xy']})"
                + (" — thinned" if tn.get("thinned") else ""))
            g = r.grid_check or {}
            if g:
                d = 100.0 * (r.net - g["net"]) / abs(g["net"]) if g["net"] else float("nan")
                k = units[0] if units else None
                gv = f"{g['net_conv'][k]:,.1f} {VOLUME_UNITS[k][0]}" if k else f"{g['net']:,.1f} {u['volume_label']}"
                put(12, f"Grid {gv}  (TIN {d:+.2f} %)")
                self.table.item(12, 0).setToolTip(
                    f"The grid ({r.cell_size:g} {u['xy']} cells), same outline and base: cut {g['cut']:,.2f}, "
                    f"fill {g['fill']:,.2f}, net {g['net']:,.2f} {u['volume_label']}")
        else:
            put(11, f"Grid, {r.cell_size:g} {u['xy']} cells")
            put(12, "— (with Method TIN)")
            self.table.item(12, 0).setToolTip("Volume Settings ▸ Method ▸ TIN of the points measures on the points "
                                              "themselves and shows the grid's figure here to compare.")
        extra = []
        if un:
            extra.append(f"Uncertainty ±{un['total']:,.1f} {u['volume_label']} (1σ), ±{un['total_95']:,.1f} (95 %)"
                         + (f" = ±{un['pct']:.1f} % of the net volume" if un["pct"] is not None else "")
                         + f", from σz = {un['sigma_z']:.3f} {u['z']} ({un['source']})"
                         + f"; surface ±{un['surface']:,.1f}, base fit ±{un['base']:,.1f} {u['volume_label']}")
        if u.get("z_assumed"):
            extra.append(f"Vertical unit assumed = {u['z']} (change in Settings ▸ Advanced)")
        if "plane_rmse" in bs:
            extra.append(f"Plane fit RMSE {bs['plane_rmse']:.3f} {u['z']}, slope {bs['plane_slope_pct']:.1f}%")
        warns = list(r.warnings)
        if self.sites[self.active].surface_outdated:
            warns.insert(0, "The point cloud was edited after this surface was made: regenerate it (⟳ beside "
                            "Surface in the Layers panel), then compute again.")
        self.warn.setText("<br>".join(extra + [f"⚠ {w}" for w in warns]))

    def _zoom_selected(self):
        rows = self.selected_rows() or ([self.list.currentRow()] if self.list.currentRow() >= 0 else [])
        if rows:
            b = [self.items[r].polygon.bounds for r in rows]
            bounds = (min(x[0] for x in b), min(x[1] for x in b), max(x[2] for x in b), max(x[3] for x in b))
            self.map.zoom_to(bounds)
            if self.tabs.currentIndex() == TAB_3D and self.view3d is not None and self.view3d.ok:
                self.view3d.reset_view(bounds)

    def _tab_changed(self, idx):
        if "results_dock" in self.__dict__:  # the Home page has no use for the side panels: give it the room
            docks = [self.results_dock]
            home = idx == TAB_HOME
            for d in docks:
                d.setVisible(not home)
            # the layers (with the site and its volumes) beside the map and the 3D view; kept closed if closed
            if "layers_dock" in self.__dict__:
                want = not home and getattr(self, "_layers_wanted", True)
                self._layers_auto = True
                self.layers_dock.setVisible(want)
                self._layers_auto = False
        if idx in (TAB_MAP, TAB_3D):
            self._show_scene()
        elif idx == TAB_HOME:
            self._refresh_home()

    def _show_scene(self):
        """The viewer is showing (2D or 3D): build its scene if something changed since it was last built (a
        switch between 2D and 3D only moves the camera)."""
        panel = self._ensure_3d()
        if not panel.ok:
            self.tabs.use_3d_for_2d = False  # no 3D engine here: the classic 2D map
            self.act_classic.setEnabled(False)
            self._classic_actions()
            self.tabs._place()
            return
        if self.tabs.currentIndex() == TAB_MAP and not self.tabs.use_3d_for_2d:
            return  # the classic map
        panel.set_view_mode(self.tabs.mode())
        if not self._3d_ready or panel.surface is not self.surface:
            self._update_3d()
        elif getattr(self, "_overlays_dirty", False):  # changed while the Home page was showing
            self._push_overlays()
    def _refresh_home(self):
        self.home.refresh()
        if self.project_path:
            n = sum(len(st.items) for st in self.sites)
            self.home.set_current(f"Current project: <b>{os.path.splitext(os.path.basename(self.project_path))[0]}"
                                  f"</b> — {len(self.sites)} site{'s' if len(self.sites) != 1 else ''}, {n} volume"
                                  f"{'s' if n != 1 else ''} · <a href='#map'>back to the viewer</a>")
        elif self.surface is not None:
            self.home.set_current(f"Open: <b>{os.path.basename(self.surface_path or '')}</b> (not saved as a project "
                                  "yet) · <a href='#map'>back to the viewer</a>")
        else:
            self.home.set_current("")

    def _leave_home(self):
        if self.tabs.currentIndex() == TAB_HOME:
            self.tabs.show_viewer()

    def _ensure_3d(self):
        if self.view3d is None:
            self.view3d = view3d.View3DPanel(self.view3d_host)
            self.view3d_host.layout().addWidget(self.view3d)
            self.view3d.polygonFinished.connect(self._polygon_drawn)
            self.view3d.drawingChanged.connect(self._drawing_changed)
            self.view3d.statusMessage.connect(lambda m: self.statusBar().showMessage(m, 5000))
            self.view3d.drawFinished.connect(self._drawn_in_3d)
            self.view3d.lassoFinished.connect(self._lasso_done)
            self.view3d.contextRequested.connect(self._point_menu)
            self.view3d.keyPressed.connect(self._viewer_key)
            self.view3d.editor = self.map  # outlines are edited through the map's rules (undo, recompute)
            self.view3d.volumeClicked.connect(lambda i: self._select_row(i) if 0 <= i < len(self.items) else None)
            self.view3d.cursorMoved.connect(lambda x, y: self.cursor_label.setText(self.map.cursor_text(x, y)))
            self.view3d.measureChanged.connect(self._measured_in_3d)
            self.view3d.measureEnded.connect(lambda: self.measure_panel.set_kind(""))
            if self.view3d.ok and self._view3d_state:
                self.view3d.chk_lock.setChecked(bool(self._view3d_state.get("tilt_locked", True)))
                self.view3d.spin_tilt.setValue(int(self._view3d_state.get("tilt", view3d.DEFAULT_TILT)))
            if self.view3d.ok:
                self.view3d.set_style((self._view3d_state or {}).get("style3d") or self._saved_3d_style())
                self.view3d.set_hillshade_colour(self.act_colour.isChecked())
                self.view3d.set_checkpoints(self._cp_overlay)
                self.view3d.styleChanged.connect(self._style3d_changed)
        return self.view3d

    def _saved_3d_style(self) -> dict:
        try:
            return json.loads(_prefs().value("style3d", "{}"))
        except (TypeError, ValueError):
            return {}

    def _style3d_changed(self, style: dict):
        """Remember the 3D display style (also the default for new projects) and mark the project changed."""
        _prefs().setValue("style3d", json.dumps(style))
        if self._view3d_state is None:
            self._view3d_state = {}
        self._view3d_state["style3d"] = style
        if self.project_path or self.items:
            self._set_dirty(True)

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
            panel.set_view_mode(self.tabs.mode())
            self._scene_layers(panel)  # drawn with the scene
            panel.set_scene(self.surface, self.items if self.map.show_volumes else [], focus_bounds=focus,
                            render=False)
            self._scene_ids = [id(it) for it in self.items] if self.map.show_volumes else None
            self._overlay_timer.stop()
            self._push_overlays()  # the overlays drawn with the scene: one render for both
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(f"3D view error: {e}", 8000)
            return
        self._3d_ready = True

    # ------------------------------------------------------------------ undo / redo
    # Snapshots hold the volumes' state *and* their computed results (results are never modified in
    # place), so undo/redo restores instantly without recomputing.
    def _snapshot(self):
        st = self.sites[self.active]
        return ([(it.name, it.polygon, replace(it.settings), replace(it.display), it.visible, it.result,
                  it.last_result) for it in self.items], self.list.currentRow(),
                [replace(a) for a in st.exclusions],
                [Section.from_dict(x.to_dict()) for x in st.sections],
                {k: pe.state() for k, pe in st.point_edits.items()})  # shared while unchanged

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

    def _restore_in_place(self, state, sel) -> Optional[list]:
        """Undo / redo of edits to existing volumes (the same volumes, by name and order): put back their
        outlines, settings and results in place and return the rows that changed, so only those are redrawn.
        None when the list itself changed (volumes added, removed, renamed or reordered)."""
        if len(state) != len(self.items) or any(it.name != s_[0] for it, s_ in zip(self.items, state)):
            return None
        changed = []
        self.list.blockSignals(True)
        try:
            for i, (it, (name, poly, st, disp, vis, res, last)) in enumerate(zip(self.items, state)):
                same = (it.polygon is poly or it.polygon.equals_exact(poly, 0)) and it.settings == st \
                    and it.display == disp and it.visible == vis and it.result is res
                if not same:
                    changed.append(i)
                    it.polygon, it.settings, it.display = poly, replace(st), replace(disp)
                    it.visible, it.result, it.last_result = vis, res, last
                    li = self.list.item(i)
                    if li is not None:
                        li.setCheckState(Qt.Checked if vis else Qt.Unchecked)
        finally:
            self.list.blockSignals(False)
        if 0 <= sel < len(self.items) and sel != self.list.currentRow():
            self._select_row(sel)
        return changed

    def _restore(self, snap):
        state, sel = snap[:2]
        st_ = self.sites[self.active]
        whole = False  # exclusion areas or point edits changed: every volume's surface changed
        if len(snap) > 2 and [a.to_dict() for a in snap[2]] != [a.to_dict() for a in st_.exclusions]:
            st_.exclusions = [replace(a) for a in snap[2]]
            self._apply_exclusion_surface()  # the snapshot's results were computed with these areas
            whole = True
        if len(snap) > 3 and [x.to_dict() for x in snap[3]] != [x.to_dict() for x in st_.sections]:
            st_.sections = [Section.from_dict(x.to_dict()) for x in snap[3]]
            self._sections_changed(select=min(self.section_panel.current(), len(st_.sections) - 1))
        if len(snap) > 4:
            changed = False
            for k, pe in st_.point_edits.items():
                want = snap[4].get(k, _NO_EDITS)
                if pe.state() is not want:
                    pe.set_state(want)
                    changed = True
            if changed:
                self.clear_point_selection()
                self._after_point_edit(st_)
                whole = True
        rows = None if whole else self._restore_in_place(state, sel)
        if rows is not None:
            for i in rows:
                if self.items[i].result is None and self.surface is not None:
                    self.compute(i, refresh=False, errors=[])
            self._set_dirty(True)
            self._refresh_volumes(rows)
            return
        self._clear_volumes()
        with self._quiet_list():
            for name, poly, st, disp, vis, res, last in state:
                self._add_item(VolumeItem(name, poly, replace(st), replace(disp), res, vis, last), compute=False,
                               mark_dirty=False)
        self._select_row(sel if 0 <= sel < len(self.items) else len(self.items) - 1)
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
        self.table.horizontalHeaderItem(0).setToolTip("In the surface's own units (from its coordinate system)")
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
            _prefs().setValue("volume_units", list(self.volume_units))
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

    def _out_dir(self, kind: str) -> str:
        """Default folder for exports ("exports") and PDF reports ("reports"): the project folder's own
        subfolder when the project has one."""
        if self.project_path:
            d = os.path.join(os.path.dirname(self.project_path), kind)
            if os.path.isdir(d):
                return d
        return self._last_dir()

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
        # reading files (surfaces, datasets, the orthophoto) is just stopped; edits and exports are asked about
        running = [self.jobs.title_of(k) for k in self.jobs.running()
                   if not k.startswith(("load", "siteload", "model:", "ortho:"))]
        if running and QMessageBox.question(
                self, "Close VolCalc", "Still running:\n  " + "\n  ".join(running)
                + "\n\nCancel and close?") != QMessageBox.Yes:
            e.ignore()
            return
        if not self._maybe_save():
            e.ignore()
            return
        if self.jobs.running() or self.pool.activeThreadCount():
            self.statusBar().showMessage("Stopping the running jobs…")
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                self._cancel_jobs()  # wait so no job reports back to a closed window
            finally:
                QApplication.restoreOverrideCursor()
        self.jobs.hide()
        e.accept()

    def _clear_volumes(self):
        if self.view3d is not None and self.view3d.ok and getattr(self.view3d, "drawing", False):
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
        from .project_dialog import ProjectDialog

        self._stash()
        dlg = ProjectDialog("new", "New project", self._default_project_location(), [], **self._folder_prefs(),
                            save_cache=self.act_cache.isChecked(), parent=self)
        res = dlg.exec()
        if res == QDialog.Rejected:
            return
        self._start_new_project()
        self._leave_home()
        if res == QDialog.Accepted:
            dlg.files = self._data_files()
            self._save_with_dialog(dlg)

    def _start_new_project(self):
        self.report_meta = None
        self.contour_layer = self.contours_shown = False  # a new project starts without contours
        self.act_contours.setChecked(False)
        self._update_contours()
        self._clear_undo()
        self._clear_volumes()
        self.project_path = None
        # a new project is blank: one empty site, nothing carried over from the old one
        st = SiteState("Site 1", cache_key=new_cache_key(set()), auto_name=True, used=time.monotonic())
        self.sites, self.active, self._removed_cache_keys = [st], 0, set()
        self.clear_point_selection()
        self._activate(0, stash=False, load=False)
        self._sync_site_combo()
        self._set_dirty(False)
        self._after_site_change()
        self.statusBar().showMessage("New project — the current surface stays loaded.", 6000)

    def _collect_view(self) -> dict:
        """Project-wide view settings (each site keeps its own map extent and selection)."""
        v = {"colour_hillshade": self.act_colour.isChecked(), "map_style": self.map.symbology(),
             "contours": dict(self.contour_settings.to_dict(), show=self.contours_shown, layer=self.contour_layer),
             "volume_units": list(self.volume_units),
             "mass_unit": self.mass_unit,
             "report": self.report_meta, "tab": 1 if self.tabs.currentIndex() == TAB_3D else 0}
        if self.view3d is not None and self.view3d.ok:
            v["tilt_locked"] = self.view3d.chk_lock.isChecked()
            v["tilt"] = self.view3d.spin_tilt.value()
            v["style3d"] = self.view3d.style()
        elif self._view3d_state:
            v.update(self._view3d_state)
        return v

    def _apply_view(self, v: dict):
        if isinstance(v.get("map_style"), dict):
            self.map.set_symbology(v["map_style"])
            self._sync_colour_action()
            self.act_colour.setChecked(bool(v.get("colour_hillshade", self.act_colour.isChecked())))
        elif v.get("colour_hillshade") is not None:  # projects from before 0.7: only the hillshade colour
            st = self.map.symbology()
            st["mode"] = "hillshade_colour" if v["colour_hillshade"] else "hillshade"
            self.map.set_symbology(st)
            self.act_colour.setChecked(bool(v["colour_hillshade"]))
        if self.view3d is not None and self.view3d.ok:
            self.view3d.set_hillshade_colour(self.act_colour.isChecked())
        self._apply_site_view(v)
        if "tilt" in v or "tilt_locked" in v or "style3d" in v:
            self._view3d_state = {"tilt": v.get("tilt", view3d.DEFAULT_TILT), "tilt_locked": v.get("tilt_locked", True)}
            if isinstance(v.get("style3d"), dict):
                self._view3d_state["style3d"] = v["style3d"]
            if self.view3d is not None and self.view3d.ok:
                self.view3d.chk_lock.setChecked(bool(self._view3d_state["tilt_locked"]))
                self.view3d.spin_tilt.setValue(int(self._view3d_state["tilt"]))
                if "style3d" in self._view3d_state:
                    self.view3d.set_style(self._view3d_state["style3d"])
        if isinstance(v.get("contours"), dict):
            self.contour_settings = ContourSettings.from_dict(v["contours"])
            self.contours_shown = bool(v["contours"].get("show", False))
            self.contour_layer = bool(v["contours"].get("layer", self.contours_shown))
            self.act_contours.setChecked(self.contours_shown)
            self._update_contours()
        if isinstance(v.get("report"), dict):
            self.report_meta = v["report"]
        if isinstance(v.get("volume_units"), list):
            self._set_units([k for k in v["volume_units"] if k in VOLUME_UNITS], remember=False)
        if v.get("mass_unit") in MASS_UNITS:
            self._set_mass_unit(v["mass_unit"], remember=False)
        if v.get("tab") in (0, 1):  # 0 = 2D map, 1 = 3D view
            self.tabs.setCurrentIndex(TAB_MAP + v["tab"])

    def save_project(self) -> bool:
        if not self.project_path:
            return self.save_project_as()
        return self._write_project(self.project_path)

    def save_project_as(self) -> bool:
        from .project_dialog import ProjectDialog

        self._stash()
        dlg = ProjectDialog("save", self._default_project_name(), self._default_project_location(),
                            self._data_files(), **self._folder_prefs(), save_cache=self.act_cache.isChecked(),
                            parent=self)
        if dlg.exec() != QDialog.Accepted:
            return False
        return self._save_with_dialog(dlg)

    # ------------------------------------------------------------------ project folders
    def _default_project_name(self) -> str:
        if self.project_path:
            return os.path.splitext(os.path.basename(self.project_path))[0]
        st = self.sites[self.active]
        return st.name if not st.auto_name else "New project"

    def _default_project_location(self) -> str:
        """Where a project (folder) is created: beside the current project's folder, else the last folder used."""
        if self.project_path:
            d = os.path.dirname(self.project_path)
            return os.path.dirname(d) if is_project_folder(self.project_path) else d
        last = _prefs().value("project_location", "")
        if last and os.path.isdir(last):
            return last
        return self._last_dir() or os.path.expanduser("~")

    def _folder_prefs(self) -> dict:
        qs = _prefs()
        on = lambda key: qs.value(key, True) not in (False, "false", "0", 0)  # noqa: E731
        return {"make_folder": on("make_project_folder"), "copy_data": on("copy_project_data")}

    def _data_files(self, sites=None) -> list:
        return project_files(sites if sites is not None else self.sites, self.report_meta)

    def _save_with_dialog(self, dlg) -> bool:
        """Create the project folder, copy the data files into it if asked, then save the project there."""
        qs = _prefs()
        qs.setValue("make_project_folder", dlg.make_folder())
        if dlg.make_folder():
            qs.setValue("copy_project_data", dlg.chk_copy.isChecked())
        self.act_cache.setChecked(dlg.save_cache())
        path = dlg.project_path()
        try:
            if dlg.make_folder():
                make_folder(os.path.dirname(os.path.dirname(path)), os.path.basename(os.path.dirname(path)))
            else:
                os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError as e:
            QMessageBox.critical(self, "Save failed", f"Could not create {os.path.dirname(path)}:\n{e}")
            return False
        qs.setValue("project_location", os.path.dirname(os.path.dirname(path)) if dlg.make_folder()
                    else os.path.dirname(path))
        if dlg.copy_data() and not self._gather(dlg.files, os.path.dirname(path)):
            return False
        return self._write_project(path)

    def _gather(self, files, folder: str) -> bool:
        """Copy data files into <folder>/data (with a progress dialog) and point the project at the copies."""
        from PySide6.QtWidgets import QProgressDialog

        todo = outside_files(files, folder)
        if not todo:
            return True
        size = sum(f.size for f in todo)
        dlg = QProgressDialog(f"Copying {len(todo)} data file(s), {human_size(size)}…", "Cancel", 0, 1000, self)
        dlg.setWindowTitle("Project folder")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(300)

        def prog(msg, frac):
            dlg.setLabelText(msg)
            dlg.setValue(int(frac * 1000))
            QApplication.processEvents()
            return not dlg.wasCanceled()

        try:
            mapping = copy_files(todo, folder, progress=prog)
        except InterruptedError:
            dlg.close()
            QMessageBox.information(self, "Project folder", "Copying was cancelled; the project was not saved.")
            return False
        except OSError as e:
            dlg.close()
            QMessageBox.critical(self, "Project folder", f"Could not copy the data files:\n{e}")
            return False
        dlg.close()
        self._relink(mapping)
        return True

    def _relink(self, mapping: dict):
        """Point the sites, checkpoint orthophotos and the report logo at copied files."""
        if not mapping:
            return
        key = {os.path.normcase(os.path.abspath(k)): v for k, v in mapping.items()}

        def new(p):
            return key.get(os.path.normcase(os.path.abspath(p))) if p else None

        self._stash()
        for st in self.sites:
            np_ = new(st.surface_path) or (new(st.unresolved) if st.unresolved else None)
            if np_:
                st.surface_path, st.unresolved = np_, None
                st.surface_fp = fingerprint(np_, st.surface_kwargs) if st.surface_fp is not None else None
            if new(st.accuracy.get("ortho")):
                st.accuracy = dict(st.accuracy, ortho=new(st.accuracy["ortho"]))
            if new(st.ortho_path):
                st.ortho_path = new(st.ortho_path)
            for m in st.surface_models:
                if new(m.path):
                    m.path = new(m.path)
        st = self.sites[self.active]
        self.surface_path, self.surface_fp = st.surface_path, st.surface_fp
        self._unresolved_surface = st.unresolved
        if self.report_meta and new(self.report_meta.get("logo_path")):
            self.report_meta = dict(self.report_meta, logo_path=new(self.report_meta["logo_path"]))
            _prefs().setValue("report_logo", self.report_meta["logo_path"])
        if self.accuracy_dialog is not None and self.accuracy_dialog.isVisible():
            self.accuracy_dialog.reload()
        self._show_surface_info()

    def gather_data_files(self):
        """File ▸ Gather Data Files into Project Folder…"""
        if not self.project_path or not is_project_folder(self.project_path):
            if QMessageBox.question(self, "Gather data files",
                                    "This project has no project folder yet. Save it with Save Project As and "
                                    "“Create a project folder” to gather its files.\n\nOpen Save Project As now?") \
                    == QMessageBox.Yes:
                self.save_project_as()
            return
        self._stash()
        folder = os.path.dirname(self.project_path)
        todo = outside_files(self._data_files(), folder)
        if not todo:
            QMessageBox.information(self, "Gather data files", "All of the project's data files are already in its "
                                                                "folder.")
            return
        names = "\n".join(f"• {os.path.basename(f.path)} ({f.label.lower()}, {human_size(f.size)})" for f in todo)
        if QMessageBox.question(self, "Gather data files",
                                f"Copy these into {os.path.join(folder, 'data')}?\n\n{names}\n\nThe originals "
                                "stay where they are.") != QMessageBox.Yes:
            return
        if self._gather(todo, folder):
            self._write_project(self.project_path)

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
                              accuracy=st.accuracy, exclusions=list(st.exclusions), sections=list(st.sections),
                              ortho_path=st.ortho_path, ortho_options=dict(st.ortho_options or {}),
                              surface_models=list(st.surface_models), changes=list(st.changes),
                              surface_name=st.surface_name, point_edits=dict(st.point_edits)))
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
        msg = f"Saved {self.project_path}"
        if is_project_folder(self.project_path):
            out = outside_files(self._data_files(), os.path.dirname(self.project_path))
            if out:
                msg += (f" — {len(out)} data file(s) are outside the project folder (File ▸ Gather Data Files "
                        "into Project Folder…)")
        self.statusBar().showMessage(msg, 10000)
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
            size = save_surface_cache(cp, raw_of(st.surface), st.surface_fp)  # without exclusion areas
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
        notices = []
        for s_ in proj.sites:
            st = SiteState(s_.name, cache_key=s_.cache_key, surface_path=s_.surface_path,
                           surface_kwargs=dict(s_.surface_kwargs), crs_wkt=s_.crs_wkt, view=dict(s_.view),
                           notes=s_.notes, accuracy=dict(s_.accuracy), exclusions=list(s_.exclusions),
                           sections=list(s_.sections), ortho_path=s_.ortho_path or s_.ortho_stored_path,
                           ortho_options=dict(s_.ortho_options or {}),
                           surface_models=list(s_.surface_models), changes=list(s_.changes),
                           surface_name=s_.surface_name, point_edits=dict(s_.point_edits))
            notices += [f"{s_.name}: {n}" if len(proj.sites) > 1 else n for n in s_.notices]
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
        self._leave_home()
        self._apply_view(proj.view)  # project-wide: units, report details, tab, 3D tilt
        self._set_dirty(False)
        self._activate(proj.active_site if 0 <= proj.active_site < len(self.sites) else 0, stash=False)
        if notices:
            QMessageBox.warning(self, "Point edits", "\n\n".join(notices))

    def _recent(self) -> list:
        val = _prefs().value("recent_projects", [])
        if isinstance(val, str):
            val = [val]
        return [p for p in (val or []) if isinstance(p, str)]

    def _add_recent(self, path: str):
        rec = [p for p in self._recent() if os.path.normcase(p) != os.path.normcase(path)]
        _prefs().setValue("recent_projects", [path] + rec[:MAX_RECENT - 1])
        if hasattr(self, "home"):
            self.home.refresh()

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
                                   lambda: _prefs().setValue("recent_projects", []))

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

        job = self._sync_job("siteload", f"Loading site {st.name}")

        def prog(msg, f):
            job(f"{st.name}: {msg}", f)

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
        except Cancelled:
            self.statusBar().showMessage(f"{st.name}: loading cancelled — the site is left out.", 10000)
            return False
        except Exception as e:  # noqa: BLE001
            self.statusBar().showMessage(f"{st.name}: surface could not be loaded ({e})", 10000)
            return False
        finally:
            self._end_sync_job("siteload")
        if any(a.enabled for a in st.exclusions):
            st.surface = apply_exclusions(st.surface, st.exclusions)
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
                sig = site_sigma_z(st.surface, st.accuracy) if todo else None
                for it in todo:
                    try:
                        if st.surface_models and not st.model_surfaces:
                            self._load_models_sync(st)
                        it.result = compute_volume(self._volume_top(st), it.polygon, it.settings, name=it.name,
                                                   site_sigma_z=sig[0] if sig else None,
                                                   sigma_source=self._sigma_source(sig),
                                                   base_model=self._base_model(st, it.settings))
                        self._apply_tin(st, it)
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
        qs = _prefs()
        meta = ReportMeta.from_dict(self.report_meta)
        # who prepared it and the logo carry over between projects
        meta.prepared_by = meta.prepared_by or qs.value("report_prepared_by", "") or ""
        meta.organization = meta.organization or qs.value("report_organization", "") or ""
        meta.logo_path = meta.logo_path or qs.value("report_logo", "") or ""
        dlg = ReportDialog(meta, scope=self._default_scope(scope), n_selected=len(self._export_items("selected")),
                           n_sites=len(self.sites), n_checkpoints=n_cp if multi else
                           len(self.accuracy_data().get("points", [])),
                           contour_settings=self.contour_settings.to_dict(),
                           n_sections=sum(len(x.sections) for x in self.sites) if multi else len(self.section_list()),
                           contour_text=(f"every {self.contour_settings.interval:g} {getattr(getattr(self, 'units', None), 'z_name', '')}"
                                         if self.contour_settings.interval else "automatic interval"), parent=self)
        if dlg.exec() != ReportDialog.Accepted:
            return
        meta, scope = dlg.values()
        meta.mass_unit = self.mass_unit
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
        sections = []
        if meta.include_sections:
            for st in (self.sites if scope == "all_sites" else [self.sites[self.active]]):
                if not st.sections:
                    continue
                surf = self.surface if st is self.sites[self.active] else st.surface
                if surf is not None:
                    sections.append({"site": st.name if multi else "", "surface": surf, "sections": list(st.sections)})
        if not chosen and not accuracy:
            QMessageBox.information(self, "Nothing to report", "No computed volumes match that choice.")
            return
        base = self._export_base(scope, "volume_report" if chosen else "accuracy_report")
        path, _ = QFileDialog.getSaveFileName(self, "Save PDF report", os.path.join(self._out_dir("reports"), base + ".pdf"),
                                              "PDF (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        prog = self._sync_job("report", f"Writing {os.path.basename(path)}")
        t_start = time.time()
        try:
            if not chosen and meta.title == ReportMeta().title:
                meta.title = "Positional Accuracy Report"
            info = build_report(path, self.surface, chosen, meta, units=self.volume_units, progress=prog,
                                accuracy=accuracy, sections=sections)
            if scope == "all_sites":
                self._evict_surfaces()
        except Cancelled:
            self._end_sync_job("report")
            _remove_partial(path, t_start)
            self.statusBar().showMessage("Report cancelled.", 6000)
            return
        except Exception as e:  # noqa: BLE001
            self._end_sync_job("report")
            _remove_partial(path, t_start)
            QMessageBox.critical(self, "Report failed", f"{e}\n\n{traceback.format_exc(limit=4)}")
            return
        self._end_sync_job("report")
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
        qs = _prefs()
        z_unit = done[0].result.units["z"]
        dlg = ExportDialog(nice_interval([it.result for it in done]), z_unit,
                           fmt=qs.value("export_format", "dxf"),
                           contours=qs.value("export_contours", True) not in (False, "false"),
                           scope=self._default_scope(scope), n_selected=len(self._export_items("selected")), parent=self,
                           site_crs=self.surface.crs if self.surface is not None else None)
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
        path, _ = QFileDialog.getSaveFileName(self, f"Export {label}", os.path.join(self._out_dir("exports"), base + ext),
                                              f"{label} (*{ext})")
        if not path:
            return
        if not path.lower().endswith(ext):
            path += ext
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            info = export(path, v["format"], [(it.name, it.polygon, it.result) for it in chosen], self.surface,
                          contour_interval=v["contour_interval"], colors=[it.display.line_color for it in chosen],
                          units=self.volume_units, rp=v.get("reprojection"))
        except Exception as e:  # noqa: BLE001
            QApplication.restoreOverrideCursor()
            QMessageBox.critical(self, "Export failed", f"{e}")
            return
        QApplication.restoreOverrideCursor()
        extra = f" and {info['contours']} contour lines" if info.get("contours") else ""
        rp = v.get("reprojection")
        self.statusBar().showMessage(f"Exported {info['volumes']} volume(s){extra} to {path}"
                                     + (f" in {rp.dst.name}" if rp is not None else ""), 8000)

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
        rp = None
        if kind in ("geojson", "tif"):  # coordinates: can be written in another system
            ok, rp = self._ask_export_crs("the volumes" if kind == "geojson" else "the cut/fill raster",
                                          raster=kind == "tif")
            if not ok:
                return
        filt = {"csv": "CSV (*.csv)", "geojson": "GeoJSON (*.geojson)", "json": "JSON (*.json)",
                "tif": "GeoTIFF (*.tif)"}[kind]
        path, _ = QFileDialog.getSaveFileName(self, "Export", os.path.join(
            self._out_dir("exports"), f"{self._export_base(scope, 'volumes')}.{kind}"), filt)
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
                polys = [it.polygon for it in done]
                if rp is not None:
                    polys, crs = [rp.geometry(p) for p in polys], rp.dst
                write_results_geojson(path, list(zip(polys, dicts)), crs)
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
                write_dz_geotiff(it.result, path, self.surface.crs, rp=rp)
            what = "" if kind == "tif" else f" ({len(done)} volume{'s' if len(done) != 1 else ''})"
            what += f" in {rp.dst.name}" if rp is not None else ""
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
        w.tabs.setCurrentIndex(TAB_3D)

        def _grab():
            if w.view3d is not None and w.view3d.ok:
                w.view3d.plotter.screenshot(os.path.splitext(screenshot)[0] + "_3d.png")
            else:
                with open(os.path.splitext(screenshot)[0] + "_3d.txt", "w") as f:
                    f.write(view3d.LAST_ERROR + "\n" + view3d.diagnostics())
            w.tabs.setCurrentIndex(TAB_MAP)
            w.act_contours.trigger()  # exercise the contour drawing too
            app.processEvents()
            w.map.redraw_now()
            w.grab().save(screenshot)
            app.quit()

        QTimer.singleShot(1500, _grab)
    elif path and path.lower().endswith(PROJECT_EXT):
        w.open_project(path)
    elif path:
        w.open_surface(path)
    sys.exit(app.exec())
