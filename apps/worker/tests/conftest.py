import sys
from pathlib import Path

# Run tests against the in-repo package without installing it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest


@pytest.fixture(autouse=True)
def _fresh_reliability(monkeypatch):
    """Every test starts with closed breakers and empty rate limits, and retries don't really sleep."""
    from worker import llm, reliability

    reliability.reset()
    monkeypatch.setattr(llm, "_hf_refused", set())
    monkeypatch.setattr(llm, "_hf_template_kwargs", True)
    monkeypatch.setattr(reliability, "_sleep", lambda s: None)
    yield
    reliability.reset()


@pytest.fixture(autouse=True)
def _no_real_keychain_or_metrics(monkeypatch):
    """Tests never read or write the OS keychain, and start with empty metrics."""
    from worker import keychain, metrics

    monkeypatch.setattr(keychain, "_backend", keychain.MemoryKeychain())
    metrics.reset()
    yield
    metrics.reset()
