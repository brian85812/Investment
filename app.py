"""Root WSGI entrypoint serving the v2026.12-U10 Multi-Engine Dashboard.

Re-exports all legacy Scheme C symbols from `sc_legacy_app` for backwards
compatibility (`build_static.py`, `debug.py`, legacy unit tests) while binding
`app` to the Multi-Engine Flask application so both `gunicorn app:app` (Render UI
overrides) and `gunicorn multi_engine.app:app` (`Procfile`) serve v2026.12-U10.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT_DIR = str(Path(__file__).resolve().parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from sc_legacy_app import *  # noqa: F401, F403, E402
from sc_legacy_app import app as legacy_sc_app  # noqa: E402, F401

from multi_engine.app import _ensure_background_started, app as multi_engine_app  # noqa: E402

app = multi_engine_app

if __name__ == "__main__":
    _ensure_background_started()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
