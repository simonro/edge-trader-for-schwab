"""Watch: the alert rules, the settings, the Scanner relay client, Telegram and the endpoints."""
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from companion.store import Store
from companion.watch import engine as eng
from companion.watch.engine import Engine, Pos, clean_settings, positions_from_state
from companion.watch.notify import PER_MINUTE, Telegram
from companion.watch.relay import RelayClient, local_base
from companion.watch.service import Watch


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def engine(**settings):
    c = Clock()
    e = Engine(settings, clock=c, mono=c)
    return e, c


LONG = Pos("AMD", "LONG", "AMD|LONG|t1", entry=100.0, rps=1.0, stop=99.0, target=102.0)
TOKEN = "123456:" + "a" * 30


def feed(e, c, sym, prices, step=1.5, source="schwab"):
    """Each price is its own observation, `step` seconds after the last one."""
    out = []
    for i, p in enumerate(prices):
        c.t += step
        e.on_state(tuple(e._pos.values()), True, None, True)      # the position list stays fresh
        out += e.on_price(sym, p, ("o", c.t, i), 0.5, source)
    return out


# ---- settings ---------------------------------------------------------------------------------

def test_settings_defaults_and_refusals():
    s = clean_settings({})
    assert s["telegram"] is False and s["rules"] == {"near_stop": True, "near_target": True, "one_r": True,
                                                     "volume_surge": True, "rejection": True}
    assert clean_settings({"near_r": 0.5, "junk": 1, "rules": {"one_r": False}})["rules"]["one_r"] is False
    assert "junk" not in clean_settings({"junk": 1})
    for bad in ({"telegram": "yes"}, {"near_r": 0}, {"near_r": True}, {"near_pct": 9}, {"rules": {"x": True}},
                {"rules": {"one_r": 1}}, {"muted": "AMD"}, {"muted": [1]}, []):
        with pytest.raises(ValueError):
            clean_settings(bad)


# ---- positions --------------------------------------------------------------------------------

def test_positions_are_stocks_only_and_take_the_frozen_r():
    st = {"positions": [
        {"symbol": "AMD", "asset_type": "EQUITY", "side": "LONG", "avg_price": 100.2, "opened": "t1",
         "stop_price": 99.0, "targets_all": [{"price": 102.0, "qty": 50}, {"price": 104.0, "qty": 50}],
         "r": {"entry": 100.0, "rps": 1.0}},
        {"symbol": "SPY", "asset_type": "COLLECTIVE_INVESTMENT", "side": "SHORT", "avg_price": 500.0, "opened": None,
         "stop_price": None, "targets_all": [], "r": None},
        {"symbol": "AMD   261120C00100000", "asset_type": "OPTION", "side": "LONG", "avg_price": 2.0},
        {"symbol": "/ESZ26", "asset_type": "FUTURE", "side": "LONG", "avg_price": 5000.0}]}
    amd, spy = positions_from_state(st)
    assert (amd.entry, amd.rps, amd.stop, amd.target, amd.key) == (100.0, 1.0, 99.0, 102.0, "AMD|LONG|t1")
    assert (spy.entry, spy.rps, spy.stop, spy.target) == (500.0, None, None, None) and spy.key == "SPY|SHORT|avg500.0"


# ---- rules ------------------------------------------------------------------------------------

def test_near_stop_needs_two_different_prints_a_second_apart():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "a", 0.5, "schwab") == []            # first print inside 0.25R
    assert e.on_price("AMD", 99.2, "a", 0.5, "schwab") == []            # the same observation again
    c.t += 0.5
    assert e.on_price("AMD", 99.2, "b", 0.5, "schwab") == []            # different, but too soon
    c.t += 0.6
    (a,) = e.on_price("AMD", 99.21, "c", 0.5, "schwab")
    assert a["rule"] == "near_stop" and a["symbol"] == "AMD" and a["level"] == 99.0
    assert a["text"] == "AMD near stop: last 99.21, stop 99.00 (0.21R away)"


def test_one_print_through_the_level_then_back_never_fires():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    assert feed(e, c, "AMD", [99.1, 99.8, 99.1, 99.8]) == []


def test_near_stop_cooldown_and_rearm():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    assert len(feed(e, c, "AMD", [99.2, 99.2])) == 1
    assert feed(e, c, "AMD", [99.2, 99.2, 99.1]) == []                  # still there: not armed again
    assert feed(e, c, "AMD", [99.6, 99.2, 99.2]) == []                  # moved away, but inside the cooldown
    c.t += eng.COOLDOWN_SECONDS
    assert len(feed(e, c, "AMD", [99.2, 99.2])) == 1


def test_at_the_stop_reads_at_not_near():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    (a,) = feed(e, c, "AMD", [98.9, 98.95])
    assert a["text"] == "AMD at its stop: last 98.95, stop 99.00"


def test_short_side_and_target_and_one_r():
    short = Pos("NVDA", "SHORT", "NVDA|SHORT|t2", entry=200.0, rps=2.0, stop=202.0, target=196.0)
    e, c = engine()
    e.on_state((short,), True, None, True)
    got = feed(e, c, "NVDA", [201.6, 201.7])                             # within 0.5 of the stop above
    assert [a["rule"] for a in got] == ["near_stop"]
    got = feed(e, c, "NVDA", [199.0, 198.0, 197.9])                      # +1R is 198.00
    assert [a["rule"] for a in got] == ["one_r"] and got[0]["text"].startswith("NVDA +1R reached")
    got = feed(e, c, "NVDA", [196.4, 196.3])
    assert [a["rule"] for a in got] == ["near_target"]
    assert feed(e, c, "NVDA", [199.5, 197.5, 197.4]) == []               # +1R only once per position


