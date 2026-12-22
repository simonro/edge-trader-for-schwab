"""Stop + target in one click (2026-12-22, Dale's CELH): with one exit working it is cancelled and confirmed gone
before the pair goes in, only after the page's confirm. Fake Schwab only."""
import pytest

from companion import trading
from tests.test_target_over_target import ACCEPT, OVERSOLD, _previews, _quiet
from tests.test_trading import Broker, JsonResp, Resp, _leaf, _mu_oco, trader  # noqa: F401

STOP, TGT = "913.23", "900.18"          # the fixture is short 57 at about 906


def _lone_stop():
    return _leaf(51, "STOP", 57, stopPrice=913.23)


def _go(trader, c, stop=STOP, target=TGT, **kw):
    trader._client = c
    return trader.set_exits("MXR", stop, target, [], set(), **kw)


def _swap(trader, c, **kw):
    first = _go(trader, c, **kw)
    assert first["needs_swap"] and c.placed == [] and c.cancelled == [], first
    return trader.set_exits("MXR", kw.get("stop", STOP), kw.get("target", TGT), [], set(), swap=first["needs_swap"])


def _blocked(trader):
    return "MXR" in trader.unresolved_symbols()


def test_no_exits_sends_one_oco(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([])
    _previews(c, ACCEPT)
    r = _go(trader, c)
    assert r["ok"], r
    assert len(c.placed) == 1 and c.placed[0]["orderStrategyType"] == "OCO" and c.previewed == c.placed
    assert not _blocked(trader)


def test_no_exits_refused_by_the_preview_sends_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([])
    _previews(c, OVERSOLD)
    r = _go(trader, c)
    assert not r["ok"] and c.placed == [] and "NO STOP" in r["error"]


def test_a_working_stop_is_cancelled_first_and_only_after_the_confirm(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()], auto_cancel=False)
    r = _swap(trader, c, stop="")                                  # blank: keep the working stop
    assert r["ok"] and c.cancelled == [51] and len(c.placed) == 1, r
    kids = c.placed[0]["childOrderStrategies"]
    assert {k["orderType"] for k in kids} == {"LIMIT", "STOP"}
    assert [k["stopPrice"] for k in kids if k["orderType"] == "STOP"] == [STOP]


def test_a_working_target_can_be_swapped_too(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_leaf(52, "LIMIT", 57, price=900.18)], auto_cancel=False)
    r = _swap(trader, c, target="")
    assert r["ok"] and c.cancelled == [52] and len(c.placed) == 1, r


def test_unconfirmed_cancel_sends_nothing_and_blocks(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()], stuck=[51])
    r = _swap(trader, c)
    assert not r["ok"] and r["unresolved_close"] and c.placed == [] and _blocked(trader)


def test_stop_filled_during_the_cancel_sends_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    trader._client = c
    offer = _go(trader, c)["needs_swap"]

    def cancel(_h, oid):
        c._find(oid)["status"] = "FILLED"
        c.qty = 0
        return Resp(200)
    c.cancel_order = cancel
    r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
    assert not r["ok"] and "filled before" in r["error"] and c.placed == [] and not _blocked(trader)


