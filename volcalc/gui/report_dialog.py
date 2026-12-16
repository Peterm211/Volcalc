"""Create PDF Report dialog."""
from __future__ import annotations

from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout)

from ..report import ReportMeta
from .export_dialog import fill_scopes

SCOPES = (("all", "All computed volumes"), ("visible", "Visible volumes only"), ("selected", "Selected volumes"),
          ("all_sites", "All sites"))


class ReportDialog(QDialog):
    def __init__(self, meta: ReportMeta, scope: str = "all", n_selected: int = 0, n_sites: int = 1,
                 n_checkpoints: int = 0, contour_settings=None, contour_text: str = "", n_sections: int = 0,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle("Create PDF Report")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.title = QLineEdit(meta.title)
        self.site = QLineEdit(meta.site)
        self.site.setPlaceholderText("e.g. Highway garage, north yard")
        self.client = QLineEdit(meta.client)
        self.date = QLineEdit(meta.survey_date)
        self.date.setPlaceholderText("e.g. 2026-11-30")
        self.by = QLineEdit(meta.prepared_by)
        self.org = QLineEdit(meta.organization)
        self.logo = QLineEdit(meta.logo_path)
        self.logo.setPlaceholderText("optional PNG/JPG shown at the top right")
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_logo)
        logo_row = QHBoxLayout()
        logo_row.addWidget(self.logo, 1)
        logo_row.addWidget(browse)
        self._include_accuracy = meta.include_accuracy
        self.notes = QPlainTextEdit(meta.notes)
        self.notes.setPlaceholderText("Optional notes: equipment, ground checks, exclusions… (blank line = new paragraph)")
        self.notes.setFixedHeight(90)
        self.scope = QComboBox()
        fill_scopes(self.scope, scope, n_selected, SCOPES, n_sites)
        self.pages = QCheckBox("A page per volume (map, results, settings)")
        self.pages.setChecked(meta.include_volume_pages)
        self.view3d = QCheckBox("3D view on each volume page")
        self.view3d.setChecked(meta.include_3d)
        self.pages.toggled.connect(self.view3d.setEnabled)
        self.view3d.setEnabled(meta.include_volume_pages)
        self.accuracy = QCheckBox(f"Accuracy assessment ({n_checkpoints} surveyed points)" if n_checkpoints else
                                  "Accuracy assessment (no surveyed points loaded)")
        self.accuracy.setToolTip("Tools ▸ Accuracy Assessment: checkpoint residuals, RMSE and the ASPRS statement")
        self.accuracy.setChecked(meta.include_accuracy and n_checkpoints > 0)
        self.accuracy.setEnabled(n_checkpoints > 0)
        self._contour_settings = contour_settings
        self.contours = QCheckBox("Contours on the maps" + (f" ({contour_text})" if contour_text else ""))
        self.contours.setToolTip("Uses the settings from Tools ▸ Contours…; index contours are labelled")
        self.contours.setChecked(meta.contours is not None and contour_settings is not None)
        self.contours.setEnabled(contour_settings is not None)
        for label, w in (("Title", self.title), ("Location", self.site), ("Client", self.client),
                         ("Survey date", self.date), ("Prepared by", self.by), ("Organization", self.org)):
            form.addRow(label, w)
        form.addRow("Logo", logo_row)
        form.addRow("Notes", self.notes)
        form.addRow("Volumes", self.scope)
        form.addRow(self.pages)
        form.addRow(self.view3d)
        form.addRow(self.accuracy)
        self.sections = QCheckBox(f"Cross-sections ({n_sections})" if n_sections else
                                  "Cross-sections (none drawn — Tools ▸ Cross-Sections)")
        self.sections.setToolTip("A map of the section lines and a profile of each, with the volumes' bases")
        self.sections.setChecked(meta.include_sections and n_sections > 0)
        self.sections.setEnabled(n_sections > 0)
        self._include_sections = meta.include_sections
        form.addRow(self.sections)
        form.addRow(self.contours)
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Create PDF…")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _pick_logo(self):
        path, _ = QFileDialog.getOpenFileName(self, "Logo image", self.logo.text(), "Images (*.png *.jpg *.jpeg)")
        if path:
            self.logo.setText(path)

    def values(self) -> tuple[ReportMeta, str]:
        meta = ReportMeta(title=self.title.text().strip() or "Volume Report", site=self.site.text().strip(),
                          client=self.client.text().strip(), survey_date=self.date.text().strip(),
                          prepared_by=self.by.text().strip(), organization=self.org.text().strip(),
                          notes=self.notes.toPlainText(), logo_path=self.logo.text().strip(),
                          include_volume_pages=self.pages.isChecked(), include_3d=self.view3d.isChecked(),
                          include_sections=self.sections.isChecked() if self.sections.isEnabled()
                          else self._include_sections,
                          include_accuracy=self.accuracy.isChecked() if self.accuracy.isEnabled()
                          else self._include_accuracy,
                          contours=self._contour_settings if self.contours.isChecked() else None)
        return meta, self.scope.currentData()
