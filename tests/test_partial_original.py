"""A partial as a percent of the trade's original size (Simon, 2026-12-27)."""
from datetime import datetime, timezone

import pytest

from companion import trading
from companion.pad.presets import clean_layout
from companion.pnl import Trade
from companion.trading import original_part, part_of
from companion.view import build_state, original_size
from tests.test_pnl import _state, txn
from tests.test_trading import Broker, _mu_oco, trader  # noqa: F401  (fixture)


def _orig(size, n, closes=False, side="SHORT"):              # the test broker holds MXR short 57
    return {"size": size, "n": n, "closes": closes, "side": side}


def _account(qty):
    return {"securitiesAccount": {"positions": [{"instrument": {"symbol": "TSX", "assetType": "EQUITY"}, "longQuantity": qty,
            "shortQuantity": 0, "averagePrice": 10.0, "longOpenProfitLoss": 0.0, "marketValue": 10.0 * qty}]}}


BUY = txn("2026-10-20T14:00:00+0000", "TSX", 100, 10.0, "OPENING")
SELL = txn("2026-10-20T14:05:00+0000", "TSX", -40, 12.0, "CLOSING")


def test_original_is_the_largest_size_held_in_the_trade():
    one = lambda txns, qty: _state(txns, _account(qty))["positions"][0]["original_qty"]
    assert one([BUY], 100) == 100
    assert one([BUY, SELL], 60) == 100                          # a partial does not lower it
    small = txn("2026-10-20T14:10:00+0000", "TSX", 20, 11.0, "OPENING")
    big = txn("2026-10-20T14:10:00+0000", "TSX", 90, 11.0, "OPENING")
    assert one([BUY, SELL, small], 80) == 100                   # an add below it changes nothing
    assert one([BUY, SELL, big], 150) == 150                    # an add past it raises it


def _order(oid, instr, *runs):
    """An order with executions Schwab shows before their transactions: (time, quantity)."""
    return {"orderId": oid, "status": "FILLED", "orderLegCollection": [
        {"legId": 1, "instruction": instr, "instrument": {"assetType": "EQUITY", "symbol": "TSX"}}],
        "orderActivityCollection": [{"executionType": "FILL", "executionLegs": [
            {"legId": 1, "quantity": q, "price": 11.0, "time": f"2026-10-20T{t}+0000"} for t, q in runs]}]}


def _now(txns, qty, orders=(), fresh=True):
    st = build_state(account=_account(qty), orders=list(orders), txns=txns, quotes={}, prev_session={}, freshness={},
                     history_complete=True, orders_fresh=fresh, auth_hours_left=100,
                     now=datetime(2026, 10, 20, 15, 0, tzinfo=timezone.utc))
    return st["positions"][0]["original_qty"]


def test_original_stays_known_when_only_the_orders_show_the_partial():
    assert _now([BUY], 60) is None                              # nothing explains the 60
    sold = _order(7, "SELL", ("14:05:00", 40))
    assert _now([BUY], 60, [sold]) == 100
    assert _now([BUY], 60, [sold], fresh=False) is None         # old orders prove nothing
    assert _now([BUY, {**SELL, "orderId": 7}], 60, [sold]) == 100       # listed now: not counted twice


def test_a_close_and_smaller_reentry_never_uses_the_old_trades_size():
    out, again = _order(7, "SELL", ("14:05:00", 100)), _order(8, "BUY", ("14:06:00", 50))
    assert _now([BUY], 50) is None                              # neither listed anywhere yet
    assert _now([BUY], 50, [out]) is None
    assert _now([BUY], 50, [out, again]) == 50                  # the new trade's own size, not 100


def test_an_unlisted_partial_before_a_listed_add_does_not_inflate_the_original():
    add = {**txn("2026-10-20T14:10:00+0000", "TSX", 60, 11.0, "OPENING"), "orderId": 9}
    assert _now([BUY, add], 120, [_order(7, "SELL", ("14:05:00", 40))]) == 120      # 100, 60, 120: never 160


def test_a_half_listed_order_counts_only_the_rest():
    sold = _order(7, "SELL", ("14:05:00", 25), ("14:05:01", 15))
    half = {**txn("2026-10-20T14:05:00+0000", "TSX", -25, 11.0, "CLOSING"), "orderId": 7}
    assert _now([BUY, half], 60, [sold]) == 100


def test_original_unknown_without_a_start_or_a_trade():
    t = Trade("TSX", "EQUITY", "TSX", "LONG", 1.0, None, max_qty=100, position=100)
    assert original_size(t, "LONG", 100, 100) is None
    assert original_size(None, "LONG", 100, 0) is None


