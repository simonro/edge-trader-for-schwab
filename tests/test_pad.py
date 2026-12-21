"""Quick entry pad: layout validation, the ticket request of an entry button, and the endpoints."""
from decimal import Decimal

import pytest

from companion.bracket import plan
from companion.pad.presets import MAX_BUTTONS, clean_layout, entry_estimate, entry_request, starter

Q = {"bid": 338.70, "ask": 338.80, "asset_type": "EQUITY", "found": True}


def _entry(**kw):
    b = {"id": "e1", "label": "Buy", "color": "green", "kind": "entry", "side": "LONG", "size_mode": "risk", "size": 500,
         "price": "ask", "offset": 0.05, "stop_mode": "box", "stop_type": "fixed", "target_r": 2}
    b.update(kw)
    return clean_layout({"cols": 3, "buttons": [b]})["buttons"][0]


def test_starter_layout_is_valid_and_round_trips():
    s = starter()
    assert s["version"] == 1 and 2 <= s["cols"] <= 6 and len(s["buttons"]) >= 6
    assert clean_layout(s) == s
    assert {b["kind"] for b in s["buttons"]} == {"entry", "position"}


def test_layout_drops_unknown_fields_and_refuses_bad_values():
    b = _entry(extra="<script>", onclick="x")
    assert "extra" not in b and "onclick" not in b
    base = {"id": "e1", "label": "Buy", "kind": "entry", "side": "LONG", "size": 500}
    for bad, word in (
            ({**base, "id": "E 1"}, "id"), ({**base, "label": ""}, "label"), ({**base, "label": "x" * 25}, "label"),
            ({**base, "label": "a\nb"}, "label"), ({**base, "color": "pink"}, "color"), ({**base, "kind": "script"}, "kind"),
            ({**base, "side": "BUY"}, "side"), ({**base, "size": "500"}, "number"), ({**base, "size": True}, "number"),
            ({**base, "size": 0}, "between"), ({**base, "size": 1e9}, "between"), ({**base, "size": float("nan")}, "between"),
            ({**base, "size_mode": "qty", "size": 10.5}, "whole"), ({**base, "price": "limit"}, "price"),
            ({**base, "price": "mid", "offset": 0.05}, "Ask or Bid"), ({**base, "price": "ask", "offset": 1.5}, "within"),
            ({**base, "price": "ask", "offset": 0.005}, "whole cents"), ({**base, "price": "ask", "offset": "0.05"}, "not a number"),
            ({**base, "stop_mode": "cents"}, "number"), ({**base, "stop_mode": "cents", "stop_cents": 0}, "between"),
            ({**base, "stop_mode": "cents", "stop_cents": 0.015}, "whole cents"), ({**base, "stop_type": "trail"}, "stop type"),
            ({**base, "target_r": 99}, "between"), ({**base, "target_r": False}, "number"),
            ({"id": "p1", "label": "x", "kind": "position", "action": "buy"}, "action"),
            ({"id": "p1", "label": "x", "kind": "position", "action": "partial", "pct": 100}, "between"),
            ({"id": "p1", "label": "x", "kind": "position", "action": "partial", "pct": 12.5}, "whole"),
            ({"id": "p1", "label": "x", "kind": "position", "action": "target"}, "number"),
            ({"id": "p1", "label": "x", "kind": "position", "action": "trail", "r": 50}, "between")):
        with pytest.raises(ValueError, match=word):
            clean_layout({"cols": 3, "buttons": [bad]})
    for bad in ([], {"buttons": "x"}, {"cols": 9, "buttons": []}, {"cols": 2.5, "buttons": []}, {"version": 2, "buttons": []},
                {"buttons": [base] * 2}, {"buttons": [{**base, "id": f"b{i}"} for i in range(MAX_BUTTONS + 1)]}):
        with pytest.raises(ValueError):
            clean_layout(bad)
    assert len(clean_layout({"buttons": [{**base, "id": f"b{i}"} for i in range(MAX_BUTTONS)]})["buttons"]) == MAX_BUTTONS


def test_entry_request_with_the_stop_box_matches_the_ticket_plan():
    req = entry_request(_entry(), " brvo ", "336.00", Q)
    assert req["symbol"] == "BRVO" and req["stop"] == "336.00" and req["entry"] == "ask" and req["entry_offset"] == 0.05
    assert req["risk"] == 500 and req["size_mode"] == "risk" and req["r"] == 2 and req["targets"] == 1
    p = plan(req["symbol"], req["side"], req["stop"], req["risk"], req["r"], Q["bid"], Q["ask"], entry=req["entry"],
             entry_offset=req["entry_offset"], size_mode=req["size_mode"], qty=req["qty"], target=bool(req["targets"]))
    assert p.ok and p.limit == Decimal("338.85") and p.target == Decimal("344.55")
    with pytest.raises(ValueError, match="stop box"):
        entry_request(_entry(), "BRVO", "  ", Q)


