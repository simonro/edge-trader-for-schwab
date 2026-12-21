"""Day / GTC stop and target (issue 13): ticket, Set stop / Set target, Keep overnight, next-day visibility.

Fake Schwab only: nothing here talks to Schwab."""
import copy
from datetime import datetime, timedelta, timezone

import pytest

from companion import poller as poller_mod
from companion import trading
from companion.orders import pending_orders
from companion.poller import Poller
from companion.store import Store
from companion.view import _exits_tif
from tests.test_trading import Broker, JsonResp, _leaf, _mu_oco, req, trader  # noqa: F401 (fixture)

GTC = "GOOD_TILL_CANCEL"


def _durations(o):
    out = [o["duration"]] if o.get("orderLegCollection") else []
    for c in o.get("childOrderStrategies") or []:
        out += _durations(c)
    return out


def _broker(monkeypatch, tr, orders, **kw):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    monkeypatch.setattr(tr, "quote", lambda s, max_age=0: {"bid": 905.9, "ask": 906.1, "mark": 906.0})
    tr._client = Broker(orders, **kw)
    tr._client.previewed = []

    def preview(_h, order):
        tr._client.previewed.append(order)
        return JsonResp(200, {"orderStrategy": {"status": "ACCEPTED"}, "orderValidationResult": {}})
    tr._client.preview_order = preview
    return tr._client


def _day(o):
    o = copy.deepcopy(o)
    for k in o.get("childOrderStrategies") or [o]:
        k["duration"] = "DAY"
    return o


# ---- ticket ---------------------------------------------------------------------------------

def test_ticket_is_day_unless_gtc_is_picked(trader):
    assert trader.submit(req())["ok"]
    assert set(_durations(trader._client.placed[0])) == {"DAY"}


def test_gtc_ticket_keeps_the_entry_day(trader):
    assert trader.submit(req(exit_tif="GTC"))["ok"]
    assert _durations(trader._client.placed[0]) == ["DAY", GTC, GTC]


def test_gtc_two_targets(trader):
    assert trader.submit(req(exit_tif="GTC", split=0.5, t1_r=1, expected_qty1=85, expected_target1="341.88"))["ok"]
    assert _durations(trader._client.placed[0]) == ["DAY"] + [GTC] * 4


@pytest.mark.parametrize("bad", ["gtc", "GOOD_TILL_CANCEL", "WEEK", 1, True, ["GTC"]])
def test_an_unknown_choice_sends_nothing(trader, bad):
    r = trader.submit(req(exit_tif=bad))
    assert not r["ok"] and "Day or GTC" in r["error"] and trader._client.placed == []


def test_options_refuse_gtc():
    assert trading.pick_tif("GTC", "OPTION")[1] and trading.pick_tif("DAY", "OPTION") == ("DAY", None)


# ---- Set stop / Set target / trail ----------------------------------------------------------

def test_set_stop_gtc_when_nothing_works(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [])
    r = trader.move_stop("MXR", "912.00", [], set(), None, "GTC")
    assert r["ok"] and "GTC" in r["message"] and _durations(c.placed[0]) == [GTC]


def test_set_target_and_trail_gtc_when_nothing_works(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [])
    assert trader.set_target("MXR", "900", None, [], set(), None, tif="GTC")["ok"]
    assert _durations(c.placed[0]) == [GTC]
    c = _broker(monkeypatch, trader, [])
    assert trader.set_trail("MXR", "$", 2.5, "MARK", [], set(), None, tif="GTC")["ok"]
    assert _durations(c.placed[0]) == [GTC]


def test_working_exits_decide_not_a_stale_choice(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    assert trader.set_target("MXR", "899", None, [], set(), None, tif="GTC")["ok"]
    assert c.placed == [] and c.replaced[0][1]["duration"] == "DAY"        # the target changed in place


# ---- Day / GTC switch -------------------------------------------------------------------------

def test_exit_tif_sends_the_same_prices_as_one_gtc_oco(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18]})
    assert r["ok"], r
    (o,), (pv,) = c.placed, c.previewed
    assert o == pv and o["orderStrategyType"] == "OCO" and _durations(o) == [GTC, GTC]
    tgt, stp = o["childOrderStrategies"]
    assert (tgt["price"], stp["stopPrice"]) == ("900.18", "913.23")
    assert stp["orderLegCollection"][0]["quantity"] == 57


