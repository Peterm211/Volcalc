"""Keep the app's stored preferences (recent projects, units, ...) out of the user's own settings while the
tests run: everything goes to an INI file in a temporary folder."""
import os
import tempfile

_SETTINGS = tempfile.mkdtemp(prefix="volcalc-test-settings-")
os.environ["VOLCALC_SETTINGS_DIR"] = _SETTINGS