def test_cents_stop_is_measured_from_the_entry_the_planner_will_use():
    for side, price, off, want_entry, want_stop in (
            ("LONG", "ask", 0.05, "338.85", "338.65"), ("LONG", "bid", 0, "338.70", "338.50"),
            ("LONG", "mid", 0, "338.75", "338.55"), ("SHORT", "bid", -0.05, "338.65", "338.85"),
            ("SHORT", "mid", 0, "338.75", "338.95")):
        b = _entry(side=side, price=price, offset=off, stop_mode="cents", stop_cents=0.20)
        assert entry_estimate(b, Decimal("338.70"), Decimal("338.80")) == Decimal(want_entry), (side, price)
        req = entry_request(b, "BRVO", "", Q)
        assert req["stop"] == want_stop, (side, price, req["stop"])
        p = plan("BRVO", side, req["stop"], 500, 2, Q["bid"], Q["ask"], entry=price, entry_offset=req["entry_offset"])
        assert p.limit == Decimal(want_entry), (side, price)          # same entry as the estimate
        assert p.ok and p.per_share == Decimal("0.20"), p.errors
    # a market entry: 20c from the ask (bid for a short), sized from the padded market price
    m = _entry(price="market", offset=0, stop_mode="cents", stop_cents=0.20)
    assert entry_request(m, "BRVO", "", Q)["stop"] == "338.60"
    assert entry_request(_entry(side="SHORT", price="market", offset=0, stop_mode="cents", stop_cents=0.20), "BRVO", "", Q)["stop"] == "338.90"
    pm = plan("BRVO", "LONG", "338.60", 500, 2, Q["bid"], Q["ask"], entry="market")
    assert pm.ok and pm.per_share == Decimal("0.37")                  # 338.97 - 338.60: fewer shares, never more risk
    # crossing $1 the stop rounds tighter, never wider
    x = entry_request(_entry(price="ask", offset=0, stop_mode="cents", stop_cents=0.05), "PNY", "", {"bid": 1.01, "ask": 1.02})
    assert x["stop"] == "0.9700"
    # a penny stock: the stop stays on its own grid and above zero
    b = _entry(price="ask", offset=0, stop_mode="cents", stop_cents=0.05)
    req = entry_request(b, "PNY", "", {"bid": 0.5000, "ask": 0.5100, "asset_type": "EQUITY"})
    assert req["stop"] == "0.4600"
    with pytest.raises(ValueError, match="below"):
        entry_request(_entry(price="ask", offset=0, stop_mode="cents", stop_cents=0.60), "PNY", "",
                      {"bid": 0.5000, "ask": 0.5100, "asset_type": "EQUITY"})


def test_entry_request_refusals_and_quantity_buttons():
    b = _entry()
    for sym in ("", "AAPL  261120C00230000", "<b>", "toolongsymbolx"):
        with pytest.raises(ValueError):
            entry_request(b, sym, "1.00", Q)
    with pytest.raises(ValueError, match="stocks"):
        entry_request(b, "AAPL", "1.00", {**Q, "asset_type": "OPTION"})
    with pytest.raises(ValueError, match="not found"):
        entry_request(b, "ZZZZ", "1.00", {"found": False})
    for q in ({"bid": 0, "ask": 0}, {"bid": 5, "ask": 4}, {"bid": "x", "ask": 1}, {}):
        with pytest.raises(ValueError, match="quote"):
            entry_request(b, "BRVO", "1.00", q)
    pos = clean_layout({"buttons": [{"id": "p1", "label": "x", "kind": "position", "action": "close"}]})["buttons"][0]
    with pytest.raises(ValueError, match="not an entry"):
        entry_request(pos, "BRVO", "1.00", Q)
    qb = _entry(size_mode="qty", size=50, target_r=0, price="mid", offset=0)
    req = entry_request(qb, "BRVO", "336.00", Q)
    assert req["size_mode"] == "qty" and req["qty"] == 50 and req["risk"] == 0 and req["targets"] == 0 and req["entry_offset"] == 0


def _client(monkeypatch):
    from fastapi.testclient import TestClient
    from companion import app as appmod

    class Mem:
        def __init__(self): self.d = {}
        def get_setting(self, k, default=None): return self.d.get(k, default)
        def set_setting(self, k, v): self.d[k] = v
        def get_ticket(self, tid): return None
    monkeypatch.setattr(appmod.trader, "store", Mem())
    monkeypatch.setattr(appmod.trader, "quote", lambda sym, max_age=1.0: {**Q, "symbol": sym, "name": "Bravo Inc"})
    return appmod, TestClient(appmod.app, base_url="http://127.0.0.1:8770"), {"X-Companion": "1", "Origin": "http://127.0.0.1:8770"}


