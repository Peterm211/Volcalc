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
    assert labels == ["Open", "Save", "New Volume", "Exclusion", "Measure", "Cross-Section", "Compute",
                      "Compute All", "Accuracy", "Report"]
    assert "(N)" in w.act_new_volume.toolTip()  # shortcut in the tooltip
    assert w.act_new_volume.text() == "&New Volume"  # menus keep the full name
    # surface tools wait for a surface; Compute waits for a selection
    assert not w.act_new_volume.isEnabled() and not w.act_measure.isEnabled() and w.act_report.isEnabled()
    s = load_surface(DEM)
    w._surface_loaded(s, DEM, {})
    assert w.act_new_volume.isEnabled() and w.act_measure.isEnabled() and not w.act_compute.isEnabled()
    # the results are a panel of their own
    assert w.results_dock.widget().isAncestorOf(w.table)
    assert not w.volumes_dock.widget().isAncestorOf(w.table)
    # Home has the window to itself; back on the map the panels return
    w.tabs.setCurrentIndex(TAB_HOME)
    assert not w.volumes_dock.isVisible() and not w.results_dock.isVisible()
    w.tabs.setCurrentIndex(TAB_MAP)
    assert w.volumes_dock.isVisible() and w.results_dock.isVisible()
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
    assert names[0] == "Results CSV…" and any("Contours Only" in n for n in names) and len(names) == 6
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
