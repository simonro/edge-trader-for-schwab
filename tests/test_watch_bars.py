"""Watch chart: the candle store, the history schedule, the poller's history step and the endpoint."""
import types
from collections import deque

from companion import poller as poller_mod
from companion.watch import bars as bars_mod
from companion.watch.bars import BarStore, parse_history


class Clock:
    def __init__(self, t=1_800_000_000.0):          # a whole minute
        self.t = t

    def __call__(self):
        return self.t


def store(*symbols):
    c = Clock()
    b = BarStore(clock=c, mono=c)
    b.keep(symbols)
    return b, c


def candle(t, o=10.0, h=10.5, l=9.5, c=10.2, v=1000):
    return {"datetime": t * 1000, "open": o, "high": h, "low": l, "close": c, "volume": v}


def test_parse_history_keeps_good_candles_in_order():
    t = 1_800_000_000
    got = parse_history({"candles": [candle(t + 60), candle(t), {"datetime": "x"}, candle(t + 120, h=1, l=2),
                                     candle(t + 180, o=0), {"open": 1}]})
    assert [c["t"] for c in got] == [t, t + 60]
    assert got[0] == {"t": t, "o": 10.0, "h": 10.5, "l": 9.5, "c": 10.2, "v": 1000.0}
    assert parse_history(None) is None and parse_history({"candles": "x"}) is None and parse_history({"candles": []}) == []


def test_built_candle_from_trades_and_day_volume():
    b, c = store("AMD")
    t0 = int(c.t)
    b.on_trade("AMD", 100.0, 5000, c.t)
    b.on_trade("AMD", 100.0, 5000, c.t)                                   # the same observation: nothing
    b.on_trade("AMD", 100.4, 5300, c.t + 10)
    b.on_trade("AMD", 99.8, 5350, c.t + 20)
    b.on_trade("AMD", 99.9, 5600, c.t + 61)                               # the next minute
    b.on_trade("TSLA", 1.0, 1, c.t)                                       # not held
    b.on_trade("AMD", "x", 1, c.t)
    b.on_trade("AMD", 100.0, 9, c.t - 500)                                # a time that makes no sense
    c.t += 61
    v = b.view("AMD")
    assert v["held"] is True and v["seeded"] is False and b.view("TSLA") == {"held": False, "candles": []}
    assert v["candles"] == [{"t": t0, "o": 100.0, "h": 100.4, "l": 99.8, "c": 99.8, "v": 350.0, "approx": True},
                            {"t": t0 + 60, "o": 99.9, "h": 99.9, "l": 99.9, "c": 99.9, "v": 250.0, "approx": True}]
    assert [x["t"] for x in b.view("AMD", after=t0 + 60)["candles"]] == [t0 + 60]


def test_two_sources_never_double_count_volume_or_reorder_the_close():
    b, c = store("AMD")
    b.on_trade("AMD", 100.0, 1000, c.t + 5)
    b.on_trade("AMD", 100.1, 1100, c.t + 10)
    b.on_trade("AMD", 100.05, 1000, c.t + 8)                              # the other source, older: no new volume
    b.on_trade("AMD", 100.2, 1150, c.t + 12)
    b.on_trade("AMD", 99.9, 900, c.t + 2)                                 # older than the first: it is the open
    (k,) = b.view("AMD")["candles"]
    assert (k["o"], k["h"], k["l"], k["c"], k["v"]) == (99.9, 100.2, 99.9, 100.2, 150.0)
    assert not any(x.startswith("_") for x in k)
    b.on_trade("AMD", 100.0, 20, c.t + 20)                                # smaller, the same day: ignored
    b.on_trade("AMD", 100.0, 70, c.t + 21)
    assert b.view("AMD")["candles"][0]["v"] == 150.0