def test_pad_endpoints_save_validate_and_plan(monkeypatch):
    appmod, c, h = _client(monkeypatch)
    assert "pad" in appmod.FEATURES and c.get("/features/pad.js").status_code == 200
    first = c.get("/api/pad/layout").json()
    assert {k: v for k, v in first.items() if k != "rev"} == starter() and len(first["rev"]) == 12
    rev = appmod.UI["prefs_rev"]
    mine = {"cols": 4, "buttons": [{"id": "e1", "label": "Buy 20c", "kind": "entry", "side": "LONG", "size": 500, "price": "ask",
                                    "offset": 0.05, "stop_mode": "cents", "stop_cents": 0.2, "target_r": 2, "junk": 1},
                                   {"id": "p1", "label": "Half", "kind": "position", "action": "partial", "pct": 50, "price": "bid", "offset": -0.02}]}
    r = c.post("/api/pad/layout", json=mine, headers=h)
    assert r.status_code == 200 and r.json()["cols"] == 4 and "junk" not in r.json()["buttons"][0]
    assert appmod.UI["prefs_rev"] == rev + 1 and c.get("/api/pad/layout").json() == r.json()
    assert c.post("/api/pad/layout", json={"buttons": [{"id": "x"}]}, headers=h).status_code == 400
    assert c.post("/api/pad/layout", json=mine).status_code in (400, 403)                # no X-Companion header
    assert c.get("/api/pad/layout").json()["cols"] == 4                                  # a refused save changes nothing
    # Import check: cleaned, nothing saved; a hostile colour never comes back
    ck = c.post("/api/pad/check", json={"cols": 2, "buttons": [{"id": "z1", "label": "x", "kind": "position", "action": "be", "evil": 1}]}, headers=h)
    assert ck.status_code == 200 and ck.json()["buttons"][0] == {"id": "z1", "label": "x", "color": "gray", "kind": "position", "key": "", "hidden": False, "action": "be"}
    bad = {"buttons": [{"id": "z1", "label": "x", "kind": "position", "action": "be", "color": 'red"><img src=x onerror=alert(1)>'}]}
    assert c.post("/api/pad/check", json=bad, headers=h).status_code == 400
    assert c.get("/api/pad/layout").json()["cols"] == 4
    # plan: the button comes from the saved layout
    lr = c.get("/api/pad/layout").json()["rev"]
    assert lr != first["rev"]
    stale = c.post("/api/pad/plan", json={"button_id": "e1", "symbol": "brvo", "stop": "", "rev": first["rev"]}, headers=h).json()
    assert not stale["ok"] and "layout changed" in stale["errors"][0]
    r = c.post("/api/pad/plan", json={"button_id": "e1", "symbol": "brvo", "stop": "", "rev": lr}, headers=h).json()
    assert r["ok"] and r["rev"] == lr, r
    assert r["req"]["stop"] == "338.65" and r["plan"]["limit"] == "338.85" and r["plan"]["entry_offset"] == 0.05
    assert r["plan"]["qty"] == 737 and r["name"] == "Bravo Inc"
    for body, word in (({"button_id": "nope", "symbol": "BRVO"}, "no longer"), ({"button_id": "p1", "symbol": "BRVO"}, "not an entry"),
                       ({"button_id": "e1", "symbol": ""}, "symbol"), ({"button_id": "e1", "symbol": "AAPL  261120C00230000"}, "symbol")):
        out = c.post("/api/pad/plan", json={**body, "rev": lr}, headers=h).json()
        assert not out["ok"] and word in out["errors"][0], (body, out)
    # a stored layout this version cannot read falls back to the starter
    appmod.trader.store.set_setting("pad_layout", '{"version": 9, "buttons": []}')
    assert c.get("/api/pad/layout").json()["buttons"] == starter()["buttons"]


def test_pad_window_kind_is_accepted(monkeypatch):
    appmod, c, h = _client(monkeypatch)
    import subprocess
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    assert c.post("/api/floating/open", json={"kind": "pad"}, headers=h).status_code == 200 and calls[0][-1] == "pad"
    assert c.post("/api/floating/open", json={"kind": "other"}, headers=h).status_code == 400
    from companion import floating
    assert "pad" in floating.DEFAULTS and "pad" in floating.TITLES


# ---- a pad press through the ticket's own submit (what pad.js sends) ----------------------------

def _pad_body(plan_d, req, ticket_id="pad-ticket-0001"):
    """The body pad.js builds from the plan it showed (submitBody in pad.js)."""
    return {"ticket_id": ticket_id, "symbol": plan_d["symbol"], "side": plan_d["side"], "stop": plan_d["stop"],
            "risk": plan_d["risk"], "r": plan_d["r_multiple"], "entry": plan_d["entry"], "target_price": None, "t1_price": None,
            "size_mode": plan_d["size_mode"], "qty": plan_d["qty"] if plan_d["size_mode"] == "qty" else None,
            "targets": req["targets"], "limit_price": None, "entry_offset": plan_d["entry_offset"] or 0, "confirm_no_stop": False,
            "expected_limit": plan_d["limit"], "expected_qty": plan_d["qty"],
            "expected_target": plan_d["target"] if plan_d["has_target"] else None, "split": 0, "t1_r": 0, "expected_qty1": 0,
            "expected_target1": None, "stop_type": req["stop_type"], "trail_unit": "R", "trail_value": 1, "trail_basis": "MARK",
            "expected_trail_offset": None, "expected_trail_start": None}


@pytest.fixture
def trader(tmp_path, monkeypatch):
    from companion import trading
    from companion.store import Store
    from tests.test_trading import FakeClient
    t = trading.Trader(Store(tmp_path / "t.db"))
    t._client, t._hash = FakeClient(), "H" * 64
    monkeypatch.setattr(trading, "market_open", lambda now=None: True)
    monkeypatch.setattr(t, "quote", lambda sym, max_age=1.0: dict(Q))
    t.arm(True)
    return t


