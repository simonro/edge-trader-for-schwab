"""Global per-trade max loss guard for intraday stocks and ETFs (companion/max_loss.py).

Tests exercise the public MaxLoss, Poller, Trader, DemoPoller, Store, and private_view APIs
against an isolated SQLite store and the fake Broker (no real Schwab calls).
"""
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from companion import demo as demo_mod
from companion import max_loss as ml_mod
from companion import poller as poller_mod
from companion import trading
from companion.app import DemoPoller
from companion.max_loss import (CONFIRM_GAP_MS, MaxLoss, configured_limit, epoch_ms, fmt_dollars,
                                fresh_stock_quote, limit_config, max_loss_price,
                                opened_today, recent_close_action, recent_exit_order, stock_open_pnl, today_et)
from companion.pnl import ET
from companion.poller import Poller
from companion.store import Store
from companion.trading import Trader
from companion.view import build_state, private_view
from tests.test_trading import Broker, JsonResp, Resp, _mu_oco


class _NowThread:
    def __init__(self, target, args, **kw):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def _today_iso(hour=10, minute=0, second=0, days_ago=0) -> str:
    d = datetime.fromisoformat(today_et()) - timedelta(days=days_ago)
    return datetime(d.year, d.month, d.day, hour, minute, second, tzinfo=ET).astimezone(timezone.utc).isoformat()


def _today_ago(minutes=10, seconds=0) -> str:
    """ISO timestamp guaranteed on today's ET session and strictly in the past (even near midnight)."""
    now_et = datetime.now(ET)
    midnight = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
    t = max(midnight + timedelta(seconds=1), now_et - timedelta(minutes=minutes, seconds=seconds))
    return t.astimezone(timezone.utc).isoformat()


def _poller(tmp_path, monkeypatch, limit="5000"):
    if limit is None:
        monkeypatch.delenv("MAX_TRADE_LOSS", raising=False)
    else:
        monkeypatch.setenv("MAX_TRADE_LOSS", str(limit))
    store = Store(tmp_path / "p.db")
    p = Poller(store)
    t = Trader(store)
    calls = []
    monkeypatch.setattr(t, "auto_max_loss", lambda *args: calls.append(args))
    p.trader = t
    monkeypatch.setattr(p, "_fresh", lambda name: True)
    monkeypatch.setattr(p, "_orders_fresh", lambda: True)
    monkeypatch.setattr(trading, "market_open", lambda now=None: True)
    monkeypatch.setattr(poller_mod.threading, "Thread", _NowThread)
    return p, calls


def _pos(symbol="BRVO", side="LONG", qty=1000, avg=100.0, asset="EQUITY", held="INTRADAY",
         opened=None, use_default_opened=True):
    if opened is None and use_default_opened:
        opened = _today_ago(10)
    return {"symbol": symbol, "side": side, "qty": qty, "avg_price": avg, "asset_type": asset,
            "held": held, "opened": opened}


def _quote_map(symbol, mark, quote_ms=None, realtime=True, bid=None, ask=None):
    qt = quote_ms if quote_ms is not None else time.time() * 1000
    b = round(mark - 0.01, 4) if bid is None else bid
    a = round(mark + 0.01, 4) if ask is None else ask
    return {symbol: {"realtime": realtime, "quote": {"mark": mark, "bidPrice": b, "askPrice": a, "quoteTime": qt}}}


def _broker_trader(tmp_path, monkeypatch, broker, mark, limit="5000", realtime=True, quote_ms=None,
                   bid=None, ask=None):
    monkeypatch.setenv("MAX_TRADE_LOSS", str(limit))
    t = Trader(Store(tmp_path / "t.db"))
    t._client, t._hash = broker, "H" * 64
    t.arm(False)  # max loss guard works even when Entries are disarmed
    monkeypatch.setattr(trading, "market_open", lambda now=None: True)
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    qt = quote_ms if quote_ms is not None else time.time() * 1000
    b = round(mark - 0.01, 4) if bid is None else bid
    a = round(mark + 0.01, 4) if ask is None else ask
    monkeypatch.setattr(t, "quote", lambda sym, max_age=0: {
        "symbol": sym, "found": True, "mark": mark, "last": mark, "bid": b, "ask": a,
        "realtime": realtime, "quote_time": qt,
    })
    return t


# ---- config, formatting, math & quote validation -------------------------------------------

def test_config_formatting_and_safe_epoch_ms(monkeypatch):
    monkeypatch.delenv("MAX_TRADE_LOSS", raising=False)
    assert configured_limit() is None and limit_config() == (None, None)
    monkeypatch.setenv("MAX_TRADE_LOSS", "0")
    assert configured_limit() is None and limit_config() == (None, None)
    monkeypatch.setenv("MAX_TRADE_LOSS", "5000")
    assert configured_limit() == 5000.0 and limit_config() == (5000.0, None)
    monkeypatch.setenv("MAX_TRADE_LOSS", "125.50")
    assert configured_limit() == 125.5 and fmt_dollars(125.5) == "$125.50" and fmt_dollars(5000.0) == "$5,000"
    for bad in ("-100", "abc", "nan", "inf", "$5,000"):
        monkeypatch.setenv("MAX_TRADE_LOSS", bad)
        lim, err = limit_config()
        assert lim is None and err and bad in err
    # Unparseable or year-0001 timestamps return None cleanly (never OSError on Windows).
    assert epoch_ms("not-a-timestamp") is None
    assert epoch_ms("0001-01-01T00:00:00+00:00") is None
    assert epoch_ms("2026-12-21T15:00:00+0000") > 0
    # Strictly confirms opened is on today's ET session.
    assert opened_today(_today_ago(10), today_et()) is not None
    assert opened_today(_today_iso(10, 0, days_ago=1), today_et()) is None
    assert opened_today(None, today_et()) is None
    assert opened_today("bad-ts", today_et()) is None