def test_partly_filled_old_stop_leaves_the_pair_on_the_rest(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    offer = _go(trader, c)["needs_swap"]

    def cancel(_h, oid):
        c._find(oid).update(status="CANCELED", filledQuantity=20)
        c.qty = -37.0
        return Resp(200)
    c.cancel_order = cancel
    r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
    assert r["ok"], r
    assert {k["orderLegCollection"][0]["quantity"] for k in c.placed[0]["childOrderStrategies"]} == {37}


@pytest.mark.parametrize("answer", [OVERSOLD, Resp(500, text="busy")])
def test_pair_refused_after_the_cancel_puts_the_old_stop_back(trader, monkeypatch, answer):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _previews(c, answer)
    r = _swap(trader, c, stop="911.00")
    assert not r["ok"] and len(c.placed) == 1, r
    assert c.placed[0]["orderType"] == "STOP" and c.placed[0]["stopPrice"] == STOP      # the OLD price
    assert "working alone" in r["error"] and not _blocked(trader)


def _reject_ocos(c):
    real = c.place_order

    def place(h, order):
        out = real(h, order)
        if order["orderStrategyType"] == "OCO":
            root = c._find(int(out.headers["Location"].split("/")[-1]))
            for o in [root] + root["childOrderStrategies"]:
                o["status"] = "REJECTED"
        return out
    c.place_order = place


def test_pair_rejected_after_acceptance_puts_the_old_stop_back(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _reject_ocos(c)
    r = _swap(trader, c)
    assert [o["orderStrategyType"] for o in c.placed] == ["OCO", "SINGLE"], c.placed
    assert not r["ok"] and "working alone" in r["error"] and not _blocked(trader)


def test_no_answer_to_the_pair_sends_nothing_more_and_blocks(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    sent = []

    def place(_h, order):
        sent.append(order)
        raise TimeoutError
    c.place_order = place
    r = _swap(trader, c)
    assert len(sent) == 1 and r["unresolved_close"] and _blocked(trader)
    again = trader.set_exits("MXR", STOP, TGT, [], set())
    assert not again["ok"] and "open outcome" in again["error"] and len(sent) == 1


def test_everything_refused_says_no_stop(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    c.place_order = lambda _h, o: Resp(400, text="no")
    r = _swap(trader, c)
    assert not r["ok"] and "NO STOP" in r["error"]


def test_the_confirm_is_bound_to_the_exit_and_size_it_showed(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    offer = _go(trader, c)["needs_swap"]
    for bad in ({**offer, "qty": 10}, {**offer, "order_id": 99}, {**offer, "price": "912.00"}, "unreadable", {}):
        r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=bad)
        assert not r["ok"] and c.cancelled == [] and c.placed == [], bad


def test_refusals_send_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    trail = {**_leaf(51, "TRAILING_STOP", 57), "stopPriceOffset": 2.0, "stopPriceLinkType": "VALUE"}
    part = _leaf(51, "STOP", 20, stopPrice=913.23)
    for orders, kw in (([_mu_oco()], {}), ([trail], {}), ([part], {}), ([], {"stop": ""}), ([], {"target": ""}),
                       ([], {"stop": "905.00"}), ([], {"target": "907.00"}), ([], {"target": "900.185"}),
                       ([], {"stop": "abc"}), ([], {"tif": "WEEK"})):
        c = Broker(orders)
        r = _go(trader, c, **kw)
        assert not r["ok"] and "needs_swap" not in r and c.placed == [] and c.cancelled == [], (orders, kw, r)


def test_set_target_refused_by_the_preview_offers_the_swap(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()], auto_cancel=False)
    _previews(c, OVERSOLD)
    trader._client = c
    r = trader.set_target("MXR", TGT, None, [], set(), None)
    assert not r["ok"] and c.placed == [] and c.cancelled == []
    assert r["needs_swap"]["order_id"] == 51 and r["needs_swap"]["stop"] == STOP and r["needs_swap"]["target"] == TGT


def test_set_target_rejected_after_acceptance_offers_the_pair(trader, monkeypatch):
    """Dale: the preview says yes, the OCO is taken in and then rejected; the old stop may be gone."""
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _reject_ocos(c)
    trader._client = c
    r = trader.set_target("MXR", TGT, None, [], set(), None)
    assert not r["ok"] and r["needs_swap"]["order_id"] is None and "NO working stop" in r["needs_swap"]["text"], r
    assert len(c.placed) == 1


def test_set_stop_refused_over_a_target_offers_the_swap_but_not_when_unclear(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for answer, offered in ((OVERSOLD, True), (Resp(500, text="busy"), False)):
        c = Broker([_leaf(52, "LIMIT", 57, price=900.18)])
        _previews(c, answer)
        trader._client = c
        r = trader.move_stop("MXR", "912.00", [], set())
        assert not r["ok"] and ("needs_swap" in r) is offered and c.placed == [], r


def test_route_asks_before_a_swap(trader, monkeypatch):
    from fastapi.testclient import TestClient
    from companion import app as appmod
    seen = []
    monkeypatch.setattr(appmod.trader, "set_exits", lambda *a: seen.append(a) or {"ok": True})
    cl = TestClient(appmod.app, base_url=f"http://127.0.0.1:{appmod.PORT}")
    h = {"X-Companion": "1"}
    cl.post("/api/position/exits", headers=h, json={"symbol": "MXR", "stop": "1", "target": "2"})
    cl.post("/api/position/exits", headers=h, json={"symbol": "MXR", "stop": "1", "target": "2", "swap": None})
    assert seen[0][-1] is None and seen[1][-1] == "unreadable"
    assert cl.post("/api/position/exits", json={}).status_code == 403


# ---- audit 2026-12-22 ----------------------------------------------------------------------------

def test_shares_filled_before_the_click_are_not_subtracted_twice(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for held, filled in ((-27.0, 30), (-37.0, 20)):
        old = {**_leaf(51, "STOP", 57, stopPrice=913.23), "filledQuantity": filled, "remainingQuantity": -held}
        c = Broker([old], position=("MXR", held, "EQUITY"))
        r = _swap(trader, c)
        assert r["ok"], r
        assert {k["orderLegCollection"][0]["quantity"] for k in c.placed[0]["childOrderStrategies"]} == {int(-held)}


def test_an_exit_still_being_cancelled_refuses(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for st in ("PENDING_CANCEL", "PENDING_REPLACE", "UNKNOWN"):
        c = Broker([{**_lone_stop(), "status": st}])
        r = _go(trader, c)
        assert not r["ok"] and c.placed == [] and "try again" in r["error"] and "needs_swap" not in r


def _late_reject(c, only_oco=True):
    """The order shows WORKING on the first list read, REJECTED when asked for by id."""
    real, late = c.order_details, set()
    place = c.place_order

    def place2(h, order):
        out = place(h, order)
        if not only_oco or order["orderStrategyType"] == "OCO":
            late.add(int(out.headers["Location"].split("/")[-1]))
        return out

    def details(h, oid):
        if oid in late:
            root = c._find(oid)
            for o in [root] + (root.get("childOrderStrategies") or []):
                o["status"] = "REJECTED"
        return real(h, oid)
    c.place_order, c.order_details = place2, details


def test_a_rejection_after_it_showed_working_still_puts_the_stop_back(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _late_reject(c)
    r = _swap(trader, c)
    assert not r["ok"] and [o["orderStrategyType"] for o in c.placed] == ["OCO", "SINGLE"], r
    assert r["error"].startswith("Cancelled the stop 913.23. Stop 913.23 is working alone") and "0 of 57" not in r["error"]


def test_a_late_rejection_of_the_stop_alone_says_no_stop(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _late_reject(c, only_oco=False)
    r = _swap(trader, c)
    assert not r["ok"] and "NO STOP" in r["error"] and len(c.placed) == 2


def test_the_stop_alone_without_an_order_id_blocks_instead_of_saying_none(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _previews(c, OVERSOLD)
    real = c.place_order
    c.place_order = lambda h, o: (real(h, o), Resp(201))[1]
    r = _swap(trader, c)
    assert r["unresolved_close"] and _blocked(trader) and "not confirmed" in r["error"]


def test_the_stop_alone_that_fills_at_once_is_not_called_missing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    _previews(c, OVERSOLD)
    real = c.place_order

    def place(h, o):
        out = real(h, o)
        c._find(int(out.headers["Location"].split("/")[-1])).update(status="FILLED", filledQuantity=57)
        return out
    c.place_order = place
    r = _swap(trader, c)
    assert "filled right away" in r["error"] and "NO STOP" not in r["error"], r


def test_one_failed_position_read_after_the_cancel_is_read_again(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for fails, ok in ((1, True), (99, False)):
        c = Broker([_lone_stop()])
        offer = _go(trader, c)["needs_swap"]
        real, left = c.account_details, [fails]

        def details(*a, **k):
            if c.cancelled and left[0] > 0:
                left[0] -= 1
                raise ConnectionError
            return real(*a, **k)
        c.account_details = details
        r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
        assert r["ok"] is ok and len(c.placed) == (1 if ok else 0), r
        assert ok or ("NO STOP" in r["error"] and not _blocked(trader))


def test_a_gtc_pair_that_took_the_old_stop_with_it_is_offered_as_gtc(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([{**_lone_stop(), "duration": "GOOD_TILL_CANCEL"}])
    real = c.place_order
    _reject_ocos(c)
    trader._client = c
    offer = trader.set_target("MXR", TGT, None, [], set(), None)["needs_swap"]
    assert offer["tif"] == "GTC" and "GTC" in offer["text"]
    c.place_order = real
    r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
    assert r["ok"] and {k["duration"] for k in c.placed[-1]["childOrderStrategies"]} == {"GOOD_TILL_CANCEL"}, r


def test_a_refused_cancel_says_what_the_old_stop_is_now(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for st, placed, words in (("WORKING", 0, "still there"), ("CANCELED", 1, "working"), ("FILLED", 0, "filled before")):
        c = Broker([_lone_stop()])
        offer = _go(trader, c)["needs_swap"]

        def cancel(_h, oid, st=st, c=c):
            c._find(oid)["status"] = st
            return Resp(400, text="no")
        c.cancel_order = cancel
        r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
        assert len(c.placed) == placed and words in (r["error"] or r["message"]), (st, r)


def test_half_a_pair_names_each_leg_and_blocks(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    real = c.place_order

    def place(h, o):
        out = real(h, o)
        for k in c._find(int(out.headers["Location"].split("/")[-1]))["childOrderStrategies"]:
            if k["orderType"] == "LIMIT":
                k["status"] = "REJECTED"
        return out
    c.place_order = place
    r = _swap(trader, c)
    assert _blocked(trader) and "stop WORKING" in r["error"] and "target REJECTED" in r["error"] and len(c.placed) == 1, r


# ---- audit pass 2 ---------------------------------------------------------------------------------

def test_the_old_exit_gone_while_the_question_was_open_sends_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for st in ("FILLED", "CANCELED"):
        c = Broker([_lone_stop()])
        offer = _go(trader, c)["needs_swap"]
        c._find(51)["status"] = st                      # the position read still lags at 57
        r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
        assert not r["ok"] and "gone since you confirmed" in r["error"] and c.placed == [] and c.cancelled == [], r


def test_a_queued_or_unreadable_pair_does_not_block_a_good_answer(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    for queued in (True, False):
        c = Broker([_lone_stop()])
        offer = _go(trader, c)["needs_swap"]
        real = c.order_details

        def details(h, oid, c=c, real=real, queued=queued):
            if c.placed and oid != 51:
                if not queued:
                    raise ConnectionError
                for k in c._find(oid)["childOrderStrategies"]:
                    k["status"] = "QUEUED"
            return real(h, oid)
        c.order_details = details
        r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
        assert r["ok"] and not _blocked(trader) and len(c.placed) == 1, r
        assert queued or "second time" in r["message"]


def test_a_refused_cancel_of_a_stop_on_its_way_out_is_waited_for(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_lone_stop()])
    offer = _go(trader, c)["needs_swap"]
    real, reads = c.order_details, []

    def cancel(_h, oid):
        c._find(oid)["status"] = "PENDING_CANCEL"
        return Resp(400, text="no")

    def details(h, oid):
        reads.append(oid)
        if reads.count(51) == 3:
            c._find(51)["status"] = "CANCELED"
        return real(h, oid)
    c.cancel_order, c.order_details = cancel, details
    r = trader.set_exits("MXR", STOP, TGT, [], set(), swap=offer)
    assert r["ok"] and len(c.placed) == 1, r