def test_a_pad_press_places_exactly_the_plan_and_keeps_every_gate(trader, monkeypatch):
    b = _entry(size=50, stop_mode="cents", stop_cents=0.20)                 # Buy $50 risk at ask +0.05, 20c stop, 2R
    req = entry_request(b, "BRVO", "", Q)
    plan_d = trader.make_plan(req, q=dict(Q)).as_dict()
    assert plan_d["ok"] and plan_d["limit"] == "338.85" and plan_d["stop"] == "338.65" and plan_d["qty"] == 250
    r = trader.submit(_pad_body(plan_d, req))
    assert r["ok"], r
    (order,) = trader._client.placed
    assert order["price"] == "338.85" and order["orderLegCollection"][0]["quantity"] == 250
    oco = order["childOrderStrategies"][0]["childOrderStrategies"]
    assert {c.get("stopPrice") or c.get("price") for c in oco} == {"338.65", "339.25"}
    # the same intent again (a lost answer, then "Ask again"): reported, never sent twice
    again = trader.submit(_pad_body(plan_d, req))
    assert again.get("duplicate") and len(trader._client.placed) == 1
    # (a NEW press is a new ticket id and a new order by design; the page ignores a second press of
    # the same button within 2.5 s, see pad.js)


def test_a_pad_press_is_refused_when_disarmed_or_the_price_moved(trader, monkeypatch):
    b = _entry(size=50, stop_mode="cents", stop_cents=0.20)
    req = entry_request(b, "BRVO", "", Q)
    plan_d = trader.make_plan(req, q=dict(Q)).as_dict()
    monkeypatch.setattr(trader, "quote", lambda sym, max_age=1.0: {**Q, "bid": 339.20, "ask": 339.30})
    r = trader.submit(_pad_body(plan_d, req))
    assert not r["ok"] and "Price moved" in r["error"] and trader._client.placed == []
    trader.arm(False)
    r = trader.submit(_pad_body(plan_d, req, "pad-ticket-0003"))
    assert not r["ok"] and trader._client.placed == []


# ---- Pad v2: Bid+ / Ask-, keys, buttons without a stop, the server's check at send --------------

def test_inside_price_is_a_quarter_of_the_spread_and_never_past_the_mid():
    from companion.bracket import inside_ok, inside_price
    D = Decimal
    for bid, ask, bp, am in (("10.00", "10.04", "10.01", "10.03"), ("10.00", "10.01", "10.00", "10.01"),
                             ("10.00", "10.02", "10.01", "10.01"), ("10.00", "10.03", "10.01", "10.02"),
                             ("10.00", "10.20", "10.05", "10.15"), ("10.00", "10.07", "10.01", "10.06"),
                             ("10.00", "10.00", "10.00", "10.00"), ("0.5000", "0.5100", "0.5025", "0.5075"),
                             ("0.9990", "1.01", "0.9990", "1.01"), ("10.001", "10.049", "10.01", "10.04")):
        assert inside_price(D(bid), D(ask), "bidplus") == D(bp), (bid, ask)
        assert inside_price(D(bid), D(ask), "askminus") == D(am), (bid, ask)
        assert inside_price(D(bid), D(ask), "bidplus") <= inside_price(D(bid), D(ask), "askminus")
    for bid, ask in (("10.05", "10.00"), ("0", "10.00"), ("NaN", "10.00")):
        assert inside_price(D(bid), D(ask), "bidplus") is None
    assert inside_price(D("10"), D("10.04"), "mid") is None
    # a limit shown earlier against a newer quote: only "more aggressive than the mode" fails
    assert inside_ok(D("10.01"), D("10.00"), D("10.04"), "bidplus", True)
    assert not inside_ok(D("10.01"), D("9.97"), D("9.99"), "bidplus", True)      # the quote fell: 10.01 now crosses
    assert inside_ok(D("10.01"), D("10.02"), D("10.06"), "bidplus", True)        # the quote rose: it only rests
    assert not inside_ok(D("10.03"), D("10.05"), D("10.09"), "askminus", False)  # a short now under the mid
    assert inside_ok(D("10.03"), D("9.95"), D("9.99"), "askminus", False)
    assert not inside_ok(D("10.01"), D("0"), D("0"), "bidplus", True)
    # a 1-tick spread: the rounded mid is the ask, so a Bid+ buy AT the ask is refused; Ask- may equal it
    assert not inside_ok(D("10.01"), D("10.00"), D("10.01"), "bidplus", True)
    assert inside_ok(D("10.00"), D("10.00"), D("10.01"), "bidplus", True)
    assert inside_ok(D("10.01"), D("10.00"), D("10.01"), "askminus", True)
    assert not inside_ok(D("10.04"), D("10.00"), D("10.04"), "askminus", True)   # room in the spread: not at the ask
    assert not inside_ok(D("10.00"), D("10.00"), D("10.01"), "askminus", False)  # a sell AT the bid is not Ask-
    assert not inside_ok(D("10.00"), D("10.00"), D("10.04"), "bidplus", False)


