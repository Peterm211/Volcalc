"""New Project / Save Project As dialog: name, location, an optional project folder holding every file the
project uses."""
from __future__ import annotations

import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QPushButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from ..project import PROJECT_EXT
from ..project_folder import free_space, human_size, safe_name
from .info import with_info


class ProjectDialog(QDialog):
    """mode: "new" (New Project: Create / Not now / Cancel) or "save" (Save Project As)."""
    LATER = 2  # exec() result for "Not now" (new project without saving it yet)

    def __init__(self, mode: str, name: str, location: str, files: list, make_folder: bool = True,
                 copy_data: bool = True, save_cache: bool = True, parent=None):
        super().__init__(parent)
        self.mode = mode
        self.files = files
        self.setWindowTitle("New Project" if mode == "new" else "Save Project As")
        self.setMinimumWidth(620)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.ed_name = QLineEdit(name)
        self.ed_name.setPlaceholderText("e.g. North yard 2026-12")
        form.addRow("Project name", self.ed_name)
        self.ed_loc = QLineEdit(location)
        b = QPushButton("Browse…")
        b.clicked.connect(self._browse)
        row = QHBoxLayout()
        row.addWidget(self.ed_loc, 1)
        row.addWidget(b)
        form.addRow("Location", row)
        lay.addLayout(form)

        self.chk_folder = QCheckBox("Create a project folder (recommended)")
        self.chk_folder.setChecked(make_folder)
        self.chk_folder.setToolTip("A folder named after the project, holding the project file, the processed "
                                   "surface and data/, exports/ and reports/ folders. Paths are stored relative to "
                                   "the project, so the whole folder can be moved, zipped or shared.")
        lay.addWidget(with_info(self.chk_folder, self.chk_folder.toolTip()))
        self.chk_copy = QCheckBox("Copy the project's data files into its data folder")
        self.chk_copy.setChecked(copy_data)
        self.chk_copy.setToolTip("Surfaces (with their world files, overviews and LAS indexes), orthophotos and the "
                                 "report logo are copied; the originals are not changed or moved.")
        lay.addWidget(with_info(self.chk_copy, self.chk_copy.toolTip()))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["File", "Used as", "Size"])
        self.tree.setRootIsDecorated(False)
        self.tree.setMaximumHeight(130)
        for f in files:
            extra = f" (+{len(f.sidecars)} companion file{'s' if len(f.sidecars) != 1 else ''})" if f.sidecars else ""
            it = QTreeWidgetItem([os.path.basename(f.path) + extra,
                                  f.label + (f" — {f.site}" if f.site and f.kind != "logo" else ""),
                                  human_size(f.size)])
            it.setToolTip(0, "\n".join(f.files))
            it.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
            self.tree.addTopLevelItem(it)
        for c in range(3):
            self.tree.resizeColumnToContents(c)
        lay.addWidget(self.tree)
        self.chk_cache = QCheckBox("Save the processed surface with the project (opens faster)")
        self.chk_cache.setChecked(save_cache)
        lay.addWidget(with_info(self.chk_cache, "Saves the gridded surface (a .vccache file) next to the project, so "
                                "it opens in seconds instead of re-reading the point cloud. It is rebuilt "
                                "automatically if the source file or the processing settings change."))
        self.preview = QLabel()
        self.preview.setWordWrap(True)
        self.preview.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.preview.setStyleSheet("color:#555;")
        lay.addWidget(self.preview)

        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.btn_ok = bb.addButton("Create" if mode == "new" else "Save", QDialogButtonBox.AcceptRole)
        self.btn_ok.setDefault(True)
        if mode == "new":
            later = bb.addButton("Not now", QDialogButtonBox.ResetRole)
            later.setToolTip("Start the new project without saving it yet (File ▸ Save Project later)")
            later.clicked.connect(lambda: self.done(self.LATER))
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        for w in (self.ed_name, self.ed_loc):
            w.textChanged.connect(self._update)
        for c in (self.chk_folder, self.chk_copy):
            c.toggled.connect(self._update)
        self._update()

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Location", self.ed_loc.text() or os.path.expanduser("~"))
        if d:
            self.ed_loc.setText(d)

    # ------------------------------------------------------------------ results
    def name(self) -> str:
        n = self.ed_name.text().strip()
        if n.lower().endswith(PROJECT_EXT):
            n = n[: -len(PROJECT_EXT)]
        return n

    def folder(self) -> str:
        """Folder the project file goes in."""
        loc = os.path.abspath(os.path.expanduser(self.ed_loc.text().strip() or "."))
        return os.path.join(loc, safe_name(self.name())) if self.chk_folder.isChecked() else loc

    def project_path(self) -> str:
        return os.path.join(self.folder(), safe_name(self.name()) + PROJECT_EXT)

    def make_folder(self) -> bool:
        return self.chk_folder.isChecked()

    def copy_data(self) -> bool:
        return self.chk_folder.isChecked() and self.chk_copy.isChecked() and bool(self.files)

    def save_cache(self) -> bool:
        return self.chk_cache.isChecked()

    # ------------------------------------------------------------------
    def _update(self):
        folder_on = self.chk_folder.isChecked()
        self.chk_copy.setEnabled(folder_on and bool(self.files))
        self.tree.setEnabled(self.chk_copy.isEnabled() and self.chk_copy.isChecked())
        if not self.files:
            self.chk_copy.setText("Copy the project's data files into its data folder (no data files yet)")
        ok = bool(self.name()) and bool(self.ed_loc.text().strip())
        self.btn_ok.setEnabled(ok)
        if not ok:
            self.preview.setText("Enter a name and a location.")
            return
        lines = [f"Project file: <b>{self.project_path()}</b>"]
        if folder_on:
            lines.append("Folders: data · exports · reports")
            if self.copy_data():
                size = sum(f.size for f in self.files)
                free = free_space(self.folder())
                lines.append(f"Copies {len(self.files)} data file{'s' if len(self.files) != 1 else ''}, "
                             f"{human_size(size)}" + (f" — <span style='color:#b00'>only {human_size(free)} free "
                                                       "on that drive</span>" if 0 <= free < size * 1.05 else ""))
        if os.path.exists(self.project_path()):
            lines.append("<span style='color:#b26a00'>A project with this name is already there and will be "
                         "replaced.</span>")
        self.preview.setText("<br>".join(lines))

    def _accept(self):
        if self.copy_data():
            size = sum(f.size for f in self.files)
            free = free_space(self.folder())
            if 0 <= free < size * 1.05:
                from PySide6.QtWidgets import QMessageBox

                if QMessageBox.question(self, "Not enough space",
                                        f"The data files need {human_size(size)} but only {human_size(free)} is free "
                                        "there. Continue anyway?") != QMessageBox.Yes:
                    return
        self.accept()
