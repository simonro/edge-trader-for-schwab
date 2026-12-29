"""Charts workspace: aggregation, studies, the series cache, leases, drawn levels, layouts, daily
candles, the service's feed and history schedule, and the endpoints."""
import types
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from companion.charts import agg, daily as daily_mod, layouts, levels, series as sr, studies, symbols as sym_mod
from companion.charts.service import Charts
from companion.watch.bars import BarStore

NY = ZoneInfo("America/New_York")


def et(h, m, day=20, month=11, year=2026):
    """Epoch seconds of a New York wall time (2026-11-20 is a Friday, a full session)."""
    return int(datetime(year, month, day, h, m, tzinfo=NY).timestamp())


def bar(t, o=10.0, h=10.5, l=9.5, c=10.2, v=1000.0, **extra):
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v, **extra}


def schwab(t, o=10.0, h=10.5, l=9.5, c=10.2, v=1000):
    return {"datetime": t * 1000, "open": o, "high": h, "low": l, "close": c, "volume": v}


class Clock:
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t


# ---- aggregation ------------------------------------------------------------------------------------

def test_sessions_and_buckets_follow_new_york_time():
    assert agg.et_minute(et(9, 30))[1] == 570 and agg.et_minute(et(9, 30, day=20, month=7))[1] == 570    # winter and summer
    assert agg.session(239) == (0, "night") and agg.session(240) == (240, "pre")
    assert agg.session(570) == (570, "regular") and agg.session(960) == (960, "post") and agg.session(1200)[1] == "night"
    assert agg.bucket(et(9, 33), 5) == et(9, 30) and agg.bucket(et(4, 7), 5) == et(4, 5)
    assert agg.bucket(et(10, 29), 60) == et(9, 30) and agg.bucket(et(10, 30), 60) == et(10, 30)
    assert agg.bucket(et(15, 45), 60) == et(15, 30)                       # the day's last hour candle is half an hour
    assert agg.bucket(et(16, 10), 60) == et(16, 0)                        # after hours start their own candle
    assert agg.bucket(et(9, 33) + 17, 1) == et(9, 33)


def test_a_candle_never_crosses_a_session_and_an_early_close_moves_the_boundary():
    base = [bar(et(9, 28), c=1.0), bar(et(9, 29), c=2.0), bar(et(9, 30), o=3.0, c=4.0), bar(et(9, 31), c=5.0)]
    got = agg.aggregate(base, 5)
    assert [(b["t"], b["c"], b.get("x")) for b in got] == [(et(9, 25), 2.0, 1), (et(9, 30), 5.0, None)]
    day = agg.et_minute(et(13, 10, day=27))[0]
    closes = {day: 780}                                                   # the Friday after Thanksgiving: 13:00
    assert agg.session(785, 780) == (780, "post")
    assert agg.bucket(et(13, 10, day=27), 60, closes) == et(13, 0, day=27)
    assert agg.bucket(et(13, 10, day=27), 60) == et(12, 30, day=27)       # without the table: taken as a full day
    half = agg.aggregate([bar(et(12, 59, day=27)), bar(et(13, 0, day=27))], 60, closes)
    assert [b.get("x") for b in half] == [None, 1] and half[1]["_seg"] == "post"


def test_aggregate_values_and_the_built_flag():
    base = [bar(et(10, 0), o=10, h=11, l=9.5, c=10.5, v=100), bar(et(10, 1), o=10.5, h=12, l=10.4, c=11.8, v=300, approx=True),
            bar(et(10, 4), o=11.8, h=11.9, l=9.0, c=9.2, v=50), bar(et(10, 5), o=9.2, h=9.3, l=9.1, c=9.25, v=10)]
    a, b = agg.aggregate(base, 5)
    assert (a["o"], a["h"], a["l"], a["c"], a["v"], a.get("approx")) == (10, 12, 9.0, 9.2, 450, True)
    assert b["t"] == et(10, 5) and "approx" not in b
    assert agg.public(a) == {"t": et(10, 0), "o": 10, "h": 12, "l": 9.0, "c": 9.2, "v": 450, "approx": True}
    assert agg.aggregate(base, 1)[1]["t"] == et(10, 1)
    assert agg.aggregate([], 5) == []


def test_weeks_start_on_monday():
    days = [{"t": agg.day_time(date(2026, 11, d)), "o": float(d), "h": d + 1.0, "l": d - 1.0, "c": d + 0.5, "v": 10.0}
            for d in (19, 20, 23, 24)]                                    # Thursday, Friday, Monday, Tuesday
    w1, w2 = agg.weekly(days)
    assert w1["t"] == agg.day_time(date(2026, 11, 16)) and (w1["o"], w1["c"], w1["v"]) == (19.0, 20.5, 20.0)
    assert w2["t"] == agg.day_time(date(2026, 11, 23)) and (w2["h"], w2["l"]) == (25.0, 22.0)


# ---- studies ----------------------------------------------------------------------------------------

