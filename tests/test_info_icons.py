"""The "i" icons beside settings: their text, the instant popup, and that the dialogs have them."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QCheckBox, QFormLayout, QLabel, QWidget  # noqa: E402

from volcalc.gui.info import InfoIcon, info_label, tip_html, with_info  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_tip_html_wraps_and_escapes():
    h = tip_html("First <b> & line.\n\nSecond paragraph.")
    assert "&lt;b&gt; &amp;" in h and h.count("<p") == 2
    assert tip_html("<b>kept</b>").count("<b>kept</b>") == 1


def test_icon_hover_and_helpers(monkeypatch):
    from volcalc.gui import info

    shown = []
    monkeypatch.setattr(info.QToolTip, "showText", lambda pos, text, w=None: shown.append(text))
    ic = InfoIcon("Explains the setting.")
    assert "Explains the setting." in ic.toolTip() and ic.accessibleDescription() == "Explains the setting."
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QEnterEvent

    ic.enterEvent(QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1)))
    assert shown and "Explains the setting." in shown[-1]
    w = QWidget()
    form = QFormLayout(w)
    cb = QCheckBox("Option")
    form.addRow(info_label("Label", "tip one"), QLabel("x"))
    form.addRow(with_info(cb, "tip two"))
    icons = w.findChildren(InfoIcon)
    assert len(icons) == 2 and cb.parent() is not None


def test_dialogs_have_icons(tmp_path):
    from volcalc.display import DisplaySettings
    from volcalc.gui.cleanup_dialog import CleanupWidget
    from volcalc.gui.settings_dialog import VolumeSettingsDialog
    from volcalc.volume import VolumeSettings

    assert len(CleanupWidget(None, True, (0, 10), "m").findChildren(InfoIcon)) == 8
    assert len(CleanupWidget(None, False, None, "m").findChildren(InfoIcon)) == 8  # filters hidden, still built
    d = VolumeSettingsDialog("v", VolumeSettings(), DisplaySettings(), "m", "m", 0.0, 0.5)
    assert len(d.findChildren(InfoIcon)) >= 8
    texts = " ".join(i.accessibleDescription() for i in d.findChildren(InfoIcon))
    assert "RMSEz" in texts and "Tonnage" in texts


def test_results_row_names_have_descriptions():
    import html

    from volcalc.gui.app import RESULT_HELP, RESULT_ROWS, MainWindow

    assert len(RESULT_HELP) == len(RESULT_ROWS)
    w = MainWindow()
    for i in range(len(RESULT_ROWS)):
        item = w.table.verticalHeaderItem(i)
        assert item.text() == RESULT_ROWS[i] and html.escape(RESULT_HELP[i][:20]) in item.toolTip()
    assert "own units" in w.table.horizontalHeaderItem(0).toolTip()
    w._set_dirty(False)
    w.close()
