import os
from types import SimpleNamespace

import pytest

from companion import schwab
from companion.poller import Poller
from companion.store import Store
from companion.view import build_state, private_view


def test_shared_env_fills_blank_keys_but_keeps_set_ones(tmp_path, monkeypatch):
    shared = tmp_path / "shared.env"
    shared.write_text("SCHWAB_APP_KEY=shared-key\nSCHWAB_APP_SECRET=shared-secret\nSCHWAB_CALLBACK_URL=https://other\n")
    monkeypatch.setenv("SCHWAB_APP_KEY", "")                   # blank line copied from .env.example
    monkeypatch.delenv("SCHWAB_APP_SECRET", raising=False)
    monkeypatch.setenv("SCHWAB_CALLBACK_URL", "https://127.0.0.1")
    schwab._fill_from(shared)
    assert os.environ["SCHWAB_APP_KEY"] == "shared-key"
    assert os.environ["SCHWAB_APP_SECRET"] == "shared-secret"
    assert os.environ["SCHWAB_CALLBACK_URL"] == "https://127.0.0.1"   # our own value wins


ACCTS = [
    {"accountNumber": "11110001", "hashValue": "HASH_A"},
    {"accountNumber": "22220002", "hashValue": "HASH_B"},
    {"accountNumber": "33330003", "hashValue": "HASH_C"},
]


def test_select_account_defaults_to_first_when_unset(monkeypatch):
    monkeypatch.delenv("SCHWAB_ACCOUNT", raising=False)
    assert schwab.select_account(ACCTS)["hashValue"] == "HASH_A"


def test_select_account_matches_last4_full_number_and_hash(monkeypatch):
    monkeypatch.setenv("SCHWAB_ACCOUNT", "0002")
    assert schwab.select_account(ACCTS)["hashValue"] == "HASH_B"

    monkeypatch.setenv("SCHWAB_ACCOUNT", "3333-0003")
    assert schwab.select_account(ACCTS)["hashValue"] == "HASH_C"

    monkeypatch.setenv("SCHWAB_ACCOUNT", "HASH_B")
    assert schwab.select_account(ACCTS)["hashValue"] == "HASH_B"


def test_select_account_rejects_unknown_without_leaking_full_numbers(monkeypatch):
    monkeypatch.setenv("SCHWAB_ACCOUNT", "99999999")
    with pytest.raises(ValueError) as exc:
        schwab.select_account(ACCTS)
    msg = str(exc.value)
    assert "...9999" in msg
    assert "...0001" in msg and "...0002" in msg
    assert "11110001" not in msg and "22220002" not in msg and "99999999" not in msg


def test_select_account_rejects_ambiguous_last4(monkeypatch):
    dups = [
        {"accountNumber": "11110001", "hashValue": "HASH_A"},
        {"accountNumber": "99990001", "hashValue": "HASH_D"},
    ]
    monkeypatch.setenv("SCHWAB_ACCOUNT", "0001")
    with pytest.raises(ValueError, match="matched 2 accounts"):
        schwab.select_account(dups)


def test_poller_connect_selects_account_and_guards_db_mismatch(tmp_path, monkeypatch):
    class _FakeResp:
        status_code = 200
        content = b"[...]"
        def json(self): return ACCTS

    class _FakeClient:
        def linked_accounts(self): return _FakeResp()

    monkeypatch.setattr(schwab, "make_client", lambda: _FakeClient())
    store = Store(tmp_path / "companion.db")
    trader = SimpleNamespace(expected_hash=None)

    monkeypatch.setenv("SCHWAB_ACCOUNT", "0002")
    p1 = Poller(store=store)
    p1.trader = trader
    assert p1._connect() is True
    assert p1.account_hash == "HASH_B"
    assert trader.expected_hash == "HASH_B"
    assert store.get_setting("account_hash") == "HASH_B"

    # Switching SCHWAB_ACCOUNT against the same DB must refuse to connect and publish non-booting error
    monkeypatch.setenv("SCHWAB_ACCOUNT", "0003")
    trader2 = SimpleNamespace(expected_hash=None)
    p2 = Poller(store=store)
    p2.trader = trader2
    assert p2._connect() is False
    assert p2.client is None
    assert p2._fatal_account_error is True
    assert trader2.expected_hash is None
    assert "account mismatch" in p2.status
    p2._publish_status()
    assert "booting" not in p2.state