def test_vwap_starts_at_the_open_restarts_each_day_and_has_even_bands():
    base = [bar(et(9, 0), h=50, l=50, c=50, v=999), bar(et(9, 30), h=10, l=10, c=10, v=100), bar(et(9, 31), h=20, l=20, c=20, v=300),
            bar(et(9, 30, day=23), h=30, l=30, c=30, v=10)]
    bars = agg.aggregate(base, 1)
    v = studies.Vwap("rth", (1.0,))
    out = [v.add(b) for b in bars]
    assert out[0] == [None, None, None]                                   # the premarket is not part of it
    assert out[1][0] == 10 and out[2][0] == pytest.approx(17.5)
    assert out[2][1] - out[2][0] == pytest.approx(out[2][0] - out[2][2]) and out[2][1] > out[2][0]
    assert out[3][0] == 30                                                # a new day starts over
    assert v.lines == ["vwap", "up1", "dn1"]
    day = studies.Vwap("day")
    assert day.add(bars[0]) == [50]                                       # thinkorswim style: from the premarket
    assert studies.Vwap("day").add({"t": 0, "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10.0, "_seg": "regular", "_day": 1}) == [None]   # a daily candle


def test_moving_averages_wait_for_enough_candles():
    e, s, a = studies.Ema(3), studies.Sma(3), studies.Atr(2)
    closes = [10.0, 11.0, 12.0, 13.0]
    ev = [e.add(bar(i, c=c))[0] for i, c in enumerate(closes)]
    sv = [s.add(bar(i, c=c))[0] for i, c in enumerate(closes)]
    assert ev[:2] == [None, None] and ev[2] == pytest.approx(11.25) and ev[3] == pytest.approx(12.125)
    assert sv == [None, None, 11.0, 12.0]
    av = [a.add(bar(i, h=c + 1, l=c - 1, c=c))[0] for i, c in enumerate(closes)]
    assert av[0] is None and av[1] == pytest.approx(2.0) and a.value == av[-1]


def test_study_settings_are_checked():
    got = studies.clean_specs([{"kind": "vwap", "bands": [2, 1]}, {"kind": "ema", "length": 8, "color": "#ABCDEF"}])
    assert got[0] == {"kind": "vwap", "anchor": "rth", "bands": [1.0, 2.0], "color": studies.COLORS[0]}
    assert got[1] == {"kind": "ema", "length": 8, "color": "#abcdef"}
    assert studies.spec_key(got[0]) == "vwap:rth:1,2" and studies.spec_key(got[1]) == "ema:8"
    assert studies.clean_specs(None) == []
    for bad in ([{"kind": "macd"}], [{"kind": "ema", "length": 1}], [{"kind": "ema", "length": True}], [{"kind": "sma", "length": 9999}],
                [{"kind": "vwap", "bands": [4]}], [{"kind": "vwap", "anchor": "week"}], [{"kind": "ema", "length": 8, "color": "red"}],
                [{"kind": "ema", "length": 8}, {"kind": "ema", "length": 8}], "x", [1], [{"kind": "ema", "length": 5}] * 9):
        with pytest.raises(ValueError):
            studies.clean_specs(bad)


def test_relative_volume_compares_the_same_time_of_day():
    base = []
    for d in (18, 19, 20):
        base += [bar(et(9, 30, day=d), v=100), bar(et(9, 31, day=d), v=100), bar(et(15, 0, day=d), v=5000)]
    prior = studies.day_volumes(base)
    today = agg.et_minute(et(9, 32, day=23))[0]
    assert studies.rvol(prior, today, 300.0, et(9, 32, day=23)) == (1.5, 3)       # 300 against 200 by 09:31
    assert studies.rvol({k: v for k, v in list(prior.items())[:1]}, today, 300.0, et(9, 32, day=23)) is None
    assert studies.rvol(prior, today, 0.0, et(9, 32, day=23)) is None


# ---- the series cache -------------------------------------------------------------------------------

def snap(real, built=(), rev=1):
    return {"rev": rev, "real": list(real), "built": [dict(b, approx=True) for b in built], "seeded": True, "error": None}


def test_series_sends_everything_once_then_only_the_forming_part():
    real = [bar(et(10, m), c=10.0 + m) for m in range(12)]
    built = [bar(et(10, 12), c=30.0), bar(et(10, 13), c=31.0)]
    specs = studies.clean_specs([{"kind": "sma", "length": 2}])
    s = sr.Series()
    first = sr.intraday(s, snap(real, built), "5m", specs, None, et(10, 14))
    assert first["reset"] is True and [c["t"] for c in first["candles"]] == [et(10, 0), et(10, 5), et(10, 10)]
    assert first["candles"][-1]["approx"] is True and first["candles"][-1]["c"] == 31.0
    assert first["from"] == et(10, 10) and "approx" not in first["candles"][0]
    pts = first["studies"]["sma:2"]
    assert pts["lines"] == ["sma"] and [p[0] for p in pts["points"]] == [et(10, 0), et(10, 5), et(10, 10)]
    assert pts["points"][0][1] is None and pts["points"][2][1] == pytest.approx((19.0 + 31.0) / 2)
    again = sr.intraday(s, snap(real, built + [bar(et(10, 14), c=40.0)]), "5m", specs, first["key"], et(10, 15))
    assert again["reset"] is False and [c["t"] for c in again["candles"]] == [et(10, 10)] and again["candles"][0]["c"] == 40.0
    assert again["studies"]["sma:2"]["points"] == [[et(10, 10), pytest.approx((19.0 + 40.0) / 2)]]
    # Schwab's candles replaced the built ones: the page gets the whole chart again.
    done = sr.intraday(s, snap(real + [bar(et(10, 12), c=30.5), bar(et(10, 13), c=31.5)], rev=2), "5m", specs, again["key"], et(10, 15))
    assert done["reset"] is True and done["from"] is None and "approx" not in done["candles"][-1]
    quiet = sr.intraday(s, snap(real + [bar(et(10, 12), c=30.5), bar(et(10, 13), c=31.5)], rev=2), "5m", specs, done["key"], et(10, 15))
    assert quiet["reset"] is False and quiet["candles"] == [] and quiet["studies"]["sma:2"]["points"] == []


def test_series_caps_what_is_sent_and_labels():
    real = [bar(et(4, 0) + 60 * i) for i in range(sr.MAX_BARS + 50)]
    s = sr.Series()
    out = sr.intraday(s, snap(real), "1m", [], None, real[-1]["t"] + 60)
    assert len(out["candles"]) == sr.MAX_BARS and out["total"] == sr.MAX_BARS + 50
    assert out["candles"][-1]["t"] == real[-1]["t"] and out["labels"]["atr"] == pytest.approx(1.0, abs=0.2)


def test_daily_and_weekly_series_keep_today_as_the_forming_candle():
    days = [{"t": agg.day_time(date(2026, 11, d)), "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10.0,
             "_day": agg.day_time(date(2026, 11, d)) // 86400, "_seg": "regular"} for d in (18, 19, 20)]
    today = {**days[0], "t": agg.day_time(date(2026, 11, 23)), "_day": agg.day_time(date(2026, 11, 23)) // 86400, "c": 9.0, "approx": True}
    d = sr.daily(sr.Series(), {"rev": 1, "days": days, "today": today}, "D", [], None, 0.0)
    assert len(d["candles"]) == 4 and d["candles"][-1] == {"t": today["t"], "o": 1.0, "h": 2.0, "l": 0.5, "c": 9.0, "v": 10.0, "approx": True}
    w = sr.daily(sr.Series(), {"rev": 1, "days": days, "today": today}, "W", [], None, 0.0)
    assert [c["t"] for c in w["candles"]] == [agg.day_time(date(2026, 11, 16)), agg.day_time(date(2026, 11, 23))]
    assert w["candles"][1].get("approx") is True and w["from"] == agg.day_time(date(2026, 11, 23))
    none = sr.daily(sr.Series(), {"rev": 1, "days": days, "today": None}, "W", [], None, 0.0)
    assert len(none["candles"]) == 1 and none["candles"][0]["v"] == 30.0


# ---- which symbols ----------------------------------------------------------------------------------

def test_symbols_a_chart_may_show():
    assert [sym_mod.clean_symbol(s) for s in ("nvda", " BRK.B ", "$SPX", "/ES", "AAPL  261120C00200000", "TOOLONG", 7, "")] == \
        ["NVDA", "BRK.B", "$SPX", None, None, None, None, None]


def test_leases_cap_focus_and_expiry():
    c = Clock(1000)
    le = sym_mod.Leases(mono=c, cap=2)
    assert le.renew("1", ["NVDA", "AMD", "TSLA", "META"], "NVDA", True, held={"AMD"}) == {"META": "2 chart symbols at most: close a chart first"}
    assert le.symbols() == ["NVDA", "AMD", "TSLA"] and le.focused() == ["NVDA"]
    assert le.renew("2", ["NVDA", "SPY"], None, True) == {"SPY": "2 chart symbols at most: close a chart first"}
    assert le.renew("2", ["NVDA"], "NVDA", False) == {}                   # a hidden window never takes the focus
    assert le.focused() == ["NVDA"]
    le.renew("1", ["AMD", "TSLA"], None, True, held={"AMD"})
    assert le.focused() == [] and le.symbols() == ["AMD", "TSLA", "NVDA"]  # NVDA is only in a hidden window now
    c.t += sym_mod.LEASE + 1
    assert le.symbols() == [] and len(le.kept()) == 2                     # candles kept a while, up to the cap
    c.t += sym_mod.RECENT_FOR
    assert le.kept() == []
    many = sym_mod.Leases(mono=c)
    for i in range(sym_mod.MAX_WINDOWS):
        many.renew(str(i), ["SPY"], None, True)
    assert many.renew("extra", ["SPY"], None, True) == {"SPY": "too many chart windows are open"}


# ---- drawn levels and layouts -----------------------------------------------------------------------

def test_drawn_levels():
    lv = {}
    a = levels.add(lv, "nvda", 166.105)
    assert lv == {"NVDA": [{"id": a["id"], "price": 166.105}]}
    levels.move(lv, "NVDA", a["id"], 167)
    assert lv["NVDA"][0]["price"] == 167.0
    for bad in (0, -1, True, "1", None, 1e9):
        with pytest.raises(ValueError):
            levels.add(lv, "NVDA", bad)
    with pytest.raises(ValueError):
        levels.add(lv, "/ES", 10)
    with pytest.raises(ValueError):
        levels.move(lv, "NVDA", "nope", 1)
    for _ in range(levels.MAX_PER_SYMBOL - 1):
        levels.add(lv, "NVDA", 1.0)
    with pytest.raises(ValueError):
        levels.add(lv, "NVDA", 1.0)
    levels.remove(lv, "NVDA", a["id"])
    assert len(lv["NVDA"]) == levels.MAX_PER_SYMBOL - 1
    assert levels.clean({"NVDA": [{"id": "a", "price": 1}, {"id": "", "price": 1}, {"id": "b", "price": -1}, "x"], "/ES": [], "AMD": "x"}) == \
        {"NVDA": [{"id": "a", "price": 1.0}]}
    assert levels.clean("x") == {}


def test_layouts_are_checked_and_padded():
    got = layouts.clean_layout({"grid": 2, "cells": [{"symbol": "nvda", "tf": "3m", "studies": []}], "junk": 1})
    assert got["grid"] == 2 and got["cells"][0] == {"symbol": "NVDA", "tf": "3m", "volume": True, "studies": []}
    assert got["cells"][1]["symbol"] is None and got["cells"][1]["tf"] == "5m" and got["cells"][1]["studies"]   # a following cell with the defaults
    assert layouts.clean_layout({"grid": 1, "cells": [{"tf": "D"}]})["cells"][0]["studies"][0]["kind"] == "sma"
    for bad in ({"grid": 3, "cells": []}, {"grid": True, "cells": []}, {"grid": 1, "cells": [{"tf": "7m"}]},
                {"grid": 1, "cells": [{"symbol": "/ES"}]}, {"grid": 1, "cells": [{"volume": "yes"}]}, {"grid": 1, "cells": "x"}, "x"):
        with pytest.raises(ValueError):
            layouts.clean_layout(bad)
    assert layouts.starter("main")["grid"] == 1 and layouts.starter("2")["grid"] == 4
    assert set(layouts.clean_all({"1": {"grid": 1, "cells": []}, "2": {"grid": 9}, "zz": {"grid": 1, "cells": []}})) == {"1"}


# ---- daily candles ----------------------------------------------------------------------------------

def test_daily_store_today_comes_from_regular_session_quotes():
    c = Clock(et(10, 0, day=23))
    d = daily_mod.DailyStore(clock=c, mono=c)
    d.keep(["NVDA"])
    assert d.pending() == ["NVDA"] and d.want() == "NVDA" and d.want() is None
    assert d.args() == {"periodType": "year", "period": 2, "frequencyType": "daily", "frequency": 1}
    d.done("NVDA", {"candles": [schwab(et(1, 0, day=19)), schwab(et(1, 0, day=20), c=11.0), {"bad": 1}]})
    s = d.snapshot("NVDA")
    assert [x["t"] for x in s["days"]] == [agg.day_time(date(2026, 11, 19)), agg.day_time(date(2026, 11, 20))] and s["today"] is None
    q = {"openPrice": 12.0, "highPrice": 13.0, "lowPrice": 11.5, "lastPrice": 12.5, "totalVolume": 777, "tradeTime": (c.t - 1) * 1000}
    d.on_quote("NVDA", q)
    t = d.snapshot("NVDA")["today"]
    assert (t["t"], t["o"], t["c"], t["v"], t["approx"]) == (agg.day_time(date(2026, 11, 23)), 12.0, 12.5, 777.0, True)
    c.t = et(17, 0, day=23)
    d.on_quote("NVDA", {**q, "lastPrice": 99.0, "tradeTime": (c.t - 1) * 1000})      # an after-hours print
    assert d.snapshot("NVDA")["today"]["c"] == 12.5
    # Schwab's own candle of today, once the day is over, is the day's candle.
    d.done("NVDA", {"candles": [schwab(et(1, 0, day=20)), schwab(et(1, 0, day=23), c=12.6)]})
    s = d.snapshot("NVDA")
    assert len(s["days"]) == 1 and s["today"]["c"] == 12.6 and "approx" not in s["today"] and s["rev"] == 2
    d.done("NVDA", None)
    assert d.snapshot("NVDA")["error"]
    d.keep([])
    assert d.snapshot("NVDA") is None
    assert daily_mod.parse_daily({"candles": "x"}) is None


# ---- the service ------------------------------------------------------------------------------------

class FakeStore:
    def __init__(self):
        self.data = {}

    def get_setting(self, key, default=None):
        return self.data.get(key, default)

    def set_setting(self, key, value):
        self.data[key] = value


class FakeWatch:
    def __init__(self, clock):
        self.bars = BarStore(clock=clock, mono=clock)
        self.relay = None
        self.done = []

    def history_want(self):
        sym = self.bars.history_want()
        return (sym, {"frequency": 1}) if sym else None

    def history_done(self, symbol, data):
        self.done.append(symbol)
        self.bars.history_done(symbol, data)


def charts(hours=None):
    c = Clock(et(10, 0, day=23))
    w, store = FakeWatch(c), FakeStore()
    return Charts(w, store, clock=c, mono=c, hours=hours), w, c, store


def cell(symbol, tf="1m", key=None, studies_=None, cid="a"):
    return {"id": cid, "symbol": symbol, "tf": tf, "studies": studies_ or [], "key": key}


def quote(c, last=100.0, realtime=True):
    return {"realtime": realtime, "quote": {"bidPrice": last - 0.01, "askPrice": last + 0.01, "lastPrice": last, "totalVolume": 5000,
                                           "tradeTime": (c.t - 0.5) * 1000, "openPrice": 99.0, "highPrice": 101.0, "lowPrice": 98.0}}


def test_feed_leases_symbols_and_serves_candles_studies_and_levels():
    ch, w, c, store = charts()
    first = ch.feed({"win": "1", "focused": "NVDA", "cells": [cell("nvda"), cell(None, cid="b"), cell("/ES", cid="c")]})
    assert first["cells"]["a"] == {"symbol": "NVDA", "tf": "1m", "waiting": True, "invalid": False}
    assert first["cells"]["b"] == {"empty": True}
    assert first["cells"]["c"] == {"symbol": "/ES", "refused": "not a stock, ETF or index symbol"}      # said, not left loading
    assert ch.symbols() == ["NVDA"] and ch.kept() == ["NVDA"]
    w.bars.keep([], ch.kept())                                            # what the watch service does at each poll
    c.t += 30                                                             # 10:00:30: the quote's trade is in the 10:00 minute
    ch.on_quotes({"NVDA": quote(c)}, {"quotes": True})
    assert ch.history_want() == ("NVDA", {"frequency": 1})
    ch.history_done("NVDA", {"candles": [schwab(et(9, 58, day=23)), schwab(et(9, 59, day=23), c=10.4)]})
    assert w.done == ["NVDA"]
    ch.level("add", "NVDA", price=101.5)
    out = ch.feed({"win": "1", "focused": "NVDA", "cells": [cell("NVDA", studies_=[{"kind": "sma", "length": 2}])]})
    a = out["cells"]["a"]
    assert a["reset"] is True and [x["t"] for x in a["candles"]] == [et(9, 58, day=23), et(9, 59, day=23), et(10, 0, day=23)]
    assert a["candles"][-1]["approx"] is True and a["candles"][-1]["c"] == 100.0       # the forming minute, built from the quote
    assert a["seeded"] is True and a["source"] == "schwab" and a["quote"]["bid"] == 99.99 and a["quote"]["stale"] is False
    assert a["levels"][0]["price"] == 101.5 and out["levels_rev"] == 2 and "sma:2" in a["studies"]
    again = ch.feed({"win": "1", "cells": [cell("NVDA", key=a["key"], studies_=[{"kind": "sma", "length": 2}])]})
    assert again["cells"]["a"]["reset"] is False and len(again["cells"]["a"]["candles"]) == 1
    for bad in ({"win": "9", "cells": []}, {"win": "1", "cells": [cell("NVDA", tf="7m")]}, {"win": "1", "cells": [{"symbol": "NVDA"}]},
                {"win": "1", "cells": [cell("NVDA")] * 7}, {"win": "1", "cells": [cell("NVDA", studies_=[{"kind": "x"}])]}):
        with pytest.raises(ValueError):
            ch.feed(bad)


def test_a_delayed_quote_builds_nothing_and_an_unknown_symbol_is_said():
    ch, w, c, _ = charts()
    ch.feed({"win": "1", "cells": [cell("NVDA"), cell("ZZZZ", cid="b")]})
    w.bars.keep([], ch.kept())
    ch.on_quotes({"NVDA": quote(c, realtime=False), "errors": {"invalidSymbols": ["ZZZZ"]}}, {"quotes": True})
    out = ch.feed({"win": "1", "cells": [cell("NVDA"), cell("ZZZZ", cid="b")]})["cells"]
    assert out["a"]["candles"] == [] and out["a"]["quote"]["delayed"] is True and out["a"]["seeded"] is False
    assert out["b"]["invalid"] is True
    ch.history_want()
    ch.history_done("NVDA", {"candles": []})
    assert ch.feed({"win": "1", "cells": [cell("NVDA")]})["cells"]["a"]["error"] == "Schwab has no candles for this symbol"


def test_daily_cells_get_their_own_history_reads_in_turn():
    ch, w, c, _ = charts()
    ch.feed({"win": "1", "cells": [cell("NVDA", tf="D"), cell("AMD", cid="b")]})
    w.bars.keep([], ch.kept())
    first = ch.history_want()
    assert first[1] == {"frequency": 1}                                   # a minute read first
    ch.history_done(first[0], {"candles": [schwab(et(9, 59, day=23))]})
    sym, args = ch.history_want()
    assert sym == "NVDA" and args["frequencyType"] == "daily" and "endDate" in args
    ch.history_done("NVDA", {"candles": [schwab(et(1, 0, day=20))]})
    assert w.done == [first[0]]                                           # the daily answer never reached the minute store
    d = ch.feed({"win": "1", "cells": [cell("NVDA", tf="D")]})["cells"]["a"]
    assert len(d["candles"]) == 1 and d["seeded"] is True
    assert ch.feed({"win": "1", "cells": [cell("AMD")]})["cells"]["a"]["symbol"] == "AMD"
    assert ch.daily.snapshot("NVDA") is None                              # no D or W cell shows it any more


def test_a_first_read_is_waiting_only_while_a_chart_on_screen_has_no_candles():
    c = Clock(et(10, 0, day=23) + 5)
    b = BarStore(clock=c, mono=c)
    b.keep([], ["NVDA", "SPY"])
    assert b.first_read_waiting() is False                                # nobody is looking at them
    b.on_screen(["NVDA"], [])
    assert b.first_read_waiting() is True and b.history_want() == "NVDA"
    assert b.first_read_waiting() is False                                # asked, not answered yet: not asked twice
    b.history_done("NVDA", None)
    c.t += 31
    b.on_screen(["NVDA"], [])
    assert b.first_read_waiting() is True                                 # it failed: once more after the pause
    b.history_want()
    b.history_done("NVDA", {"candles": [schwab(et(9, 59, day=23))]})
    c.t += 120
    b.on_screen(["NVDA"], [])
    assert b.first_read_waiting() is False                                # a refresh is never a first read


def test_a_daily_chart_also_counts_as_waiting_for_its_first_read():
    ch, w, c, _ = charts()
    assert ch.daily.first_read_waiting() is False
    ch.feed({"win": "1", "cells": [cell("NVDA", tf="D")]})
    assert ch.daily.first_read_waiting() is True and ch.history_first() is True
    assert ch.daily.want() == "NVDA" and ch.daily.first_read_waiting() is False


def test_active_symbol_levels_and_layouts_are_saved():
    ch, _, _, store = charts()
    assert ch.set_active("nvda", "pad") == {"symbol": "NVDA", "seq": 1, "source": "pad"}
    assert ch.set_active("NVDA", "trade")["seq"] == 1                     # the same symbol again changes nothing
    assert ch.set_active("NVDA", "pad")["seq"] == 1
    assert ch.set_active("NVDA", "ticket") == {"symbol": "NVDA", "seq": 2, "source": "ticket"}   # but another window of the link counts
    ch.active = {"symbol": "NVDA", "seq": 1, "source": "pad"}
    for bad in (("/ES", "pad"), ("NVDA", "elsewhere"), (None, "pad")):
        with pytest.raises(ValueError):
            ch.set_active(*bad)
    a = ch.level("add", "NVDA", price=10)["levels"][0]
    assert ch.level("move", "NVDA", a["id"], 11)["levels"][0]["price"] == 11.0
    assert ch.level("delete", "NVDA", a["id"])["levels"] == []
    with pytest.raises(ValueError):
        ch.level("explode", "NVDA")
    assert ch.layout("2")["grid"] == 4
    saved = ch.save_layout("2", {"grid": 1, "cells": [{"symbol": "SPY", "tf": "D"}]})
    again = Charts(FakeWatch(Clock(0)), store)
    assert again.layout("2") == saved and again.levels == {}
    with pytest.raises(ValueError):
        ch.layout("nope")


def test_an_early_close_from_schwabs_hours_is_remembered():
    hours = {"today": {"date": "2026-11-27", "close": "2026-11-27T13:00:00-05:00"}}
    ch, _, _, store = charts(hours=lambda: hours)
    ch.note_hours()
    day = agg.et_minute(et(13, 0, day=27))[0]
    assert ch.closes == {day: 780} and ch.closes_rev == 1
    ch.note_hours()
    assert ch.closes_rev == 1
    assert Charts(FakeWatch(Clock(0)), store).closes == {day: 780}
    full, _, _, _ = charts(hours=lambda: {"today": {"close": "2026-11-23T16:00:00-05:00"}})
    full.note_hours()
    assert full.closes == {}
    for odd in (lambda: None, lambda: {"today": None}, lambda: {"today": {"close": "x"}}, lambda: 1 / 0):
        broken, _, _, _ = charts(hours=odd)
        try:
            broken.note_hours()
        except ZeroDivisionError:
            pass                                                          # the poller's observer catches what a hook raises
        assert broken.closes == {}


# ---- the candle store's schedule: held stocks before chart seeds ---------------------------------

def test_history_order_puts_held_stocks_before_chart_seeds():
    c = Clock(et(10, 0, day=23) + 5)
    b = BarStore(clock=c, mono=c)
    b.keep(["AMD"], ["NVDA", "TSLA", "SPY"])
    b.on_screen(["NVDA"], ["TSLA"])
    order = []
    for _ in range(4):
        s = b.history_want()
        order.append(s)
        b.history_done(s, {"candles": [schwab(et(9, 59, day=23))]})
    assert order[:2] == ["NVDA", "AMD"] and set(order[2:]) == {"TSLA", "SPY"} and order[2] == "TSLA"
    assert b.history_want() is None
    c.t += 301                                                            # everything is due again
    b.on_screen(["NVDA"], ["TSLA"])
    assert [b.history_want() for _ in range(4)] == ["NVDA", "AMD", "TSLA", "SPY"]


def test_old_candles_are_dropped_by_whole_days(monkeypatch):
    from companion.watch import bars as bars_mod
    monkeypatch.setattr(bars_mod, "KEEP_MINUTES", 4)
    c = Clock(et(12, 0, day=23))
    b = BarStore(clock=c, mono=c)
    b.keep(["AMD"])
    b.history_done("AMD", {"candles": [schwab(et(10, m, day=19)) for m in (0, 1, 2)] + [schwab(et(10, m, day=20)) for m in (0, 1, 2)]})
    assert [x["t"] for x in b.snapshot("AMD")["real"]] == [et(10, m, day=20) for m in (0, 1, 2)]


# ---- endpoints --------------------------------------------------------------------------------------

def app_with_charts(tmp_path, monkeypatch, windows=True):
    from companion.charts import routes
    from tests.test_watch import app_with_watch
    client, poller, app = app_with_watch(tmp_path, monkeypatch)
    poller.snapshot = lambda: {"positions": [{"symbol": "AMD", "asset_type": "EQUITY"}]}
    extra = []
    assert routes.register(app, poller, lambda r: _guard(r), extra, windows=windows) == ["charts"]
    return TestClient(app), poller, app, extra


def _guard(request):
    from fastapi import HTTPException
    if request.headers.get("x-companion") != "1":
        raise HTTPException(403, "missing header")


def test_endpoints(tmp_path, monkeypatch):
    client, poller, app, extra = app_with_charts(tmp_path, monkeypatch)
    h = {"x-companion": "1"}
    assert client.post("/api/charts/feed", json={"win": "1", "cells": []}).status_code == 403
    r = client.post("/api/charts/feed", json={"win": "1", "focused": "NVDA", "cells": [cell("NVDA")]}, headers=h).json()
    assert r["cells"]["a"]["waiting"] is True and r["demo"] is False and r["active"]["symbol"] is None
    assert extra[0]() == ["NVDA"] and poller.watch_history[0].__self__ is app.state.charts
    assert client.post("/api/charts/feed", json={"win": "nope", "cells": []}, headers=h).status_code == 400
    assert client.post("/api/charts/feed", content=b"[1]", headers={**h, "content-type": "application/json"}).status_code == 400
    assert client.post("/api/charts/active", json={"symbol": "tsla", "source": "ticket"}, headers=h).json()["symbol"] == "TSLA"
    assert client.post("/api/charts/active", json={"symbol": "/ES", "source": "ticket"}, headers=h).status_code == 400
    lv = client.post("/api/charts/levels", json={"op": "add", "symbol": "NVDA", "price": 12.5}, headers=h).json()
    assert lv["ok"] and lv["levels"][0]["price"] == 12.5
    assert client.post("/api/charts/levels", json={"op": "add", "symbol": "NVDA", "price": -1}, headers=h).status_code == 400
    assert client.get("/api/charts/layout?win=main").json()["grid"] == 1
    saved = client.post("/api/charts/layout", json={"win": "1", "layout": {"grid": 2, "cells": [{"symbol": "SPY"}]}}, headers=h).json()
    assert saved["grid"] == 2 and client.get("/api/charts/layout?win=1").json() == saved
    assert client.post("/api/charts/layout", json={"win": "1", "layout": {"grid": 5}}, headers=h).status_code == 400
    lib = client.get("/charts/lightweight-charts.js")
    assert lib.status_code == 200 and "Apache License 2.0" in lib.text[:300] and "v5." in lib.text[:300]
    page = client.get("/features/charts.js")
    assert page.status_code == 200 and page.text.startswith("window.EDGE_CHART_WINDOWS = true;") and app.state.chart_windows is True
    assert client.get("/charts/chartcell.js").status_code == 200


def test_charts_windows_are_off_unless_switched_on(tmp_path, monkeypatch):
    """Tabled 2026-11-23: without EDGE_CHART_WINDOWS=1 only the main page's chart is served."""
    monkeypatch.delenv("EDGE_CHART_WINDOWS", raising=False)
    client, poller, app, extra = app_with_charts(tmp_path, monkeypatch, windows=None)
    h = {"x-companion": "1"}
    assert app.state.chart_windows is False
    assert client.get("/features/charts.js").text.startswith("window.EDGE_CHART_WINDOWS = false;")
    ok = client.post("/api/charts/feed", json={"win": "main", "focused": "AMD", "cells": [cell("AMD")]}, headers=h)
    assert ok.status_code == 200 and ok.json()["cells"]["a"]["symbol"] == "AMD"
    assert client.get("/api/charts/layout?win=main").json()["grid"] == 1
    assert client.post("/api/charts/layout", json={"win": "main", "layout": {"grid": 1, "cells": [{"tf": "5m"}]}}, headers=h).status_code == 200
    assert client.post("/api/charts/levels", json={"op": "add", "symbol": "AMD", "price": 12.5}, headers=h).json()["ok"]
    for r in (client.post("/api/charts/feed", json={"win": "1", "cells": [cell("NVDA")]}, headers=h),
              client.get("/api/charts/layout?win=1"),
              client.post("/api/charts/layout", json={"win": "2", "layout": {"grid": 1, "cells": []}}, headers=h),
              client.post("/api/charts/active", json={"symbol": "NVDA", "source": "trade"}, headers=h)):
        assert r.status_code == 400 and "switched off" in r.json()["detail"]
    # The symbol link of the Chart window and the Pad works without the Charts windows (2026-11-26).
    assert client.get("/api/charts/active").json()["symbol"] is None
    said = client.post("/api/charts/active", json={"symbol": "nvda", "source": "chart"}, headers=h).json()
    assert said["symbol"] == "NVDA" and said["source"] == "chart"
    again = client.post("/api/charts/active", json={"symbol": "TSLA", "source": "pad"}, headers=h).json()
    assert again["symbol"] == "TSLA" and again["seq"] == said["seq"] + 1
    got = client.get("/api/charts/active").json()
    assert {k: got[k] for k in again} == again and got["stop"]["price"] is None
    # The link's stop price: a double-clicked price from a chart is a proposal; the Pad and the ticket say
    # what their own stop box holds. Never an order.
    s1 = client.post("/api/charts/stop", json={"symbol": "tsla", "price": 251.237, "source": "chart"}, headers=h).json()
    assert s1 == {"symbol": "TSLA", "price": 251.237, "seq": 1, "source": "chart"}
    assert client.post("/api/charts/stop", json={"symbol": "TSLA", "price": 251.237, "source": "chart"}, headers=h).json()["seq"] == 2
    s2 = client.post("/api/charts/stop", json={"symbol": "TSLA", "price": 251.24, "source": "pad"}, headers=h).json()
    assert s2 == {"symbol": "TSLA", "price": 251.24, "seq": 1, "source": "pad"}
    assert client.post("/api/charts/stop", json={"symbol": "TSLA", "price": 251.24, "source": "pad"}, headers=h).json()["seq"] == 1
    s3 = client.post("/api/charts/stop", json={"symbol": "TSLA", "price": 250.9, "source": "ticket"}, headers=h).json()
    read = client.get("/api/charts/active").json()
    assert read["stop"]["price"] == 251.237 and read["stop"]["source"] == "chart" and read["stop"]["age_s"] >= 0
    assert read["held"]["pad"]["price"] == 251.24 and read["held"]["ticket"]["price"] == 250.9 and s3["seq"] == 1
    assert read["held"]["pad"]["age_s"] >= 0 and read["age_s"] >= 0
    assert client.post("/api/charts/stop", json={"symbol": "TSLA", "price": None, "source": "pad"}, headers=h).json()["price"] is None
    assert client.get("/api/charts/active").json()["held"]["ticket"]["price"] == 250.9          # the ticket's stop is its own
    for bad in ({"symbol": "TSLA", "price": -1, "source": "pad"}, {"symbol": "TSLA", "price": "9", "source": "pad"},
                {"symbol": "TSLA", "price": True, "source": "pad"}, {"symbol": "/ES", "price": 5, "source": "pad"},
                {"symbol": "TSLA", "price": 5, "source": "trade"}):
        assert client.post("/api/charts/stop", json=bad, headers=h).status_code == 400
    # The same symbol said by the link's other window counts as said (the Pad and the Chart window follow each other).
    same = client.post("/api/charts/active", json={"symbol": "TSLA", "source": "chart"}, headers=h).json()
    assert same["seq"] == again["seq"] + 1 and same["source"] == "chart"
    assert client.post("/api/charts/active", json={"symbol": "/ES", "source": "chart"}, headers=h).status_code == 400
    assert client.post("/api/charts/active", json={"symbol": "AMD", "source": "chart"}).status_code in (400, 403)   # no header
    shown = client.post("/api/charts/feed", json={"win": "chart", "focused": "TSLA", "cells": [cell("TSLA")]}, headers=h)
    assert shown.status_code == 200 and shown.json()["cells"]["a"]["symbol"] == "TSLA"       # a symbol that is not held
    assert extra[0]() == ["TSLA", "AMD"]                                  # it joins the quote read while the window shows it
    client.post("/api/charts/feed", json={"win": "chart", "cells": []}, headers=h)
    assert extra[0]() == ["AMD"]                                          # no symbol beyond the main page's chart
    monkeypatch.setenv("EDGE_CHART_WINDOWS", "1")
    _, _, app2, _ = app_with_charts(tmp_path / "on", monkeypatch, windows=None)
    assert app2.state.chart_windows is True


def test_charts_need_the_watch_package():
    from companion.charts import routes
    app = FastAPI()
    assert routes.register(app, types.SimpleNamespace(store=None), lambda r: None, []) == []


# ---- the relay client: priority order, and a Scanner that takes fewer symbols -----------------------

def test_relay_keeps_the_callers_order_and_learns_a_smaller_scanner():
    from companion.watch import relay as relay_mod
    from companion.watch.relay import RelayClient
    c = Clock(1000)
    want = [f"S{chr(65 + i)}" for i in range(30)]                         # held first, then the charts, most wanted first
    posts = []

    def fetch(method, path, body=None):
        if method == "POST":
            posts.append(body["symbols"])
            taken, refused = body["symbols"][:10], {s: "at most 10 symbols" for s in body["symbols"][10:]}
            return {"available": True, "watching": {s: "pending" for s in taken}, "refused": refused}
        return {"available": True, "seq": 0, "epoch": 1, "now_ms": 0, "symbols": {}}

    r = RelayClient("http://127.0.0.1:7787", lambda: want, lambda *a: None, lambda s: None, fetch=fetch, mono=c)
    r.step()
    assert posts[0] == want[:relay_mod.MAX_SYMBOLS]                       # not sorted: the first ones matter most
    r.step()
    assert posts[1] == want[:10]                                          # it said 10: only the 10 most wanted are asked for
    want.insert(0, "NEW")                                                 # a newly held stock
    r.step()
    assert posts[2][0] == "NEW" and len(posts[2]) == 10 and want[10] not in posts[2]


# ---- found by the code audit (2026-11-23) -------------------------------------------------------------

def test_the_batched_quote_is_only_used_when_it_was_really_read_for_that_symbol(monkeypatch):
    from companion import app as appmod
    fake = types.SimpleNamespace(quotes={"NVDA": {"quote": {"lastPrice": 1.0}}, "AMD": {"quote": {}}}, quotes_read=None)
    monkeypatch.setattr(appmod, "poller", fake)
    assert appmod._batched_quote("NVDA") == (None, None)                  # nothing was ever read
    now = appmod.time.monotonic()
    fake.quotes_read = (now - 1.0, frozenset({"NVDA", "AMD"}))
    entry, age = appmod._batched_quote("NVDA")
    assert entry == {"quote": {"lastPrice": 1.0}} and 0.9 <= age <= 1.5
    assert appmod._batched_quote("AMD") == (None, None)                   # in the answer, but without a quote
    fake.quotes_read = (now - 1.0, frozenset({"AMD"}))
    assert appmod._batched_quote("NVDA") == (None, None)                  # an old answer: the last read did not ask for it
    fake.quotes_read = (now - appmod.BATCH_FRESH - 1, frozenset({"NVDA"}))
    assert appmod._batched_quote("NVDA") == (None, None)                  # the poller stopped reading: too old
    assert [bool(appmod.LOOKUP_RE.match(x)) for x in ("NVDA", "BRK.B", "$SPX", "/ES", "TSLA1", "A B", "TOOLONG")] == \
        [True, True, True, False, False, False, False]


def test_quote_read_is_stamped_and_drops_the_extras_after_a_failure():
    from companion import poller as poller_mod
    from tests.test_watch_bars import fake_poller
    p, _ = fake_poller()
    p.account = {"securitiesAccount": {"positions": [{"instrument": {"symbol": "AMD"}}]}}
    p.orders_today, p.orders_sweep, p.orders_followed, p.terminal = {}, {}, {}, set()
    p.quotes, p.quotes_read, p._no_extra_until, p.account_hash, p._chart_only = {}, None, 0.0, "h", set()
    p.fresh = {"quotes": {"ok_at": None, "error": None, "interval": 3}}
    p.store = types.SimpleNamespace(log_request=lambda *a: None, save_quotes=lambda q: saved.append(set(q)))
    p.extra_quotes = lambda: ["NVDA"]
    saved, asked = [], []
    ok = types.SimpleNamespace(status_code=200, content=b"x", headers={}, text="",
                               json=lambda: {"AMD": {"quote": {}}, "NVDA": {"quote": {}}, "errors": {"invalidSymbols": []}})
    bad = types.SimpleNamespace(status_code=400, content=b"x", headers={}, text="bad symbol", json=lambda: {})
    answers = [ok, bad, ok]
    p.client = types.SimpleNamespace(quotes=lambda syms: asked.append(list(syms)) or answers.pop(0))
    assert p._poll("quotes") is True
    assert asked[-1] == ["AMD", "NVDA"] and p.quotes_read[1] == frozenset({"AMD", "NVDA"}) and saved == [{"AMD"}]
    first = p.quotes_read
    assert p._poll("quotes") is False and p.quotes_read is first          # a failed read stamps nothing
    assert p._poll("quotes") is True and asked[-1] == ["AMD"]             # the next ones ask for the positions alone
    p._no_extra_until = 0.0
    assert p._quote_symbols() == ["AMD", "NVDA"]
    # With nothing to quote no request goes out, and nothing is stamped as read.
    p.account, p.extra_quotes = {"securitiesAccount": {"positions": []}}, None
    assert p._poll("quotes") is True and len(asked) == 3 and p.quotes_read[1] == frozenset({"AMD"})


def test_any_rate_limit_pauses_chart_reads_for_minutes():
    from companion import poller as poller_mod
    from tests.test_watch_bars import fake_poller
    p, calls = fake_poller()
    p._cooldown_until = poller_mod.time.monotonic() + 5                   # a 429 on a poll or an order
    p.watch_history = (lambda: ("AMD", {}), lambda s, d: None)
    p._history_step()
    assert calls == [] and p._next_history - poller_mod.time.monotonic() > poller_mod.HISTORY_LIMITED - 5


def test_an_afternoon_daily_read_never_becomes_the_days_final_candle():
    c = Clock(et(15, 40, day=23))
    d = daily_mod.DailyStore(clock=c, mono=c)
    d.keep(["NVDA"])
    d.done("NVDA", {"candles": [schwab(et(1, 0, day=20)), schwab(et(1, 0, day=23), c=102.0, h=103.0, v=30)]})
    c.t = et(15, 59, day=23)
    d.on_quote("NVDA", {"openPrice": 100.0, "highPrice": 104.0, "lowPrice": 99.0, "lastPrice": 103.9, "totalVolume": 60,
                        "tradeTime": (c.t - 1) * 1000})
    c.t = et(16, 6, day=23)
    t = d.snapshot("NVDA")["today"]
    assert (t["c"], t["v"], t.get("approx")) == (103.9, 60.0, True)       # the 15:40 read is older than the quote's candle
    d.done("NVDA", {"candles": [schwab(et(1, 0, day=20)), schwab(et(1, 0, day=23), c=104.0, h=104.5, v=61)]})
    t = d.snapshot("NVDA")["today"]
    assert t["c"] == 104.0 and "approx" not in t                          # read after the close: the day's candle


def test_this_weeks_candle_is_marked_as_forming_without_a_quote():
    days = [{"t": agg.day_time(date(2026, 11, d)), "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10.0,
             "_day": agg.day_time(date(2026, 11, d)) // 86400, "_seg": "regular"} for d in (19, 20, 23, 24)]
    w = sr.daily(sr.Series(), {"rev": 1, "days": days, "today": None}, "W", [], None, et(8, 0, day=25))
    assert [c.get("approx") for c in w["candles"]] == [None, True]        # Wednesday before the open: the week is not over
    old = sr.daily(sr.Series(), {"rev": 1, "days": days[:2], "today": None}, "W", [], None, et(8, 0, day=25))
    assert [c.get("approx") for c in old["candles"]] == [None]


def test_a_built_minute_schwab_does_not_have_leaves_the_forming_part():
    c = Clock(et(10, 1, day=23) + 10)
    b = BarStore(clock=c, mono=c)
    b.keep(["AMD"])
    b.on_trade("AMD", 10.0, 1000, et(10, 1, day=23) + 5)                  # this app saw a print at 10:01
    c.t = et(10, 5, day=23) + 30
    b.on_trade("AMD", 10.1, 1100, et(10, 5, day=23) + 5)                  # and the forming minute
    b.history_done("AMD", {"candles": [schwab(et(10, 0, day=23)), schwab(et(10, 2, day=23)), schwab(et(10, 4, day=23))]})
    snap_ = b.snapshot("AMD")
    assert [x["t"] for x in snap_["built"]] == [et(10, 5, day=23)]        # 10:01 no longer pins the chart's forming part
    assert b.judged("AMD", et(10, 1, day=23))["real"] is False            # the alerts still have it
    rev = snap_["rev"]
    b.history_done("AMD", {"candles": [schwab(et(10, 0, day=23)), schwab(et(10, 2, day=23)), schwab(et(10, 4, day=23))]})
    assert b.snapshot("AMD")["rev"] == rev                                # told once


def test_a_symbol_schwab_knows_again_is_not_kept_as_unknown():
    ch, w, c, _ = charts()
    ch.feed({"win": "1", "cells": [cell("ZZZZ")]})
    w.bars.keep([], ch.kept())
    ch.on_quotes({"errors": {"invalidSymbols": ["ZZZZ"]}}, {"quotes": True})
    assert ch.feed({"win": "1", "cells": [cell("ZZZZ")]})["cells"]["a"]["invalid"] is True
    ch.on_quotes({"ZZZZ": quote(c)}, {"quotes": True})
    assert ch.feed({"win": "1", "cells": [cell("ZZZZ")]})["cells"]["a"]["invalid"] is False


# ---- a stop or target dragged on a chart: the server's own look at the position ----------------------

def test_a_move_from_a_chart_is_refused_unless_the_position_still_matches():
    from companion.app import expect_mismatch
    pos = {"symbol": "NVDA", "side": "LONG", "opened": "2026-11-23T10:00:00-05:00", "qty": 100, "stop_price": 187.42,
           "trail": None, "targets_all": [{"price": 191.86, "qty": 100}]}
    stop = {"kind": "stop", "side": "LONG", "opened": pos["opened"], "qty": 100, "from": 187.42}
    target = {**stop, "kind": "target", "from": 191.86}
    assert expect_mismatch(pos, stop, "stop") is None and expect_mismatch(pos, target, "target") is None
    assert expect_mismatch({**pos, "qty": -100, "side": "SHORT"}, {**stop, "side": "SHORT"}, "stop") is None   # size is compared unsigned
    refused = [
        (None, stop, "stop"), (pos, None, "stop"), (pos, "unreadable", "stop"), (pos, {}, "stop"),
        (pos, {**stop, "kind": "close"}, "stop"),
        (pos, target, "stop"), (pos, stop, "target"),                     # a target request on the stop route, and the reverse
        (pos, {**stop, "opened": "2026-11-23T11:00:00-05:00"}, "stop"),   # the symbol was closed and opened again
        ({**pos, "opened": None}, {**stop, "opened": None}, "stop"),      # an unknown open time never matches
        (pos, {**stop, "side": "SHORT"}, "stop"), (pos, {**stop, "qty": 50}, "stop"), (pos, {**stop, "qty": "x"}, "stop"),
        (pos, {**stop, "qty": float("nan")}, "stop"), (pos, {**stop, "from": float("nan")}, "stop"),
        (pos, {**stop, "from": 187.0}, "stop"),                           # the stop was moved meanwhile
        ({**pos, "stop_price": None}, stop, "stop"),                      # the stop is gone
        ({**pos, "trail": {"order_id": 1}}, stop, "stop"), ({**pos, "trail": {"order_id": 1}}, target, "target"),
        ({**pos, "targets_all": []}, target, "target"),
        ({**pos, "targets_all": [{"price": 191.86}, {"price": 195.0}]}, target, "target"),      # two targets: not from a chart
        (pos, {**target, "from": 192.0}, "target"),
    ]
    for p_, e, kind in refused:
        why = expect_mismatch(p_, e, kind)
        assert why and why.startswith("Nothing sent"), (p_, e, kind, why)


def test_the_fresh_read_is_checked_against_what_the_chart_showed():
    from companion.trading import chart_expect_mismatch
    order = lambda **k: types.SimpleNamespace(order_type="STOP", stop=None, price=None, **k)
    s1, s2 = order(), order()
    s1.stop, s2.stop = 187.42, 187.90
    t1 = types.SimpleNamespace(order_type="LIMIT", stop=None, price=191.86)
    trailing = types.SimpleNamespace(order_type="TRAILING_STOP", stop=None, price=None)
    stop = {"kind": "stop", "side": "LONG", "qty": 100, "from": 187.42}
    target = {**stop, "kind": "target", "from": 191.86}
    assert chart_expect_mismatch(stop, "stop", "LONG", 100, [s1], []) is None
    assert chart_expect_mismatch(stop, "stop", "LONG", 100, [s1, s2], []) is None        # several stops: the one the dashboard shows
    assert chart_expect_mismatch({**stop, "side": "SHORT", "from": 187.90}, "stop", "SHORT", -100, [s1, s2], []) is None
    assert chart_expect_mismatch(target, "target", "LONG", 100, [s1], [t1]) is None
    refused = [
        (stop, "stop", "LONG", 100, [], []),                              # no stop any more: a chart never creates one
        (stop, "stop", "LONG", 100, [s2], []),                            # moved meanwhile (thinkorswim, a few seconds ago)
        (stop, "stop", "LONG", 100, [trailing], []),                      # a trailing stop set a moment ago
        (stop, "stop", "LONG", 100, [s1, trailing], []),
        (stop, "stop", "LONG", 50, [s1], []), (stop, "stop", "SHORT", -100, [s1], []),
        (stop, "target", "LONG", 100, [s1], [t1]), (None, "stop", "LONG", 100, [s1], []),
        ({**stop, "from": float("nan")}, "stop", "LONG", 100, [s1], []),
        (target, "target", "LONG", 100, [s1], []), (target, "target", "LONG", 100, [s1], [t1, t1]),
        (target, "target", "LONG", 100, [trailing], [t1]), ({**target, "from": 190.0}, "target", "LONG", 100, [s1], [t1]),
    ]
    for args in refused:
        why = chart_expect_mismatch(*args)
        assert why and why.startswith("Nothing sent"), (args, why)


def test_the_detached_chart_window_is_served_while_the_grid_windows_are_off(tmp_path, monkeypatch):
    monkeypatch.delenv("EDGE_CHART_WINDOWS", raising=False)
    client, poller, app, extra = app_with_charts(tmp_path, monkeypatch, windows=None)
    h = {"x-companion": "1"}
    assert client.get("/api/charts/layout?win=chart").json()["grid"] == 1
    ok = client.post("/api/charts/feed", json={"win": "chart", "focused": "AMD", "cells": [cell("AMD")]}, headers=h)
    assert ok.status_code == 200 and ok.json()["cells"]["a"]["symbol"] == "AMD"
    assert client.post("/api/charts/layout", json={"win": "chart", "layout": {"grid": 1, "cells": [{"tf": "5m"}]}}, headers=h).status_code == 200
    assert client.post("/api/charts/feed", json={"win": "1", "cells": []}, headers=h).status_code == 400
    assert layouts.starter("chart") == layouts.starter("main") and "chart" in layouts.WINDOWS


def test_a_symbol_typed_in_the_ticket_gets_its_candles_ahead(tmp_path, monkeypatch):
    from companion.charts import routes
    from tests.test_watch import app_with_watch
    client, poller, app = app_with_watch(tmp_path, monkeypatch)
    poller.snapshot = lambda: {"positions": []}
    assert routes.register(app, poller, _guard, [], windows=False, warm=lambda: ["AVGO"]) == ["charts"]
    watch = app.state.watch
    assert list(watch.chart_keep()) == ["AVGO"] and list(watch.chart_symbols()) == []     # candles, but no quotes and no relay
    watch.on_poll({"positions": []}, {}, {"account": True, "orders": True, "quotes": True, "regular": True})
    assert watch.bars.has("AVGO") and poller.watch_history[0]()[0] == "AVGO"             # its history is read before any position
