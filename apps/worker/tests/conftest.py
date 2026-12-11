import sys
from pathlib import Path

# Run tests against the in-repo package without installing it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest


@pytest.fixture(autouse=True)
def _fresh_reliability(monkeypatch):
    """Every test starts with closed breakers and empty rate limits, and retries don't really sleep."""
    from worker import reliability

    reliability.reset()
    monkeypatch.setattr(reliability, "_sleep", lambda s: None)
    yield
    reliability.reset()
