"""In-process WebSocket routes share a stepped clock with their test client."""
from functools import partial
from itertools import count

import pytest

from app import main
from app.session import SessionManager
from app.settings import Settings


@pytest.fixture
def clocked_app(monkeypatch, tmp_path):
    now_ms = count(10_000).__next__
    monkeypatch.setattr(main, "SessionManager", partial(SessionManager, now_ms=now_ms))
    return main.create_app(Settings(diagnostics_directory=tmp_path))
