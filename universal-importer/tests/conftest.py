"""Test-only environment defaults.

``app.py`` reads security settings at import time and now defaults to auth ON.
The integration suite exercises the local/demo flow, so it explicitly opts out
of authentication and uses a fixed inbound-webhook secret. Production code is
not affected: these values are only set when running pytest.
"""

from __future__ import annotations

import os

os.environ.setdefault("UI_AUTH_ENABLED", "0")
os.environ.setdefault("UI_SECRET_KEY", "pytest-only-key-not-for-production")
os.environ.setdefault("UI_INCOMING_SECRET", "pytest-incoming-secret")