def test_exit_tif_lone_stop_and_lone_target(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_leaf(51, "STOP", 57, stopPrice=913.23))])
    assert trader.set_exit_tif("MXR", "GTC", [], set())["ok"] and c.placed[0]["orderType"] == "STOP"
    c = _broker(monkeypatch, trader, [_day(_leaf(52, "LIMIT", 57, price=900.18))])
    r = trader.set_exit_tif("MXR", "GTC", [], set())
    assert r["ok"] and "no stop" in r["message"] and _durations(c.placed[0]) == [GTC]


def test_exit_tif_already_gtc_sends_nothing(trader, monkeypatch):
    oco = _mu_oco()
    for k in oco["childOrderStrategies"]:
        k["duration"] = GTC
    c = _broker(monkeypatch, trader, [oco])
    assert "already" in trader.set_exit_tif("MXR", "GTC", [], set())["message"] and c.placed == []


def test_exit_tif_refusals_send_nothing(trader, monkeypatch):
    def two():
        a, b = _day(_mu_oco()), _day(_mu_oco())
        b["orderId"], b["childOrderStrategies"][0]["orderId"], b["childOrderStrategies"][1]["orderId"] = 60, 61, 62
        return [a, b]
    trail = _day(_leaf(51, "TRAILING_STOP", 57, stopPriceOffset=2.0, stopPriceLinkType="VALUE", stopPriceLinkBasis="MARK"))
    limit = _day(_leaf(51, "STOP_LIMIT", 57, stopPrice=913.23, price=914.0))
    for orders, word in [([], "No working"), (two(), "do not cover"), ([trail], "trailing"), ([limit], "cannot be re-sent"),
                         ([_day(_leaf(51, "STOP", 20, stopPrice=913.23))], "do not cover"),
                         ([_day(_leaf(51, "STOP", 57, stopPrice=906.0))], "at the market")]:
        c = _broker(monkeypatch, trader, orders)
        r = trader.set_exit_tif("MXR", "GTC", [], set())
        assert not r["ok"] and word in r["error"] and c.placed == [], (word, r)


@pytest.mark.parametrize("expect", ["missing", {}, {"qty": 57, "stop": 912.0, "targets": [900.18]},
                                    {"qty": 57, "stop": 913.23, "targets": []}, {"qty": 50, "stop": 913.23, "targets": [900.18]}])
def test_exit_tif_needs_what_the_page_showed(trader, monkeypatch, expect):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    assert "changed" in trader.set_exit_tif("MXR", "GTC", [], set(), expect)["error"] and c.placed == []