def test_no_r_uses_a_percent_of_the_price_and_has_no_one_r():
    p = Pos("KO", "LONG", "KO|LONG|t", entry=60.0, rps=None, stop=59.0, target=None)
    e, c = engine()
    e.on_state((p,), True, None, True)
    assert feed(e, c, "KO", [59.3, 59.3]) == []                           # 0.25% of 59.3 is 0.148
    (a,) = feed(e, c, "KO", [59.14, 59.13])
    assert a["rule"] == "near_stop" and "R away" not in a["text"]
    assert feed(e, c, "KO", [70.0, 71.0]) == []


def test_nothing_fires_while_paused_closed_stale_or_muted():
    for setup in ("stale_state", "not_regular", "old_price", "muted", "rule_off", "state_aged"):
        e, c = engine(**({"muted": [LONG.key]} if setup == "muted" else
                         {"rules": {"near_stop": False}} if setup == "rule_off" else {}))
        e.on_state((LONG,), True, None, setup != "not_regular")
        if setup == "stale_state":
            e.on_state((), False, "account data is stale", True)
        age = 20.0 if setup == "old_price" else 0.5
        out = e.on_price("AMD", 99.1, "a", age, "schwab")
        c.t += 30.0 if setup == "state_aged" else 2.0
        if setup not in ("state_aged", "stale_state"):
            e.on_state((LONG,), True, None, setup != "not_regular")
        out += e.on_price("AMD", 99.1, "b", age, "schwab")
        assert out == [], setup


def test_a_reopened_position_is_a_new_position():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    assert len(feed(e, c, "AMD", [101.0, 101.1])) == 1                    # +1R
    again = Pos("AMD", "LONG", "AMD|LONG|t9", entry=100.0, rps=1.0, stop=99.0, target=None)
    e.on_state((again,), True, None, True)
    assert [a["rule"] for a in feed(e, c, "AMD", [101.0, 101.1])] == ["one_r"]


def test_two_trades_must_be_a_second_apart_by_their_own_times():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    e.on_price("AMD", 99.2, "a", 3.0, "schwab")                          # traded 3 s before it was read
    c.t += 3
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "b", 5.6, "schwab") == []             # read 3 s later, traded 0.4 s later
    c.t += 3
    e.on_state((LONG,), True, None, True)
    assert len(e.on_price("AMD", 99.2, "c", 1.0, "schwab")) == 1


def test_a_moved_stop_starts_over_and_each_source_counts_alone():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    e.on_price("AMD", 99.2, "a", 0.5, "schwab")
    moved = Pos("AMD", "LONG", LONG.key, entry=100.0, rps=1.0, stop=99.5, target=102.0)
    c.t += 2
    e.on_state((moved,), True, None, True)
    assert e.on_price("AMD", 99.6, "b", 0.5, "schwab") == []             # near the NEW stop: first sight of it
    c.t += 2
    e.on_state((moved,), True, None, True)
    assert e.on_price("AMD", 99.6, "c", 0.5, "scanner") == []            # the other source: could be the same trade
    c.t += 2
    e.on_state((moved,), True, None, True)
    (a,) = e.on_price("AMD", 99.6, "d", 0.5, "scanner")
    assert a["level"] == 99.5


def test_alternating_sources_on_a_quiet_symbol_still_confirm():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    for i in range(2):                                                   # a trade every 12 s, seen by both
        got = e.on_price("AMD", 99.2, ("relay", i), 0.2, "scanner")
        c.t += 11
        e.on_state((LONG,), True, None, True)
        got += e.on_price("AMD", 99.2, ("rest", i), 11.2, "schwab")
        c.t += 1
        e.on_state((LONG,), True, None, True)
    assert len(got) == 1                                                 # the second trade confirmed, once


def test_a_moving_trailing_stop_does_not_hold_back_the_other_rules():
    e, c = engine()
    got = []
    for i, price in enumerate([100.6, 100.8, 101.0, 101.2]):             # rising: the trail moves every poll
        c.t += 3
        e.on_state((Pos("AMD", "LONG", LONG.key, 100.0, 1.0, 98.6 + i * 0.2, 102.0, True),), True, None, True)
        got += e.on_price("AMD", price, ("o", i), 0.5, "schwab")
    assert [a["rule"] for a in got] == ["one_r"]


def test_a_stalled_poller_starts_the_count_over():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    e.on_price("AMD", 99.2, "a", 0.5, "schwab")
    c.t += eng.STATE_MAX_AGE + 1                                         # no rebuild for 16 s
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "b", 0.5, "schwab") == []


def test_a_stop_removed_and_put_back_or_a_silent_pause_starts_over():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    e.on_price("AMD", 99.2, "a", 0.5, "schwab")
    c.t += 2
    e.on_state((Pos("AMD", "LONG", LONG.key, 100.0, 1.0, None, 102.0),), True, None, True)
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "b", 0.5, "schwab") == []
    e.on_state((), False, "orders data is stale", True)                  # a pause with no price during it
    c.t += 2
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "c", 0.5, "schwab") == []
    c.t += 2
    e.on_state((LONG,), True, None, True)
    assert len(e.on_price("AMD", 99.2, "d", 0.5, "schwab")) == 1


def test_a_pause_or_a_settings_change_starts_the_count_over():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    e.on_price("AMD", 99.2, "a", 0.5, "schwab")
    e.on_state((), False, "quotes data is stale", True)
    c.t += 2
    assert e.on_price("AMD", 99.2, "b", 0.5, "schwab") == []
    e.on_state((LONG,), True, None, True)
    c.t += 2
    assert e.on_price("AMD", 99.2, "c", 0.5, "schwab") == []             # first sight after the pause
    e.set_settings({"near_r": 0.3})
    c.t += 2
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "d", 0.5, "schwab") == []
    c.t += 2
    e.on_state((LONG,), True, None, True)
    assert len(e.on_price("AMD", 99.2, "e", 0.5, "schwab")) == 1