def test_stock_open_pnl_trigger_price_and_fresh_mark():
    assert stock_open_pnl("LONG", 1000, 100.0, 95.0) == -5000.0
    assert stock_open_pnl("SHORT", 1000, 100.0, 105.0) == -5000.0
    assert stock_open_pnl("LONG", 0, 100.0, 95.0) is None
    assert max_loss_price("LONG", 1000, 100.0, 5000.0) == 95.0
    assert max_loss_price("SHORT", 1000, 100.0, 5000.0) == 105.0
    assert max_loss_price("LONG", 100, 20.0, 5000.0) is None     # unreachable below $0
    assert max_loss_price("SHORT", 100, 20.0, 5000.0) == 70.0    # reachable on a short

    now_ms = 1_700_000_000_000.0
    qt = str(int(now_ms - 1_000))
    mark = lambda *a: fresh_stock_quote(*a)[0]
    assert mark(95.0, 94.99, 95.01, qt, True, now_ms) == 95.0          # string quoteTime ok
    assert mark(95.0, 94.99, 95.01, None, True, now_ms) is None        # missing quoteTime
    assert mark(50.0, 0.01, 100.0, qt, True, now_ms) is None           # wide stub spread
    assert mark(95.0, 96.0, 95.0, qt, True, now_ms) is None            # crossed book
    assert mark(95.0, 0.0, 95.01, qt, True, now_ms) is None            # one-sided book
    assert mark(95.0, 94.99, 95.01, qt, False, now_ms) is None         # delayed
    assert fresh_stock_quote(95.0, 94.99, 95.01, qt, None, now_ms) == (None, None, "delayed quote")  # fail closed
    assert mark(95.0, 94.99, 95.01, qt, True, now_ms, now_ms) is None  # pre-entry
    assert mark(95.0, 94.99, 95.01, now_ms - 20_000, True, now_ms) is None  # stale
    assert fresh_stock_quote(95.0, 94.99, 95.01, now_ms + 10_000, True, now_ms) == (None, None, "quote clock skew")
    assert fresh_stock_quote(80.0, 100.0, 100.02, qt, True, now_ms) == (None, None, "mark outside bid/ask")
    assert fresh_stock_quote(87.0, 93.5, 106.5, qt, True, now_ms) == (None, None, "mark outside bid/ask")
    assert fresh_stock_quote(0.19, 0.20, 0.2002, qt, True, now_ms) == (None, None, "mark outside bid/ask")


# ---- feature OFF, persistence, startup recovery & dismissal isolation ----------------------

def test_feature_off_changes_nothing(tmp_path, monkeypatch):
    p, calls = _poller(tmp_path, monkeypatch, limit=None)
    st = {"positions": [_pos("BRVO", "LONG", 1000, 100.0)], "trading": p.trader.status()}
    p.quotes = _quote_map("BRVO", 80.0)
    p._max_loss(st)
    assert calls == []
    assert "max_loss" not in st["positions"][0]
    assert st["trading"]["max_trade_loss"] is None
    assert st["trading"]["max_trade_loss_error"] is None
    assert st["trading"]["max_loss_paused"] is None


def test_invalid_limit_surfaces_error_in_status(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_TRADE_LOSS", "not-a-number")
    t = Trader(Store(tmp_path / "bad.db"))
    st = t.status()
    assert st["max_trade_loss"] is None
    assert "not-a-number" in st["max_trade_loss_error"]


def test_startup_recovers_stranded_sending_to_check_and_dismiss_never_clears_unresolved_close(tmp_path):
    store = Store(tmp_path / "m.db")
    ml1 = MaxLoss(store)
    opened = _today_ago(10)
    tkey = f"BRVO|LONG|{opened}"
    assert ml1.claim(tkey, "2026-12-20", "BRVO", "LONG", opened, "crash mid-send")
    # Account switch must refuse while a max-loss close is SENDING.
    busy, _ = store.pending_duties()
    assert any("BRVO" in b and "max-loss" in b for b in busy)

    # Simulated restart next morning: stranded SENDING recovers to CHECK under today's ET day.
    ml2 = MaxLoss(store)
    row = ml2.get(tkey)
    assert row["state"] == "CHECK" and row["day"] == today_et()
    assert any(a["kind"] == "max_loss" and a["status"] == "CHECK" for a in store.actions_since("2000"))

    # Separate real unresolved close on the same symbol must NOT be cleared by dismissing max_loss.
    trader = Trader(store)
    store.log_action("close", "BRVO", None, "UNKNOWN", "separate manual close unclear")
    assert "BRVO" in trader.unresolved_symbols()
    assert ml2.dismiss(tkey) is True
    assert ml2.get(tkey)["state"] == "DISMISSED"
    assert "BRVO" in trader.unresolved_symbols(), "dismissing max_loss must never clear a broker unresolved close"
    assert not ml2.claim(tkey, today_et(), "BRVO", "LONG", opened, "retry")

    # CHECK rows from an earlier session stay visible until dismissed or resolved.
    old_key = "OLDX|LONG|2026-12-01T15:00:00+00:00"
    assert ml2.claim(old_key, "2026-12-01", "OLDX", "LONG", "2026-12-01T15:00:00+00:00", "old breach")
    ml2.finish(old_key, "OLDX", "CHECK", "verify in thinkorswim")
    assert any(a["key"] == old_key for a in ml2.alerts(set()))
    assert ml2.dismiss(old_key) is True
    assert not any(a["key"] == old_key for a in ml2.alerts(set()))


# ---- poller detection, two-quote confirm, pause UI & strict today check --------------------

def test_poller_requires_two_distinct_quotes_one_second_apart_and_rearms_on_reopen(tmp_path, monkeypatch):
    p, calls = _poller(tmp_path, monkeypatch, limit="5000")
    opened = _today_ago(10)
    tkey = f"BRVO|LONG|{opened}"
    base_ms = time.time() * 1000 - 10_000
    mono = [100.0]
    monkeypatch.setattr(ml_mod.time, "monotonic", lambda: mono[0])

    # Above trigger -> ARMED, no call.
    st = {"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)], "trading": {"unresolved": []}}
    p.quotes = _quote_map("BRVO", 95.01, quote_ms=base_ms)
    p._max_loss(st)
    assert calls == []
    assert st["positions"][0]["max_loss"] == {
        "key": tkey, "limit": 5000.0, "trigger": 95.0, "state": "ARMED", "detail": None,
    }

    # Single bad print -> does NOT trigger; same quoteTime polled repeatedly -> still waits.
    p.quotes = _quote_map("BRVO", 94.90, quote_ms=base_ms + 100)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    assert calls == []

    # Bounce resets confirmation count.
    p.quotes = _quote_map("BRVO", 95.20, quote_ms=base_ms + 500)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    assert calls == []

    # New breach: 2nd quote only 500ms later -> still waits; 1,000ms later -> triggers once.
    p.quotes = _quote_map("BRVO", 94.90, quote_ms=base_ms + 1_000)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    assert calls == []
    mono[0] += 0.5
    p.quotes = _quote_map("BRVO", 94.85, quote_ms=base_ms + 1_500)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    assert calls == []
    mono[0] += 0.6
    p.quotes = _quote_map("BRVO", 94.80, quote_ms=base_ms + 1_000 + CONFIRM_GAP_MS)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    assert len(calls) == 1 and calls[0][:3] == (tkey, "BRVO", "LONG")

    # Second poll on same trade does not re-fire; a later trade today (new opened) DOES fire after 2 quotes.
    p.quotes = _quote_map("BRVO", 94.00, quote_ms=base_ms + 4_000)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 100.0, opened=opened)]})
    assert len(calls) == 1
    reopen = _today_ago(5)
    p.quotes = _quote_map("BRVO", 90.00, quote_ms=base_ms + 5_000)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 96.0, opened=reopen)]})
    assert len(calls) == 1
    p.quotes = _quote_map("BRVO", 89.90, quote_ms=base_ms + 6_200)
    p._max_loss({"positions": [_pos("BRVO", "LONG", 1000, 96.0, opened=reopen)]})
    assert len(calls) == 2


