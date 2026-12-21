"""Protect fill: a partly filled bracket entry whose exits wait at Schwab (SNDK 2026-12-01).

Fake Schwab only: nothing here talks to Schwab."""
import copy

import pytest

from companion import trading
from companion.orders import stuck_entries
from tests.test_trading import Broker, JsonResp, Resp, trader  # noqa: F401 (fixture)


def _kid(oid, otype, qty=287, status="AWAITING_PARENT_ORDER", instr="SELL", sym="SNDK", **px):
    return {"orderId": oid, "orderStrategyType": "SINGLE", "orderType": otype, "status": status,
            "duration": "DAY", "quantity": qty, "filledQuantity": 0, **px,
            "orderLegCollection": [{"instruction": instr, "quantity": qty,
                                    "instrument": {"symbol": sym, "assetType": "EQUITY"}}]}


def _sndk(filled=556, status="WORKING", kids_status="AWAITING_PARENT_ORDER", two=True, stop=87.73,
          trail=False, side="LONG"):
    """The real SNDK order 1008849895609 (574 @ 88.60, two OCOs), as Schwab showed it."""
    out = "SELL" if side == "LONG" else "BUY_TO_COVER"

    def oco(oid, target, q):
        kids = [_kid(oid + 1, "LIMIT", q, kids_status, out, price=target)]
        if trail:
            kids.append(_kid(oid + 2, "TRAILING_STOP", q, kids_status, out, stopPriceOffset=0.5,
                             stopPriceLinkType="VALUE", stopPriceLinkBasis="MARK"))
        elif stop is not None:
            kids.append(_kid(oid + 2, "STOP", q, kids_status, out, stopPrice=stop))
        if len(kids) == 1:
            return kids[0]
        return {"orderId": oid, "orderStrategyType": "OCO", "status": kids_status, "childOrderStrategies": kids}

    targets = [(10, 89.47 if side == "LONG" else 87.0, 287), (20, 90.34 if side == "LONG" else 86.0, 287)] \
        if two else [(10, 90.34 if side == "LONG" else 86.0, 574)]
    return {"orderId": 1, "orderStrategyType": "TRIGGER", "orderType": "LIMIT", "status": status,
            "duration": "DAY", "price": 88.6, "quantity": 574, "filledQuantity": filled,
            "remainingQuantity": 574 - filled, "enteredTime": "2026-12-01T16:45:13+0000",
            "orderLegCollection": [{"instruction": "BUY" if side == "LONG" else "SELL_SHORT", "quantity": 574,
                                    "instrument": {"symbol": "SNDK", "assetType": "EQUITY"}}],
            "childOrderStrategies": [oco(oid, t, q) for oid, t, q in targets]}


# ---- detection ------------------------------------------------------------------------------

def test_the_real_sndk_shape_is_stuck_with_the_farthest_target():
    (x,) = stuck_entries([_sndk()])
    assert (x["order_id"], x["side"], x["filled"], x["remaining"]) == (1, "LONG", 556, 18)
    assert x["stop"] == 87.73 and x["target"] == 90.34 and x["dropped"] == [89.47]
    assert x["protectable"] and x["trail"] is None


def test_not_stuck_when_unfilled_fully_filled_or_exits_live():
    assert stuck_entries([_sndk(filled=0)]) == []
    assert stuck_entries([_sndk(filled=574, status="FILLED", kids_status="WORKING")]) == []
    assert stuck_entries([_sndk(kids_status="WORKING")]) == []
    assert stuck_entries([_sndk(status="CANCELED")]) == []


def test_a_known_terminal_entry_is_not_stuck():
    assert stuck_entries([_sndk()], known_terminal={1}) == []


def test_short_side_keeps_the_lowest_target():
    (x,) = stuck_entries([_sndk(side="SHORT", stop=90.0)])
    assert x["side"] == "SHORT" and x["target"] == 86.0 and x["dropped"] == [87.0]


def test_trailing_and_no_stop_shapes():
    (x,) = stuck_entries([_sndk(trail=True)])
    assert x["trail"] == {"offset": 0.5, "link": "VALUE", "basis": "MARK"} and x["stop"] is None
    (y,) = stuck_entries([_sndk(stop=None, two=False)])
    assert y["stop"] is None and y["target"] == 90.34 and y["protectable"]


def test_an_exit_on_another_symbol_is_not_protectable():
    o = _sndk()
    o["childOrderStrategies"][0]["childOrderStrategies"][0]["orderLegCollection"][0]["instrument"]["symbol"] = "XYZ"
    (x,) = stuck_entries([o])
    assert not x["protectable"] and "cannot rebuild" in x["why"]


# ---- Trader.protect_fill with a fake Schwab ------------------------------------------------