def test_plan_takes_bid_plus_and_ask_minus_for_stocks_only():
    kw = dict(symbol="BRVO", side="LONG", stop="9.50", risk=100, r_multiple=2, bid=10.00, ask=10.20)
    assert plan(**kw, entry="bidplus").limit == Decimal("10.05") and plan(**kw, entry="askminus").limit == Decimal("10.15")
    short = dict(kw, side="SHORT", stop="10.80")
    assert plan(**short, entry="bidplus").limit == Decimal("10.05") and plan(**short, entry="askminus").limit == Decimal("10.15")
    o = plan(**{**kw, "symbol": "AAPL  261120C00230000", "stop": "5.00"}, entry="bidplus", asset="OPTION", multiplier=100)
    assert not o.ok and "stocks" in o.errors[0]


def test_button_keys_and_no_stop_rules():
    assert _entry(key="KeyB")["key"] == "KeyB" and _entry(key="Shift+F2")["key"] == "Shift+F2" and _entry()["key"] == ""
    assert _entry(key="Ctrl+KeyB")["key"] == "Ctrl+KeyB" and _entry(key="Alt+Digit1")["key"] == "Alt+Digit1"
    assert _entry(key="Ctrl+Shift+KeyB")["key"] == "Ctrl+Shift+KeyB" and _entry(key="Alt+Shift+F2")["key"] == "Alt+Shift+F2"
    for bad in ("Enter", "Space", "Escape", "Tab", "F5", "F11", "Shift+Enter", "b", "KeyBB", 5, "<script>", "Ctrl+KeyC", "Ctrl+KeyW", "Alt+F4", "Ctrl+F4",
                "Ctrl+Alt+KeyB", "Ctrl+Alt+Shift+KeyB", "Shift+Ctrl+KeyB", "Ctrl+Shift+KeyA", "Ctrl+Shift+KeyI",
                "Alt+Shift+F4", "Meta+KeyB", "Fn+KeyB"):
        with pytest.raises(ValueError, match="key"):
            _entry(key=bad)
    two = [{"id": "p1", "label": "a", "kind": "position", "action": "be", "key": "KeyE"},
           {"id": "p2", "label": "b", "kind": "position", "action": "close", "key": "KeyE"}]
    with pytest.raises(ValueError, match="share a key"):
        clean_layout({"buttons": two})
    ns = _entry(size_mode="qty", size=200, stop_mode="none", target_r=0, price="bidplus", offset=0)
    assert ns["stop_type"] == "none" and ns["stop_mode"] == "none"
    for bad, word in ((dict(size_mode="risk", size=500, stop_mode="none", target_r=0), "shares"),
                      (dict(size_mode="qty", size=200, stop_mode="none", target_r=2), "target"),
                      (dict(stop_type="none"), "stop type"), (dict(price="bidplus", offset=0.05), "offset")):
        with pytest.raises(ValueError, match=word):
            _entry(**bad)
    req = entry_request(ns, "BRVO", "999", Q)                       # the stop box is ignored: this button has no stop
    assert req["stop"] == "" and req["stop_type"] == "none" and req["targets"] == 0 and req["qty"] == 200
    p = plan("BRVO", "LONG", req["stop"], 0, 0, 338.70, 338.80, entry="bidplus", stop_type="none", size_mode="qty", qty=200, target=False)
    assert p.ok and not p.has_stop and p.qty == 200 and p.limit == Decimal("338.72")
    # a cents stop is measured from the Bid+ price the planner will use
    cb = _entry(price="askminus", offset=0, stop_mode="cents", stop_cents=0.20)
    assert entry_estimate(cb, Decimal("338.70"), Decimal("338.80")) == Decimal("338.78")
    assert entry_request(cb, "BRVO", "", Q)["stop"] == "338.58"


def test_a_no_stop_pad_button_needs_the_confirm_and_an_inside_price_is_rechecked(trader, monkeypatch):
    ns = _entry(size_mode="qty", size=100, stop_mode="none", target_r=0, price="bidplus", offset=0)
    wide = {**Q, "bid": 338.60, "ask": 338.80}
    monkeypatch.setattr(trader, "quote", lambda sym, max_age=1.0: dict(wide))
    req = entry_request(ns, "BRVO", "", wide)
    plan_d = trader.make_plan(req, q=dict(wide)).as_dict()
    assert plan_d["ok"] and plan_d["limit"] == "338.65" and not plan_d["has_stop"]
    r = trader.submit(_pad_body(plan_d, req, "pad-ticket-ns01"))
    assert not r["ok"] and trader._client.placed == []                       # no confirm_no_stop: refused
    # the quote fell: the Bid+ limit shown would now cross the ask
    monkeypatch.setattr(trader, "quote", lambda sym, max_age=1.0: {**Q, "bid": 338.55, "ask": 338.60})
    r = trader.submit({**_pad_body(plan_d, req, "pad-ticket-ns02"), "confirm_no_stop": True})
    assert not r["ok"] and "no longer a Bid+ price" in r["error"] and trader._client.placed == []
    monkeypatch.setattr(trader, "quote", lambda sym, max_age=1.0: dict(wide))
    r = trader.submit({**_pad_body(plan_d, req, "pad-ticket-ns03"), "confirm_no_stop": True})
    assert r["ok"], r
    (order,) = trader._client.placed
    assert order["price"] == "338.65" and not order.get("childOrderStrategies")
    # a delayed quote: no Bid+ / Ask- plan at all
    assert not trader.make_plan(req, q={**wide, "realtime": False}).ok