def test_poller_strictly_requires_today_opened_and_skips_non_intraday_stocks(tmp_path, monkeypatch):
    p, calls = _poller(tmp_path, monkeypatch, limit="1000")
    now_ms = time.time() * 1000
    old_opened = _today_iso(10, 0, days_ago=14)
    positions = [
        _pos("BRVO  261221C00100000", "LONG", 10, 5.0, asset="OPTION", held="INTRADAY"),
        _pos("/ES", "LONG", 2, 5000.0, asset="FUTURE", held="INTRADAY"),
        _pos("CARR", "LONG", 1000, 100.0, asset="EQUITY", held="CARRIED"),
        _pos("MIXD", "LONG", 1000, 100.0, asset="EQUITY", held="MIXED"),
        _pos("OLD1", "LONG", 1000, 100.0, asset="EQUITY", held="INTRADAY", opened=old_opened),
        _pos("NOOP", "LONG", 1000, 100.0, asset="EQUITY", held="INTRADAY", opened=None, use_default_opened=False),
        _pos("BADT", "LONG", 1000, 100.0, asset="EQUITY", held="INTRADAY", opened="corrupt-date"),
        _pos("GOOD", "LONG", 1000, 100.0, asset="EQUITY", held="INTRADAY"),
    ]
    p.quotes = {
        pos["symbol"]: {"realtime": True, "quote": {
            "mark": 95.0, "bidPrice": 94.99, "askPrice": 95.01, "quoteTime": now_ms,
        }} for pos in positions
    }
    st = {"positions": positions, "trading": {"unresolved": []}}
    p._max_loss(st)
    p.quotes = {
        pos["symbol"]: {"realtime": True, "quote": {
            "mark": 94.9, "bidPrice": 94.89, "askPrice": 94.91, "quoteTime": now_ms + 1_500,
        }} for pos in positions
    }
    p._max_loss(st)
    assert [c[1] for c in calls] == ["GOOD"]
    assert all("max_loss" not in pos for pos in st["positions"][:4])
    # Non-today, missing, or corrupt open time all show PAUSED and never trigger.
    assert st["positions"][4]["max_loss"]["state"] == "PAUSED"
    assert st["positions"][4]["max_loss"]["detail"] == "open time not from today"
    assert st["positions"][5]["max_loss"]["state"] == "PAUSED"
    assert "today" in st["positions"][5]["max_loss"]["detail"]
    assert st["positions"][6]["max_loss"]["state"] == "PAUSED"


def test_poller_reports_paused_states_for_delayed_closed_cooldown_and_unresolved(tmp_path, monkeypatch):
    p, calls = _poller(tmp_path, monkeypatch, limit="5000")
    opened = _today_ago(10)
    now_ms = time.time() * 1000

    # 1. Missing/delayed realtime flag -> PAUSED.
    st = {"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}}
    p.quotes = _quote_map("BRVO", 90.0, quote_ms=now_ms, realtime=None)
    p._max_loss(st)
    assert st["positions"][0]["max_loss"]["state"] == "PAUSED" and st["positions"][0]["max_loss"]["detail"] == "delayed quote"

    # 2. Unclear order on symbol -> PAUSED.
    st2 = {"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": ["BRVO"]}}
    p.quotes = _quote_map("BRVO", 90.0, quote_ms=now_ms, realtime=True)
    p._max_loss(st2)
    assert st2["positions"][0]["max_loss"]["state"] == "PAUSED"
    assert "unclear" in st2["positions"][0]["max_loss"]["detail"]

    # 3. 429 cooldown -> global paused.
    p.cooldown_left = lambda: 15.0
    st3 = {"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}}
    p._max_loss(st3)
    assert st3["trading"]["max_loss_paused"] == "Schwab 429 pause"
    assert st3["positions"][0]["max_loss"]["state"] == "PAUSED"

    # 4. Market closed -> global paused.
    p.cooldown_left = lambda: 0.0
    monkeypatch.setattr(trading, "market_open", lambda now=None: False)
    st4 = {"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}}
    p._max_loss(st4)
    assert st4["trading"]["max_loss_paused"] == "market closed"
    assert st4["positions"][0]["max_loss"]["state"] == "PAUSED"

    # 5. Per-symbol pending fills live in view.py:build_state() strictly for today's equity fills
    #    (unrelated option/stock fills and >1-day-old GTC discrepancies never pause BRVO).
    monkeypatch.setattr(trading, "market_open", lambda now=None: True)
    now_iso_fill = datetime.now(timezone.utc).isoformat()
    old_iso_fill = _today_iso(10, 0, days_ago=21)
    orders_sample = [
        {"orderId": 701, "status": "FILLED", "orderLegCollection": [
            {"legId": 1, "instruction": "BUY", "instrument": {"symbol": "OTHER", "assetType": "EQUITY"}}],
            "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
                {"legId": 1, "quantity": 100.0, "price": 50.0, "time": now_iso_fill}]}]},
        {"orderId": 702, "status": "FILLED", "orderLegCollection": [
            {"legId": 1, "instruction": "BUY_TO_OPEN", "instrument": {"symbol": "BRVO  261221C00100000", "assetType": "OPTION"}}],
            "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
                {"legId": 1, "quantity": 5.0, "price": 1.0, "time": now_iso_fill}]}]},
        {"orderId": 703, "status": "FILLED", "orderLegCollection": [
            {"legId": 1, "instruction": "BUY", "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
            "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
                {"legId": 1, "quantity": 100.0, "price": 100.0, "time": old_iso_fill}]}]},
    ]
    acct_sample = {"securitiesAccount": {"positions": [
        {"instrument": {"symbol": "BRVO", "assetType": "EQUITY"}, "longQuantity": 1000.0, "shortQuantity": 0.0, "averagePrice": 100.0},
        {"instrument": {"symbol": "OTHER", "assetType": "EQUITY"}, "longQuantity": 100.0, "shortQuantity": 0.0, "averagePrice": 50.0},
    ]}}
    built = build_state(account=acct_sample, orders=orders_sample, txns=[], quotes={}, prev_session={},
                        freshness={}, history_complete=True, orders_fresh=True, auth_hours_left=24.0)
    by_sym = {pos["symbol"]: pos for pos in built["positions"]}
    assert by_sym["BRVO"]["fills_pending"] is False
    assert by_sym["OTHER"]["fills_pending"] is True

    st5 = {"positions": [_pos("BRVO", opened=opened), {**_pos("OTHER", opened=opened), "fills_pending": True}],
           "trading": {"unresolved": []}}
    p._max_loss(st5)
    assert st5["trading"]["max_loss_paused"] is None
    assert st5["positions"][0]["max_loss"]["state"] == "ARMED"
    assert st5["positions"][1]["max_loss"]["state"] == "PAUSED"
    assert st5["positions"][1]["max_loss"]["detail"] == "fills catching up"
    st6 = {"positions": [{**_pos("BRVO", opened=opened), "ledger": "MISMATCH"}], "trading": {"unresolved": []}}
    p._max_loss(st6)
    assert st6["positions"][0]["max_loss"]["state"] == "PAUSED"
    assert st6["positions"][0]["max_loss"]["detail"] == "fills catching up"
    # 6. Missing averagePrice shows PAUSED, never ARMED.
    st7 = {"positions": [_pos("BRVO", avg=0.0, opened=opened)], "trading": {"unresolved": []}}
    p._max_loss(st7)
    assert st7["positions"][0]["max_loss"]["state"] == "PAUSED"
    assert st7["positions"][0]["max_loss"]["detail"] == "missing average price"
    assert calls == []


