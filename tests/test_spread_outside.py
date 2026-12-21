"""Verticals opened in thinkorswim: recognized as one row, taken over on a click. Nothing talks to Schwab."""
import copy
from datetime import date

import pytest

from companion.spreads.outside import recognize, vertical_of
from companion.spreads.spreads import SpreadBook
from companion.store import Store
from companion.view import private_view

from test_spread_desk import HI_C, HI_P, LO_C, LO_P, desk  # noqa: F401  (the fake Schwab desk)

TODAY = date(2026, 11, 3)


def order(near=LO_C, far=HI_C, buy=LO_C, qty=1, px=(9.27, 4.52), oid=900, status="FILLED", **kw):
    legs = [{"legId": i, "quantity": float(qty), "instruction": "BUY_TO_OPEN" if s == buy else "SELL_TO_OPEN",
             "instrument": {"assetType": "OPTION", "symbol": s, "underlyingSymbol": "NFLX",
                            "optionDeliverables": [{"symbol": "NFLX", "deliverableUnits": 100.0}]}}
            for i, s in ((1, near), (2, far))]
    ex = [{"legId": i, "quantity": float(qty), "price": p, "time": "2026-11-02T15:13:05+0000"} for i, p in ((1, px[0]), (2, px[1]))]
    return {"orderId": oid, "status": status, "complexOrderStrategyType": "VERTICAL", "orderType": "NET_DEBIT",
            "quantity": float(qty), "filledQuantity": float(qty), "price": 4.75, "enteredTime": "2026-11-02T14:36:49+0000",
            "orderLegCollection": legs, "orderActivityCollection": [{"executionType": "FILL", "executionLegs": ex}], **kw}


def row(sym, side, qty=1, fills=("1:4",), ledger="MATCH"):
    return {"symbol": sym, "asset_type": "OPTION", "side": side, "qty": float(qty), "fill_ids": list(fills), "ledger": ledger,
            "held": "INTRADAY"}


ROWS = [row(LO_C, "LONG", fills=["1:4"]), row(HI_C, "SHORT", fills=["2:4"])]
OF = {"1:4": 900, "2:4": 900}


def test_a_call_debit_spread_and_its_numbers():
    v = vertical_of(order())
    assert v["kind"] == "CALL_DEBIT" and [l["symbol"] for l in v["legs"]] == [LO_C, HI_C] and v["qty"] == 1
    t = v["ticket"]
    assert (t["entry_limit"], t["width"], t["max_loss"], t["max_gain"], t["breakeven"]) == (4.75, 5.0, 475.0, 25.0, 654.75)
    assert v["created"] == "2026-11-02T15:13:05+00:00"


@pytest.mark.parametrize("near,far,buy,px,kind,be", [
    (HI_P, LO_P, LO_P, (9.0, 7.0), "PUT_CREDIT", 608.0), (HI_P, LO_P, HI_P, (9.0, 7.0), "PUT_DEBIT", 608.0),
    (LO_C, HI_C, HI_C, (9.0, 7.0), "CALL_CREDIT", 652.0)])
def test_every_kind_whatever_the_leg_order(near, far, buy, px, kind, be):
    v = vertical_of(order(near, far, buy, px=px))
    w = vertical_of(order(far, near, buy, px=px[::-1]))
    assert v["kind"] == w["kind"] == kind and v["legs"][0]["symbol"] == w["legs"][0]["symbol"] == near
    assert v["ticket"]["breakeven"] == w["ticket"]["breakeven"] == be


def test_orders_that_are_not_one_finished_standard_vertical():
    assert vertical_of(order(status="WORKING")) is None
    assert vertical_of(order(status="REPLACED")) is None
    assert vertical_of(order(complexOrderStrategyType="CUSTOM")) is None
    assert vertical_of(order(orderActivityCollection=[])) is None                 # fills not listed yet
    assert vertical_of(order(far=HI_P)) is None                                   # a call and a put
    closing = order(); closing["orderLegCollection"][0]["instruction"] = "BUY_TO_CLOSE"
    assert vertical_of(closing) is None
    odd = order(); odd["orderLegCollection"][1]["instrument"]["optionDeliverables"][0]["deliverableUnits"] = 50.0
    assert vertical_of(odd) is None
    ratio = order(); ratio["orderLegCollection"][1]["quantity"] = 2.0
    assert vertical_of(ratio) is None


def test_a_cancelled_rest_counts_what_filled():
    o = order(qty=2, status="CANCELED", quantity=5.0)
    assert vertical_of(o)["qty"] == 2