def test_partial_at_bid_plus_without_a_usable_quote_is_refused_not_sent_at_market(trader, monkeypatch):
    from companion import trading
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    for q in ({"bid": 0, "ask": 0}, {"bid": 10.05, "ask": 10.00}, {"bid": 10.00, "ask": 10.04, "realtime": False}):
        monkeypatch.setattr(trader, "quote", lambda s, max_age=0, q=q: dict(q))
        r = trader._send_partial(trader._client, "BRVO", "SELL", "EQUITY", 10, "bidplus")
        assert "error" in r and "Nothing was sent" in r["error"] and trader._client.placed == [], (q, r)
    r = trader._send_partial(trader._client, "AAPL  261120C00230000", "SELL_TO_CLOSE", "OPTION", 1, "askminus")
    assert "stocks" in r["error"] and trader._client.placed == []


def test_the_server_checks_a_pad_submission_against_the_saved_button(monkeypatch):
    appmod, c, h = _client(monkeypatch)
    mine = {"cols": 3, "buttons": [{"id": "e1", "label": "Buy", "kind": "entry", "side": "LONG", "size": 50, "price": "ask",
                                    "offset": 0.05, "stop_mode": "cents", "stop_cents": 0.2, "target_r": 2, "key": "F1"},
                                   {"id": "e2", "label": "Buy box", "kind": "entry", "side": "LONG", "size": 50, "price": "mid", "stop_mode": "box", "target_r": 0}]}
    rev = c.post("/api/pad/layout", json=mine, headers=h).json()["rev"]
    r = c.post("/api/pad/plan", json={"button_id": "e1", "symbol": "BRVO", "stop": "", "rev": rev}, headers=h).json()
    body = {**_pad_body(r["plan"], r["req"], "pad-ticket-srv1"), "pad": {"rev": rev, "button_id": "e1", "stop_box": ""}}
    calls = []
    monkeypatch.setattr(appmod.trader, "submit", lambda b, o=None, t=None: calls.append(b) or {"ok": True})
    monkeypatch.setattr(appmod.poller, "_merged_orders", lambda: [], raising=False)
    monkeypatch.setattr(appmod.poller, "terminal", set(), raising=False)
    send = lambda b: c.post("/api/ticket/submit", json=b, headers=h).json()
    for change, word in (({"pad": {"rev": "000000000000", "button_id": "e1"}}, "layout changed"),
                         ({"pad": {"rev": rev, "button_id": "gone"}}, "no longer"), ({"pad": "x"}, "pad data"),
                         ({"risk": 5000}, "not what the saved pad button"), ({"side": "SHORT"}, "not what"),
                         ({"entry": "market"}, "not what"), ({"entry_offset": 0.5}, "not what"),
                         ({"stop_type": "none"}, "not what"), ({"targets": 0}, "not what"), ({"r": 9}, "not what"),
                         ({"limit_price": "1.00"}, "not what"), ({"size_mode": "qty", "qty": 5000}, "not what")):
        out = send({**body, **change})
        assert not out["ok"] and word in out["error"] and calls == [], (change, out)
    # the box-stop button: the stop sent must be the stop the pad box held
    r2 = c.post("/api/pad/plan", json={"button_id": "e2", "symbol": "BRVO", "stop": "336.00", "rev": rev}, headers=h).json()
    b2 = {**_pad_body(r2["plan"], r2["req"], "pad-ticket-srv2"), "pad": {"rev": rev, "button_id": "e2", "stop_box": "336.00"}}
    assert "not what" in send({**b2, "stop": "300.00"})["error"] and calls == []
    # the cents-stop button: a stop that is not its 20c from the shown entry is refused
    assert "not what" in send({**body, "stop": "300.00"})["error"] and calls == []
    assert "not what" in send({**body, "stop": "338.60"})["error"] and calls == []
    assert send(body)["ok"] and len(calls) == 1
    again = send({**body, "ticket_id": "pad-ticket-srv3"})                   # the same button + symbol right away (another window)
    assert not again["ok"] and "less than" in again["error"] and len(calls) == 1
    assert send(b2)["ok"] and len(calls) == 2                               # another button is not held back
    # a refused submit frees its hold: the next try of that button is not "too soon"
    appmod.app.state.pad_done({**b2, "symbol": "ZZZ", "ticket_id": "t-free-0001"}, False)
    monkeypatch.setattr(appmod.trader, "submit", lambda b, o=None, t=None: {"ok": False, "error": "Price moved"})
    b3 = {**b2, "ticket_id": "pad-ticket-srv4", "symbol": "CHLY"}
    assert send(b3)["error"] == "Price moved" and send({**b3, "ticket_id": "pad-ticket-srv5"})["error"] == "Price moved"
    # "Ask again" for a ticket the store knows skips the pad check (a changed layout must not hide its result)
    monkeypatch.setattr(appmod.trader.store, "get_ticket", lambda tid: {"status": "ACCEPTED"} if tid == "pad-ticket-srv1" else None, raising=False)
    monkeypatch.setattr(appmod.trader, "submit", lambda b, o=None, t=None: {"ok": True, "duplicate": True})
    assert send({**body, "pad": {"rev": "000000000000", "button_id": "e1"}}).get("duplicate")
    monkeypatch.setattr(appmod.trader, "submit", lambda b, o=None, t=None: calls.append(b) or {"ok": True})
    # a plain ticket (no "pad") is not checked by the pad
    plain = {k: v for k, v in body.items() if k != "pad"}
    assert send({**plain, "risk": 5000})["ok"] and len(calls) == 3