def test_finish_and_release_tolerate_transient_sqlite_lock(tmp_path, monkeypatch):
    store = Store(tmp_path / "lock.db")
    ml = MaxLoss(store)
    opened = _today_ago(10)
    k1 = f"LOCK|LONG|{opened}"
    assert ml.claim(k1, today_et(), "LOCK", "LONG", opened, "breach")
    orig_update, orig_del = ml._update_state, ml._delete_sending
    fail = [True]

    def flaky_update(*a, **kw):
        if fail[0]:
            raise sqlite3.OperationalError("database is locked")
        return orig_update(*a, **kw)

    monkeypatch.setattr(ml, "_update_state", flaky_update)
    res = ml.finish(k1, "LOCK", "DONE", "closed", order_id=42, ok=True)
    assert res["ok"] and res["state"] == "DONE"
    assert ml.get(k1)["state"] == "SENDING"
    fail[0] = False
    store.flush_late()
    assert ml.get(k1)["state"] == "DONE" and ml.get(k1)["order_id"] == 42

    k2 = f"RELK|LONG|{opened}"
    assert ml.claim(k2, today_et(), "RELK", "LONG", opened, "bounce")
    fail[0] = True

    def flaky_del(*a, **kw):
        if fail[0]:
            raise sqlite3.OperationalError("database is locked")
        return orig_del(*a, **kw)

    monkeypatch.setattr(ml, "_delete_sending", flaky_del)
    assert ml.release(k2, count_failure=False)["state"] == "RELEASED"
    assert ml.get(k2)["state"] == "SENDING"
    fail[0] = False
    store.flush_late()
    assert ml.get(k2) is None

    # Resolve clicked while the SENDING->CHECK write is still queued: it lands after it, so no zombie CHECK.
    k3 = f"RESQ|LONG|{opened}"
    assert ml.claim(k3, today_et(), "RESQ", "LONG", opened, "timeout")
    fail[0] = True
    ml.finish(k3, "RESQ", "CHECK", "timeout mid-send")
    ml.resolve_checks("RESQ")
    assert ml.get(k3)["state"] == "SENDING"
    fail[0] = False
    store.flush_late()
    assert ml.get(k3)["state"] == "DISMISSED"


# ---- end-to-end Trader.auto_max_loss adversarial race & safety tests -----------------------

def test_auto_max_loss_liquidates_short_cancels_leftovers_and_reads_positions_once_before_send(tmp_path, monkeypatch):
    broker = Broker([_mu_oco()], position=("MXR", -57.0, "EQUITY"), auto_cancel=False)
    broker.avg = 900.0
    acct_calls_before_place = []
    orig_acct = broker.account_details
    broker.account_details = lambda _h, fields=None: (acct_calls_before_place.append(len(broker.placed)), orig_acct(_h, fields))[1]

    t = _broker_trader(tmp_path, monkeypatch, broker, mark=990.0, limit="5000")
    opened = _today_ago(10)
    tkey = f"MXR|SHORT|{opened}"
    assert t.max_loss.claim(tkey, today_et(), "MXR", "SHORT", opened, "breach")

    res = t.auto_max_loss(tkey, "MXR", "SHORT", [_mu_oco()], set())
    assert res["ok"] and res["state"] == "DONE" and broker.qty == 0
    assert acct_calls_before_place.count(0) == 1
    (order,) = broker.placed
    assert order["orderType"] == "MARKET"
    assert order["orderLegCollection"][0]["instruction"] == "BUY_TO_COVER"
    assert order["orderLegCollection"][0]["instrument"]["assetType"] == "EQUITY"
    assert broker.cancelled
    act = next(a for a in t.store.actions_since("2000") if a["kind"] == "max_loss")
    assert act["status"] == "DONE" and not act["detail"].startswith("[")