def test_after_a_restart_a_near_rule_waits_for_the_price_to_move_away():
    c = Clock()
    e = Engine({}, {f"{LONG.key}|near_stop": c.t - 3600}, clock=c, mono=c)
    e.on_state((LONG,), True, None, True)
    assert feed(e, c, "AMD", [99.2, 99.2, 99.2]) == []                    # still sitting there
    assert len(feed(e, c, "AMD", [99.6, 99.2, 99.2])) == 1


def test_fired_alerts_from_the_log_survive_a_restart():
    c = Clock()
    e = Engine({}, {f"{LONG.key}|one_r": c.t - 5000, f"{LONG.key}|near_stop": c.t - 10}, clock=c, mono=c)
    e.on_state((LONG,), True, None, True)
    assert feed(e, c, "AMD", [101.0, 101.1]) == []                        # +1R already told
    assert feed(e, c, "AMD", [99.2, 99.2]) == []                          # near stop fired 10 s before the restart


def test_a_feed_gap_starts_the_confirmation_over():
    e, c = engine()
    e.on_state((LONG,), True, None, True)
    e.on_price("AMD", 99.2, "a", 0.5, "scanner")
    e.reset_symbol("AMD")
    c.t += 2
    e.on_state((LONG,), True, None, True)
    assert e.on_price("AMD", 99.2, "b", 0.5, "scanner") == []


def test_health_states():
    e, c = engine()
    assert e.health()["state"] == "paused"
    e.on_state((), True, None, True)
    assert e.health()["state"] == "idle"
    e.on_state((LONG,), True, None, False)
    assert e.health()["state"] == "closed"
    e.on_state((LONG,), True, None, True)
    h = e.health()
    assert h["state"] == "watching" and h["symbols"] == ["AMD"] and h["keys"] == {"AMD": LONG.key}
    c.t += eng.STATE_MAX_AGE + 1
    assert e.health()["state"] == "paused"
    e.on_state((), False, "quotes data is stale", True)
    assert e.health() ["reason"] == "quotes data is stale"


# ---- relay client -----------------------------------------------------------------------------

def test_relay_address_must_be_local_http():
    assert local_base("http://127.0.0.1:7787") == "http://127.0.0.1:7787"
    assert local_base("http://localhost:7787/") == "http://localhost:7787"
    for bad in (None, "", "https://127.0.0.1:7787", "http://example.com:7787", "http://127.0.0.1:7787/x",
                "http://user:pw@127.0.0.1:7787", "http://127.0.0.1.evil.com:7787", "ftp://localhost", "http://127.0.0.1:x"):
        assert local_base(bad) is None, bad


def relay(answers):
    """answers: a list of dicts (or exceptions) handed out to GET /ticks in order."""
    c = Clock()
    seen = types.SimpleNamespace(ticks=[], gaps=[], calls=[], want=["AMD"])

    def fetch(method, path, body=None):
        seen.calls.append((method, path.split("?")[0], body))
        if method == "POST":
            return {"available": True, "watching": {"AMD": "pending"}, "refused": {}}
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    r = RelayClient("http://127.0.0.1:7787", lambda: seen.want, lambda *a: seen.ticks.append(a),
                    seen.gaps.append, fetch=fetch, mono=c)
    return r, c, seen


def ticks(seq, status="live", epoch=1, ts=(), dropped=False):
    return {"available": True, "seq": seq, "epoch": epoch, "now_ms": 10_000,
            "symbols": {"AMD": {"status": status, "reason": None, "last": 99.5, "size": 100, "volume": 5000,
                                "dropped": dropped,
                                "ticks": [{"seq": s, "t": 10_000 - 200, "p": p, "v": 5000 + s} for s, p in ts]}}}


def test_relay_hands_on_only_ticks_that_are_trades():
    a = ticks(3, ts=[(1, 99.5), (2, 99.5), (3, 99.6)])
    a["symbols"]["AMD"]["ticks"][1]["v"] = 5001                           # same price, same volume: not a trade
    r, c, seen = relay([a])
    r.step()
    assert [(t[1], t[2][2]) for t in seen.ticks] == [(99.5, 1), (99.6, 3)] and seen.ticks[0][4] == pytest.approx(9.8)


def test_relay_leases_then_hands_live_ticks_in_order():
    r, c, seen = relay([ticks(0, status="pending"), ticks(3, ts=[(3, 99.6), (2, 99.5)]), ticks(3)])
    r.step()
    assert seen.calls[0] == ("POST", "/api/v2/watch", {"symbols": ["AMD"], "ttl": 60})
    assert seen.ticks == [] and r.live("AMD") is None and r.fresh("AMD") is False
    assert seen.gaps == []                                                 # not live is not a gap: REST covers it
    r.step()
    assert r.fresh("AMD") is True
    assert [(t[0], t[1], t[2][2]) for t in seen.ticks] == [("AMD", 99.5, 2), ("AMD", 99.6, 3)]
    assert seen.ticks[0][3] == pytest.approx(0.2) and r.live("AMD")["last"] == 99.5
    r.step()
    assert len(seen.ticks) == 2 and [x[0] for x in seen.calls].count("POST") == 1       # lease not renewed yet
    c.t += 11
    assert r.fresh("AMD") is False                                         # quiet for 10 s: the quote read takes over
    assert r.status()["available"] is True


def test_relay_renews_the_lease_and_reports_gaps():
    r, c, seen = relay([ticks(1, ts=[(1, 99.5)]), ticks(5, ts=[(5, 99.7)], dropped=True), ticks(6, epoch=2), OSError("down")])
    r.step()
    c.t += 21
    r.step()
    assert [x[0] for x in seen.calls].count("POST") == 2 and seen.gaps == ["AMD"]
    r.step()
    assert seen.gaps == ["AMD", "AMD"]                                    # a new epoch: start over
    c.t += 1
    assert r.step() > 1 and r.live("AMD") is None                         # the Scanner went away
    assert r.status()["available"] is False and seen.gaps[-1] == "AMD"


