"""Partial "Keep working" and All (Simon, 2026-12-19, public issue 13 question).

With rest=True a partial limit that has not filled in 3 s stays working: nothing goes at market and
nothing is rebuilt. All (100%) with rest is a working limit for the whole position, not a market Close.
Fake Schwab only."""
from companion import trading
from tests.test_trading import (OPT, Broker, OptBroker, Resp, _mu_oco, _opt_oco, _opt_quote,  # noqa: F401
                                trader)


def _kinds(c):
    return [o.get("orderType") or o["orderStrategyType"] for o in c.placed]


def _quiet(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 906.10, "ask": 906.30, "mark": 906.2})


def test_keep_working_leaves_the_limit_and_sends_nothing_at_market(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)       # short 57: the limit just rests
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    assert r["ok"] and r["warn"] and r["resting"], r
    assert _kinds(trader._client) == ["LIMIT"]                     # no market rest, no rebuilt OCO
    assert trader._client.cancelled == []
    assert "NO STOP" in r["message"] and "913.23" in r["message"]   # says which stop was lost
    assert "puts stop 913.23 and target 900.18 back" in r["message"] and "only Close and Cancel orders" in r["message"]


def test_a_resting_partial_needs_no_resolve_and_close_still_works(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    assert "MXR" not in trader.unresolved_symbols()
    r = trader.close_position("MXR", [], set())
    assert not r.get("unresolved_close") and trader._client.placed[-1]["orderType"] == "MARKET", r


def test_while_it_works_other_actions_are_refused_and_send_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()], fill_limits=False)
    trader._client = c
    trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    sent = len(c.placed)
    for r in (trader.move_stop("MXR", "913.00", [], set()),
              trader.set_target("MXR", "899.00", None, [], set(), None),
              trader.take_partial("MXR", 0.25, None, [], set(), mode="market")):
        assert not r["ok"] and "Keep working limit" in r["error"] and "Cancel orders" in r["error"], r
    assert len(c.placed) == sent and not getattr(c, "replaced", [])


def test_once_the_limit_is_cancelled_actions_work_again(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()], fill_limits=False)
    trader._client = c
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    oid = next(a["order_id"] for a in trader.store.actions_since("2000") if a["status"] == "RESTING")
    c.cancel_order(None, oid)
    r = trader.move_stop("MXR", "913.00", [], set())
    assert r["ok"], r
    assert any(a["order_id"] == oid and a["status"] == "CANCELED" for a in trader.store.actions_since("2000"))


def test_an_unreadable_resting_limit_refuses(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()], fill_limits=False)
    trader._client = c
    trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    c.order_details = lambda h, oid: Resp(500, text="busy")
    r = trader.move_stop("MXR", "913.00", [], set())
    assert not r["ok"] and "Could not read" in r["error"], r


def test_keep_working_mid_with_a_one_tick_spread_refuses_never_market(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 906.10, "ask": 906.11, "mark": 906.1})
    trader._client = Broker([_mu_oco()], fill_limits=False)
    for pct in (0.5, 1.0):
        r = trader.take_partial("MXR", pct, None, [], set(), mode="mid", rest=True)
        assert not r["ok"] and "No limit price" in r["error"], r
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 0, "ask": 906.11, "mark": 906.1})
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    assert not r["ok"] and "No limit price" in r["error"], r
    assert trader._client.placed == []


def test_keep_working_is_refused_on_a_trailing_stop(trader, monkeypatch):
    from tests.test_trading import _leaf
    _quiet(trader, monkeypatch)
    trail = {"orderId": 70, "orderStrategyType": "OCO", "status": "WORKING", "childOrderStrategies": [
        _leaf(71, "TRAILING_STOP", 57, stopPriceLinkBasis="LAST", stopPriceLinkType="VALUE", stopPriceOffset=1.0),
        _leaf(72, "LIMIT", 57, price=900.18)]}
    trader._client = Broker([trail], fill_limits=False)
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    assert not r["ok"] and "trailing stop" in r["error"] and trader._client.placed == [], r