class Desk(Broker):
    """Broker plus Schwab's preview, holding the SNDK entry and the filled shares."""

    def __init__(self, entry, held=556.0, preview=None, rest_fills=False, cancel_http=200, cancel_stuck=False):
        super().__init__([entry], position=("SNDK", held, "EQUITY"))
        self.previewed, self.preview = [], preview
        self.rest_fills, self.cancel_http, self.cancel_stuck = rest_fills, cancel_http, cancel_stuck

    def preview_order(self, _h, order):
        self.previewed.append(copy.deepcopy(order))
        return self.preview or JsonResp(200, {"orderValidationResult": {"rejects": []}})

    def cancel_order(self, _h, oid):
        self.cancelled.append(oid)
        if self.cancel_http != 200:
            return Resp(self.cancel_http, text="nope")
        o = self._find(oid)
        if self.rest_fills:              # the last shares fill before the cancel lands
            o.update(status="FILLED", filledQuantity=574, remainingQuantity=0)
            self.qty = 574.0
            return Resp(200)
        if self.cancel_stuck:
            o["status"] = "PENDING_CANCEL"
            return Resp(200)

        def kill(n):
            n["status"] = "CANCELED"
            for ch in n.get("childOrderStrategies") or []:
                kill(ch)
        kill(o)
        o["remainingQuantity"] = 0
        return Resp(200)


@pytest.fixture
def desk(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)

    def use(**kw):
        trader._client = Desk(_sndk(**{k: kw.pop(k) for k in list(kw) if k in ("filled", "two", "stop", "trail")}),
                              **kw)
        return trader._client
    return use


def _actions(trader):
    return [(a["kind"], a["status"]) for a in trader.store.actions_since("2000-01-01")]


def test_protect_cancels_the_rest_then_one_oco_with_the_farthest_target(trader, desk):
    c = desk()
    r = trader.protect_fill(1, [], set())
    assert r["ok"], r
    assert c.cancelled == [1]
    (order,) = c.placed
    assert order["orderStrategyType"] == "OCO"
    limit, stop = order["childOrderStrategies"]
    assert limit["price"] == "90.34" and stop["stopPrice"] == "87.73"
    assert limit["orderLegCollection"][0]["quantity"] == 556 and limit["orderLegCollection"][0]["instruction"] == "SELL"
    assert c.previewed and c.previewed[0] == order        # Schwab previewed exactly what was sent
    assert "89.47 was dropped" in r["message"]
    assert ("protect", "DONE") in _actions(trader)


def test_preview_refused_cancels_nothing(trader, desk):
    c = desk(preview=JsonResp(200, {"orderValidationResult": {"rejects": [{"message": "no"}]}}))
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and "Nothing was sent" in r["error"]
    assert c.cancelled == [] and c.placed == []


def test_rest_fills_before_the_cancel_sends_nothing(trader, desk):
    c = desk(rest_fills=True)
    r = trader.protect_fill(1, [], set())
    assert r["ok"] and "filled before the cancel" in r["message"] and c.placed == []


def test_unconfirmed_cancel_blocks_the_symbol(trader, desk):
    c = desk(cancel_stuck=True)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and r["unresolved_close"] and c.placed == []
    assert "SNDK" in trader.unresolved_symbols()
    # Resolve (the user checked thinkorswim) unblocks it, like an unclear close.
    trader.resolve_close("SNDK")
    assert "SNDK" not in trader.unresolved_symbols()


def test_refused_cancel_sends_nothing_else(trader, desk):
    c = desk(cancel_http=400)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and c.placed == []


def test_more_shares_held_than_filled_is_refused(trader, desk):
    c = desk(held=700.0)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and "more than this entry filled" in r["error"]
    assert c.cancelled == [] and c.placed == []


def test_other_working_orders_on_the_symbol_are_refused(trader, desk):
    c = desk()
    c.orders[77] = _kid(77, "LIMIT", 10, status="WORKING", price=95.0)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and "other working order" in r["error"] and c.cancelled == []


def test_not_stuck_any_more_is_refused(trader, desk):
    c = desk(filled=0)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and "no longer partly filled" in r["error"] and c.cancelled == []


def test_an_unclear_earlier_close_blocks_protect(trader, desk):
    c = desk()
    trader.store.log_action("close", "SNDK", None, "UNKNOWN", "no answer")
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and r.get("unresolved_close") and c.cancelled == []


def test_single_target_ticket_drops_nothing(trader, desk):
    c = desk(two=False)
    r = trader.protect_fill(1, [], set())
    assert r["ok"] and "dropped" not in r["message"]
    assert c.placed[0]["childOrderStrategies"][0]["price"] == "90.34"