def test_relay_tells_a_gap_once_when_a_live_symbol_stops_being_live():
    r, c, seen = relay([ticks(1, ts=[(1, 99.5)]), ticks(1, status="stale"), ticks(1, status="stale"), ticks(1, status="pending")])
    for _ in range(4):
        r.step()
    assert seen.gaps == ["AMD"]


def test_relay_never_follows_a_redirect():
    from companion.watch.relay import _NoRedirect
    assert _NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://example.com/") is None


def test_relay_ignores_what_it_did_not_lease_and_stale_reads():
    r, c, seen = relay([{"available": True, "seq": 2, "epoch": 1, "now_ms": 10_000, "symbols": {
        "TSLA": {"status": "live", "ticks": [{"seq": 2, "t": 9_900, "p": 1.0}]},
        "AMD": {"status": "stale", "last": 99.0, "ticks": [{"seq": 1, "t": 9_900, "p": 99.0}]}}}])
    r.step()
    assert seen.ticks == [] and r.live("AMD") is None and r.status()["symbols"]["AMD"]["status"] == "stale"
    assert seen.gaps == []
    seen.want = []
    r._fetch = lambda m, p, b=None: {"available": True, "symbols": {}}      # the idle no-symbol read
    assert r.step() > 1 and r.status()["symbols"] == {}


# ---- telegram ---------------------------------------------------------------------------------

def test_telegram_not_set_up_sends_nothing():
    sent = []
    t = Telegram("", None, send=lambda *a: sent.append(a) or (True, None))
    got = []
    assert t.enqueue("x", done=got.append) is False and got == ["not set up"] and sent == []
    assert t.send_now("x")[0] is False and t.status()["configured"] is False


def test_telegram_delivery_record_and_rate_limit():
    c = Clock()
    sent, results = [], []
    answers = [(True, None), (False, "HTTP 401: the bot token is wrong")]
    t = Telegram(TOKEN, "42", send=lambda tok, chat, text: sent.append(text) or (answers.pop(0) if answers else (True, None)),
                 mono=c, clock=c)
    t._deliver("one", results.append)
    t._deliver("two", results.append)
    assert results == ["sent", "failed: HTTP 401: the bot token is wrong"]
    st = t.status()
    assert (st["sent"], st["failed"]) == (1, 1) and TOKEN not in str(st)
    for i in range(PER_MINUTE + 3):
        t._deliver(f"m{i}", results.append)
    assert len(sent) == PER_MINUTE - 1 and results[-1].startswith("dropped")
    t._flush_overflow()
    assert "more alerts not sent" in sent[-1] and len(sent) == PER_MINUTE
    c.t += 61
    t._deliver("later", results.append)
    assert results[-1] == "sent"


def test_telegram_refuses_values_that_do_not_look_like_a_token_or_chat():
    for token, chat in (("123456:" + "a" * 30 + "\nX", "42"), ("abc", "42"), (TOKEN, "my chat"), (TOKEN, "")):
        sent = []
        t = Telegram(token, chat, send=lambda *a: sent.append(a) or (True, None))
        assert t.configured is False and t.send_now("x")[0] is False and sent == []
        assert t.status()["bad"] is bool(token and chat) or t.status()["bad"] is True or chat == ""
    assert Telegram(TOKEN, "-1001234567890").configured and Telegram(TOKEN, "@my_channel").configured


def test_telegram_never_reports_exception_text_and_counts_test_sends():
    c = Clock()

    def boom(token, chat, text):
        raise RuntimeError(f"URL can't contain control characters: /bot{token}/sendMessage")

    t = Telegram(TOKEN, "42", send=boom, mono=c, clock=c)
    ok, err = t.send_now("x")
    assert ok is False and TOKEN not in err and "RuntimeError" in err and TOKEN not in str(t.status())
    got = []
    t._deliver("y", got.append)
    assert got and TOKEN not in got[0]
    t2 = Telegram(TOKEN, "42", send=lambda *a: (True, None), mono=c, clock=c)
    for _ in range(PER_MINUTE):
        assert t2.send_now("test")[0] is True
    t2._deliver("alert", got.append)
    assert got[-1].startswith("dropped")                                   # test sends used the minute up
    assert t2.send_now("one more") == (False, f"over the limit of {PER_MINUTE} messages a minute: try again in a minute")


# ---- service and endpoints --------------------------------------------------------------------

STATE = {"positions": [{"symbol": "AMD", "asset_type": "EQUITY", "side": "LONG", "avg_price": 100.0, "opened": "t1",
                        "stop_price": 99.0, "targets_all": [{"price": 102.0, "qty": 10}], "r": {"entry": 100.0, "rps": 1.0},
                        "held": "INTRADAY"}]}
FRESH = {"account": True, "orders": True, "quotes": True, "regular": True}


def quotes(c, last, trade_ago=0.5, realtime=True):
    return {"AMD": {"realtime": realtime, "quote": {"bidPrice": last - 0.01, "askPrice": last + 0.01, "bidSize": 300,
                                                    "askSize": 500, "lastPrice": last, "lastSize": 100, "totalVolume": 9000,
                                                    "tradeTime": (c.t - trade_ago) * 1000, "quoteTime": c.t * 1000}}}


def service(tmp_path, token=TOKEN, **settings):
    c = Clock()
    store = Store(tmp_path / "w.db")
    sent = []
    tg = Telegram(token, "42" if token else None, send=lambda tok, chat, text: sent.append(text) or (True, None), mono=c, clock=c)
    w = Watch(store, tg, mono=c, clock=c)
    if settings:
        w.save_settings(settings)
    return w, c, sent, store