def test_exit_tif_refused_by_the_preview_leaves_the_day_exits(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    c.preview_order = lambda h, o: JsonResp(400, {"message": "no"})
    r = trader.set_exit_tif("MXR", "GTC", [], set())
    assert not r["ok"] and "still working" in r["error"] and c.placed == []


# ---- the next morning -----------------------------------------------------------------------

def _carried(status="WORKING"):
    """Yesterday's filled bracket: the entry is FILLED, its GTC stop and target still work under it."""
    oco = _mu_oco()
    for k in oco["childOrderStrategies"]:
        k["duration"], k["status"] = GTC, status
    oco["status"] = status
    ent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    return {"orderId": 40, "orderStrategyType": "TRIGGER", "orderType": "LIMIT", "status": "FILLED", "duration": "DAY",
            "price": 910.0, "quantity": 57, "filledQuantity": 57, "remainingQuantity": 0, "enteredTime": ent,
            "orderLegCollection": [{"instruction": "SELL_SHORT", "quantity": 57, "positionEffect": "OPENING",
                                    "instrument": {"symbol": "MXR", "assetType": "EQUITY"}}],
            "childOrderStrategies": [oco]}


class _Lists:
    """Schwab whose lists never show yesterday's filled entry (the case that is not known)."""

    def __init__(self, tree):
        self.tree, self.asked = tree, []

    @staticmethod
    def _resp(body):
        r = JsonResp(200, body)
        r.content = b"json"
        return r

    def account_orders(self, h, a, b, status=None):
        return self._resp([])

    def order_details(self, h, oid):
        self.asked.append(oid)
        return self._resp(self.tree)


class _Clock:
    """time.monotonic for the poller, moved by hand."""

    def __init__(self, monkeypatch):
        self.t = 10_000.0
        monkeypatch.setattr(poller_mod.time, "monotonic", lambda: self.t)


def _poller(tmp_path, client, saved, symbols=("MXR",)):
    store = Store(tmp_path / "p.db")
    store.save_orders(saved)
    p = Poller(store)
    p.client, p.account_hash = client, "H"
    p.account = {"securitiesAccount": {"positions": [{"instrument": {"symbol": s}} for s in symbols]}}
    return p


def test_a_gtc_stop_under_yesterdays_filled_entry_is_still_seen(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)
    p = _poller(tmp_path, _Lists(_carried()), [_carried()])     # a fresh start: only the saved orders know it
    assert p._poll("orders_sweep") and p.client.asked == [40]
    pend = pending_orders(p._merged_orders(), p.terminal)
    assert {x.role for x in pend} == {"STOP", "TARGET"} and _exits_tif(pend, "MXR", "SHORT") == "GTC"
    clock.t += 30
    p._poll("orders_sweep")
    assert p.client.asked == [40]                # not on every sweep: the minute's budget is small
    clock.t += 60
    p._poll("orders_sweep")
    assert p.client.asked == [40, 40]            # asked again, so a cancel is noticed
    p.client.tree = _carried("CANCELED")
    clock.t += 90
    p._poll("orders_sweep")
    assert pending_orders(p._merged_orders(), p.terminal) == []
    clock.t += 900
    p._poll("orders_sweep")
    assert len(p.client.asked) == 3              # finished: not asked any more


def test_day_exits_of_yesterday_are_not_followed(tmp_path):
    store, o = Store(tmp_path / "p.db"), _carried()
    for k in o["childOrderStrategies"][0]["childOrderStrategies"]:
        k["duration"] = "DAY"
    store.save_orders([o])
    p = Poller(store)
    p.client, p.account_hash = _Lists(o), "H"
    assert p._poll("orders_sweep") and p.client.asked == []


class _Overnight(Broker):
    """Today's list leaves out orders of an earlier day."""

    def account_orders(self, _h, start, end, maxResults=None, status=None):
        return JsonResp(200, [o for o in self.orders.values() if o["orderId"] != 40])


def test_moving_a_carried_gtc_stop_confirms_it_with_its_target(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    tree = _carried()["childOrderStrategies"][0]
    tree["orderId"] = 40
    trader._client = _Overnight([tree])
    r = trader.move_stop("MXR", "911.00", [copy.deepcopy(tree)], set())
    assert r["ok"] and r["oco_kept"], r
    assert trader._client.replaced[0][1]["duration"] == GTC


def test_an_action_reads_the_older_exits_again(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [])
    old = _carried()
    now = copy.deepcopy(old)
    now["childOrderStrategies"][0]["childOrderStrategies"][0]["stopPrice"] = 911.0     # moved since the poller's copy
    c.__class__ = _Overnight
    c.orders = {40: now}
    r = trader.set_target("MXR", "899", None, [old], set(), None)
    assert r["ok"] and "Stop 911.00 unchanged" in r["message"], r          # the stop it read again, kept
    assert c.placed == [] and c.replaced[0][1]["duration"] == GTC


# ---- an exit that cannot be read (audit 1: H1, H2, M1 to M3, L1, L3, L4) ----------------------

def _bad(status=500):
    r = JsonResp(status, {})
    r.content, r.headers, r.text = b"x", {}, "no"
    return r


def _state(p, protection="NONE"):
    st = {"positions": [{"symbol": "MXR", "protection": protection, "exit_tif": None}]}
    p._mark_unread(st)
    return st["positions"][0]


def test_an_exit_that_could_not_be_read_is_unknown_not_missing(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)
    p = _poller(tmp_path, _Lists(_carried()), [_carried()])
    good, p.client.order_details = p.client.order_details, lambda h, oid: _bad()
    p._poll("orders_sweep")
    assert _state(p) == {"symbol": "MXR", "protection": "UNKNOWN", "exit_tif": "UNKNOWN"}
    assert p._merged_orders() == [] and [o["orderId"] for o in p.order_snapshot()] == [40]     # the trader is told
    p.client.order_details = good
    clock.t += 60
    p._poll("orders_sweep")
    assert _state(p, "FULL")["protection"] == "FULL"
    p.client.order_details = lambda h, oid: _bad()
    for _ in range(10):
        clock.t += 30
        p._poll("orders_sweep")
    assert _state(p, "FULL")["protection"] == "UNKNOWN"          # an old "full" is not shown for ever


def test_set_stop_refuses_while_an_older_exit_cannot_be_read(trader, monkeypatch):
    for status in (500, 404, 429):
        c = _broker(monkeypatch, trader, [])
        c.order_details = lambda h, oid, s=status: _bad(s)
        for r in (trader.move_stop("MXR", "912.00", [_carried()], set()),
                  trader.set_target("MXR", "899", None, [_carried()], set(), None),
                  trader.set_exit_tif("MXR", "GTC", [_carried()], set()),
                  trader.take_partial("MXR", 0.5, None, [_carried()], set(), mode="market")):
            assert not r["ok"] and "could not be read" in r["error"], r
        assert c.placed == []
    r = trader.submit(req(symbol="MXR"), [_carried()], set())
    assert not r["ok"] and c.placed == []


def test_cancel_orders_cancels_the_moved_stop_and_says_when_it_could_not_read(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [])
    old, now = _carried(), _carried()
    now["childOrderStrategies"][0]["childOrderStrategies"][0]["orderId"] = 1051          # moved a moment ago
    c.__class__, c.orders = _Overnight, {40: now}
    trader.cancel_symbol_orders("MXR", [old], set())
    assert 1051 in c.cancelled
    c.order_details = lambda h, oid: _bad()
    r = trader.cancel_symbol_orders("MXR", [old], set())
    assert not r["ok"] and "could not be read" in r["error"]


def test_an_action_makes_the_poller_read_that_symbol_again_soon(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)
    p = _poller(tmp_path, _Lists(_carried()), [_carried()])
    p.trader = type("T", (), {"touched": {}})()
    p._poll("orders_sweep")
    p._poll("orders_today")
    assert p.client.asked == [40]
    p.trader.touched["MXR"] = clock.t
    clock.t += 5
    p._poll("orders_today")
    clock.t += 6
    p._poll("orders_today")
    clock.t += 5
    p._poll("orders_today")
    assert p.client.asked == [40, 40, 40]


def test_unreadable_orders_do_not_keep_a_good_one_out(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)
    bad = [{**_carried(), "orderId": 100 + i} for i in range(12)]
    p = _poller(tmp_path, _Lists(_carried()), [_carried(), *bad])
    good, asked = p.client.order_details, []

    def details(h, oid):
        asked.append(oid)
        return good(h, oid) if oid == 40 else _bad(404)
    p.client.order_details = details
    for _ in range(20):
        p._poll("orders_sweep")
        clock.t += 60
    assert 40 in p.orders_followed and not p._gtc_unread()       # Schwab does not know the others: dropped
    assert len(asked) < 100 and max(asked.count(b["orderId"]) for b in bad) <= 8


def test_a_child_waiting_for_a_cancelled_entry_is_not_open():
    o = {**_carried("AWAITING_PARENT_ORDER"), "status": "CANCELED"}
    assert not trading._has_open(o) and trading._has_open({**o, "status": "WORKING"})
    assert trading._has_open(_carried()) and not trading._has_open(_carried(), known={40, 50, 51, 52})


def test_exit_tif_target_without_an_answer_says_it_may_be_live(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_leaf(52, "LIMIT", 57, price=900.18))])

    def boom(h, o):
        raise TimeoutError
    c.place_order = boom
    assert "MAY have been placed" in trader.set_exit_tif("MXR", "GTC", [], set())["error"]


