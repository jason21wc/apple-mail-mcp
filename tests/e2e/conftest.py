"""Shared fixtures for the end-to-end tool tests."""

import pytest

from apple_mail_fast_mcp.security import rate_limiter


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    """Start every test with empty rate-limit windows.

    The suite calls more tools of one tier than that tier allows in a
    minute, so without this a test's result depends on which tests ran
    before it. The unit suite does the same.
    """
    rate_limiter.reset()