def test_service_fires_from_the_quote_read_logs_and_queues_telegram(tmp_path):
    w, c, sent, store = service(tmp_path, telegram=True)
    w.on_poll(STATE, quotes(c, 99.2), FRESH)
    c.t += 3
    w.on_poll(STATE, quotes(c, 99.2, trade_ago=3.5), FRESH)              # the same trade read again: one observation
    assert w.view()["alerts"] == []
    w.on_poll(STATE, quotes(c, 99.15), FRESH)
    (a,) = w.view()["alerts"]
    assert a["rule"] == "near_stop" and a["delivery"] == "waiting" and a["source"] == "schwab"
    text, done = w.tg._q.get_nowait()
    w.tg._deliver(text, done)
    assert sent == ["AMD near stop: last 99.15, stop 99.00 (0.15R away)"] and w.view()["alerts"][0]["delivery"] == "sent"
    assert store.watch_alerts_recent(5, 0)[0]["delivery"] == "sent"
    for word in ("account", "$", "shares", "P&L"):
        assert word not in sent[0]
    # a restart keeps the feed and the cooldown
    w2 = Watch(store, w.tg, mono=c, clock=c)
    assert len(w2.view()["alerts"]) == 1
    w2.on_poll(STATE, quotes(c, 99.6), FRESH)
    c.t += 3
    w2.on_poll(STATE, quotes(c, 99.2), FRESH)
    c.t += 3
    w2.on_poll(STATE, quotes(c, 99.19), FRESH)
    assert len(w2.view()["alerts"]) == 1


def test_service_pauses_on_stale_data_delayed_quotes_and_old_trades(tmp_path):
    w, c, sent, _ = service(tmp_path)
    for kw, flags in (({}, {**FRESH, "orders": False}), ({"realtime": False}, FRESH), ({"trade_ago": 40}, FRESH)):
        w.on_poll(STATE, quotes(c, 99.2, **kw), flags)
        c.t += 3
        w.on_poll(STATE, quotes(c, 99.1, **kw), flags)
        c.t += 3
    assert w.view()["alerts"] == []
    w.on_poll(STATE, quotes(c, 99.2), {**FRESH, "orders": False})
    assert w.view()["health"]["state"] == "paused" and "orders" in w.view()["health"]["reason"]


def test_service_level_one_view_stale_and_hidden(tmp_path):
    w, c, _, _ = service(tmp_path)
    w.on_poll(STATE, quotes(c, 99.5), FRESH)
    q = w.view()["l1"]["AMD"]
    assert (q["bid"], q["ask"], q["bid_size"], q["last"], q["volume"], q["source"], q["stale"]) == (
        99.49, 99.51, 300, 99.5, 9000, "schwab", False)
    c.t += 11
    assert w.view()["l1"]["AMD"]["stale"] is True
    v = w.view({"AMD"})
    assert v["l1"] == {} and v["health"]["symbols"] == [] and v["health"]["keys"] == {}


def test_service_uses_relay_ticks_instead_of_the_quote_read(tmp_path):
    w, c, _, _ = service(tmp_path)
    fresh = {"on": True}
    w.relay = types.SimpleNamespace(live=lambda s: {"last": 99.21, "size": 50, "volume": 9100, "age_s": 0.2},
                                    fresh=lambda s: fresh["on"],
                                    status=lambda: {"configured": True, "available": True,
                                                    "symbols": {"AMD": {"status": "live"}}, "refused": {}})
    w.on_poll(STATE, quotes(c, 99.2), FRESH)
    c.t += 3
    w.on_poll(STATE, quotes(c, 99.1), FRESH)
    assert w.view()["alerts"] == []                                       # the quote read is not a second source
    q = w.view()["l1"]["AMD"]
    assert (q["source"], q["last"], q["last_size"], q["volume"]) == ("scanner", 99.21, 50, 9100)
    assert q["bid"] == pytest.approx(99.09)                               # bid and ask stay Schwab's
    w.on_tick("AMD", 99.2, ("relay", 1, 1), 0.2)
    c.t += 1.5
    w.on_poll(STATE, quotes(c, 99.1), FRESH)
    w.on_tick("AMD", 99.19, ("relay", 1, 2), 0.2)
    assert [a["source"] for a in w.view()["alerts"]] == ["scanner"]
    assert w.wanted() == ["AMD"]
    assert w.view({"AMD"})["relay"]["symbols"] == {} and w.view({"AMD"})["alerts"] == []    # private mode
    assert w.view(set())["relay"]["symbols"] == {"AMD": {"status": "live"}}


def test_a_quiet_relay_symbol_falls_back_to_the_quote_read(tmp_path):
    w, c, _, _ = service(tmp_path)
    w.relay = types.SimpleNamespace(live=lambda s: None, fresh=lambda s: False, status=lambda: {"configured": True})
    w.on_poll(STATE, quotes(c, 99.2), FRESH)
    c.t += 3
    w.on_poll(STATE, quotes(c, 99.15), FRESH)
    assert [a["source"] for a in w.view()["alerts"]] == ["schwab"]


def test_a_delayed_or_missing_quote_is_shown_as_not_watched(tmp_path):
    w, c, _, _ = service(tmp_path)
    w.on_poll(STATE, quotes(c, 99.2, realtime=False), FRESH)
    assert w.view()["health"]["blind"] == {"AMD": "delayed quote"}
    w.on_poll(STATE, {}, FRESH)
    assert w.view()["health"]["blind"] == {"AMD": "no quote from Schwab"}
    w.on_poll(STATE, quotes(c, 99.2), FRESH)
    assert w.view()["health"]["blind"] == {}


