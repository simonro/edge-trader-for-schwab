"""Set target changes the target in place (public issue 16).

Some accounts refuse a new stop + target OCO for shares the old exits still hold, so a working pair of
one fixed stop and one target is changed with Schwab's replace, like Move stop. Fake Schwab only."""
from companion import trading
from tests.test_trading import Broker, JsonResp, Resp, _leaf, _mu_oco, _mu_quote, trader  # noqa: F401 (fixture)


def _last(trader):
    return trader.store.actions_since("2000-01-01")[-1]      # rows of one millisecond keep the order written


def _target_now(c):
    tg = [k for o in c.orders.values() for k in o.get("childOrderStrategies") or []
          if k.get("orderType") == "LIMIT" and k.get("status") == "WORKING"]
    return [k["price"] for k in tg]


def test_set_target_replaces_only_the_target(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)
    c = trader._client = Broker([_mu_oco()])                   # short 57, stop 913.23, target 900.18
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert r["ok"] and "Stop 913.23 unchanged; OCO kept" in r["message"], r
    assert c.placed == []                                      # no new OCO
    (oid, body), = c.replaced
    assert body["orderType"] == "LIMIT" and body["price"] == "898.00" and body["duration"] == "DAY"
    assert body["orderLegCollection"][0]["quantity"] == 57
    assert "stopPrice" not in body
    assert _target_now(c) == [898.0]


def test_set_target_in_r_replaces_too(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)
    c = trader._client = Broker([_mu_oco()])
    r = trader.set_target("MXR", None, 3, [], set(), {"side": "SHORT", "entry": 910.0, "rps": 3.0})
    assert r["ok"] and r["target"] == "901.00" and c.replaced[0][1]["price"] == "901.00", r


def test_same_price_sends_nothing(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)
    c = trader._client = Broker([_mu_oco()])
    r = trader.set_target("MXR", "900.18", None, [], set(), None)
    assert r["ok"] and "Nothing was sent" in r["message"]
    assert c.placed == [] and not getattr(c, "replaced", [])


def test_a_refused_replace_keeps_the_old_exits(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)

    class Refuses(Broker):
        def replace_order(self, h, oid, body):
            self.replaced = getattr(self, "replaced", []) + [(oid, body)]
            return Resp(400, text="order cannot be replaced")
    c = trader._client = Refuses([_mu_oco()])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "refused the new target" in r["error"] and "should still be working" in r["error"]
    assert c.placed == [] and _target_now(c) == [900.18]
    assert _last(trader)["status"] == "REJECTED"


def test_no_answer_says_it_may_have_changed(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)

    class Silent(Broker):
        def replace_order(self, h, oid, body):
            raise TimeoutError("read timed out")
    trader._client = Silent([_mu_oco()])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "MAY have been changed" in r["error"]
    assert _last(trader)["status"] == "UNKNOWN"


def test_an_accepted_replace_that_schwab_then_rejects_says_why(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)

    class LaterRejects(Broker):
        def replace_order(self, h, oid, body):
            r = super().replace_order(h, oid, body)
            new = self._find(oid + 1000)
            new.update(status="REJECTED", statusDescription="Shares are held by another order")
            return r
    trader._client = LaterRejects([_mu_oco()])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "REJECTED: Shares are held by another order" in r["error"], r
    assert "old target 900.18 is REPLACED" in r["error"] and "NO target" in r["error"]


def test_a_replaced_target_that_fills_at_once_is_a_close(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)

    class Fills(Broker):
        def replace_order(self, h, oid, body):
            r = super().replace_order(h, oid, body)
            self._find(oid + 1000).update(status="FILLED", filledQuantity=57)
            for o in self.orders.values():
                for k in o.get("childOrderStrategies") or []:
                    if k.get("orderType") == "STOP":
                        k["status"] = "CANCELED"
            self.qty = 0.0
            return r
    trader._client = Fills([_mu_oco()])
    r = trader.set_target("MXR", "900.00", None, [], set(), None)
    assert r["ok"] and "filled as it entered: position closed" in r["message"], r


