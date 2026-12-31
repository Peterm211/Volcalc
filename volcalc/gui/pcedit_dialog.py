"""Edit Points: delete, keep or reclassify the selected points (inside a shape drawn on the screen, or an outline
on the map) of the shown point clouds. Counts what the selection holds by class (in the background) and lets it
be narrowed by elevation and class. The edit is kept with the project; the files are never changed."""
from __future__ import annotations

import math
import traceback
from dataclasses import replace

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QProgressBar, QRadioButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..pcedit import ACTION_LABELS, CLASS_NAMES, census, class_name, merge_census
from .info import InfoIcon, with_info


class _Sig(QObject):
    progress = Signal(str, float)
    done = Signal(object)
    failed = Signal(str)


_RUNNING = set()  # tasks still counting (kept alive if their dialog closes first)


class CensusTask(QRunnable):
    """Count the selection's points in each point cloud: jobs of (name, path, edits, to_scene)."""

    def __init__(self, jobs, selection):
        super().__init__()
        self.jobs, self.selection = jobs, selection
        self.sig = _Sig()
        self.stop = False

    @Slot()
    def run(self):
        try:
            parts = []
            for i, (name, path, edits, to_scene) in enumerate(self.jobs):
                parts.append(census(path, self.selection.polygon, region=self.selection.region, edits=edits,
                                    to_scene=to_scene, cancelled=lambda: self.stop,
                                    progress=lambda m, f, i=i, n=name: self.sig.progress.emit(
                                        f"{n}: {m}", (i + f) / len(self.jobs))))
            self.sig.done.emit(merge_census(parts))
        except InterruptedError:
            pass
        except Exception as e:  # noqa: BLE001
            self.sig.failed.emit(f"{e}\n\n{traceback.format_exc()}")
        finally:
            _RUNNING.discard(self)