def test_market_cents_stop_check_and_the_in_flight_hold(monkeypatch):
    from companion.pad.presets import _cents_stop_ok
    b = _entry(price="market", offset=0, size_mode="qty", size=10, stop_mode="cents", stop_cents=0.20, target_r=0)
    big = {"bid": 999.90, "ask": 1000.00, "asset_type": "EQUITY", "found": True}
    req = entry_request(b, "BRVO", "", big)
    p = plan("BRVO", "LONG", req["stop"], 0, 0, 999.90, 1000.00, entry="market", size_mode="qty", qty=10, target=False)
    assert p.ok and str(p.limit) == "1000.50" and req["stop"] == "999.80"
    assert _cents_stop_ok(b, {"expected_limit": "1000.50", "stop": "999.80"})
    for wide in ("999.30", "999.70", "999.90", "0", "x"):
        assert not _cents_stop_ok(b, {"expected_limit": "1000.50", "stop": wide}), wide
    sb = _entry(side="SHORT", price="market", offset=0, size_mode="qty", size=10, stop_mode="cents", stop_cents=0.20, target_r=0)
    sreq = entry_request(sb, "BRVO", "", big)
    sp = plan("BRVO", "SHORT", sreq["stop"], 0, 0, 999.90, 1000.00, entry="market", size_mode="qty", qty=10, target=False)
    assert sp.ok and _cents_stop_ok(sb, {"expected_limit": str(sp.limit), "stop": sreq["stop"]})
    assert not _cents_stop_ok(sb, {"expected_limit": str(sp.limit), "stop": "1001.20"})
    # the hold: while one submit of a button + symbol is in flight nothing else gets it, however long it takes
    appmod, c, h = _client(monkeypatch)
    mine = {"cols": 3, "buttons": [{"id": "e1", "label": "Buy", "kind": "entry", "side": "LONG", "size_mode": "qty", "size": 10,
                                    "price": "mid", "stop_mode": "none", "target_r": 0}]}
    rev = c.post("/api/pad/layout", json=mine, headers=h).json()["rev"]
    body = lambda tid: {"ticket_id": tid, "symbol": "HOLD", "side": "LONG", "size_mode": "qty", "qty": 10, "expected_qty": 10,
                        "entry": "mid", "entry_offset": 0, "stop_type": "none", "targets": 0, "stop": "", "split": 0,
                        "pad": {"rev": rev, "button_id": "e1", "stop_box": ""}}
    check, done = appmod.app.state.pad_check, appmod.app.state.pad_done
    a, b2 = body("ticket-aaaa-0001"), body("ticket-bbbb-0002")
    assert check(a) is None
    import companion.pad.routes as routes
    monkeypatch.setattr(routes.time, "monotonic", lambda t=routes.time.monotonic(): t + 3600)    # an hour later, A still in flight
    assert "already sending" in check(b2) and "already sending" in check(body("ticket-aaaa-0001"))
    done(b2, False)                                   # a request that does not own the hold cannot free it
    assert "already sending" in check(body("ticket-cccc-0003"))
    done(a, True)                                     # A went out: the cooldown starts now
    assert "less than" in check(body("ticket-dddd-0004"))
    monkeypatch.setattr(routes.time, "monotonic", lambda t=routes.time.monotonic(): t + 3610)
    e = body("ticket-eeee-0005")
    assert check(e) is None
    done(e, False)                                    # nothing went out: free at once
    assert check(body("ticket-ffff-0006")) is None


def test_partial_button_by_share_count():
    one = lambda **k: clean_layout({"buttons": [{"id": "p1", "label": "x", "kind": "position", "action": "partial", **k}]})["buttons"][0]
    b = one(part="shares", shares=100, price="mid")
    assert b["part"] == "shares" and b["shares"] == 100 and "pct" not in b
    old = one(pct=50)                                          # a layout saved before share counts existed
    assert old["part"] == "pct" and old["pct"] == 50 and "shares" not in old
    for bad, word in (({"part": "shares"}, "number"), ({"part": "shares", "shares": 0}, "between"),
                      ({"part": "shares", "shares": 10.5}, "whole"), ({"part": "shares", "shares": "100"}, "number"),
                      ({"part": "lots", "pct": 50}, "size")):
        with pytest.raises(ValueError, match=word):
            one(**bad)


