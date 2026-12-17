import os
import tempfile
from pathlib import Path

import pytest

# main creates a default ASGI app at import time. Keep it off the developer database.
_boot = tempfile.TemporaryDirectory()
os.environ["MOOD_DB_PATH"] = str(Path(_boot.name) / "bootstrap.sqlite3")
os.environ["MOOD_DB_BACKEND"] = "sqlite"



@pytest.fixture(autouse=True)
def central_account_service(monkeypatch):
    monkeypatch.setattr("nethub_status.read_account_status", lambda *args: {"active": True, "emailVerified": True})