def test_private_mode_shows_only_alerts_of_open_shown_positions(tmp_path):
    w, c, _, _ = service(tmp_path)
    w.on_poll(STATE, quotes(c, 99.2), FRESH)
    c.t += 3
    w.on_poll(STATE, quotes(c, 99.15), FRESH)
    assert len(w.view()["alerts"]) == 1 and len(w.view(set())["alerts"]) == 1
    w.mute("AMD|LONG|t1", True)
    assert w.view(set())["settings"]["muted"] == ["AMD|LONG|t1"]
    w.on_poll({"positions": []}, {}, FRESH)                               # the position closed
    assert len(w.view()["alerts"]) == 1 and w.view(set())["alerts"] == []
    assert w.view(set())["settings"]["muted"] == [] and w.view()["settings"]["muted"] == ["AMD|LONG|t1"]
    again = {"positions": [{**STATE["positions"][0], "opened": "t7"}]}    # the same symbol, a new position
    w.on_poll(again, quotes(c, 100.5), FRESH)
    assert w.view(set())["alerts"] == [] and w.view(set())["health"]["symbols"] == ["AMD"]


def test_carried_symbols_come_from_the_same_state(tmp_path):
    w, c, _, _ = service(tmp_path)
    carried = {"positions": [{**STATE["positions"][0], "held": "CARRIED"}]}
    w.on_poll(carried, quotes(c, 99.5), FRESH)
    assert w.carried() == {"AMD"} and w.view(w.carried())["l1"] == {}
    w.on_poll(STATE, quotes(c, 99.5), FRESH)
    assert w.carried() == set()


def test_no_alerts_on_notice_when_every_quote_is_delayed(tmp_path):
    w, c, _, _ = service(tmp_path, telegram=True)
    texts = []
    w.tg.enqueue = lambda text, done=None: (texts.append(text), done("sent"))
    w.on_poll(STATE, quotes(c, 100.5, realtime=False), FRESH)
    w.health_step()
    assert texts == []
    c.t += 31
    w.on_poll(STATE, quotes(c, 100.5, realtime=False), FRESH)
    w.health_step()
    assert len(texts) == 1 and "delayed or missing quote" in texts[0]


def test_a_notice_with_no_answer_is_given_up_and_tried_again(tmp_path):
    w, c, _, _ = service(tmp_path, telegram=True)
    calls = []
    w.tg.enqueue = lambda text, done=None: calls.append(done)             # never answers
    w.on_poll(STATE, quotes(c, 100.5), FRESH)
    w.health_step()
    w.health_step()
    assert len(calls) == 1
    c.t += 61
    w.on_poll(STATE, quotes(c, 100.5), FRESH)
    w.health_step()
    assert len(calls) == 2
    calls[0]("sent")                                                      # the late answer to the first one is ignored
    assert w._told is None
    calls[1]("sent")
    assert w._told == "on"


def test_health_notices_on_pause_and_resume(tmp_path):
    w, c, _, _ = service(tmp_path, telegram=True)
    texts, answer = [], {"s": "failed: HTTP 500"}
    w.tg.enqueue = lambda text, done=None: (texts.append(text), done(answer["s"]))
    w.health_step()
    c.t += 31
    w.health_step()                                                       # paused since the start: said, but not delivered
    assert len(texts) == 1 and texts[0].startswith("Edge Trader alerts PAUSED") and w._told is None
    answer["s"] = "sent"
    texts.clear()
    c.t += 61
    w.on_poll(STATE, quotes(c, 100.5), FRESH)
    w.health_step()
    w.health_step()
    assert texts == ["Edge Trader alerts on."]
    w.on_poll(STATE, quotes(c, 100.5), {**FRESH, "quotes": False})
    w.health_step()
    c.t += 31
    w.health_step()
    w.health_step()
    assert len(texts) == 2 and texts[1].startswith("Edge Trader alerts PAUSED: quotes data is stale")
    w.on_poll(STATE, quotes(c, 100.5), FRESH)
    w.health_step()
    assert texts[2] == "Edge Trader alerts resumed."
    w.on_poll({"positions": []}, {}, FRESH)                               # flat: quiet, no message
    w.health_step()
    assert len(texts) == 3


def test_telegram_switch_off_sends_nothing(tmp_path):
    w, c, sent, _ = service(tmp_path)
    w.on_poll(STATE, quotes(c, 99.2), FRESH)
    c.t += 3
    w.on_poll(STATE, quotes(c, 99.15), FRESH)
    w.health_step()
    assert w.view()["alerts"][0]["delivery"] == "off" and w.tg._q.empty() and sent == []


def app_with_watch(tmp_path, monkeypatch, private=False, demo=False, env=None, saved=None, detect=False):
    from companion.watch import routes
    for k in ("EDGE_TELEGRAM_TOKEN", "EDGE_TELEGRAM_CHAT", "EDGE_WATCH_RELAY"):
        monkeypatch.delenv(k, raising=False)
    if env:
        monkeypatch.setenv("EDGE_WATCH_RELAY", env)
    poller = types.SimpleNamespace(store=Store(tmp_path / "r.db"), watch=None, snapshot=lambda: {})
    if saved:
        poller.store.set_setting(routes.RELAY_SETTING, saved)
    app = FastAPI()

    def guard(request):
        if request.headers.get("x-companion") != "1":
            from fastapi import HTTPException
            raise HTTPException(403, "missing header")

    monkeypatch.setattr(routes, "probe", lambda base: (False, "not found (test)", None))   # never reach a real Scanner
    monkeypatch.setattr(routes, "DETECT", detect)                                         # no look-out thread in tests
    monkeypatch.setattr(RelayClient, "start", lambda self: None)                          # no relay thread in tests
    assert routes.register(app, poller, guard, private=private, demo=demo) == ["watch", "live"]
    return TestClient(app), poller, app