@pytest.mark.parametrize("extra", [{"session": "SEAMLESS"}, {"stopType": "MARK"}, {"specialInstruction": "ALL_OR_NONE"}])
def test_exit_tif_never_drops_a_setting(trader, monkeypatch, extra):
    c = _broker(monkeypatch, trader, [{**_day(_leaf(51, "STOP", 57, stopPrice=913.23)), **extra}])
    r = trader.set_exit_tif("MXR", "GTC", [], set())
    assert not r["ok"] and "does not copy" in r["error"] and c.placed == []


# ---- audit 2 ----------------------------------------------------------------------------------

def test_saved_exits_are_known_before_any_read_answered(tmp_path):
    p = _poller(tmp_path, None, [_carried()])
    assert [o["orderId"] for o in p.order_snapshot()] == [40] and _state(p)["protection"] == "UNKNOWN"


def test_close_still_cancels_a_leftover_when_an_older_order_cannot_be_read(trader, monkeypatch):
    left = _leaf(71, "STOP", 57, stopPrice=913.23)
    for boom in (False, True):
        c = _broker(monkeypatch, trader, [copy.deepcopy(left)], auto_cancel=False, after_qty=0.0)
        real = c.order_details

        def details(h, oid):
            if oid != 40:
                return real(h, oid)
            if boom:
                raise TimeoutError
            return _bad()
        c.order_details = details
        r = trader.close_position("MXR", [_carried()], set())
        assert 71 in c.cancelled and not r["ok"] and "Could not read 1 older" in r["message"], r


