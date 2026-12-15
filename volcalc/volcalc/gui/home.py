"""Home tab: start a project, reopen a recent one, and the user guide and changelog."""
from __future__ import annotations

import os
import re
import sys
from datetime import datetime
from typing import Optional

from PySide6.QtCore import QSettings, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog, QDialogButtonBox, QFrame, QHBoxLayout,
                               QHeaderView, QLabel, QMenu, QPushButton, QScrollArea, QTextBrowser, QTreeWidget,
                               QTreeWidgetItem, QVBoxLayout, QWidget)

from .. import __version__

DOC_PDF = "docs/VolCalc_Documentation.pdf"
CHANGELOG = "CHANGELOG.md"
STYLE = """
QLabel#title { font-size: 22pt; font-weight: 600; }
QLabel#h2 { font-size: 12.5pt; font-weight: 600; margin-top: 6px; }
QFrame#panel { border: 1px solid palette(mid); border-radius: 8px; background: palette(base); }
QPushButton#big { padding: 8px 14px; text-align: left; font-size: 10.5pt; }
"""


def resource(name: str) -> Optional[str]:
    """A file shipped with VolCalc (user guide, changelog): next to the package in a source checkout or editable
    install, or inside / beside the Windows program."""
    pkg = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # .../volcalc (the package)
    cands = [os.path.join(os.path.dirname(pkg), name), os.path.join(pkg, "resources", os.path.basename(name))]
    if getattr(sys, "frozen", False):
        cands += [os.path.join(getattr(sys, "_MEIPASS", ""), name),
                  os.path.join(os.path.dirname(sys.executable), name),
                  os.path.join(os.path.dirname(sys.executable), os.path.basename(name))]
    return next((c for c in cands if c and os.path.isfile(c)), None)


def latest_changes(text: str) -> tuple:
    """(heading, markdown) of the newest version in a changelog."""
    parts = re.split(r"(?m)^## ", text)
    for p in parts[1:]:
        head, _, body = p.partition("\n")
        if head.strip().startswith("["):
            return head.strip(), body.strip()
    return "", ""


def recent_projects() -> list:
    val = QSettings("VolCalc", "VolCalc").value("recent_projects", [])
    if isinstance(val, str):
        val = [val] if val else []
    return [p for p in (val or []) if isinstance(p, str) and p]


class ChangelogDialog(QDialog):
    def __init__(self, text: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("VolCalc — Changelog")
        self.resize(820, 720)
        lay = QVBoxLayout(self)
        view = QTextBrowser()
        view.setOpenExternalLinks(True)
        view.setMarkdown(text)
        lay.addWidget(view)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)


