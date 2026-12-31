"""A small, non-modal window listing the jobs that are running: each with its step, a progress bar, the time it
has taken (and an estimate of what's left) and a Cancel button. The rest of the window stays usable for looking
around (pan, zoom, rotate); a job that changes the project locks editing until it's done or cancelled."""

from __future__ import annotations

import time
from typing import Callable, Optional

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget)

SHOW_AFTER_MS = 600  # quick jobs finish before the window appears


def _clock(s: float) -> str:
    s = int(round(s))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


class JobRow(QFrame):
    cancelRequested = Signal()

    def __init__(self, title: str, can_cancel: bool, parent=None):
        super().__init__(parent)
        self.t0 = time.monotonic()
        self.frac = 0.0
        self.cancelling = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(3)
        top = QHBoxLayout()
        self.title = QLabel(f"<b>{title}</b>")
        top.addWidget(self.title, 1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setVisible(can_cancel)
        self.cancel_btn.clicked.connect(self._cancel)
        top.addWidget(self.cancel_btn)
        lay.addLayout(top)
        self.step = QLabel("Starting…")
        self.step.setWordWrap(True)
        self.step.setMinimumWidth(320)
        lay.addWidget(self.step)
        row = QHBoxLayout()
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        row.addWidget(self.bar, 1)
        self.pct = QLabel("0 %")
        self.pct.setMinimumWidth(42)
        self.pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.pct)
        lay.addLayout(row)
        self.time = QLabel("")
        self.time.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.time)
        self.setFrameShape(QFrame.StyledPanel)

    def _cancel(self):
        if self.cancelling:
            return
        self.cancelling = True
        self.cancel_btn.setEnabled(False)
        self.step.setText("Cancelling…")
        self.cancelRequested.emit()

    def update_progress(self, msg: str, frac: Optional[float]):
        if self.cancelling:
            return
        if msg:
            self.step.setText(msg)
        if frac is None:  # no measure of progress: a busy bar
            self.bar.setRange(0, 0)
            self.pct.setText("")
            return
        if self.bar.maximum() == 0:
            self.bar.setRange(0, 1000)
        self.frac = max(0.0, min(1.0, float(frac)))
        self.bar.setValue(int(self.frac * 1000))
        self.pct.setText(f"{self.frac * 100:.0f} %")
        self.tick()

    def tick(self):
        el = time.monotonic() - self.t0
        txt = f"Elapsed {_clock(el)}"
        if 0.03 < self.frac < 1.0 and el > 3:
            txt += f" · about {_clock(el * (1 - self.frac) / self.frac)} left"
        self.time.setText(txt)


class ProgressWindow(QWidget):
    """Running jobs. add(key, title, cancel) → row; progress(key, msg, frac); finish(key)."""

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Tool | Qt.WindowTitleHint | Qt.CustomizeWindowHint)
        self.setWindowTitle("Working…")
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.rows: dict = {}
        self._cancel: dict = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        self.box = QVBoxLayout()
        lay.addLayout(self.box)
        self.note = QLabel("You can keep looking around (pan, zoom, rotate) while this runs.")
        self.note.setStyleSheet("color: palette(mid);")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        self._show_timer = QTimer(self)
        self._show_timer.setSingleShot(True)
        self._show_timer.timeout.connect(self._show)
        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(lambda: [r.tick() for r in self.rows.values()])

    def add(self, key, title: str, cancel: Optional[Callable[[], None]] = None, note: str = "") -> JobRow:
        self.finish(key)
        row = JobRow(title, cancel is not None, self)
        if cancel is not None:
            row.cancelRequested.connect(cancel)
        self.rows[key] = row
        self.box.addWidget(row)
        if note:
            self.note.setText(note)
        if not self.isVisible() and not self._show_timer.isActive():
            self._show_timer.start(SHOW_AFTER_MS)
        self._tick.start()
        return row

    def progress(self, key, msg: str, frac: Optional[float]):
        row = self.rows.get(key)
        if row is not None:
            row.update_progress(msg, frac)

    def finish(self, key):
        row = self.rows.pop(key, None)
        if row is not None:
            self.box.removeWidget(row)
            row.deleteLater()
        if not self.rows:
            self._show_timer.stop()
            self._tick.stop()
            self.hide()
        else:
            self.adjustSize()

    def running(self) -> list:
        return list(self.rows)

    def title_of(self, key) -> str:
        row = self.rows.get(key)
        return row.title.text().replace("<b>", "").replace("</b>", "") if row is not None else ""

    def _show(self):
        if not self.rows:
            return
        self.adjustSize()
        p = self.parentWidget()
        if p is not None:  # bottom-right corner of the main window, clear of the status bar
            g = p.frameGeometry()
            self.move(QPoint(g.right() - self.width() - 24, g.bottom() - self.height() - 56))
        self.show()