def test_two_target_entry_button_sends_half_at_the_first_target(trader):
    from companion.pad.presets import submit_mismatch
    b = _entry(size=50, stop_mode="cents", stop_cents=0.20, target_r=2, target1_r=1)
    for bad in ({"target1_r": 2}, {"target1_r": 3}, {"target_r": 0, "target1_r": 1},
                {"size_mode": "qty", "size": 100, "stop_mode": "none", "target_r": 0, "target1_r": 1}):
        with pytest.raises(ValueError):
            _entry(**{"size": 50, "stop_mode": "cents", "stop_cents": 0.20, "target_r": 2, **bad})
    req = entry_request(b, "BRVO", "", Q)
    assert req["split"] == 0.5 and req["t1_r"] == 1 and req["targets"] == 1
    p = trader.make_plan(req, q=dict(Q)).as_dict()
    assert p["ok"] and p["qty"] == 250 and p["qty1"] == 125
    body = {**_pad_body(p, req), "split": p["split"], "t1_r": p["t1_r"], "expected_qty1": p["qty1"], "expected_target1": p["target1"]}
    assert submit_mismatch(b, body, "") is None
    for change in ({"split": 0}, {"split": 0.6}, {"t1_r": 1.5}, {"t1_price": "339.00"}):
        assert submit_mismatch(b, {**body, **change}, ""), change
    assert submit_mismatch(b, {**body, "exit_tif": "DAY"}, "") is None
    assert submit_mismatch(b, {**body, "exit_tif": "GTC"}, "")               # a pad button's exits are Day
    assert submit_mismatch(_entry(size=50, stop_mode="cents", stop_cents=0.20), body, "")      # a one-target button
    one = _entry(size=50, stop_mode="cents", stop_cents=0.20)
    req1 = entry_request(one, "BRVO", "", Q); p1 = trader.make_plan(req1, q=dict(Q)).as_dict()
    assert submit_mismatch(one, _pad_body(p1, req1), "") is None
    assert submit_mismatch(one, {**_pad_body(p1, req1), "t1_price": "339.00"}, "")              # never a first-target price
    r = trader.submit(body)
    assert r["ok"], r
    (order,) = trader._client.placed
    assert order["orderStrategyType"] == "TRIGGER" and len(order["childOrderStrategies"]) == 2
    qtys = sorted(o["childOrderStrategies"][0]["orderLegCollection"][0]["quantity"] for o in order["childOrderStrategies"])
    assert qtys == [125, 125]


def test_add_buttons_and_hidden_buttons():
    pb = lambda **kw: clean_layout({"buttons": [{"id": "a1", "label": "Add", "kind": "position", **kw}]})["buttons"][0]
    a = pb(action="add", shares=200, price="bidplus", keep="risk", key="Alt+Digit3")
    assert (a["shares"], a["price"], a["offset"], a["keep"], a["hidden"]) == (200, "bidplus", 0, "risk", False)
    assert pb(action="add", shares=50)["keep"] == "stop" and pb(action="add", shares=50)["price"] == "mid"
    for bad in ({"shares": 0}, {"shares": 2.5}, {"shares": None}, {"shares": 50, "keep": "all"},
                {"shares": 50, "price": "mid", "offset": 0.05}):
        with pytest.raises(ValueError):
            pb(action="add", **bad)
    assert _entry(hidden=True)["hidden"] is True and _entry()["hidden"] is False
    with pytest.raises(ValueError, match="hidden"):
        _entry(hidden="yes")
    assert len(clean_layout({"buttons": [{**_entry(), "id": f"b{i}", "key": ""} for i in range(64)]})["buttons"]) == 64


def test_a_hidden_pad_button_cannot_plan_or_send(monkeypatch):
    appmod, c, h = _client(monkeypatch)
    lay = {"cols": 3, "buttons": [{"id": "e1", "label": "Buy", "kind": "entry", "side": "LONG", "size": 50, "price": "mid",
                                   "stop_mode": "cents", "stop_cents": 0.2, "target_r": 2, "hidden": True}]}
    rev = c.post("/api/pad/layout", json=lay, headers=h).json()["rev"]
    r = c.post("/api/pad/plan", json={"button_id": "e1", "symbol": "BRVO", "stop": "", "rev": rev}, headers=h).json()
    assert not r["ok"] and "hidden" in r["errors"][0]
    assert "hidden" in appmod.app.state.pad_check({"symbol": "BRVO", "pad": {"rev": rev, "button_id": "e1", "stop_box": ""}})


def test_matrix_row_names_are_text_only_and_checked():
    """The Matrix view's row names ride in the layout: known fields only, bad values refuse the layout."""
    base = {"version": 1, "cols": 3, "buttons": starter()["buttons"]}
    assert clean_layout(base)["rows"] == []                                   # an older layout has none
    out = clean_layout({**base, "rows": [{"title": " Buy ", "sub": "risk, 2R target", "junk": 1}, {"title": "", "sub": ""},
                                         {"title": "Short"}, {"title": "", "sub": ""}]})
    assert out["rows"] == [{"title": "Buy", "sub": "risk, 2R target"}, {"title": "", "sub": ""}, {"title": "Short", "sub": ""}]
    assert clean_layout(out) == out                                           # round trip
    for bad in ("x", [1], [{"title": 5}], [{"title": "x" * 17}], [{"sub": "y" * 29}], [{"title": "a\nb"}], [{}] * 14):
        with pytest.raises(ValueError):
            clean_layout({**base, "rows": bad})