class HomePage(QWidget):
    newProject = Signal()
    openProject = Signal(str)  # "" = ask for a file
    openSurface = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(STYLE)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        main = QVBoxLayout(body)
        main.setContentsMargins(28, 22, 28, 22)

        # header
        head = QHBoxLayout()
        logo = QLabel()
        ico = os.path.join(os.path.dirname(__file__), "volcalc.png")
        if os.path.exists(ico):
            logo.setPixmap(QPixmap(ico).scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        head.addWidget(logo)
        tcol = QVBoxLayout()
        title = QLabel("VolCalc")
        title.setObjectName("title")
        tcol.addWidget(title)
        sub = QLabel(f"Version {__version__} · Stockpile and cut/fill volumes from LiDAR point clouds and DEMs")
        sub.setStyleSheet("color:#777;")
        tcol.addWidget(sub)
        head.addLayout(tcol, 1)
        main.addLayout(head)
        self.current = QLabel()
        self.current.setStyleSheet("color:#555;")
        self.current.setTextFormat(Qt.RichText)
        main.addWidget(self.current)

        cols = QHBoxLayout()
        cols.setSpacing(22)
        main.addLayout(cols, 1)

        # left: start + recent projects
        left = QVBoxLayout()
        cols.addLayout(left, 3)
        lbl = QLabel("Start")
        lbl.setObjectName("h2")
        left.addWidget(lbl)
        brow = QHBoxLayout()
        for text, tip, sig in (("New Project…", "Name the project and choose where it goes (Ctrl+N)", self.newProject),
                               ("Open Project…", "Open a .vcproj file (Ctrl+O)", None),
                               ("Open Point Cloud / DEM…", "LAS/LAZ or GeoTIFF; start measuring straight away "
                                                           "(Ctrl+Shift+O)", self.openSurface)):
            b = QPushButton(text)
            b.setObjectName("big")
            b.setToolTip(tip)
            if sig is None:
                b.clicked.connect(lambda: self.openProject.emit(""))
            else:
                b.clicked.connect(sig.emit)
            brow.addWidget(b)
        brow.addStretch(1)
        left.addLayout(brow)
        lbl = QLabel("Recent projects")
        lbl.setObjectName("h2")
        left.addWidget(lbl)
        self.recent = QTreeWidget()
        self.recent.setHeaderLabels(["Project", "Modified", "Folder"])
        self.recent.setRootIsDecorated(False)
        self.recent.setAlternatingRowColors(True)
        self.recent.setSelectionMode(QAbstractItemView.SingleSelection)
        h = self.recent.header()
        h.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        h.setStretchLastSection(True)
        self.recent.itemActivated.connect(lambda it, _c: self._open(it))
        self.recent.setContextMenuPolicy(Qt.CustomContextMenu)
        self.recent.customContextMenuRequested.connect(self._menu)
        self.recent.setMinimumHeight(220)
        left.addWidget(self.recent, 1)
        self.empty = QLabel("No recent projects yet — projects you save or open are listed here.")
        self.empty.setStyleSheet("color:#888;")
        left.addWidget(self.empty)
        hint = QLabel("Double-click to open · right-click for more")
        hint.setStyleSheet("color:#888;")
        left.addWidget(hint)

        # right: help + what's new
        right = QVBoxLayout()
        cols.addLayout(right, 2)
        lbl = QLabel("Help")
        lbl.setObjectName("h2")
        right.addWidget(lbl)
        self.doc_path = resource(DOC_PDF)
        self.changelog_path = resource(CHANGELOG)
        self.btn_doc = QPushButton("User guide (PDF)")
        self.btn_doc.setObjectName("big")
        self.btn_doc.clicked.connect(self.open_docs)
        self.btn_log = QPushButton("Changelog")
        self.btn_log.setObjectName("big")
        self.btn_log.clicked.connect(self.show_changelog)
        for b, path, what in ((self.btn_doc, self.doc_path, "user guide"),
                              (self.btn_log, self.changelog_path, "changelog")):
            b.setEnabled(path is not None)
            b.setToolTip(path or f"The {what} isn't included with this copy of VolCalc (it is in the source "
                                 "folder and the Windows program).")
        hb = QHBoxLayout()
        hb.addWidget(self.btn_doc)
        hb.addWidget(self.btn_log)
        hb.addStretch(1)
        right.addLayout(hb)
        self.whats_new_title = QLabel("What's new")
        self.whats_new_title.setObjectName("h2")
        right.addWidget(self.whats_new_title)
        self.whats_new = QTextBrowser()
        self.whats_new.setOpenExternalLinks(True)
        self.whats_new.setMinimumHeight(220)
        right.addWidget(self.whats_new, 1)
        self._fill_whats_new()
        self.refresh()

    # ------------------------------------------------------------------
    def _changelog_text(self) -> str:
        if not self.changelog_path:
            return ""
        try:
            with open(self.changelog_path, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def _fill_whats_new(self):
        head, body = latest_changes(self._changelog_text())
        if not body:
            self.whats_new_title.setVisible(False)
            self.whats_new.setVisible(False)
            return
        ver = head.split("]")[0].strip("[ ")
        self.whats_new_title.setText(f"What's new in {ver}")
        self.whats_new.setMarkdown(body)

    def open_docs(self):
        if self.doc_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.doc_path))

    def show_changelog(self):
        text = self._changelog_text()
        if text:
            ChangelogDialog(text, self).exec()

    def set_current(self, text: str):
        self.current.setText(text)
        self.current.setVisible(bool(text))

    def refresh(self):
        """Reload the recent projects (newest first as VolCalc keeps them; missing files greyed)."""
        self.recent.clear()
        for p in recent_projects():
            exists = os.path.isfile(p)
            mod = datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M") if exists else "not found"
            it = QTreeWidgetItem([os.path.splitext(os.path.basename(p))[0], mod, os.path.dirname(p)])
            it.setData(0, Qt.UserRole, p)
            it.setToolTip(0, p)
            it.setToolTip(2, os.path.dirname(p))
            if not exists:
                for c in range(3):
                    it.setForeground(c, self.palette().placeholderText())
            self.recent.addTopLevelItem(it)
        self.empty.setVisible(self.recent.topLevelItemCount() == 0)

    def _open(self, item):
        if item is not None:
            self.openProject.emit(item.data(0, Qt.UserRole))

    def _remove(self, path: str):
        rec = [p for p in recent_projects() if os.path.normcase(p) != os.path.normcase(path)]
        QSettings("VolCalc", "VolCalc").setValue("recent_projects", rec)
        self.refresh()

    def _menu(self, pos):
        item = self.recent.itemAt(pos)
        if item is None:
            return
        p = item.data(0, Qt.UserRole)
        m = QMenu(self)
        m.addAction("Open", lambda: self._open(item)).setEnabled(os.path.isfile(p))
        m.addAction("Show in folder",
                    lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(p)))).setEnabled(
            os.path.isdir(os.path.dirname(p)))
        m.addAction("Copy path", lambda: QApplication.clipboard().setText(p))
        m.addSeparator()
        m.addAction("Remove from list", lambda: self._remove(p))
        m.exec(self.recent.viewport().mapToGlobal(pos))