def test_recognized_only_when_the_account_holds_exactly_what_the_order_filled():
    assert [v["order_id"] for v in recognize([order()], ROWS, OF, TODAY)] == [900]
    assert recognize([order()], ROWS[:1], OF, TODAY) == []
    assert recognize([order()], [row(LO_C, "LONG", 2), ROWS[1]], OF, TODAY) == []
    assert recognize([order()], [row(LO_C, "SHORT"), ROWS[1]], OF, TODAY) == []
    assert recognize([order()], ROWS, OF, date(2026, 11, 7)) == []                # expired


def test_a_leg_built_by_other_fills_is_not_that_spread():
    assert recognize([order()], ROWS, {"1:4": 900, "2:4": 901}, TODAY) == []
    assert recognize([order()], ROWS, {"1:4": 900}, TODAY) == []                  # a fill of an unknown order
    old = [row(LO_C, "LONG", fills=[], ledger="MISMATCH"), row(HI_C, "SHORT", fills=[], ledger="MISMATCH")]
    assert len(recognize([order()], old, {}, TODAY)) == 1                         # older than the fill history


def test_the_book_finds_it_in_todays_orders_or_in_the_store(tmp_path):
    book = SpreadBook(Store(tmp_path / "o.db"))
    book.store.save_transactions([{"activityId": a, "orderId": 900, "time": "2026-11-02T15:13:05+0000", "type": "TRADE"} for a in (1, 2)])
    assert book.outside([], ROWS, TODAY) == []
    assert len(book.outside([order()], ROWS, TODAY)) == 1
    book.store.save_orders([order()])
    assert len(book.outside([], ROWS, date(2026, 11, 4))) == 1                    # next day: from the store
    book.create("t1", "NFLX", "CALL_DEBIT", vertical_of(order())["legs"], 1)
    assert book.outside([order()], ROWS, TODAY) == []                             # a ledger spread owns the contracts


def take(desk, **kw):
    c = desk.t._client
    c.orders[900] = order(**kw)
    c.positions = {LO_C: 1, HI_C: -1}
    return desk.adopt(900, {900})


def test_manage_as_spread_records_it_open_and_sends_nothing(desk):
    desk.t.arm(False)                                        # no order: no arming needed
    r = take(desk)
    assert r["ok"], r
    c, book = desk.t._client, desk.book
    assert c.placed == [] and c.cancelled == []
    sp = book.get(r["spread_id"])
    assert sp["state"] == "OPEN" and sp["entry_order_id"] == 900 and book.held_units(sp) == 1
    assert sp["created"] == "2026-11-02T15:13:05+00:00" and book.view(sp)["adopted"] is True
    book.reconcile([], {LO_C: 1.0, HI_C: -1.0}, TODAY, True)  # the entry is read from the store on later days
    assert book.get(r["spread_id"])["state"] == "OPEN" and book.to_follow([]) == []
    assert "leg of a companion spread" in desk.t._spread_gate([HI_C])["error"]
    assert not desk.adopt(900, {900})["ok"]


def test_its_close_is_the_paired_close(desk):
    sid = take(desk)["spread_id"]
    r = desk.close({"spread_id": sid, "expected_limit": "1.80"})
    assert r["ok"], r
    o = desk.t._client.placed[0]
    assert o["orderType"] == "NET_CREDIT" and {l["instruction"] for l in o["orderLegCollection"]} == {"SELL_TO_CLOSE", "BUY_TO_CLOSE"}


def test_taking_over_is_refused_when_something_does_not_fit(desk):
    c = desk.t._client
    assert "does not show" in desk.adopt(900, set())["error"]
    c.orders[900], c.positions = order(), {LO_C: 1}
    assert "no longer holds" in desk.adopt(900, {900})["error"]
    c.positions = {LO_C: 1, HI_C: -1}
    w = copy.deepcopy(order(oid=901, status="WORKING")); w["orderActivityCollection"], w["filledQuantity"] = [], 0.0
    c.orders[901] = w
    assert "901" in desk.adopt(900, {900})["error"]
    del c.orders[901]
    desk.sweep_fresh = lambda: False
    assert not desk.adopt(900, {900})["ok"]
    desk.sweep_fresh = lambda: True
    desk.t.store.log_action("close", LO_C, None, "UNKNOWN", "")
    assert "open outcome" in desk.adopt(900, {900})["error"]
    assert desk.book.active() == [] and desk.book.unconfirmed() is None and c.placed == []


def test_released_by_resolve_it_can_be_taken_over_again(desk):
    sid = take(desk)["spread_id"]
    desk.book.set_state(sid, "BROKEN", "x")
    assert desk.book.resolve(sid)[0]
    assert take(desk)["ok"]


