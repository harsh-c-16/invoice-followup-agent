import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.update(ENV_FILE="/nonexistent", AGENT_EMAIL="agent@test.local", AGENT_PASSWORD="x",
                  SMTP_HOST="localhost", GEMINI_API_KEY="x")

import pytest

from followup import config, db
from followup import web     # noqa: F401  (loads Flask before any test starts threads)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    c = db.connect()
    db.init(c)
    return c
