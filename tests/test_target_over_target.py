"""A new target never goes in on top of a sell that is still open (2026-12-21).

A user report: Set stop with a lone target working sends a stop + target OCO, and some accounts reject it as
oversold. ADSK: after a partial that was not final, the rebuilt stop + target OCO was rejected and the
rest had no stop. Fake Schwab only."""
from companion import trading
from tests.test_trading import JsonResp, Broker, Resp, _leaf, _mu_oco, trader  # noqa: F401

OVERSOLD = Resp(400, text='{"message":"This order may result in an oversold/overbought position"}')
ACCEPT = JsonResp(200, {"orderValidationResult": {"rejects": []}})


def _quiet(trader, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    monkeypatch.setattr(trader, "quote", lambda s, max_age=0: {"bid": 906.10, "ask": 906.30, "mark": 906.2})


def _previews(c, answer):
    c.previewed = []

    def preview(_h, order):
        c.previewed.append(order)
        return answer
    c.preview_order = preview


def test_set_stop_over_a_lone_target_asks_the_preview_and_sends_when_accepted(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_leaf(52, "LIMIT", 57, price=900.18)])          # target only, no stop
    _previews(c, ACCEPT)
    trader._client = c
    r = trader.move_stop("MXR", "912.00", [], set())
    assert r["ok"], r
    assert len(c.previewed) == 1 and c.previewed[0]["orderStrategyType"] == "OCO"
    assert c.placed == c.previewed


def test_set_stop_over_a_lone_target_refused_by_the_preview_sends_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_leaf(52, "LIMIT", 57, price=900.18)])
    _previews(c, OVERSOLD)
    trader._client = c
    r = trader.move_stop("MXR", "912.00", [], set())
    assert not r["ok"] and r["not_sent"] and c.placed == [] and c.cancelled == [], r
    assert "NO STOP" in r["error"] and "Cancel orders" in r["error"] and "oversold" in r["error"]


def test_an_unclear_preview_also_sends_nothing(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_leaf(52, "LIMIT", 57, price=900.18)])
    _previews(c, Resp(500, text="busy"))
    trader._client = c
    r = trader.move_stop("MXR", "912.00", [], set())
    assert not r["ok"] and c.placed == [] and "try again" in r["error"], r


def test_a_stop_with_no_target_working_needs_no_preview(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([])
    c.preview_order = lambda *a: (_ for _ in ()).throw(AssertionError("no preview for a lone stop"))
    trader._client = c
    assert trader.move_stop("MXR", "912.00", [], set())["ok"]


def test_partial_rebuilds_stop_and_target_when_everything_is_final(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()])                                    # short 57, stop 913.23, target 900.18
    trader._client = c
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="market")
    assert r["ok"], r
    oco = c.placed[-1]
    assert oco["orderStrategyType"] == "OCO" and "NOT put back" not in r["message"]


def test_partial_with_the_old_target_still_pending_cancel_puts_back_the_stop_alone(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()])
    trader._client = c
    real_place = c.place_order

    def place(h, order):                     # the old target hangs in PENDING_CANCEL (ADSK)
        out = real_place(h, order)
        for o in c.orders.values():
            for k in o.get("childOrderStrategies") or []:
                if k.get("orderType") == "LIMIT" and k.get("status") == "CANCELED" and k.get("price") == 900.18:
                    k["status"] = "PENDING_CANCEL"
        return out
    c.place_order = place
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="market")
    last = c.placed[-1]
    assert last["orderType"] == "STOP" and last["orderStrategyType"] == "SINGLE", last
    assert "NOT put back" in r["message"] and "900.18" in r["message"] and "not final" in r["message"], r


def test_partial_not_confirmed_final_puts_back_the_stop_alone(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = Broker([_mu_oco()])
    trader._client = c
    monkeypatch.setattr(trader, "_send_partial", lambda *a, **k: {"filled": 0.0, "avg": None, "how": "limit",
                                                                  "unresolved": True})
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="mid")
    assert c.placed and c.placed[-1]["orderType"] == "STOP", c.placed
    assert "NOT put back" in (r.get("message") or r.get("error")) and r["unresolved_close"]


def test_chain_strike_counts():
    assert trading.chain_strikes("all") == "all" and trading.chain_strikes("ALL") == "all"
    assert trading.chain_strikes("20") == 20 and trading.chain_strikes(2) == 4 and trading.chain_strikes(500) == 100
    assert trading.chain_strikes(None) == 16 and trading.chain_strikes("x") == 16


def test_all_strikes_leaves_strike_count_out(trader):
    seen = {}

    class C:
        def option_chains(self, sym, **kw):
            seen.update(kw)
            return JsonResp(200, {"putExpDateMap": {}})
    trader._ensure = lambda: C()
    trader.chain("AAPL", "2026-12-24", "PUT", "all")
    assert "strikeCount" not in seen
    trader.chain("AAPL", "2026-12-24", "PUT", 40)
    assert seen["strikeCount"] == 40
