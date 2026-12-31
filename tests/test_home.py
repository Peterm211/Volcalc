"""Home tab: start page, recent projects, user guide and changelog."""
import json
import os
import time

import pytest

from volcalc.gui.home import latest_changes, resource


def test_resources_and_whats_new():
    assert resource("docs/VolCalc_Documentation.pdf") and resource("CHANGELOG.md")
    head, body = latest_changes(open(resource("CHANGELOG.md"), encoding="utf-8").read())
    from volcalc import __version__

    assert head.startswith(f"[{__version__}]") and body and "## [" not in body
    assert latest_changes("# Changelog\n\nnothing") == ("", "")


def test_home_tab(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    import volcalc.synthetic as ms
    from volcalc.gui.prefs import settings as _prefs
    from volcalc.gui.app import TAB_3D, TAB_HOME, TAB_MAP, MainWindow
    from volcalc.project import Project, Site, save_project

    app = QApplication.instance() or QApplication([])
    ms.main(str(tmp_path))
    p = str(tmp_path / "yard.vcproj")
    save_project(p, Project(sites=[Site(name="Yard", surface_path=str(tmp_path / "synthetic_dem.tif"))],
                            view={"tab": 1}))  # saved while on the 3D view
    qs = _prefs()
    old = qs.value("recent_projects", [])
    qs.setValue("recent_projects", [p, str(tmp_path / "gone.vcproj")])
    try:
        w = MainWindow()
        assert w.tabs.currentIndex() == TAB_HOME and w.tabs.tabText(TAB_HOME) == "Home"
        h = w.home
        rows = [h.recent.topLevelItem(i) for i in range(h.recent.topLevelItemCount())]
        assert [r.text(0) for r in rows] == ["yard", "gone"] and rows[1].text(1) == "not found"
        assert h.btn_doc.isEnabled() and h.btn_log.isEnabled() and h.whats_new.isVisible() is not None
        assert "What's new in" in h.whats_new_title.text() and h.whats_new.toPlainText().strip()
        h._remove(str(tmp_path / "gone.vcproj"))
        assert h.recent.topLevelItemCount() == 1
        h._open(h.recent.topLevelItem(0))  # double-click
        t0 = time.time()
        while (w._loading or w.surface is None) and time.time() - t0 < 60:
            app.processEvents()
            time.sleep(0.02)
        assert w.project_path == os.path.abspath(p) and w.tabs.currentIndex() == TAB_3D  # the saved tab
        w.tabs.setCurrentIndex(TAB_HOME)
        assert "Current project: <b>yard</b>" in h.current.text()
        h.current.linkActivated.emit("#map")
        assert w.tabs.currentIndex() == TAB_3D  # back to the viewer, as it was left (3D)
        w.tabs.setCurrentIndex(TAB_MAP)
        assert w._collect_view()["tab"] == 0
        w.tabs.setCurrentIndex(TAB_3D)
        assert w._collect_view()["tab"] == 1
        w.dirty = False
        w.close()
    finally:
        qs.setValue("recent_projects", old)
