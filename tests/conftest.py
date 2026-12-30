"""Shared test setup.

The spread fixtures use contracts that expire in November 2026, and the spread desk refuses
actions on an expired contract. So during tests its clock reads the fixtures' day (2026-11-03),
moved by whole days only: the time of day and every interval between calls stay real.
"""
import datetime as _dt

import pytest

FIXTURE_DAY = _dt.date(2026, 11, 3)


class _FixtureDay(_dt.datetime):
    @classmethod
    def now(cls, tz=None):
        real = _dt.datetime.now(tz)
        return real + _dt.timedelta(days=(FIXTURE_DAY - real.date()).days)


@pytest.fixture(autouse=True)
def _spread_desk_on_fixture_day(monkeypatch):
    try:
        from companion.spreads import spread_desk
    except ImportError:          # a build without the spreads package
        return
    monkeypatch.setattr(spread_desk, "datetime", _FixtureDay)


import os as _os

_os.environ.pop("SCHWAB_ACCOUNT", None)     # a developer's own setting never picks the tests' data file


@pytest.fixture(autouse=True)
def _no_real_account_choice(tmp_path, monkeypatch):
    """Tests never read or write the real data/account_choice.json (the header account menu's pick), and
    the many endpoint tests that predate the account token do not have to send it (tests/test_account_switch.py
    checks the token itself)."""
    from companion import schwab
    monkeypatch.setattr(schwab, "_choice_file", lambda: tmp_path / "account_choice.json")
    monkeypatch.setenv("EDGE_ACCOUNT_TOKEN_OPTIONAL", "1")
    monkeypatch.delenv("MAX_TRADE_LOSS", raising=False)  # a developer's .env never arms max loss during tests