def test_private_view_hides_a_carried_one():
    out = {**vertical_of(order()), "order_id": 900}
    day = {"positions": ROWS, "outside_spreads": [out]}
    assert private_view(day)["outside_spreads"] == [out]
    carried = {"positions": [{**ROWS[0], "held": "CARRIED"}, ROWS[1]], "outside_spreads": [out]}
    assert private_view(carried)["outside_spreads"] == []


# ---- after the audit ------------------------------------------------------------------------------

def test_an_spxw_vertical_is_recognized_with_schwabs_own_names():
    near, far = "SPXW  261106P06800000", "SPXW  261106P06790000"
    o = order(near, far, far, px=(9.0, 7.0))
    for l in o["orderLegCollection"]:
        l["instrument"].update(underlyingSymbol="SPXW", optionDeliverables=[{"symbol": "$SPX", "deliverableUnits": 100.0}])
    assert vertical_of(o)["kind"] == "PUT_CREDIT"
    o["orderLegCollection"][0]["instrument"]["optionDeliverables"][0]["symbol"] = "$NDX"
    assert vertical_of(o) is None


def test_an_old_resting_entry_is_found_after_it_fills(tmp_path, monkeypatch):
    from companion.spreads import spreads
    book = SpreadBook(Store(tmp_path / "o.db"))
    book.store.save_transactions([{"activityId": a, "orderId": 900, "time": "2026-11-02T15:13:05+0000", "type": "TRADE"} for a in (1, 2)])
    book.store.save_orders([order(status="WORKING")])
    assert book.outside([], ROWS, TODAY) == []
    book.store.save_orders([order()])
    now = spreads.time.monotonic()
    monkeypatch.setattr(spreads.time, "monotonic", lambda: now + spreads.OLD_ORDERS + 1)
    assert len(book.outside([], ROWS, TODAY)) == 1


def test_fills_that_contradict_the_order_count_even_while_the_ledger_lags():
    late = [row(LO_C, "LONG", fills=["1:4"], ledger="MISMATCH"), row(HI_C, "SHORT", fills=[], ledger="MISMATCH")]
    assert recognize([order()], late, {"1:4": 901}, TODAY) == []
    assert recognize([order()], late, {"1:4": 900}, TODAY)[0]["ready"] is False      # shown, not yet to take over
    assert recognize([order()], ROWS, OF, TODAY)[0]["ready"] is True
    assert recognize([order()], late, {"1:4": 900}, date(2027, 1, 5)) == []          # (expired by then)


def test_stop_managing_undoes_it(desk):
    sid = take(desk)["spread_id"]
    assert desk.release(sid)["ok"]
    assert desk.book.owner_of([LO_C]) is None and desk.t._spread_gate([LO_C]) is None
    assert not desk.release(sid)["ok"] and desk.t._client.placed == []
    assert take(desk)["ok"]


def test_stop_managing_is_refused_with_an_order_out_or_for_its_own_spreads(desk):
    sid = take(desk)["spread_id"]
    desk.book.attach_order(sid, "target", 950)                      # sent, not seen yet
    assert "still be working" in desk.release(sid)["error"]
    own = desk.book.create("ticket-1", "NFLX", "PUT_CREDIT", [{"symbol": HI_P, "side": "SHORT"}, {"symbol": LO_P, "side": "LONG"}], 1,
                           state="OPEN")
    assert "opened outside" in desk.release(own)["error"]
    assert desk.book.owner_of([LO_C]) and desk.book.owner_of([HI_P])


def test_partly_filled_then_cancelled_closes_only_what_is_held(desk):
    c = desk.t._client
    c.orders[900] = order(qty=2, status="CANCELED", quantity=5.0)
    c.positions = {LO_C: 2, HI_C: -2}
    sid = desk.adopt(900, {900})["spread_id"]
    assert desk.close({"spread_id": sid, "expected_limit": "1.80", "qty": 1})["qty"] == 1
    assert c.placed[0]["quantity"] == 1


def test_a_target_on_a_taken_over_spread(desk):
    sid = take(desk)["spread_id"]
    p = desk.target_plan(sid, price="4.90")
    assert p["ok"], p
    r = desk.set_target({"spread_id": sid, "expected_limit": p["limit"]})
    assert r["ok"], r
    o = desk.t._client.placed[0]
    assert o["duration"] == "GOOD_TILL_CANCEL" and o["quantity"] == 1 and o["orderType"] == "NET_CREDIT"


def test_the_journal_uses_the_record_that_is_still_managed(desk):
    from companion.journal.sync import Journal
    for _ in range(8):                                               # random ids: the order must not depend on them
        sid = take(desk)["spread_id"]
        j = Journal(desk.t.store)
        assert j._spread_orders()[900]["spread_id"] == sid
        assert desk.release(sid)["ok"]
