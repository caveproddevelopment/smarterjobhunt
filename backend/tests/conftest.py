import sys

import pytest


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """Each test starts with no requests counted against the per-IP limits
    (web_guards keeps them in memory for the life of the process)."""
    guards = sys.modules.get("web_guards")
    if guards:
        guards._counts.clear()
    yield