def test_whole_shares_are_not_lost_to_floats():
    assert part_of(100, 0.29) == 29 and part_of(90, 0.25) == 22 and part_of(57, 0.5) == 28 and part_of(3, 0.25) == 0


@pytest.mark.parametrize("orig, pct, size, n, word", [
    (_orig(100, 25), 0.25, 75, 25, None),
    (_orig(100, 25, True), 0.25, 25, 25, None),
    (_orig(100, 25), 0.25, 25, 0, "would now close"),           # the button did not say it closes
    (_orig(100, 25, True), 0.25, 75, 0, "no longer closes"),
    (_orig(100, 50), 0.5, 25, 0, "only 25 are left"),
    (_orig(150, 25), 0.25, 75, 0, "not the 25"),                # the original grew since the button was drawn
    (_orig(None, 25), 0.25, 75, 0, "not known"),
    (_orig(100, None), 0.25, 75, 0, "could not be read"),
    (_orig(100, 100, True), 1.0, 100, 0, "between 0 and 100"),
    (_orig(3, 0), 0.25, 3, 0, "less than 1"),
    (_orig(100, 25), 0.25, 200, 0, "grew"),                     # an add filled since the snapshot
    (_orig(100, 25.9), 0.25, 75, 0, "could not be read"),
    (_orig(100, True), 0.01, 75, 0, "could not be read"),
])
def test_original_part(orig, pct, size, n, word):
    got, why = original_part(orig, pct, size, "shares")
    assert got == n and (why is None if word is None else word in why and "Nothing sent" in why), (got, why)


def test_partial_of_the_original_sends_that_count_and_protects_the_rest(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    trader._client = Broker([_mu_oco()])                        # short 57 now, 80 at its largest
    r = trader.take_partial("MXR", 0.25, None, [], set(), mode="market", original=_orig(80, 20))
    assert r["ok"], r
    partial, rebuild = trader._client.placed
    assert partial["orderLegCollection"][0]["quantity"] == 20
    assert {c["orderLegCollection"][0]["quantity"] for c in rebuild["childOrderStrategies"]} == {37}


def test_a_mismatch_sends_nothing_and_a_labelled_close_closes(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    trader._client = Broker([_mu_oco()])
    for o in (_orig(228, 57), _orig(228, 40), _orig(400, 100), _orig(None, 57), _orig(80, 20, side="LONG")):
        r = trader.take_partial("MXR", 0.25, None, [], set(), mode="market", original=o)
        assert not r["ok"] and "Nothing sent" in r["error"], r
    assert trader._client.placed == []
    trader.take_partial("MXR", 0.25, None, [], set(), mode="market", original=_orig(228, 57, True))
    assert trader._client.placed[0]["orderLegCollection"][0]["quantity"] == 57


def test_the_route_uses_the_servers_original_not_the_pages(monkeypatch):
    from fastapi.testclient import TestClient
    from companion import app as appmod
    got = {}
    monkeypatch.setattr(appmod.poller, "snapshot", lambda: {"positions": [{"symbol": "TSX", "original_qty": 100.0, "side": "LONG"}]})
    monkeypatch.setattr(appmod.poller, "order_snapshot", lambda: [])
    monkeypatch.setattr(appmod.trader, "take_partial", lambda *a, **k: got.update(original=a[-1]) or {"ok": True})
    c = TestClient(appmod.app, base_url="http://127.0.0.1:8770")
    h = {"X-Companion": "1", "Origin": "http://127.0.0.1:8770"}
    go = lambda **b: c.post("/api/position/partial", json={"symbol": "TSX", "pct": 0.25, "mode": "mid", **b}, headers=h).json()
    assert go(of="original", n=25, closes=False, size=999)["ok"]
    assert got["original"] == {"size": 100.0, "side": "LONG", "n": 25, "closes": False}
    assert go()["ok"] and got["original"] is None               # as before: of what is left
    got.clear()
    assert not go(of="origin")["ok"] and not got


def test_pad_button_percent_of():
    one = lambda **k: clean_layout({"buttons": [{"id": "p1", "label": "x", "kind": "position", "action": "partial", **k}]})["buttons"][0]
    assert one(pct=25)["of"] == "left"                          # layouts saved before this keep their meaning
    assert one(pct=25, of="original")["of"] == "original"
    assert "of" not in one(part="shares", shares=10, of="original")
    with pytest.raises(ValueError, match="percent of"):
        one(pct=25, of="start")