class PointEditDialog(QDialog):
    """values() -> dict(selection, action, new_class) once accepted.

    jobs: (name, path, edits, to_scene) of each point cloud the edit applies to; selection: pcedit.Selection
    (a polygon on the map or a region drawn on the screen)."""

    def __init__(self, jobs, selection, units=None, parent=None, how: str = "selection"):
        super().__init__(parent)
        self.setWindowTitle("Edit Points")
        self.setMinimumWidth(560)
        self.jobs = list(jobs)
        self.base = selection
        self.units = units
        self.result_census = None
        zu = getattr(units, "z_name", "") if units is not None else ""
        lay = QVBoxLayout(self)

        names = ", ".join(f"<b>{j[0]}</b>" for j in self.jobs)
        depth = ("every point in the column" if selection.region is None else
                 "every point inside it, through the whole depth of the view")
        top = QLabel(f"{names} · the points inside the {how or 'selection'} ({depth})")
        top.setWordWrap(True)
        lay.addWidget(top)

        # what's inside, by class
        g = QGroupBox("Points in the selection")
        gl = QVBoxLayout(g)
        self.status = QLabel("Counting the points inside…")
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        gl.addWidget(self.status)
        gl.addWidget(self.bar)
        self.classes = QTreeWidget()
        self.classes.setHeaderLabels(["Class", "Name", "Points inside"])
        self.classes.setRootIsDecorated(False)
        self.classes.setMinimumHeight(130)
        hdr = self.classes.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.classes.itemChanged.connect(lambda *_: self._update_count())
        gl.addWidget(with_info(QLabel("Apply to the ticked classes:"),
                               "Untick a class to leave its points alone, e.g. tick only the class a loader or "
                               "steam was put in, or untick Ground to keep the ground under a machine."))
        gl.addWidget(self.classes)
        zrow = QHBoxLayout()
        self.use_zmin = QCheckBox("Only at or above")
        self.zmin = QDoubleSpinBox()
        self.use_zmax = QCheckBox("Only at or below")
        self.zmax = QDoubleSpinBox()
        for sb in (self.zmin, self.zmax):
            sb.setRange(-1e7, 1e7)
            sb.setDecimals(2)
            sb.setSuffix(f" {zu}" if zu else "")
            sb.setEnabled(False)
            sb.valueChanged.connect(self._update_count)
        self.use_zmin.toggled.connect(lambda on: (self.zmin.setEnabled(on), self._update_count()))
        self.use_zmax.toggled.connect(lambda on: (self.zmax.setEnabled(on), self._update_count()))
        zrow.addWidget(self.use_zmin)
        zrow.addWidget(self.zmin)
        zrow.addSpacing(12)
        zrow.addWidget(self.use_zmax)
        zrow.addWidget(self.zmax)
        zrow.addWidget(InfoIcon("The selection takes every point inside it, whatever its height. The elevations "
                                "are in each file's own vertical unit."))
        zrow.addStretch(1)
        gl.addLayout(zrow)
        note = QLabel("Elevation limits take part of the column: e.g. only above the pile's top to take out "
                      "steam, or above the ground to take a vehicle and not the ground under it.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid)")
        gl.addWidget(note)
        self.count_txt = QLabel("")
        self.count_txt.setStyleSheet("font-weight: 600")
        gl.addWidget(self.count_txt)
        lay.addWidget(g)

        # what to do with them
        g = QGroupBox("Edit")
        gl = QVBoxLayout(g)
        self.actions = QButtonGroup(self)
        self.radio = {}
        for k, label in ACTION_LABELS.items():
            r = QRadioButton(label)
            self.radio[k] = r
            self.actions.addButton(r)
            if k == "classify":
                row = QHBoxLayout()
                row.addWidget(r)
                self.new_class = QComboBox()
                for c, name in CLASS_NAMES.items():
                    self.new_class.addItem(f"{c} – {name}", c)
                self.new_class.setCurrentIndex(list(CLASS_NAMES).index(7))
                self.new_class.setEnabled(False)
                r.toggled.connect(self.new_class.setEnabled)
                row.addWidget(self.new_class)
                row.addStretch(1)
                gl.addLayout(row)
            else:
                gl.addWidget(r)
        self.radio["cut"].setChecked(True)
        tip = QLabel("The edit is kept with the project (Undo takes it back) and the point cloud files are never "
                     "changed; File ▸ Export ▸ Point Cloud writes a copy with the edits. Set a class to keep the "
                     "points but out of the surface: class 7 (low point / noise) and 18 (high noise) are left out of "
                     "surfaces by default.")
        tip.setWordWrap(True)
        tip.setStyleSheet("color: palette(mid)")
        gl.addWidget(tip)
        self.actions.buttonToggled.connect(lambda *_: self._update_count())
        lay.addWidget(g)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Edit")
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self.task = CensusTask(self.jobs, selection)
        self.task.setAutoDelete(False)
        self.task.sig.progress.connect(self._progress)
        self.task.sig.done.connect(self._counted)
        self.task.sig.failed.connect(self._failed)
        _RUNNING.add(self.task)
        QThreadPool.globalInstance().start(self.task)

    # -- counting
    def _progress(self, msg, frac):
        self.status.setText(msg)
        self.bar.setValue(int(frac * 100))

    def _failed(self, msg):
        self.bar.hide()
        self.status.setText("Couldn't count the points: " + msg.split("\n")[0])

    def _counted(self, c):
        self.result_census = c
        self.bar.hide()
        self.status.setText(f"{c.inside:,} of {c.total:,} points are in the selection."
                            if c.inside else "No points in the selection.")
        self.classes.blockSignals(True)
        self.classes.clear()
        for cls, n in c.by_class.items():
            it = QTreeWidgetItem([str(cls), class_name(cls), f"{n:,}"])
            it.setData(0, Qt.UserRole, cls)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(0, Qt.Checked)
            it.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
            self.classes.addTopLevelItem(it)
        self.classes.blockSignals(False)
        if c.inside:
            lo, hi = c.zrange
            step = 10 ** math.floor(math.log10(max(hi - lo, 1e-3) / 20))
            for sb, v in ((self.zmin, lo), (self.zmax, hi)):
                sb.blockSignals(True)
                sb.setSingleStep(step)
                sb.setValue(v)
                sb.blockSignals(False)
            self.zmin.setToolTip(f"Points inside reach from {lo:,.2f} to {hi:,.2f}")
            self.zmax.setToolTip(self.zmin.toolTip())
        self._update_count()

    def _ticked(self):
        """Ticked classes, or None when all are (no class filter)."""
        if self.classes.topLevelItemCount() == 0:
            return None
        out, every = set(), True
        for i in range(self.classes.topLevelItemCount()):
            it = self.classes.topLevelItem(i)
            if it.checkState(0) == Qt.Checked:
                out.add(int(it.data(0, Qt.UserRole)))
            else:
                every = False
        return None if every else out

    def selection(self):
        return replace(self.base, zmin=self.zmin.value() if self.use_zmin.isChecked() else None,
                       zmax=self.zmax.value() if self.use_zmax.isChecked() else None, classes=self._ticked())

    def action(self) -> str:
        return next(k for k, r in self.radio.items() if r.isChecked())

    def _update_count(self):
        c = self.result_census
        if c is None:
            return
        s = self.selection()
        n = c.count(s.zmin, s.zmax, s.classes)
        if n is None:
            self.count_txt.setText("Selected: counted when the edit runs (too many points inside to count "
                                   "elevation limits ahead)")
            return
        act = self.action()
        after = {"cut": c.total - n, "crop": n, "classify": c.total}[act]
        self.count_txt.setText(f"Selected: {n:,} points  ·  {after:,} points will be left")

    def _accept(self):
        c = self.result_census
        if c is not None:
            s = self.selection()
            n = c.count(s.zmin, s.zmax, s.classes)
            if n == 0:
                QMessageBox.information(self, "Edit Points", "The selection holds no points: nothing to edit.")
                return
        self.accept()

    def values(self) -> dict:
        return {"selection": self.selection(), "action": self.action(),
                "new_class": int(self.new_class.currentData())}

    def done(self, r):  # noqa: D401 - Qt override: stop counting when the dialog closes
        self.task.stop = True
        super().done(r)
