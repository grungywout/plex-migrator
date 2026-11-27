"""Test package. Keeps test runs from writing recovery journals into the real ~/.local/state."""

import os
import tempfile

os.environ.setdefault("PLEX_MIGRATOR_STATE_DIR", tempfile.mkdtemp(prefix="pm-test-state-"))