def test_auto_max_loss_prevents_double_sell_on_lagging_position(tmp_path, monkeypatch):
    opened = _today_ago(10)
    now_iso_fill = datetime.now(timezone.utc).isoformat()
    # 1. Schwab stop just FILLED in /orders while /accounts still reports LONG 1000 -> hold off, no sell.
    filled_stop = {
        "orderId": 501, "status": "FILLED", "orderType": "STOP", "filledQuantity": 1000.0,
        "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
        "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
            {"quantity": 1000.0, "price": 95.0, "time": now_iso_fill}]}],
    }
    b1 = Broker([filled_stop], position=("BRVO", 1000.0, "EQUITY"))
    b1.avg = 100.0
    t1 = _broker_trader(tmp_path / "d1", monkeypatch, b1, mark=90.0, limit="5000")
    k1 = f"BRVO|LONG|{opened}"
    assert t1.max_loss.claim(k1, today_et(), "BRVO", "LONG", opened, "breach")
    r1 = t1.auto_max_loss(k1, "BRVO", "LONG", [], set())
    assert r1["state"] == "HELD_OFF" and b1.placed == []

    # 2. Recent manual Close action while /accounts still reports LONG 1000 -> hold off, not short 1000.
    b2 = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    b2.avg = 100.0
    t2 = _broker_trader(tmp_path / "d2", monkeypatch, b2, mark=90.0, limit="5000")
    t2.store.log_action("close", "BRVO", 777, "FILLED", "SELL 1000 @ 95.00")
    assert t2.max_loss.claim(k1, today_et(), "BRVO", "LONG", opened, "breach")
    r2 = t2.auto_max_loss(k1, "BRVO", "LONG", [], set())
    assert r2["state"] == "HELD_OFF" and b2.placed == []

    # 3. Stop filled on an EARLIER trade (before `opened`) does NOT block closing the new trade.
    old_stop = {
        **filled_stop,
        "orderId": 499,
        "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
            {"quantity": 1000.0, "price": 99.0, "time": _today_ago(20)}]}],
    }
    b3 = Broker([old_stop], position=("BRVO", 1000.0, "EQUITY"))
    b3.avg = 100.0
    t3 = _broker_trader(tmp_path / "d3", monkeypatch, b3, mark=90.0, limit="5000")
    assert t3.max_loss.claim(k1, today_et(), "BRVO", "LONG", opened, "breach")
    r3 = t3.auto_max_loss(k1, "BRVO", "LONG", [], set())
    assert r3["ok"] and r3["state"] == "DONE" and b3.qty == 0

    # 4. Recent manual partial action while /accounts and /orders lag -> hold off, no oversell.
    b4 = Broker([], position=("BRVO", 200.0, "EQUITY"))
    b4.avg = 100.0
    t4 = _broker_trader(tmp_path / "d4", monkeypatch, b4, mark=70.0, limit="5000")
    t4.store.log_action("partial", "BRVO", 778, "FILLED", "SELL 100 @ 75.00")
    assert t4.max_loss.claim(k1, today_et(), "BRVO", "LONG", opened, "breach")
    assert t4.auto_max_loss(k1, "BRVO", "LONG", [], set())["state"] == "HELD_OFF" and b4.placed == []

    # 5. Timestamp-less FILLED exit holds off for 30s, then stops looping HELD_OFF forever.
    no_ts_stop = {
        "orderId": 505, "status": "FILLED", "orderType": "STOP", "filledQuantity": 1000.0,
        "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
    }
    seen = {}
    assert recent_exit_order([no_ts_stop], "BRVO", "LONG", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=100.0) is not None
    assert recent_exit_order([no_ts_stop], "BRVO", "LONG", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=131.0) is None
    no_ts_partial_limit = {
        "orderId": 506, "status": "WORKING", "orderType": "LIMIT", "filledQuantity": 50.0,
        "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
    }
    assert recent_exit_order([no_ts_partial_limit], "BRVO", "LONG", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=200.0) is not None
    assert recent_exit_order([no_ts_partial_limit], "BRVO", "LONG", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=231.0) is None
    # Timestamp-less order missing orderId still caps at 30s; bare LONG BUY entry never blocks a SHORT.
    no_id_stop = {"status": "FILLED", "orderType": "STOP", "filledQuantity": 100.0,
                  "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                          "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}]}
    assert recent_exit_order([no_id_stop], "BRVO", "LONG", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=300.0) is not None
    assert recent_exit_order([no_id_stop], "BRVO", "LONG", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=331.0) is None
    bare_long_buy = {"orderId": 507, "status": "FILLED", "orderType": "LIMIT", "filledQuantity": 100.0,
                     "orderLegCollection": [{"instruction": "BUY",
                                             "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}]}
    assert recent_exit_order([bare_long_buy], "BRVO", "SHORT", epoch_ms(opened), time.time() * 1000,
                             seen_filled=seen, now_mono=400.0) is None


def test_auto_max_loss_refused_and_429_stop_loudly_and_leftover_shares_are_check(tmp_path, monkeypatch):
    opened = _today_ago(10)
    k = f"BRVO|LONG|{opened}"
    stop_order = {
        "orderId": 301, "status": "WORKING", "orderType": "STOP", "quantity": 1000.0, "stopPrice": 94.0,
        "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
    }

    # 1. HTTP 400 -> permanent FAILED with explicit "guard is OFF"; stop untouched.
    b400 = Broker([stop_order.copy()], position=("BRVO", 1000.0, "EQUITY"))
    b400.avg = 100.0
    b400.place_order = lambda _h, order: Resp(400, text="bad order")
    t400 = _broker_trader(tmp_path / "r400", monkeypatch, b400, mark=90.0, limit="5000")
    assert t400.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res400 = t400.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res400["state"] == "FAILED" and "guard is OFF" in res400["message"]
    assert b400.orders[301]["status"] == "WORKING"
    assert not t400.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "retry")

    # 2. HTTP 429 on place_order -> permanent FAILED with explicit "guard is OFF"; stop untouched.
    b429 = Broker([stop_order.copy()], position=("BRVO", 1000.0, "EQUITY"))
    b429.avg = 100.0
    b429.place_order = lambda _h, order: Resp(429, text="throttled")
    t429 = _broker_trader(tmp_path / "r429", monkeypatch, b429, mark=90.0, limit="5000")
    assert t429.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res429 = t429.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res429["state"] == "FAILED" and "guard is OFF" in res429["message"]
    assert b429.orders[301]["status"] == "WORKING"

    # 3. 201 -> REJECTED (order was accepted by Schwab) -> permanent CHECK with explicit "guard is OFF".
    b_rej = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    b_rej.avg = 100.0
    def reject_place(_h, order):
        b_rej.orders[888] = {"orderId": 888, "status": "REJECTED", "filledQuantity": 0.0}
        return Resp(201, {"Location": ".../orders/888"})
    b_rej.place_order = reject_place
    t_rej = _broker_trader(tmp_path / "rrej", monkeypatch, b_rej, mark=90.0, limit="5000")
    assert t_rej.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res_rej = t_rej.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res_rej["state"] == "CHECK" and "guard is OFF" in res_rej["message"]

    # 5. FILLED status with lagged filledQuantity=0 -> CHECK (not misleading FAILED "was refused").
    b_f0 = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    b_f0.avg = 100.0
    def filled_zero_place(_h, order):
        b_f0.orders[889] = {"orderId": 889, "status": "FILLED", "filledQuantity": 0.0}
        return Resp(201, {"Location": ".../orders/889"})
    b_f0.place_order = filled_zero_place
    t_f0 = _broker_trader(tmp_path / "f0", monkeypatch, b_f0, mark=90.0, limit="5000")
    assert t_f0.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    assert t_f0.auto_max_loss(k, "BRVO", "LONG", [], set())["state"] == "CHECK"

    # 4. Leftover shares after fill (e.g. entry still filling) -> CHECK, NEVER DONE.
    b_left = Broker([], position=("BRVO", 1000.0, "EQUITY"), after_qty=500.0)
    b_left.avg = 100.0
    t_left = _broker_trader(tmp_path / "left", monkeypatch, b_left, mark=90.0, limit="5000")
    assert t_left.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res_left = t_left.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res_left["state"] == "CHECK" and "500" in res_left["message"]


def test_auto_max_loss_never_gives_up_on_pre_send_failures_or_unclear_order(tmp_path, monkeypatch):
    opened = _today_ago(10)
    k = f"MXR|LONG|{opened}"
    clock = [1000.0]
    monkeypatch.setattr(ml_mod.time, "monotonic", lambda: clock[0])

    # 1. 10 consecutive pre-send read failures keep watching and still close when Schwab recovers.
    broker = Broker([], position=("MXR", 1000.0, "EQUITY"))
    broker.avg = 100.0
    acct_calls = []
    orig_acct = broker.account_details
    def flaky_acct(_h, fields=None):
        acct_calls.append(1)
        if len(acct_calls) <= 10:
            raise RuntimeError("transient network error")
        return orig_acct(_h, fields)
    broker.account_details = flaky_acct
    t = _broker_trader(tmp_path / "retry", monkeypatch, broker, mark=90.0, limit="5000")
    for _ in range(10):
        assert t.max_loss.claim(k, today_et(), "MXR", "LONG", opened, "breach")
        res = t.auto_max_loss(k, "MXR", "LONG", [], set())
        assert res["state"] == "RELEASED" and t.max_loss.get(k) is None
        clock[0] += 60.0
    assert t.max_loss.claim(k, today_et(), "MXR", "LONG", opened, "breach")
    ok = t.auto_max_loss(k, "MXR", "LONG", [], set())
    assert ok["ok"] and ok["state"] == "DONE" and broker.qty == 0

    # 2. Unclear prior order (_blocked) releases instead of SKIPPED; closes once resolved.
    b2 = Broker([], position=("MXR", 1000.0, "EQUITY"))
    b2.avg = 100.0
    t2 = _broker_trader(tmp_path / "blk", monkeypatch, b2, mark=90.0, limit="5000")
    t2.store.log_action("partial", "MXR", 123, "UNKNOWN", "unclear partial")
    assert t2.max_loss.claim(k, today_et(), "MXR", "LONG", opened, "breach")
    r_blk = t2.auto_max_loss(k, "MXR", "LONG", [], set())
    assert r_blk["state"] == "RELEASED" and b2.placed == [] and t2.max_loss.get(k) is None
    clock[0] += 60.0
    t2.resolve_close("MXR")
    assert t2.max_loss.claim(k, today_et(), "MXR", "LONG", opened, "breach")
    assert t2.auto_max_loss(k, "MXR", "LONG", [], set())["state"] == "DONE" and b2.qty == 0


def test_auto_max_loss_rechecks_market_hours_and_opened_today_under_lock(tmp_path, monkeypatch):
    opened = _today_ago(10)
    k = f"BRVO|LONG|{opened}"
    broker = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    broker.avg = 100.0
    t = _broker_trader(tmp_path / "mkt", monkeypatch, broker, mark=90.0, limit="5000")

    # Market closes right after _send_lock is acquired (e.g. 3:59:55 -> 4:00:02).
    checks = [0]
    def closing_now(now=None):
        checks[0] += 1
        return checks[0] == 1
    monkeypatch.setattr(trading, "market_open", closing_now)
    assert t.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res = t.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res["state"] == "RELEASED" and broker.placed == []

    # Non-today opened timestamp passed directly to auto_max_loss never sends.
    monkeypatch.setattr(trading, "market_open", lambda now=None: True)
    old_opened = _today_iso(10, 0, days_ago=5)
    old_key = f"BRVO|LONG|{old_opened}"
    assert t.max_loss.claim(old_key, today_et(), "BRVO", "LONG", old_opened, "old")
    r_old = t.auto_max_loss(old_key, "BRVO", "LONG", [], set())
    assert r_old["state"] == "RELEASED" and broker.placed == []


def test_auto_max_loss_supports_etf_and_etf_covered_call_guard(tmp_path, monkeypatch):
    opened = _today_ago(10)
    broker = Broker([], position=("SYNT", 500.0, "COLLECTIVE_INVESTMENT"))
    broker.avg = 100.0
    t = _broker_trader(tmp_path / "etf1", monkeypatch, broker, mark=89.5, limit="5000")
    tkey = f"SYNT|LONG|{opened}"
    assert t.max_loss.claim(tkey, today_et(), "SYNT", "LONG", opened, "breach")
    res = t.auto_max_loss(tkey, "SYNT", "LONG", [], set())
    assert res["ok"] and res["state"] == "DONE" and broker.qty == 0
    assert broker.placed[0]["orderLegCollection"][0]["instrument"]["assetType"] == "EQUITY"

    short_call = {"instrument": {"symbol": "SYNT  261221C00110000", "assetType": "OPTION",
                                 "underlyingSymbol": "SYNT", "putCall": "CALL"},
                  "longQuantity": 0, "shortQuantity": 5}
    broker2 = Broker([], position=("SYNT", 500.0, "COLLECTIVE_INVESTMENT"), others=[short_call])
    broker2.avg = 100.0
    t2 = _broker_trader(tmp_path / "etf2", monkeypatch, broker2, mark=89.5, limit="5000")
    assert t2.max_loss.claim(tkey, today_et(), "SYNT", "LONG", opened, "breach")
    res2 = t2.auto_max_loss(tkey, "SYNT", "LONG", [], set())
    assert res2["state"] == "SKIPPED" and broker2.placed == [] and "guard is OFF" in res2["message"]


def test_auto_max_loss_5xx_flip_carried_and_demo(tmp_path, monkeypatch):
    opened = _today_ago(10)
    # 1. Carried position -> SKIPPED, nothing sent.
    broker_car = Broker([], position=("CARR", 1000.0, "EQUITY"))
    broker_car.avg = 100.0
    orig_acct = broker_car.account_details
    def carried_acct(_h, fields=None):
        data = orig_acct(_h, fields).json()
        data["securitiesAccount"]["positions"][0]["previousSessionLongQuantity"] = 1000.0
        return JsonResp(200, data)
    broker_car.account_details = carried_acct
    tc = _broker_trader(tmp_path / "car", monkeypatch, broker_car, mark=90.0, limit="5000")
    k_car = f"CARR|LONG|{opened}"
    assert tc.max_loss.claim(k_car, today_et(), "CARR", "LONG", opened, "breach")
    assert tc.auto_max_loss(k_car, "CARR", "LONG", [], set())["state"] == "SKIPPED" and broker_car.placed == []

    # 2. 5xx -> CHECK + unresolved_symbols; resolve_close clears BOTH so user isn't prompted twice.
    broker500 = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    broker500.avg = 100.0
    broker500.place_order = lambda _h, order: Resp(503, text="unavailable")
    t = _broker_trader(tmp_path / "s500", monkeypatch, broker500, mark=90.0, limit="5000")
    k_500 = f"BRVO|LONG|{opened}"
    assert t.max_loss.claim(k_500, today_et(), "BRVO", "LONG", opened, "breach")
    assert t.auto_max_loss(k_500, "BRVO", "LONG", [], set())["state"] == "CHECK"
    assert "BRVO" in t.unresolved_symbols() and t.status()["max_loss_checks"] == []
    t.resolve_close("BRVO")
    assert "BRVO" not in t.unresolved_symbols() and t.status()["max_loss_checks"] == []

    # 3. Post-fill flip -> CHECK surfaced in status()["max_loss_checks"] even after side flips; Dismiss clears it.
    broker_flip = Broker([], position=("FLIP", 1000.0, "EQUITY"), after_qty=-1000.0)
    broker_flip.avg = 100.0
    tf = _broker_trader(tmp_path / "flip", monkeypatch, broker_flip, mark=90.0, limit="5000")
    k_flip = f"FLIP|LONG|{opened}"
    assert tf.max_loss.claim(k_flip, today_et(), "FLIP", "LONG", opened, "breach")
    res_f = tf.auto_max_loss(k_flip, "FLIP", "LONG", [], set())
    assert res_f["state"] == "CHECK" and "WARNING" in res_f["message"]
    checks = tf.status()["max_loss_checks"]
    assert len(checks) == 1 and checks[0]["key"] == k_flip and checks[0]["symbol"] == "FLIP"
    assert tf.max_loss.dismiss(k_flip) is True and tf.status()["max_loss_checks"] == []

    # 4. Demo mode: DemoPoller shows visual trigger lines for screenshots as PAUSED ("demo mode") and never dispatches.
    monkeypatch.setattr(demo_mod, "_STARTED", datetime.fromisoformat(_today_iso(12, 0)))
    monkeypatch.setenv("MAX_TRADE_LOSS", "500")
    dp = DemoPoller.__new__(DemoPoller)
    dp.store = Store(tmp_path / "demo.db")
    dp.terminal, dp.orders_today = set(), {}
    dp.trader = Trader(dp.store)
    snap = dp.snapshot()
    nvda = next(p for p in snap["positions"] if p["symbol"] == "NVDA")
    msft = next(p for p in snap["positions"] if p["symbol"] == "MSFT")
    assert nvda["max_loss"]["trigger"] == round(nvda["avg_price"] - 500 / nvda["qty"], 4)
    assert nvda["max_loss"]["state"] == "PAUSED" and nvda["max_loss"]["detail"] == "demo mode"
    assert snap["trading"]["max_loss_paused"] == "demo mode"
    assert "max_loss" not in msft  # carried position stays untouched in demo too


def test_private_view_filters_hidden_max_loss_checks_and_done():
    snap = {
        "positions": [_pos("BRVO", held="INTRADAY"), _pos("CARR", held="CARRIED")],
        "trading": {
            "unresolved": ["BRVO", "CARR", "CLSD"],
            "max_loss_checks": [{"key": "k1", "symbol": "BRVO", "detail": "ok"},
                                {"key": "k2", "symbol": "CARR", "detail": "hidden"},
                                {"key": "k3", "symbol": "CLSD", "detail": "closed"}],
            "max_loss_done": [{"key": "d1", "symbol": "BRVO"},
                              {"key": "d2", "symbol": "CLSD"},
                              {"key": "d3", "symbol": "CARR"}],
        },
    }
    pv = private_view(snap)
    assert [c["symbol"] for c in pv["trading"]["max_loss_checks"]] == ["BRVO"]
    assert pv["trading"]["max_loss_checks_hidden"] == 2
    assert [d["symbol"] for d in pv["trading"]["max_loss_done"]] == ["BRVO", "CLSD"]


def test_poller_follow_retains_recently_filled_gtc_exit_for_max_loss(tmp_path, monkeypatch):
    p, calls = _poller(tmp_path, monkeypatch, limit="5000")
    opened = _today_ago(10)
    gtc_filled = {
        "orderId": 9999, "status": "CANCELED", "orderStrategyType": "OCO", "filledQuantity": 0.0,
        "childOrderStrategies": [{
            "orderId": 10000, "status": "FILLED", "orderType": "STOP", "filledQuantity": 1000.0,
            "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                    "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
            "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
                {"quantity": 1000.0, "price": 95.0, "time": datetime.now(timezone.utc).isoformat()}]}],
        }],
    }
    p.client = object()
    p.account_hash = "H"
    monkeypatch.setattr(p, "_call", lambda name, fn: gtc_filled)
    p._follow([9999])
    assert 9999 in p.terminal and 9999 in p._recent_filled_orders
    now_ms = time.time() * 1000
    p.quotes = _quote_map("BRVO", 90.0, quote_ms=now_ms)
    st = {"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}}
    p._max_loss(st)
    assert st["positions"][0]["max_loss"]["state"] == "PAUSED"
    assert st["positions"][0]["max_loss"]["detail"] == "fills catching up"
    assert calls == []
    # Older same-day GTC entry fill (>60s ago) does NOT falsely pause after a stop cancel.
    old_gtc = {
        "orderId": 9998, "status": "FILLED", "orderType": "LIMIT", "filledQuantity": 1000.0,
        "orderLegCollection": [{"instruction": "BUY", "positionEffect": "OPENING",
                                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}],
        "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
            {"quantity": 1000.0, "price": 100.0, "time": opened}]}],
    }
    p._recent_filled_orders = {9998: (time.monotonic(), old_gtc)}
    st_old = {"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}}
    p._max_loss(st_old)
    assert st_old["positions"][0]["max_loss"]["state"] == "ARMED"


def test_auto_max_loss_post_fill_read_error_wording(tmp_path, monkeypatch):
    opened = _today_ago(10)
    k = f"BRVO|LONG|{opened}"
    broker = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    broker.avg = 100.0
    orig_acct = broker.account_details
    acct_calls = [0]
    def fail_after_fill(_h, fields=None):
        acct_calls[0] += 1
        if acct_calls[0] >= 3:
            raise RuntimeError("boom")
        return orig_acct(_h, fields)
    broker.account_details = fail_after_fill
    t = _broker_trader(tmp_path / "posterr", monkeypatch, broker, mark=90.0, limit="5000")
    assert t.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res = t.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res["state"] == "CHECK" and "could not verify remaining shares" in res["message"]


def test_recent_close_action_handles_rejected_resting_and_filled(tmp_path):
    store = Store(tmp_path / "rca.db")
    opened = _today_ago(10)
    opened_ms, now_ms = epoch_ms(opened), time.time() * 1000
    # 1. REJECTED / RATE_LIMITED / CANCELED(0/100) / RESTING(0/100) / _unresolved_close re-check -> no hold-off.
    for kind, status, detail in [
        ("close", "REJECTED", "HTTP 400"),
        ("close", "RATE_LIMITED", "HTTP 429"),
        ("partial", "RESTING", "SELL 0/100 (limit 95.00 at the mid, left working)"),
        ("partial", "CANCELED", "SELL 0/100"),
        ("close", "CANCELED", "final status, checked again at Schwab"),
    ]:
        store.log_action(kind, "BRVO", None, "SENDING", "SELL 100")
        store.log_action(kind, "BRVO", 1, status, detail)
        assert recent_close_action(store, "BRVO", opened_ms, now_ms) is None, (kind, status, detail)
    # 2. RESTING / CANCELED with positive fill (50/100, 20/50) and REPLACED DO hold off.
    store.log_action("partial", "BRVO", None, "SENDING", "SELL 100")
    store.log_action("partial", "BRVO", 2, "RESTING", "SELL 50/100 (limit 95.00)")
    assert recent_close_action(store, "BRVO", opened_ms, now_ms) == "a manual partial just filled"
    store.log_action("partial", "BRVO", None, "SENDING", "SELL 50")
    store.log_action("partial", "BRVO", 20, "CANCELED", "SELL 20/50 (limit 95.00)")
    assert recent_close_action(store, "BRVO", opened_ms, now_ms) == "a manual partial just filled"
    store.log_action("close", "BRVO", 21, "REPLACED", "SELL 100")
    assert recent_close_action(store, "BRVO", opened_ms, now_ms) == "a manual close was replaced"
    # 3. Earlier FILLED row followed by a newer REJECTED close STILL holds off.
    store2 = Store(tmp_path / "rca2.db")
    store2.log_action("close", "BRVO", 3, "FILLED", "SELL 100")
    store2.log_action("close", "BRVO", None, "SENDING", "SELL 100")
    store2.log_action("close", "BRVO", None, "REJECTED", "HTTP 400")
    assert recent_close_action(store2, "BRVO", opened_ms, now_ms) == "a manual close just ran"
    # 4. Non-terminal close status (WORKING 50/100) followed by _unresolved_close CANCELED still holds off.
    store3 = Store(tmp_path / "rca3.db")
    store3.log_action("close", "BRVO", None, "SENDING", "SELL 100")
    store3.log_action("close", "BRVO", 4, "WORKING", "SELL 50/100 @ 95.00")
    store3.log_action("close", "BRVO", 4, "CANCELED", "final status, checked again at Schwab")
    assert recent_close_action(store3, "BRVO", opened_ms, now_ms) == "a manual close just ran"


def test_auto_max_loss_waits_for_post_fill_position_lag_and_flags_zero_fill_warning(tmp_path, monkeypatch):
    opened = _today_ago(10)
    k = f"BRVO|LONG|{opened}"
    # 1. /accounts lags at 1000 shares for 2 reads after fill, then reports 0 -> DONE (not false CHECK).
    broker = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    broker.avg = 100.0
    orig_acct = broker.account_details
    reads = [0]
    def lagging_acct(_h, fields=None):
        reads[0] += 1
        data = orig_acct(_h, fields).json()
        if reads[0] in (2, 3, 4):
            data["securitiesAccount"]["positions"] = [{
                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"},
                "longQuantity": 1000.0, "shortQuantity": 0.0, "averagePrice": 100.0,
            }]
        return JsonResp(200, data)
    broker.account_details = lagging_acct
    t = _broker_trader(tmp_path / "lagok", monkeypatch, broker, mark=90.0, limit="5000")
    assert t.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res = t.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res["ok"] and res["state"] == "DONE"

    # 2. ok=False, filled=0 with post-check WARNING -> CHECK (never silently dropped as FAILED).
    b2 = Broker([], position=("BRVO", 1000.0, "EQUITY"))
    b2.avg = 100.0
    t2 = _broker_trader(tmp_path / "warn0", monkeypatch, b2, mark=90.0, limit="5000")
    monkeypatch.setattr(t2, "_close_locked", lambda *a, **kw: {
        "ok": False, "order_id": 999, "filled": 0.0, "unresolved_close": False,
        "error": "Close sent, 0 of 1000 filled (Schwab: CANCELED). WARNING: you are now SHORT 1000 BRVO.",
    })
    assert t2.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    res2 = t2.auto_max_loss(k, "BRVO", "LONG", [], set())
    assert res2["state"] == "CHECK" and "WARNING" in res2["message"]

    # 3. Stale TRIGGER bracket (parent FILLED, child stop WORKING) in orders_sweep never shadows
    # a confirmed terminal child fill in _recent_filled_orders.
    p, calls = _poller(tmp_path / "frozen", monkeypatch, limit="5000")
    frozen = {"orderId": 9999, "status": "FILLED", "orderStrategyType": "TRIGGER",
              "childOrderStrategies": [{"orderId": 10001, "status": "WORKING", "orderType": "STOP",
                                        "filledQuantity": 0.0}]}
    filled = {"orderId": 9999, "status": "FILLED", "orderStrategyType": "TRIGGER",
              "childOrderStrategies": [{"orderId": 10001, "status": "FILLED", "orderType": "STOP",
                                        "filledQuantity": 1000.0, "closeTime": _today_iso(10, 0, days_ago=1),
                                        "orderLegCollection": [{"instruction": "SELL", "positionEffect": "CLOSING",
                                                                "instrument": {"symbol": "BRVO", "assetType": "EQUITY"}}]}]}
    p.orders_sweep = {9999: frozen}
    p._recent_filled_orders = {9999: (time.monotonic(), filled)}
    now_ms = time.time() * 1000
    p.quotes = _quote_map("BRVO", 90.0, quote_ms=now_ms)
    p._max_loss({"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}})
    p.quotes = _quote_map("BRVO", 89.9, quote_ms=now_ms + 1_500)
    p._max_loss({"positions": [_pos("BRVO", opened=opened)], "trading": {"unresolved": []}})
    assert len(calls) == 1
    tree = next(o for o in calls[0][3] if o.get("orderId") == 9999)
    assert tree["childOrderStrategies"][0]["status"] == "FILLED"


def test_dismiss_endpoint_and_account_switch_warning(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from companion import app as app_mod

    monkeypatch.delenv("SCHWAB_ACCOUNT", raising=False)
    monkeypatch.setenv("MAX_TRADE_LOSS", "5000")
    monkeypatch.setattr(app_mod, "DEMO", False)
    monkeypatch.setattr(app_mod, "PRIVATE", False)
    store = Store(tmp_path / "api.db")
    t = Trader(store)
    monkeypatch.setattr(app_mod, "trader", t)
    class FakePoller:
        def __init__(self):
            self.store = store
            self.linked = [{"hashValue": "H1", "accountNumber": "1111"}, {"hashValue": "H2", "accountNumber": "2222"}]
            self.account_hash = "H1"
        def snapshot(self):
            return {"positions": [{"symbol": "BRVO", "max_loss": {"state": "ARMED"}}]}
    monkeypatch.setattr(app_mod, "poller", FakePoller())
    client = TestClient(app_mod.app, base_url=f"http://127.0.0.1:{app_mod.PORT}")
    hdr = {"X-Companion": "1", "Origin": f"http://127.0.0.1:{app_mod.PORT}"}

    # Missing guard header rejected; unknown key -> ok False; valid CHECK key -> ok True.
    assert client.post("/api/max_loss/dismiss", json={"key": "k"}).status_code == 403
    assert client.post("/api/max_loss/dismiss", json={"key": "missing"}, headers=hdr).json() == {"ok": False}
    k = f"BRVO|LONG|{_today_ago(10)}"
    assert t.max_loss.claim(k, today_et(), "BRVO", "LONG", _today_ago(10), "unclear")
    t.max_loss.finish(k, "BRVO", "CHECK", "verify in thinkorswim")
    # Account switch blocked while CHECK exists.
    sw_blk = app_mod._switch({"id": app_mod._row_id("H2")})
    assert sw_blk["ok"] is False and "max-loss close needs check" in sw_blk["error"]
    assert client.post("/api/max_loss/dismiss", json={"key": k}, headers=hdr).json() == {"ok": True}
    # After dismiss, account switch warns (needs_confirm) about active max-loss guard.
    sw_warn = app_mod._switch({"id": app_mod._row_id("H2")})
    assert sw_warn["ok"] is False and sw_warn["needs_confirm"] is True
    assert any("BRVO: max-loss guard ($5,000)" in w for w in sw_warn["pending"])


def test_max_loss_done_today_surfaced_in_status(tmp_path):
    store = Store(tmp_path / "done.db")
    t = Trader(store)
    opened = _today_ago(10)
    k = f"BRVO|LONG|{opened}"
    assert t.max_loss.claim(k, today_et(), "BRVO", "LONG", opened, "breach")
    t.max_loss.finish(k, "BRVO", "DONE", "closed", order_id=10, ok=True)
    assert t.status()["max_loss_done"] == [{"key": k, "symbol": "BRVO"}]