def test_endpoints(tmp_path, monkeypatch):
    client, poller, app = app_with_watch(tmp_path, monkeypatch)
    assert callable(poller.watch) and len(app.state.on_stop) == 1
    c = Clock(__import__("time").time())
    poller.watch(STATE, quotes(c, 99.5), FRESH)
    d = client.get("/api/watch").json()
    assert d["l1"]["AMD"]["last"] == 99.5 and d["telegram"]["configured"] is False and d["relay"] == {"configured": False}
    assert "token" not in str(d).lower()
    assert client.post("/api/watch/settings", json={"telegram": True}).status_code == 403
    h = {"X-Companion": "1"}
    r = client.post("/api/watch/settings", json={"telegram": True, "near_r": 0.5, "muted": ["X|LONG|t"]}, headers=h).json()
    assert r["settings"]["telegram"] is True and r["settings"]["near_r"] == 0.5 and r["settings"]["muted"] == []
    assert client.post("/api/watch/settings", json={"near_r": 7}, headers=h).status_code == 400
    assert client.post("/api/watch/mute", json={"key": "ZZZ|LONG|t", "on": True}, headers=h).status_code == 400
    r = client.post("/api/watch/mute", json={"key": "AMD|LONG|t1", "on": True}, headers=h).json()
    assert r["settings"]["muted"] == ["AMD|LONG|t1"]
    assert client.post("/api/watch/settings", json={"voice": True}, headers=h).json()["settings"]["muted"] == ["AMD|LONG|t1"]
    t = client.post("/api/watch/test", json={}, headers=h).json()
    assert t["ok"] is False and "not set up" in t["error"]
    assert client.get("/features/watch.js").status_code == 200


def test_probe_tells_a_relay_from_anything_else():
    from companion.watch.relay import probe

    def get_with(ticks, version=None):
        def get(base, path):
            if isinstance(ticks, Exception) and "ticks" in path:
                raise ticks
            return ticks if "ticks" in path else (version or {})
        return get
    assert probe("http://127.0.0.1:7787", get_with({"available": True, "symbols": {}}, {"current": "1.4.0"})) == (True, None, "1.4.0")
    ok, why, _ = probe("http://127.0.0.1:7787", get_with(OSError("refused")))
    assert not ok and "does not answer" in why
    ok, why, _ = probe("http://127.0.0.1:7787", get_with(ValueError("html")))
    assert not ok and "not Edge Scanner" in why
    ok, why, _ = probe("http://127.0.0.1:7787", get_with({"hello": 1}))
    assert not ok and "tick relay" in why
    ok, why, _ = probe("http://127.0.0.1:7787", get_with({"available": False, "symbols": {}}))
    assert not ok and "stream is off" in why
    import http.client
    import urllib.error
    ok, why, _ = probe("http://127.0.0.1:7787", get_with(http.client.BadStatusLine("junk")))
    assert not ok and "not Edge Scanner" in why
    ok, why, _ = probe("http://127.0.0.1:7787", get_with(urllib.error.HTTPError("u", 404, "nf", {}, None)))
    assert not ok and "older Edge Scanner" in why


def test_relay_with_nothing_to_lease_still_learns_the_scanner_answers():
    r, c, seen = relay([{"available": True, "symbols": {}}, OSError("down")])
    seen.want = []
    assert r.status()["available"] is False and r.status()["error"] == "not asked yet"
    r.step()
    assert r.status()["available"] is True and r.status()["error"] is None
    assert seen.calls == [("GET", "/api/v2/watch/ticks", None)]           # no lease, one read
    r.step()
    assert len(seen.calls) == 1                                           # not again within IDLE_CHECK
    c.t += 11
    r.step()                                                              # the Scanner quit while nothing was wanted
    assert len(seen.calls) == 2 and r.status()["available"] is False


def test_relay_closed_mid_read_hands_nothing_on():
    r, c, seen = relay([])
    r._leased = ("AMD",)
    r._closed = True
    r._take(ticks(1, ts=[(1, 99.5)]), c())
    assert seen.ticks == [] and r.status() == {"configured": False} and r.fresh("AMD") is False


def test_relay_close_stops_being_live_and_tells_the_gap():
    r, c, seen = relay([ticks(1, ts=[(1, 99.5)]), ticks(2, ts=[(2, 99.6)])])
    r.step()
    assert r.fresh("AMD") and r.live("AMD")
    r.close()
    assert r.status() == {"configured": False} and r.live("AMD") is None and r.fresh("AMD") is False
    assert seen.gaps == ["AMD"]
    r._take(ticks(2, ts=[(2, 99.6)]), c())                               # a read already on its way changes nothing
    assert r.fresh("AMD") is False and len(seen.ticks) == 1


def test_live_endpoint_and_connect_disconnect(tmp_path, monkeypatch):
    from companion.watch import routes
    client, poller, app = app_with_watch(tmp_path, monkeypatch)
    h = {"X-Companion": "1"}
    d = client.get("/api/watch/live").json()
    assert d["source"] == "schwab" and d["connected"] is False and d["env"] is False and d["found"] is None
    assert client.post("/api/watch/relay", json={"action": "connect"}).status_code == 403
    assert client.post("/api/watch/relay", json={"action": "boom"}, headers=h).status_code == 400
    r = client.post("/api/watch/relay", json={"action": "connect", "address": "http://example.com:7787"}, headers=h).json()
    assert r["ok"] is False and "127.0.0.1" in r["error"]
    r = client.post("/api/watch/relay", json={"action": "connect"}, headers=h).json()
    assert r == {"ok": False, "error": "not found (test)"} and poller.store.get_setting(routes.RELAY_SETTING) is None
    monkeypatch.setattr(routes, "probe", lambda base: (True, None, "1.4.0"))
    r = client.post("/api/watch/relay", json={"action": "connect", "address": "http://localhost:7790/"}, headers=h).json()
    assert r == {"ok": True, "address": "http://localhost:7790", "version": "1.4.0"}
    assert poller.store.get_setting(routes.RELAY_SETTING) == "http://localhost:7790"
    first = app.state.watch.relay
    d = client.get("/api/watch/live").json()
    assert d["connected"] is True and d["address"] == "http://localhost:7790" and d["source"] == "schwab"   # not answering yet
    client.post("/api/watch/relay", json={"action": "connect"}, headers=h)
    assert first.status() == {"configured": False} and app.state.watch.relay is not first        # the old client is closed
    assert client.post("/api/watch/relay", json={"action": "disconnect"}, headers=h).json() == {"ok": True}
    d = client.get("/api/watch/live").json()
    assert d["connected"] is False and d["manual_off"] is True and not poller.store.get_setting(routes.RELAY_SETTING)
    assert client.get("/features/live.js").status_code == 200