def test_without_keep_working_the_old_3s_then_market_path_is_unchanged(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid")
    assert _kinds(trader._client) == ["LIMIT", "MARKET", "OCO"], r


def test_keep_working_that_fills_in_time_rebuilds_the_exits_as_usual(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=True)
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    assert r["ok"] and not r.get("resting"), r
    assert _kinds(trader._client) == ["LIMIT", "OCO"]


def test_all_with_keep_working_is_a_limit_for_the_whole_position_not_a_close(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    r = trader.take_partial("MXR", 1.0, None, [], set(), mode="ask", offset="0.05", rest=True)
    assert r["ok"] and r["resting"], r
    (order,) = trader._client.placed
    assert order["orderType"] == "LIMIT" and order["orderLegCollection"][0]["quantity"] == 57
    assert order["price"] == "906.35"                              # ask + 0.05, the offset applies
    assert "all MXR" in r["message"] and "set the stop on what is left" not in r["message"]


def test_all_with_keep_working_that_fills_leaves_the_position_flat(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=True)
    r = trader.take_partial("MXR", 1.0, None, [], set(), mode="mid", rest=True)
    assert r["ok"] and "flat" in r["message"], r
    assert _kinds(trader._client) == ["LIMIT"]


def test_all_without_keep_working_is_still_a_market_close(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    trader.take_partial("MXR", 1.0, None, [], set(), mode="mid")
    assert _kinds(trader._client)[0] == "MARKET"


def test_keep_working_is_ignored_at_market(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    trader.take_partial("MXR", 1.0, None, [], set(), mode="market", rest=True)
    assert _kinds(trader._client)[0] == "MARKET"                   # All at market = Close


def test_keep_working_with_an_unread_status_cancels_and_never_goes_to_market(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()], fill_limits=False)
    real = c.order_details
    reads = {"n": 0}

    def flaky(h, oid):                                             # the 3 s of reads fail: status unknown
        reads["n"] += 1
        return real(h, oid) if reads["n"] > 12 else Resp(500, text="busy")
    c.order_details = flaky
    trader._client = c
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    assert "MARKET" not in _kinds(c), (_kinds(c), r)
    assert c.cancelled                                             # the limit was cancelled, not left unknown


def test_option_all_with_keep_working_rests_a_limit_on_option_ticks(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    _opt_quote(trader, monkeypatch, bid=0.55, ask=0.70)
    trader._client = OptBroker([_opt_oco()], fill_limits=False)
    r = trader.take_partial(OPT, 1.0, None, [], set(), mode="mid", rest=True)
    assert r["ok"] and r["resting"], r
    (order,) = trader._client.placed
    assert order["orderLegCollection"][0]["instruction"] == "SELL_TO_CLOSE"
    assert order["orderLegCollection"][0]["quantity"] == 4 and order["price"] == "0.60"


# ---- Put the exits back once when the Keep working limit FILLS (Simon, 2026-12-21, after V) ----

def _rest(trader, monkeypatch, **kw):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()], fill_limits=False, **kw)
    trader._client = c
    r = trader.take_partial("MXR", None, 20, [], set(), mode="bid", rest=True)
    assert r["resting"], r
    oid = next(a["order_id"] for a in trader.store.actions_since("2000") if a["status"] == "RESTING")
    return c, oid


def _fill(c, oid, n=20, price=906.1):
    o = c._find(oid)
    o.update(status="FILLED", filledQuantity=n, orderActivityCollection=[
        {"executionType": "FILL", "executionLegs": [{"quantity": n, "price": price}]}])
    c.qty += n                                   # short 57: buying back 20 leaves 37


def _run(trader, oid):
    assert trader.store.set_rest_rebuild(oid, "SENDING", "limit filled", only_from="PENDING")
    return trader.rest_rebuild(oid, [], set())


def test_resting_partial_records_the_stop_and_target_to_put_back(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    row = trader.store.rest_rebuild(oid)
    assert row["state"] == "PENDING" and row["stop"] == "913.23" and row["target"] == "900.18"
    assert row["n"] == 20 and row["size_before"] == 57 and row["side"] == "SHORT"


def test_message_says_the_stop_comes_back_when_it_fills(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    r = trader.take_partial("MXR", None, 20, [], set(), mode="bid", rest=True)
    assert "when it fills, the app puts stop 913.23 and target 900.18 back" in r["message"], r


def test_filled_limit_puts_one_oco_back_on_what_is_left(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["ok"] and r["state"] == "DONE", r
    (oco,) = c.placed[sent:]
    assert oco["orderStrategyType"] == "OCO"
    legs = [k["orderLegCollection"][0]["quantity"] for k in oco["childOrderStrategies"]]
    assert legs == [37, 37]
    prices = {k.get("orderType"): k.get("price") or k.get("stopPrice") for k in oco["childOrderStrategies"]}
    assert prices == {"LIMIT": "900.18", "STOP": "913.23"}
    assert trader.store.rest_rebuild(oid)["state"] == "DONE"


def test_it_never_runs_twice(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    _run(trader, oid)
    assert not trader.store.set_rest_rebuild(oid, "SENDING", "again", only_from="PENDING")


def test_cancelled_limit_puts_nothing_back(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    c.cancel_order(None, oid)
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["state"] == "SKIPPED" and "CANCELED" in r["message"] and len(c.placed) == sent, r


def test_not_filled_yet_goes_back_to_pending(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    r = _run(trader, oid)
    assert r["state"] == "PENDING" and trader.store.rest_rebuild(oid)["state"] == "PENDING"


def test_a_stop_set_by_hand_meanwhile_means_nothing_is_sent(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    c.auto_cancel = False
    c.place_order(None, {"orderStrategyType": "SINGLE", "orderType": "STOP", "stopPrice": "912.00",
                         "session": "NORMAL", "duration": "DAY", "orderLegCollection": [
                             {"instruction": "BUY_TO_COVER", "quantity": 37,
                              "instrument": {"symbol": "MXR", "assetType": "EQUITY"}}]})
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["state"] == "SKIPPED" and "working order" in r["message"] and len(c.placed) == sent, r


def test_a_stop_now_through_the_market_is_not_sent(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 913.40, "ask": 913.50, "mark": 913.45})
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["state"] == "SKIPPED" and "through the market" in r["message"] and len(c.placed) == sent, r


def test_a_position_that_changed_is_not_protected_by_guess(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    c.qty = -60                                 # more than before the limit: something else happened
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["state"] == "CHECK" and len(c.placed) == sent, r


def test_flat_after_the_fill_sends_nothing(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    c.qty = 0
    r = _run(trader, oid)
    assert r["state"] == "SKIPPED" and "flat" in r["message"], r


def test_all_with_keep_working_records_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trader._client = Broker([_mu_oco()], fill_limits=False)
    r = trader.take_partial("MXR", 1.0, None, [], set(), mode="bid", rest=True)
    assert r["resting"] and trader.store.rest_rebuilds() == [], r


def test_a_lagging_position_waits_instead_of_giving_up(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    c.qty = -57                                  # Schwab's position has not caught up with the fill yet
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["state"] == "PENDING" and len(c.placed) == sent, r
    c.qty = -37                                  # caught up: the next try protects the 37 left
    r = _run(trader, oid)
    assert r["state"] == "DONE", r


def test_fills_not_all_listed_yet_waits(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    c._find(oid)["orderActivityCollection"][0]["executionLegs"][0]["quantity"] = 12
    r = _run(trader, oid)
    assert r["state"] == "PENDING", r


def test_waiting_is_bounded_then_check(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    for _ in range(trading.Trader.REST_TRIES - 1):
        assert _run(trader, oid)["state"] == "PENDING"
    r = _run(trader, oid)
    assert r["state"] == "CHECK" and "Nothing was sent" in r["message"] and "NO STOP" in r["message"], r


def test_a_limit_changed_in_thinkorswim_is_a_check(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    c._find(oid)["status"] = "REPLACED"
    r = _run(trader, oid)
    assert r["state"] == "CHECK" and "changed outside the app" in r["message"], r


def test_a_read_error_before_the_send_waits_and_says_nothing_was_sent(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    monkeypatch.setattr(trader, "_position", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    r = _run(trader, oid)
    assert r["state"] == "PENDING", r


def test_last_through_the_stop_is_not_sent(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    _fill(c, oid)
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 913.00, "ask": 913.20, "last": 913.30})
    sent = len(c.placed)
    r = _run(trader, oid)
    assert r["state"] == "SKIPPED" and len(c.placed) == sent, r


def test_gtc_exits_come_back_gtc(trader, monkeypatch):
    c, oid = _rest(trader, monkeypatch)
    with trader.store._lock, trader.store._con:
        trader.store._con.execute("update rest_rebuild set tif='GOOD_TILL_CANCEL' where order_id=?", (oid,))
    _fill(c, oid)
    sent = len(c.placed)
    assert _run(trader, oid)["state"] == "DONE"
    (oco,) = c.placed[sent:]
    assert {k["duration"] for k in oco["childOrderStrategies"]} == {"GOOD_TILL_CANCEL"}


# ---- the poller side ----

def _poller(tmp_path, monkeypatch, orders):
    from companion import poller as poller_mod
    from companion.poller import Poller
    from companion.store import Store
    store = Store(tmp_path / "p.db")
    p = Poller(store)
    calls = []

    class T:
        def __init__(self):
            self.store = store

        def rest_rebuild(self, *a):
            calls.append(a)
    p.trader = T()
    monkeypatch.setattr(p, "_fresh", lambda name: True)
    monkeypatch.setattr(p, "_orders_fresh", lambda: True)
    monkeypatch.setattr(p, "_merged_orders", lambda: orders)
    monkeypatch.setattr(p, "order_snapshot", lambda: orders)
    monkeypatch.setattr(trading, "market_open", lambda now=None: True)

    class Now:
        def __init__(self, target, name=None, daemon=None, args=()):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)
    monkeypatch.setattr(poller_mod.threading, "Thread", Now)
    store.add_rest_rebuild(77, "MXR", "SHORT", 20, 57, "913.23", "900.18", "DAY")
    return p, store, calls


def test_poller_hands_a_filled_limit_over_once(tmp_path, monkeypatch):
    p, store, calls = _poller(tmp_path, monkeypatch, [{"orderId": 77, "status": "FILLED"}])
    st = {"positions": [{"symbol": "MXR"}]}
    p._rest_rebuild(st)
    p._rest_rebuild(st)
    assert len(calls) == 1 and calls[0][0] == 77
    assert st["positions"][0]["rest_rebuild"]["state"] == "SENDING"


def test_poller_waits_while_working_and_skips_a_cancel(tmp_path, monkeypatch):
    orders = [{"orderId": 77, "status": "WORKING"}]
    p, store, calls = _poller(tmp_path, monkeypatch, orders)
    st = {"positions": [{"symbol": "MXR"}]}
    p._rest_rebuild(st)
    assert not calls and st["positions"][0]["rest_rebuild"]["state"] == "PENDING"
    orders[0]["status"] = "CANCELED"
    p._rest_rebuild(st)
    assert not calls and store.rest_rebuild(77)["state"] == "SKIPPED"


def test_poller_filled_after_the_close_is_a_loud_check(tmp_path, monkeypatch):
    p, store, calls = _poller(tmp_path, monkeypatch, [{"orderId": 77, "status": "FILLED"}])
    monkeypatch.setattr(trading, "market_open", lambda now=None: False)
    p._rest_rebuild({"positions": []})
    row = store.rest_rebuild(77)
    assert not calls and row["state"] == "CHECK" and "NO STOP" in row["detail"]


def test_poller_turns_a_sending_row_left_by_a_stopped_app_into_check(tmp_path, monkeypatch):
    p, store, calls = _poller(tmp_path, monkeypatch, [{"orderId": 77, "status": "FILLED"}])
    store.set_rest_rebuild(77, "SENDING", "limit filled")
    p._rest_rebuild({"positions": []})
    row = store.rest_rebuild(77)
    assert not calls and row["state"] == "CHECK" and "MAY have been sent" in row["detail"]
