"""The app's stored preferences (recent projects, units, window layout...).

Set VOLCALC_SETTINGS_DIR to keep them in an INI file in that folder instead of the user's normal settings
(the tests do this, so running them never touches your own recent-projects list or preferences)."""
from __future__ import annotations

import os

from PySide6.QtCore import QSettings


def settings() -> QSettings:
    folder = os.environ.get("VOLCALC_SETTINGS_DIR")
    if folder:
        os.makedirs(folder, exist_ok=True)
        return QSettings(os.path.join(folder, "VolCalc.ini"), QSettings.IniFormat)
    return QSettings("VolCalc", "VolCalc")