def test_exits_not_in_one_oco_still_get_a_new_oco(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)
    oco = _mu_oco()
    tgt, stop = oco["childOrderStrategies"]
    lone_stop = {**stop, "orderStrategyType": "SINGLE"}
    lone_tgt = {**tgt, "orderStrategyType": "SINGLE"}
    c = trader._client = Broker([lone_stop, lone_tgt])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not getattr(c, "replaced", []) and len(c.placed) == 1, r
    assert c.placed[0]["orderStrategyType"] == "OCO"


def test_a_new_oco_that_schwab_then_rejects_says_why(trader, monkeypatch):
    # The exact report in issue 16: the new OCO was accepted, then not working. Now Schwab's reason shows.
    _mu_quote(trader, monkeypatch)
    monkeypatch.setattr(trader, "_replace_target", lambda *a, **k: None)

    class Rejects(Broker):
        def place_order(self, h, order):
            r = super().place_order(h, order)
            new = self.orders[max(self.orders)]
            new["status"] = "REJECTED"
            new["statusDescription"] = "Insufficient shares available"
            for k in new.get("childOrderStrategies") or []:
                k["status"] = "REJECTED"
            return r
    trader._client = Rejects([_mu_oco()])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "Schwab shows the new order as REJECTED" in r["error"], r


def test_a_partly_filled_target_is_not_replaced(trader, monkeypatch):
    # Audit H1: 20 of 57 filled after the position was read; a replace would buy 57 again.
    _mu_quote(trader, monkeypatch)
    class FillsMeanwhile(Broker):
        def order_details(self, h, oid):
            r = super().order_details(h, oid)
            return JsonResp(200, {**r.json(), "filledQuantity": 20, "remainingQuantity": 37}) if oid == 52 else r
    c = trader._client = FillsMeanwhile([_mu_oco()])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "partly filled" in r["error"] and "Nothing was sent" in r["error"]
    assert c.placed == [] and not getattr(c, "replaced", [])


def test_mixed_day_and_gtc_exits_are_rebuilt_as_one(trader, monkeypatch):
    # Audit M3: a GTC stop with a DAY target keeps the new-OCO rebuild, which makes both GTC.
    _mu_quote(trader, monkeypatch)
    oco = _mu_oco()
    oco["childOrderStrategies"][0]["duration"] = "GOOD_TILL_CANCEL"
    oco["childOrderStrategies"][1]["duration"] = "DAY"
    c = trader._client = Broker([oco])
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert r["ok"] and not getattr(c, "replaced", []), r
    assert {k["duration"] for k in c.placed[0]["childOrderStrategies"]} == {"GOOD_TILL_CANCEL"}


def test_auto_breakeven_still_works_after_an_in_place_target_change(trader, monkeypatch):
    from tests.test_trading import _ticket_tree
    _mu_quote(trader, monkeypatch)
    trader._client = Broker([_ticket_tree(_mu_oco())])
    trader.store.insert_ticket({"ticket_id": "t-mxr", "symbol": "MXR", "side": "SHORT", "qty": 57, "limit": "908.00",
                                "stop": "913.23", "target": "900.18", "risk": 300.0, "request": {}})
    trader.store.update_ticket("t-mxr", "ACCEPTED", order_id=40)
    trader.store.add_auto_be("t-mxr", "MXR")
    assert trader.set_target("MXR", "898.00", None, [], set(), None)["ok"]
    assert trader.store.set_auto_be("t-mxr", "SENDING", only_from="PENDING")
    r = trader.auto_breakeven("t-mxr", "MXR", "SHORT", 908.0, [], set())
    assert r["state"] == "DONE", r
    assert trader._client.replaced[-1][1]["stopPrice"] == "908.00"
