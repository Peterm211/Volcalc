"""Keep the app's stored preferences (recent projects, units, ...) out of the user's own settings while the
tests run: everything goes to an INI file in a temporary folder."""
import os
import tempfile

_SETTINGS = tempfile.mkdtemp(prefix="volcalc-test-settings-")
os.environ["VOLCALC_SETTINGS_DIR"] = _SETTINGS


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _export_in_the_site_system(monkeypatch):
    """Exports ask which coordinate system to write in (a dialog): the tests keep the site's, unless a test
    replaces this."""
    try:
        import volcalc.gui.export_crs as ec
    except Exception:  # noqa: BLE001 - no Qt
        return
    monkeypatch.setattr(ec, "ask_export_crs", lambda *a, **k: (True, None))