def test_volume_that_cannot_be_trusted_is_marked():
    b, c = store("AMD")
    t0 = int(c.t)
    b.on_trade("AMD", 100.0, 1000, c.t)                                   # the day's first count lands here
    assert b.judged("AMD", t0) is None                                    # the minute is not over
    for _ in range(21):                                                   # read every 3 s, nothing trades
        c.t += 3
        b.on_trade("AMD", 100.0, 1000, t0)
    assert b.judged("AMD", t0)["vol_ok"] is False
    c.t += 3
    b.on_trade("AMD", 100.0, 1200, c.t)                                   # read 3 s after the last one: a clean difference
    c.t = t0 + 121
    j = b.judged("AMD", t0 + 60)
    assert j["vol_ok"] is True and j["bar"]["v"] == 200.0 and j["real"] is False and j["ticks"] is False
    c.t += 200
    b.on_trade("AMD", 100.0, 9000, c.t, "scanner")                        # nothing read for 200 s: whose volume is it?
    c.t += 60
    j = b.judged("AMD", int(c.t // 60) * 60 - 60)
    assert j["vol_ok"] is False and j["ticks"] is True
    assert [x.get("volbad") for x in b.candles("AMD")] == [True, False, True]
    b.history_done("AMD", {"candles": [candle(t0, v=777)]})
    assert b.judged("AMD", t0) == {"bar": {"t": t0, "o": 10.0, "h": 10.5, "l": 9.5, "c": 10.2, "v": 777.0},
                                   "real": True, "ticks": False, "vol_ok": True}


def test_rev_grows_only_when_schwabs_candles_change():
    b, c = store("AMD")
    t0 = int(c.t)
    assert b.view("AMD")["rev"] == 0 and b.view("AMD")["seen_age_s"] is None
    b.on_trade("AMD", 100.0, 1, c.t)
    c.t += 70
    assert b.view("AMD")["rev"] == 0 and b.view("AMD")["seen_age_s"] == 70
    b.on_trade("AMD", 100.0, 1, c.t - 80)                                 # an older print from the other source
    assert b.view("AMD")["seen_age_s"] == 70
    b.history_done("AMD", {"candles": [candle(t0)]})
    assert b.view("AMD")["rev"] == 1
    b.history_done("AMD", {"candles": [candle(t0)]})
    assert b.view("AMD")["rev"] == 1
    b.history_done("AMD", {"candles": [candle(t0, c=10.3)]})
    assert b.view("AMD")["rev"] == 2


def test_schwab_candles_replace_built_ones_only_for_finished_minutes():
    b, c = store("AMD")
    t0 = int(c.t)
    b.on_trade("AMD", 100.0, 5000, c.t)
    c.t += 65
    b.on_trade("AMD", 101.0, 5100, c.t)
    b.history_done("AMD", {"candles": [candle(t0 - 60), candle(t0, o=100.0, h=100.9, l=99.7, c=100.5, v=4321),
                                       candle(t0 + 60, o=101.0, h=101.0, l=101.0, c=101.0, v=1)]})
    v = b.view("AMD")
    assert v["seeded"] is True and v["error"] is None and v["age_s"] == 0
    assert [(x["t"], x.get("approx", False)) for x in v["candles"]] == [(t0 - 60, False), (t0, False), (t0 + 60, True)]
    assert v["candles"][1]["v"] == 4321.0 and v["candles"][2]["v"] == 100.0   # the running minute stays built
    b.history_done("AMD", None)
    assert b.view("AMD")["error"] and b.view("AMD")["seeded"] is True


def test_history_schedule_seeds_first_then_favors_the_stock_on_screen():
    b, c = store("AMD", "NVDA")
    b.viewed("NVDA")
    assert b.history_want() == "NVDA" and b.history_range("NVDA") == {"seed": True, "minutes": None, "days": bars_mod.SEED_DAYS}
    b.history_done("NVDA", {"candles": []})
    assert b.history_want() == "AMD"
    assert b.history_want() is None                                       # AMD was just asked and has not answered
    c.t += bars_mod.SEED_RETRY + 1
    b.viewed("NVDA")
    assert b.history_want() == "AMD"                                      # a failed seed is asked again
    b.history_done("AMD", {"candles": []})
    assert b.history_range("AMD") == {"seed": False, "minutes": 30, "days": None}
    assert b.history_want() == "NVDA"                                     # on screen and a minute has ended since
    c.t += 1
    b.history_done("NVDA", {"candles": []})
    assert b.history_want() is None
    c.t += bars_mod.OTHER_EVERY
    assert b.history_want() == "AMD"                                      # nobody is looking now: oldest read first
    b.history_done("AMD", {"candles": []})
    assert b.history_want() == "NVDA"


def test_on_screen_stock_is_read_again_soon_after_a_minute_ends():
    b, c = store("AMD")
    b.viewed("AMD")
    assert b.history_want() == "AMD"
    c.t += 30                                                             # read at :30
    b.history_done("AMD", {"candles": []})
    c.t += 31                                                             # :01 of the next minute: too early
    b.viewed("AMD")
    assert b.history_want() is None
    c.t += 4                                                              # :05: the finished candle is ready
    b.viewed("AMD")
    assert b.history_want() == "AMD"


def test_candles_go_when_the_position_closes():
    b, c = store("AMD")
    b.on_trade("AMD", 100.0, 1, c.t)
    b.keep([])
    assert b.view("AMD")["held"] is False and b.history_want() is None


# ---- the poller's history step ----------------------------------------------------------------

def fake_poller(sent=0):
    p = poller_mod.Poller.__new__(poller_mod.Poller)
    calls = []
    p._sent = deque([poller_mod.time.monotonic()] * sent)
    p._sent_lock = poller_mod.threading.Lock()
    p._cooldown_until = 0.0
    p._next_history = 0.0
    p._stop = types.SimpleNamespace(is_set=lambda: False, wait=lambda s: None)
    p.watch_history_first = None
    p.fresh = {}
    p.store = types.SimpleNamespace(log_request=lambda *a: None)
    resp = types.SimpleNamespace(status_code=200, content=b"x", json=lambda: {"candles": []}, headers={}, text="")
    p.client = types.SimpleNamespace(price_history=lambda sym, **kw: calls.append((sym, kw)) or resp)
    p._hclient = p.client                 # the history thread's own client
    return p, calls


def test_poller_reads_history_only_with_budget_to_spare():
    p, calls = fake_poller(sent=10)
    done = []
    p.watch_history = (lambda: ("AMD", {"periodType": "day", "period": 2}), lambda s, d: done.append((s, d)))
    p._history_step()
    assert calls == [("AMD", {"periodType": "day", "period": 2})] and done == [("AMD", {"candles": []})]
    p._history_step()
    assert len(calls) == 1                                                # not again within HISTORY_EVERY
    busy, calls2 = fake_poller(sent=poller_mod.MAX_PER_MIN - poller_mod.HISTORY_HEADROOM)
    asked = []
    busy.watch_history = (lambda: asked.append(1) or ("AMD", {}), lambda s, d: None)
    busy._history_step()
    assert calls2 == [] and asked == []                                   # shed: not even asked which symbol
    cool, calls3 = fake_poller()
    cool._cooldown_until = poller_mod.time.monotonic() + 30
    cool.watch_history = (lambda: ("AMD", {}), lambda s, d: None)
    cool._history_step()
    assert calls3 == []


def test_a_chart_on_screen_without_candles_gets_its_first_read_on_a_busy_minute():
    """A ticket being filled in pushes the minute over the charts' share: the empty chart still loads."""
    busy = poller_mod.MAX_PER_MIN - poller_mod.HISTORY_HEADROOM
    first = [True]
    p, calls = fake_poller(sent=busy)
    p.watch_history = (lambda: ("NVDA", {}), lambda s, d: None)
    p.watch_history_first = lambda: first[0]
    p._history_step()
    assert calls == [("NVDA", {})]
    first[0], p._next_history = False, 0.0                                # it has its candles: back to the normal share
    p._history_step()
    assert len(calls) == 1
    full, calls2 = fake_poller(sent=poller_mod.MAX_PER_MIN - poller_mod.HISTORY_FIRST)
    full.watch_history, full.watch_history_first = (lambda: ("NVDA", {}), lambda s, d: None), lambda: True
    full._history_step()
    assert calls2 == []                                                   # never the last ones: positions and orders come first


def test_history_reads_have_their_own_thread_and_client():
    """A slow read waits on the history thread: the core loop never calls it, and it never uses the
    poller's own client."""
    import inspect
    assert "_history_step" not in inspect.getsource(poller_mod.Poller._run)
    assert "_history_step" in inspect.getsource(poller_mod.Poller._history_loop)
    p, calls = fake_poller()
    own = []
    resp = types.SimpleNamespace(status_code=200, content=b"x", json=lambda: {"candles": []}, headers={}, text="")
    p._hclient = types.SimpleNamespace(price_history=lambda sym, **kw: own.append(sym) or resp)
    p.watch_history = (lambda: ("AMD", {}), lambda s, d: None)
    p._history_step()
    assert own == ["AMD"] and calls == []
    # Not connected (or the login is expiring): nothing is asked, not even which symbol.
    off, calls2 = fake_poller()
    off.client = None
    asked = []
    off.watch_history = (lambda: asked.append(1) or ("AMD", {}), lambda s, d: None)
    off._history_step()
    assert calls2 == [] and asked == []


def test_chart_symbols_ride_the_quote_read_and_stay_out_of_the_store():
    p, _ = fake_poller()
    p.account = {"securitiesAccount": {"positions": [{"instrument": {"symbol": "AMD"}}]}}
    p.orders_today, p.orders_sweep, p.orders_followed, p.terminal = {}, {}, {}, set()
    p.extra_quotes = lambda: ["NVDA", "AMD", 7, "SPY"]
    assert p._quote_symbols() == ["AMD", "NVDA", "SPY"] and p._chart_only == {"NVDA", "SPY"}
    p.extra_quotes = lambda: 1 / 0
    assert p._quote_symbols() == ["AMD"] and p._chart_only == set()       # logged, never raised
    p.extra_quotes = None
    assert p._quote_symbols() == ["AMD"]


def test_poller_history_step_contains_errors_and_does_nothing_without_the_package():
    p, calls = fake_poller()
    p.watch_history = None
    p._history_step()
    p.watch_history = (lambda: 1 / 0, lambda s, d: None)
    p._history_step()                                                     # logged, never raised
    assert calls == []


# ---- service and endpoint ---------------------------------------------------------------------

def test_service_feeds_bars_and_builds_the_history_request(tmp_path):
    from tests.test_watch import FRESH, STATE, quotes, service
    w, c, _, _ = service(tmp_path)
    w.on_poll(STATE, quotes(c, 99.5), FRESH)
    assert w.bars.view("AMD")["candles"][0]["c"] == 99.5
    sym, args = w.history_want()
    end = args.pop("endDate")
    assert sym == "AMD" and args == {"periodType": "day", "frequencyType": "minute", "frequency": 1,
                                     "needExtendedHoursData": True, "period": bars_mod.SEED_DAYS}
    assert abs(end.timestamp() - (c.t + 60)) < 1                          # up to now: without it Schwab stops at yesterday's close
    w.history_done("AMD", {"candles": []})
    c.t += 400
    w.on_poll(STATE, quotes(c, 99.6), FRESH)
    sym, args = w.history_want()
    assert "period" not in args and (args["endDate"] - args["startDate"]).total_seconds() == 31 * 60
    w.on_tick("AMD", 99.7, ("relay", 1, 1), 0.2, c.t, 9500)
    assert w.bars.view("AMD")["candles"][-1]["c"] == 99.7
    w.on_poll({"positions": []}, {}, FRESH)
    assert w.bars.view("AMD")["held"] is False


def test_bars_endpoint_and_private_mode(tmp_path, monkeypatch):
    from tests.test_watch import FRESH, STATE, Clock as C2, app_with_watch, quotes
    client, poller, _ = app_with_watch(tmp_path, monkeypatch)
    assert poller.watch_history is not None
    c = C2(__import__("time").time())
    poller.watch(STATE, quotes(c, 99.5), FRESH)
    d = client.get("/api/watch/bars?symbol=amd").json()
    assert d["held"] is True and d["candles"][0]["approx"] is True
    assert client.get("/api/watch/bars?symbol=TSLA").json() == {"held": False, "candles": []}
    assert client.get("/api/watch/bars").json()["held"] is False
    client2, poller2, _ = app_with_watch(tmp_path / "p", monkeypatch, private=True)
    poller2.watch({"positions": [{**STATE["positions"][0], "held": "CARRIED"}]}, quotes(c, 99.5), FRESH)
    assert client2.get("/api/watch/bars?symbol=AMD").json() == {"held": False, "candles": []}