def test_a_timeout_never_blocks_cancel_orders(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_leaf(51, "STOP", 57, stopPrice=913.23)])
    real = c.order_details

    def details(h, oid):
        if oid == 40:
            raise TimeoutError
        return real(h, oid)
    c.order_details = details
    r = trader.cancel_symbol_orders("MXR", [_carried()], set())
    assert 51 in c.cancelled and not r["ok"] and "could not be read" in r["error"]


def test_a_real_order_is_not_dropped_by_a_few_quick_404s(tmp_path, monkeypatch):
    clock = _Clock(monkeypatch)
    p = _poller(tmp_path, _Lists(_carried()), [_carried()])
    answers = []
    p.client.order_details = lambda h, oid: _bad(answers.pop(0))
    for code, dt in [(404, 5), (404, 5), (404, 400), (500, 5), (404, 5), (404, 5), (404, 5)]:
        answers.append(code)
        p._follow([40])
        clock.t += dt
    assert 40 in p.gtc_open and _state(p)["protection"] == "UNKNOWN"


def _other():
    """Another older GTC bracket on the symbol, with its own order ids."""
    o = _carried()
    oco = o["childOrderStrategies"][0]
    o["orderId"], oco["orderId"] = 41, 60
    oco["childOrderStrategies"][0]["orderId"], oco["childOrderStrategies"][1]["orderId"] = 61, 62
    return o


def test_auto_be_waits_for_an_unreadable_order_a_few_times(trader, monkeypatch):
    from tests.test_trading import _filled_entry, _pending_autobe
    c = _broker(monkeypatch, trader, [_filled_entry(_mu_oco())])
    real = c.order_details
    c.order_details = lambda h, oid: _bad() if oid == 41 else real(h, oid)
    tid = _pending_autobe(trader)
    for i in range(trading.BE_UNREAD_MAX):
        assert trader.store.set_auto_be(tid, "SENDING", only_from="PENDING")
        r = trader.auto_breakeven(tid, "MXR", "SHORT", 908.0, [_other()], set())
        assert r["state"] == ("FAILED" if i == trading.BE_UNREAD_MAX - 1 else "PENDING"), (i, r)
    assert not getattr(c, "replaced", []) and c.placed == []


def test_older_entries_and_finished_copies_do_not_block_an_action(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    real = c.order_details
    c.order_details = lambda h, oid: _bad() if 100 <= oid < 1000 or oid == 90 else real(h, oid)
    entries = [{"orderId": 100 + i, "orderStrategyType": "SINGLE", "orderType": "LIMIT", "status": "WORKING", "duration": GTC,
                "price": 950.0, "quantity": 1, "orderLegCollection": [{"instruction": "SELL_SHORT", "quantity": 1,
                "instrument": {"symbol": "MXR", "assetType": "EQUITY"}}]} for i in range(9)]
    frozen = _leaf(90, "STOP", 57, stopPrice=920.0)
    r = trader.move_stop("MXR", "912.00", entries + [frozen], {90})
    assert r["ok"], r


def test_a_cover_marked_buy_is_read_again_too():
    o = _leaf(90, "STOP", 57, stopPrice=913.23)
    leg = o["orderLegCollection"][0]
    leg["instruction"] = "BUY"
    assert trading._has_open(o, "MXR", exits=True)
    leg["positionEffect"] = "OPENING"
    assert not trading._has_open(o, "MXR", exits=True)


# ---- Day / GTC switch on the Stop and Target rows (Simon, 2026-12-17) --------------------------

def _gtc_oco():
    oco = _mu_oco()
    for k in oco["childOrderStrategies"]:
        k["duration"] = GTC
    return oco


def test_exit_tif_back_to_day(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_gtc_oco()])
    r = trader.set_exit_tif("MXR", "DAY", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18]})
    assert r["ok"] and "Day now" in r["message"], r
    assert _durations(c.placed[0]) == ["DAY", "DAY"]
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    assert "already Day" in trader.set_exit_tif("MXR", "DAY", [], set())["message"] and c.placed == []