def test_trailing_stop_is_rebuilt_as_a_trailing_stop(trader, desk):
    c = desk(trail=True)
    r = trader.protect_fill(1, [], set())
    stop = c.placed[0]["childOrderStrategies"][1]
    assert stop["orderType"] == "TRAILING_STOP" and stop["stopPriceOffset"] == 0.5
    assert r["ok"], r


def test_no_stop_ticket_puts_the_target_back_and_says_no_stop(trader, desk):
    c = desk(stop=None, two=False)
    r = trader.protect_fill(1, [], set())
    (order,) = c.placed
    assert order["orderType"] == "LIMIT" and order["price"] == "90.34"
    assert not r["ok"] and "NO STOP" in r["error"]


# ---- audit fixes (independent Claude review, 2026-12-01) --------------------------------------

def test_a_refusal_never_blocks_the_symbol(trader, desk):
    desk(held=700.0)
    assert not trader.protect_fill(1, [], set())["ok"]
    assert "SNDK" not in trader.unresolved_symbols()
    assert trader._blocked("SNDK", trader._client) is None


def test_an_open_block_is_checked_first_and_never_settled_by_a_refusal(trader, desk):
    c = desk(filled=0)                   # nothing stuck any more: would be a refusal
    trader.store.log_action("protect", "SNDK", 1, "UNKNOWN", "cancel not confirmed")
    r = trader.protect_fill(1, [], set())
    assert r.get("unresolved_close") and "SNDK" in trader.unresolved_symbols()


def test_a_server_error_on_the_cancel_is_confirmed_by_reading_the_order(trader, desk, monkeypatch):
    c = desk()
    real = c.cancel_order

    def flaky(h, oid):
        real(h, oid)                     # Schwab did cancel it, then answered 502
        return Resp(502)
    monkeypatch.setattr(c, "cancel_order", flaky)
    r = trader.protect_fill(1, [], set())
    assert r["ok"] and len(c.placed) == 1


def test_exits_not_cancelled_with_the_entry_send_nothing(trader, desk, monkeypatch):
    c = desk()

    def only_parent(h, oid):
        c.cancelled.append(oid)
        c._find(oid)["status"] = "CANCELED"   # the waiting children stay AWAITING_PARENT_ORDER
        return Resp(200)
    monkeypatch.setattr(c, "cancel_order", only_parent)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and r["unresolved_close"] and c.placed == []


def test_a_failure_after_the_cancel_says_it_was_cancelled_and_blocks(trader, desk, monkeypatch):
    c = desk()
    calls = {"n": 0}
    real = c.account_details

    def boom(h, fields=None):
        calls["n"] += 1
        if calls["n"] > 1:               # the first read (before the cancel) works
            raise RuntimeError("down")
        return real(h, fields)
    monkeypatch.setattr(c, "account_details", boom)
    r = trader.protect_fill(1, [], set())
    assert not r["ok"] and "WAS cancelled" in r["error"] and r["unresolved_close"]
    assert "SNDK" in trader.unresolved_symbols()


def test_what_the_confirm_showed_must_still_hold(trader, desk):
    c = desk()
    bad = {"filled": 500, "stop": 87.73, "trail_offset": None, "target": 90.34}
    r = trader.protect_fill(1, [], set(), expect=bad)
    assert not r["ok"] and "changed since you confirmed" in r["error"] and c.cancelled == []
    good = {"filled": 556, "stop": 87.73, "trail_offset": None, "target": 90.34}
    assert trader.protect_fill(1, [], set(), expect=good)["ok"]


def test_a_missing_expect_from_the_page_is_refused(trader, desk):
    c = desk()
    r = trader.protect_fill(1, [], set(), expect="missing")
    assert not r["ok"] and c.cancelled == []


def test_an_option_order_on_the_underlying_does_not_refuse_a_stock(trader, desk):
    c = desk()
    opt = _kid(77, "LIMIT", 1, status="WORKING", price=1.0, sym="SNDK  261218C00090000")
    opt["orderLegCollection"][0]["instrument"].update(assetType="OPTION", underlyingSymbol="SNDK")
    c.orders[77] = opt
    assert trader.protect_fill(1, [], set())["ok"]


def test_first_fill_time_comes_from_the_executions():
    o = _sndk()
    o["orderActivityCollection"] = [
        {"executionType": "FILL", "executionLegs": [{"quantity": 442, "price": 88.6, "time": "2026-12-01T16:45:14+0000"}]},
        {"executionType": "FILL", "executionLegs": [{"quantity": 114, "price": 88.6, "time": "2026-12-01T16:45:19+0000"}]}]
    (x,) = stuck_entries([o])
    assert x["first_fill"] == "2026-12-01T16:45:14+0000"
    assert stuck_entries([_sndk()])[0]["first_fill"] is None