def test_store_upgrade_guard_checks_existing_snapshots_and_history(tmp_path):
    # Existing DB with snapshot from 11110001 but no account_hash setting yet
    s1 = Store(tmp_path / "snap.db")
    s1.save_positions({"securitiesAccount": {"accountNumber": "11110001", "positions": []}})
    assert s1.check_or_bind_account("HASH_B", "22220002") is not None   # different account refused
    assert s1.get_setting("account_hash") is None
    assert s1.check_or_bind_account("HASH_A", "11110001") is None       # same account seamlessly bound
    assert s1.get_setting("account_hash") == "HASH_A"

    # Existing DB with orders but no snapshot refuses rather than guessing
    s2 = Store(tmp_path / "orders.db")
    s2.save_orders([{"orderId": 1, "enteredTime": "2026-01-01T15:00:00Z", "status": "FILLED"}])
    assert s2.check_or_bind_account("HASH_A", "11110001") is not None


def test_trader_ensure_blocks_single_account_db_mismatch(tmp_path, monkeypatch):
    from companion.trading import Trader

    class _Resp:
        def raise_for_status(self): pass
        def json(self): return [{"accountNumber": "22220002", "hashValue": "HASH_B"}]

    class _Client:
        def linked_accounts(self): return _Resp()

    monkeypatch.setattr(schwab, "make_trading_client", lambda: _Client())
    store = Store(tmp_path / "mismatch.db")
    store.set_setting("account_hash", "HASH_A")
    t = Trader(store)
    with pytest.raises(RuntimeError, match="different Schwab account"):
        t._ensure()


def test_view_exposes_masked_account_and_private_view_hides_it():
    snap = build_state(
        account={"securitiesAccount": {"accountNumber": "11110001", "currentBalances": {}}},
        orders=[], txns=[], quotes={}, prev_session={}, freshness={},
        history_complete=True, orders_fresh=True, auth_hours_left=100.0,
    )
    assert snap["account"] == "...0001"
    assert "11110001" not in str(snap)
    assert private_view(snap)["account"] is None


def _poller_with(accts, tmp_path, monkeypatch):
    class _R:
        status_code = 200
        content = b"[...]"
        def json(self): return accts

    class _C:
        def linked_accounts(self): return _R()

    monkeypatch.setattr(schwab, "make_client", lambda: _C())
    return Poller(store=Store(tmp_path / "c.db"))


def test_account_number_is_named_only_with_several_accounts(tmp_path, monkeypatch):
    monkeypatch.delenv("SCHWAB_ACCOUNT", raising=False)
    (tmp_path / "1").mkdir()
    one = _poller_with(ACCTS[:1], tmp_path / "1", monkeypatch)
    assert one._connect() is True and one.linked_count == 1
    one.account = {"securitiesAccount": {"accountNumber": "11110001", "currentBalances": {}}}
    one._rebuild()
    assert one.state.get("account") is None
    (tmp_path / "3").mkdir()
    three = _poller_with(ACCTS, tmp_path / "3", monkeypatch)
    assert three._connect() is True and three.linked_count == 3
    three.account = {"securitiesAccount": {"accountNumber": "11110001", "currentBalances": {}}}
    three._rebuild()
    assert three.state.get("account") == "...0001"


def test_a_bad_account_list_is_retried_not_fatal(tmp_path, monkeypatch):
    monkeypatch.delenv("SCHWAB_ACCOUNT", raising=False)
    p = _poller_with([{"accountNumber": "11110001"}], tmp_path, monkeypatch)
    assert p._connect() is False
    assert p._fatal_account_error is False and p.client is None