@pytest.mark.parametrize("bad", [None, "gtc", "GOOD_TILL_CANCEL", 1])
def test_exit_tif_needs_day_or_gtc(trader, monkeypatch, bad):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    assert not trader.set_exit_tif("MXR", bad, [], set())["ok"] and c.placed == []


def _two_targets():
    """A two-target entry's exits: two OCOs, 28 and 29 shares, the same stop (short, so lower is farther)."""
    a, b = _day(_mu_oco()), _day(_mu_oco())
    b["orderId"], b["childOrderStrategies"][0]["orderId"], b["childOrderStrategies"][1]["orderId"] = 60, 61, 62
    a["childOrderStrategies"][1]["price"] = 905.00
    for o, n in ((a, 28), (b, 29)):
        for k in o["childOrderStrategies"]:
            k["quantity"] = n
            k["orderLegCollection"][0]["quantity"] = n
    return [a, b]


def test_exit_tif_two_targets_keeps_the_farthest(trader, monkeypatch):
    c = _broker(monkeypatch, trader, _two_targets())
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [905.0, 900.18]})
    assert r["ok"], r
    (o,) = c.placed
    tgt, stp = o["childOrderStrategies"]
    assert (tgt["price"], stp["stopPrice"]) == ("900.18", "913.23") and _durations(o) == [GTC, GTC]
    assert stp["orderLegCollection"][0]["quantity"] == 57
    assert "905.00 dropped" in r["message"]


def test_exit_tif_two_targets_needs_both_shown(trader, monkeypatch):
    c = _broker(monkeypatch, trader, _two_targets())
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18]})
    assert "changed" in r["error"] and c.placed == []


def test_exit_tif_two_stops_keeps_the_tighter(trader, monkeypatch):
    orders = _two_targets()
    orders[1]["childOrderStrategies"][0]["stopPrice"] = 915.00          # looser for a short
    c = _broker(monkeypatch, trader, orders)
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18, 905.0]})
    assert r["ok"] and c.placed[0]["childOrderStrategies"][1]["stopPrice"] == "913.23" and "tighter" in r["message"], r


def test_exit_tif_warns_when_an_old_exit_is_still_working(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_gtc_oco()], auto_cancel=False)
    r = trader.set_exit_tif("MXR", "DAY", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18]})
    assert not r["ok"] and "still working" in r["error"] and "covered twice" in r["error"], r


def test_exit_tif_warns_when_the_size_changed_meanwhile(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    place = c.place_order

    def place_then_fill(h, o):
        r = place(h, o)
        c.qty = -27.0
        return r
    c.place_order = place_then_fill
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18]})
    assert not r["ok"] and "27 shares" in r["error"], r


def test_exit_tif_needs_a_quote(trader, monkeypatch):
    c = _broker(monkeypatch, trader, [_day(_mu_oco())])
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 0, "ask": 906.1})
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18]})
    assert not r["ok"] and "bid and ask" in r["error"] and c.placed == []


def test_exit_tif_two_targets_at_one_price(trader, monkeypatch):
    orders = _two_targets()
    orders[0]["childOrderStrategies"][1]["price"] = 900.18
    c = _broker(monkeypatch, trader, orders)
    r = trader.set_exit_tif("MXR", "GTC", [], set(), {"qty": 57, "stop": 913.23, "targets": [900.18, 900.18]})
    assert r["ok"] and c.placed[0]["childOrderStrategies"][0]["price"] == "900.18", r