def test_a_slow_connect_never_undoes_a_disconnect(tmp_path, monkeypatch):
    from companion.watch import routes
    client, poller, app = app_with_watch(tmp_path, monkeypatch)
    h = {"X-Companion": "1"}

    def slow_probe(base):                     # a Disconnect is clicked while Connect is still checking
        assert client.post("/api/watch/relay", json={"action": "disconnect"}, headers=h).json() == {"ok": True}
        return True, None, "1.4.0"
    monkeypatch.setattr(routes, "probe", slow_probe)
    r = client.post("/api/watch/relay", json={"action": "connect"}, headers=h).json()
    assert r["ok"] is False and "meanwhile" in r["error"]
    assert client.get("/api/watch/live").json()["connected"] is False and not poller.store.get_setting(routes.RELAY_SETTING)


def test_live_only_when_every_wanted_symbol_is_covered(tmp_path, monkeypatch):
    client, poller, app = app_with_watch(tmp_path, monkeypatch)
    fake = types.SimpleNamespace(status=lambda: {"configured": True, "available": True, "address": "http://127.0.0.1:7787"},
                                 fresh=lambda s: s == "AMD")
    app.state.watch.relay = fake
    monkeypatch.setattr(app.state.watch, "wanted", lambda: ["AMD", "TSLA"])
    d = client.get("/api/watch/live").json()
    assert d["source"] == "mixed" and d["wanted"] == 2 and d["slow"] == ["TSLA"]
    fake.fresh = lambda s: True
    assert client.get("/api/watch/live").json()["source"] == "scanner"
    fake.fresh = lambda s: False
    assert client.get("/api/watch/live").json()["source"] == "schwab"


def test_saved_address_is_used_at_start_and_env_wins(tmp_path, monkeypatch):
    client, poller, app = app_with_watch(tmp_path, monkeypatch, saved="http://127.0.0.1:7791")
    assert app.state.watch.relay.base == "http://127.0.0.1:7791"
    client2, _, app2 = app_with_watch(tmp_path / "b", monkeypatch, env="http://127.0.0.1:7792", saved="http://127.0.0.1:7791")
    assert app2.state.watch.relay.base == "http://127.0.0.1:7792"
    r = client2.post("/api/watch/relay", json={"action": "disconnect"}, headers={"X-Companion": "1"}).json()
    assert r["ok"] is False and "EDGE_WATCH_RELAY" in r["error"]
    assert client2.get("/api/watch/live").json()["env"] is True


def test_demo_never_connects(tmp_path, monkeypatch):
    import threading
    from companion.watch import routes
    started = []
    monkeypatch.setattr(routes, "threading", types.SimpleNamespace(
        Thread=lambda *a, **k: types.SimpleNamespace(start=lambda: started.append(k.get("name"))),
        Event=threading.Event, Lock=threading.Lock))
    client, poller, app = app_with_watch(tmp_path, monkeypatch, demo=True, saved="http://127.0.0.1:7791", detect=True)
    assert app.state.watch.relay is None and "watch-detect" not in started
    r = client.post("/api/watch/relay", json={"action": "connect"}, headers={"X-Companion": "1"}).json()
    assert r["ok"] is False and "Demo" in r["error"]


def test_private_mode_hides_carried_symbols(tmp_path, monkeypatch):
    client, poller, _ = app_with_watch(tmp_path, monkeypatch, private=True)
    c = Clock(__import__("time").time())
    poller.watch({"positions": [{**STATE["positions"][0], "held": "CARRIED"}]}, quotes(c, 99.5), FRESH)
    d = client.get("/api/watch").json()
    assert d["l1"] == {} and d["health"]["symbols"] == [] and d["settings"]["muted"] == []
    h = {"X-Companion": "1"}
    assert client.post("/api/watch/mute", json={"key": "AMD|LONG|t1", "on": True}, headers=h).status_code == 400


def test_look_for_scanner_tries_7787_then_7777():
    from companion.watch.routes import look_for_scanner, SCANNER_LOOK
    assert SCANNER_LOOK == ("http://127.0.0.1:7787", "http://127.0.0.1:7777")
    down = (False, "Edge Scanner does not answer at this address. Is it running?", None)
    off = (False, "Edge Scanner is running, but its live quote stream is off.", None)
    up = (True, None, "1.3.9")
    asked = []

    def by(table):
        def p(a):
            asked.append(a)
            return table[a]
        return p
    a7787, a7777 = SCANNER_LOOK
    assert look_for_scanner(by({a7787: up, a7777: down})) == (a7787, *up)
    assert asked == [a7787]                                   # found on the first port: the second is not asked
    assert look_for_scanner(by({a7787: down, a7777: up})) == (a7777, *up)
    assert look_for_scanner(by({a7787: down, a7777: off})) == (a7777, *off)   # an answer beats "not running"
    assert look_for_scanner(by({a7787: down, a7777: down})) == (a7787, *down)
