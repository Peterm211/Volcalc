"""Window layout: toolbar, Results panel, File ▸ Export, Home tab, map background, base-surface help."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from volcalc import load_surface  # noqa: E402

HERE = os.path.dirname(__file__)
DEM = os.path.join(HERE, "..", "sample_data", "synthetic_dem.tif")


def _app():
    return QApplication.instance() or QApplication([])


def test_toolbar_results_and_home():
    _app()
    from volcalc.gui.app import TAB_HOME, TAB_MAP, MainWindow

    w = MainWindow()
    w.resize(1366, 768)
    w.show()
    labels = [a.iconText() for a in w.toolbar.actions() if not a.isSeparator()]
    assert labels == ["Open", "Save", "New Volume", "Exclusion", "Measure", "Cross-Section", "Edit Points",
                      "Compute", "Compute All", "Accuracy", "Report"]
    assert "(N)" in w.act_new_volume.toolTip()  # shortcut in the tooltip
    assert w.act_new_volume.text() == "&New Volume"  # menus keep the full name
    # surface tools wait for a surface; Compute waits for a selection
    assert not w.act_new_volume.isEnabled() and not w.act_measure.isEnabled() and w.act_report.isEnabled()
    s = load_surface(DEM)
    w._surface_loaded(s, DEM, {})
    assert w.act_new_volume.isEnabled() and w.act_measure.isEnabled() and not w.act_compute.isEnabled()
    assert not w.act_edit_points.isEnabled()  # a DEM has no points to edit
    # the results are a panel of their own
    assert w.results_dock.widget().isAncestorOf(w.table)
    assert not w.volumes_dock.widget().isAncestorOf(w.table)
    # Home has the window to itself; back on the map the panels return
    w.tabs.setCurrentIndex(TAB_HOME)
    assert not w.layers_dock.isVisible() and not w.results_dock.isVisible()
    w.tabs.setCurrentIndex(TAB_MAP)
    assert w.layers_dock.isVisible() and w.results_dock.isVisible() and not w.volumes_dock.isVisible()
    assert w.minimumSizeHint().height() <= 720  # still fits a small laptop screen
    # View ▸ Toolbar hides it
    assert w.toolbar.toggleViewAction() in w._view_menu.actions()
    w._set_dirty(False)
    w.close()


def test_export_submenu():
    _app()
    from volcalc.gui.app import MainWindow

    w = MainWindow()
    file_menu = w.menuBar().actions()[0].menu()
    top = [a.text() for a in file_menu.actions()]
    assert not any(t.startswith("Export ") for t in top)  # no loose export items
    names = [a.text().replace("&", "") for a in w.export_menu.actions() if not a.isSeparator()]
    assert names[0] == "Results CSV…" and any("Contours Only" in n for n in names) and len(names) == 11
    assert any("Surface as GeoTIFF" in n for n in names) and any("Exclusion Areas" in n for n in names)
    assert names[-2].startswith("Point Cloud with Its Edits") and names[-1].startswith("Point Cloud Colorized")
    w._set_dirty(False)
    w.close()


def test_dark_background_option():
    _app()
    from volcalc.gui.app import MainWindow
    from volcalc.gui.map_view import THEMES
    from volcalc.gui.prefs import settings
    from volcalc.gui.sections_panel import PALETTES

    w = MainWindow()
    assert not w.act_dark.isChecked()
    assert w.map.view.backgroundBrush().color().name() == THEMES["light"]["bg"]
    w.act_dark.setChecked(True)
    assert w.map.view.backgroundBrush().color().name() == THEMES["dark"]["bg"]
    assert w.section_panel._pal is PALETTES["dark"]
    assert settings().value("dark_plots") in (True, "true")
    w._set_dirty(False)
    w.close()
    w2 = MainWindow()  # remembered
    assert w2.act_dark.isChecked() and w2.map.view.backgroundBrush().color().name() == THEMES["dark"]["bg"]
    w2.act_dark.setChecked(False)
    w2._set_dirty(False)
    w2.close()


def test_base_surface_help():
    _app()
    from shapely.geometry import box

    from volcalc.base import BASE_HELP, BaseMethod
    from volcalc.gui.app import VolumeItem
    from volcalc.gui.settings_dialog import VolumeSettingsDialog

    assert set(BASE_HELP) == set(BaseMethod)
    it = VolumeItem("v", box(0, 0, 1, 1))
    d = VolumeSettingsDialog(it.name, it.settings, it.display, "meter", "m", 0, 0.5)
    texts = {lab.text() for lab in d.findChildren(QLabel)}
    assert all(h in texts for h in BASE_HELP.values())
    assert d.base_buttons[BaseMethod.HIGHEST].toolTip() == BASE_HELP[BaseMethod.HIGHEST]


def test_layers_panel_on_the_left():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.app import TAB_3D, TAB_HOME, TAB_MAP, MainWindow

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    w.show()
    w.tabs.setCurrentIndex(TAB_MAP)
    app.processEvents()
    assert w.dockWidgetArea(w.layers_dock) == Qt.LeftDockWidgetArea
    assert w.layers_dock.isVisible() and not w.volumes_dock.isVisible()  # volumes are in the Layers panel
    assert w.layers_dock.widget().isAncestorOf(w.site_combo)  # the site selector too
    w.tabs.setCurrentIndex(TAB_3D)
    app.processEvents()
    assert w.layers_dock.isVisible()  # beside the 3D view too
    w.tabs.setCurrentIndex(TAB_MAP)
    app.processEvents()
    assert w.layers_dock.isVisible()
    w.act_layers_panel.trigger()  # View ▸ Layers Panel off: stays off across tab changes
    w.tabs.setCurrentIndex(TAB_HOME)
    w.tabs.setCurrentIndex(TAB_MAP)
    app.processEvents()
    assert not w.layers_dock.isVisible() and not w.act_layers_panel.isChecked()
    w.act_layers_panel.trigger()
    app.processEvents()
    assert w.layers_dock.isVisible()
    w._refresh_layers()
    assert not w.layers.btn_props.isEnabled()
    w._set_dirty(False)
    w.close()


def test_layers_tree_holds_the_volumes():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox
    from shapely.geometry import box

    from volcalc import load_surface
    from volcalc.gui.app import MainWindow, VolumeItem

    app = QApplication.instance() or QApplication([])
    w = MainWindow()
    here = os.path.dirname(__file__)
    dem = os.path.join(here, "..", "sample_data", "synthetic_dem.tif")
    s = load_surface(dem)
    w._surface_loaded(s, dem, {})
    x0, y0, x1, y1 = s.bounds
    for k in range(3):
        w._add_item(VolumeItem(f"v{k}", box(x0 + 20 + 60 * k, y0 + 20, x0 + 70 + 60 * k, y0 + 70)), compute=True)
    w._refresh_layers()
    top = [w.layers.tree.topLevelItem(i).text(0) for i in range(w.layers.tree.topLevelItemCount())]
    assert top == ["Surfaces", "Vectors"]  # headings, as in a point cloud editor (only those with layers)
    surfs = w.layers.tree.topLevelItem(0)
    assert surfs.child(0).text(0).startswith("★ ")  # the ★ dataset
    assert w.layers.tree.topLevelItem(1).child(0).text(0) == "Volumes"
    vol = w.layers.item("volumes")
    assert vol.childCount() == 3 and vol.child(1).text(0) == "v1" and "yd³" in vol.child(1).text(1)
    # select in the tree -> the volumes are selected (map, results)
    w.layers.tree.clearSelection()
    vol.child(0).setSelected(True)
    vol.child(2).setSelected(True)
    app.processEvents()
    assert w.selected_rows() == [0, 2]
    # select on the map / list -> the tree follows
    from PySide6.QtCore import QItemSelectionModel

    w.list.setCurrentRow(1, QItemSelectionModel.ClearAndSelect)  # as a click does
    app.processEvents()
    assert w.layers.selected() == [("volumes", 1)]
    # tick: hide a volume
    w.layers.item("volumes", 1).setCheckState(0, Qt.Unchecked)
    assert not w.items[1].visible
    # rename in place
    w.layers.item("volumes", 1).setText(0, "middle")
    assert w.items[1].name == "middle"
    # ⚙ on a volume opens its settings
    w._refresh_layers()
    w.layers.tree.setCurrentItem(w.layers.item("volumes", 2))
    called = []
    w.edit_settings = lambda: called.append(w.list.currentRow())
    assert w.layers.btn_props.isEnabled()
    w.layers.btn_props.click()
    assert called == [2]
    # − deletes it
    orig = QMessageBox.question
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
    try:
        w.layers.btn_remove.click()
    finally:
        QMessageBox.question = orig
    assert [it.name for it in w.items] == ["v0", "middle"]
    w._set_dirty(False)
    w.close()
