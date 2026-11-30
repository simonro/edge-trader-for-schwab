"""Watch candle alerts: volume surge and rejection, early and confirmed."""
from datetime import datetime

import pytest

from companion.watch import signals as sig
from companion.watch.engine import Pos, clean_settings
from companion.watch.signals import BarSignals, ET, is_regular, levels, rejection, split_sessions, surge

# Tuesday 2026-11-03, 10:30 New York time, a whole minute.
T0 = int(datetime(2026, 11, 3, 10, 30, tzinfo=ET).timestamp())
PREV = int(datetime(2026, 11, 2, 11, 0, tzinfo=ET).timestamp())
POS = Pos("AMD", "LONG", "AMD|LONG|t1", entry=100.0, rps=1.0, stop=99.0, target=102.0)
S = clean_settings({})


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def bar(t, o=100.0, h=100.1, l=99.9, c=100.0, v=1000.0):
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def session(n=25, v=1000.0, px=100.0):
    """n quiet regular minutes ending just before T0, and two of the day before."""
    return ([bar(PREV, h=103.0, l=97.0), bar(PREV + 60, h=102.5, l=97.5)]
            + [bar(T0 - 60 * (n - i), o=px, h=px + 0.1, l=px - 0.1, c=px, v=v) for i in range(n)])


def test_regular_session_and_sessions_split():
    assert is_regular(T0) and not is_regular(int(datetime(2026, 11, 3, 9, 29, tzinfo=ET).timestamp()))
    assert not is_regular(int(datetime(2026, 11, 3, 16, 0, tzinfo=ET).timestamp()))
    assert not is_regular(int(datetime(2026, 11, 7, 11, 0, tzinfo=ET).timestamp()))          # a Saturday
    pre = bar(int(datetime(2026, 11, 3, 8, 0, tzinfo=ET).timestamp()))
    today, prev = split_sessions(session(5) + [pre, bar(T0), bar(T0 + 60)], T0)
    assert len(today) == 5 and all(c["t"] < T0 for c in today) and [c["t"] for c in prev] == [PREV, PREV + 60]


def test_levels_in_order():
    today, prev = split_sessions(session(5), T0)
    got = levels(POS, today, prev)
    assert [n for n, _ in got] == ["target", "entry", "VWAP", "high of day", "low of day", "prior day high", "prior day low"]
    d = dict(got)
    assert d["VWAP"] == pytest.approx(100.0) and d["high of day"] == 100.1 and d["prior day high"] == 103.0
    assert [n for n, _ in levels(Pos("X", "LONG", "k", None, None, None, None), [], [])] == []
    doubt = [dict(today[0], volbad=True)] + today[1:]
    assert "VWAP" not in dict(levels(POS, doubt, prev))                    # a VWAP from untrusted volume is no level


def test_surge_needs_a_baseline_a_multiple_and_a_floor():
    today, _ = split_sessions(session(25), T0)
    assert surge(bar(T0, v=3000), today, 3.0, 0) == (3.0, 20)
    gappy = [dict(c, volbad=True) if i % 2 else c for i, c in enumerate(today)]
    assert surge(bar(T0, v=3000), gappy, 3.0, 0) == (3.0, 10)               # untrusted volumes are no baseline
    assert surge(bar(T0, v=3000), [dict(c, volbad=True) for c in today], 3.0, 0) is None
    assert surge(bar(T0, v=2999), today, 3.0, 0) is None
    assert surge(bar(T0, v=3000), today, 3.0, 5000) is None                 # under the share floor
    assert surge(bar(T0, v=3000), today[:9], 3.0, 0) is None                # too early in the session
    assert surge(bar(T0, v=3000), [bar(1, v=0)] * 20, 3.0, 0) is None       # no volume to compare with


def test_rejection_shapes():
    lv = [("VWAP", 100.5)]
    assert rejection(bar(T0, o=100.2, h=100.7, l=100.1, c=100.2), lv, 50) == ("VWAP", 100.5, "below")
    assert rejection(bar(T0, o=100.8, h=100.9, l=100.3, c=100.8), lv, 50) == ("VWAP", 100.5, "above")
    assert rejection(bar(T0, o=100.2, h=100.7, l=100.1, c=100.6), lv, 50) is None      # closed through it
    assert rejection(bar(T0, o=100.2, h=100.45, l=100.1, c=100.2), lv, 50) is None     # never reached it
    assert rejection(bar(T0, o=100.2, h=100.55, l=99.5, c=100.3), lv, 50) is None      # the wick is small
    assert rejection(bar(T0, o=100.49, h=100.51, l=100.49, c=100.49), lv, 50) is None  # a candle with no range
    both = [("target", 100.6), ("VWAP", 100.5)]
    assert rejection(bar(T0, o=100.2, h=100.7, l=100.1, c=100.2), both, 50)[0] == "target"


def judge(s, c, b, real=True, ticks=False, candles=None, settings=S, pos=POS):
    return s.judge(pos, b, real, ticks, candles if candles is not None else session(), settings)


def test_a_surge_fires_once_from_schwabs_candle():
    c = Clock(T0 + 65)
    s = BarSignals(clock=c)
    alerts, notes = judge(s, c, bar(T0, o=100.0, c=100.4, h=100.5, v=8000))
    (a,) = alerts
    assert notes == [] and a["rule"] == "volume_surge" and a["early"] is False and a["source"] == "schwab candle"
    assert a["text"] == "AMD volume surge: 8,000 shares in the 10:30 minute, 8.0x the median of the 20 minutes before (up candle, close 100.40)"
    assert judge(s, c, bar(T0, v=8000)) == ([], [])                       # the same candle again
    for word in ("$", "account", "P&L"):
        assert word not in a["text"]


def test_an_early_alert_is_confirmed_or_not_by_schwabs_candle():
    c = Clock(T0 + 63)
    s = BarSignals(clock=c)
    (a,), _ = judge(s, c, bar(T0, v=8000), real=False)
    assert a["early"] is True and a["text"].endswith("[early, Schwab's candle not in yet]") and a["source"] == "schwab"
    assert s.waiting(POS.key) == [T0]
    assert judge(s, c, bar(T0, v=9000), real=False) == ([], [])           # still built: nothing new
    c.t += 60
    alerts, notes = judge(s, c, bar(T0, v=7800), real=True)
    assert alerts == [] and notes == [{"alert": a, "result": "confirmed"}] and s.waiting(POS.key) == []
    # another minute: early, then Schwab's candle says no
    c.t = T0 + 600 + 63
    (b,), _ = judge(s, c, bar(T0 + 600, v=8000), real=False, candles=session() + [bar(T0 + 60 * i) for i in range(1, 10)])
    c.t += 30
    alerts, notes = judge(s, c, bar(T0 + 600, v=1500), real=True, candles=session() + [bar(T0 + 60 * i) for i in range(1, 10)])
    assert alerts == [] and notes == [{"alert": b, "result": "not confirmed"}]


def test_a_rejection_is_early_only_from_ticks():
    c = Clock(T0 + 63)
    rej = bar(T0, o=101.8, h=102.2, l=101.7, c=101.8)                     # through the 102 target and back
    s = BarSignals(clock=c)
    assert judge(s, c, rej, real=False, ticks=False) == ([], [])          # 3 s quotes: wait for Schwab's candle
    c.t += 20
    (a,), _ = judge(s, c, rej, real=True)
    assert a["rule"] == "rejection" and a["name"] == "target" and a["early"] is False
    assert a["text"] == "AMD rejected at target 102.00: high 102.20, closed 101.80 (10:30 candle)"
    s2 = BarSignals(clock=Clock(T0 + 63))
    (b,), _ = judge(s2, None, rej, real=False, ticks=True)
    assert b["early"] is True and b["source"] == "scanner"
    held = bar(T0, o=100.2, h=100.3, l=99.8, c=100.2)                     # dipped under the 100 entry and came back
    (h,), _ = judge(BarSignals(clock=Clock(T0 + 63)), None, held)
    assert h["text"] == "AMD held entry 100.00: low 99.80, closed 100.20 (10:30 candle)"


def test_an_early_rejection_at_another_level_is_not_confirmed():
    c = Clock(T0 + 63)
    s = BarSignals(clock=c)
    (a,), _ = judge(s, c, bar(T0, o=101.8, h=102.2, l=101.7, c=101.8), real=False, ticks=True)
    c.t += 30
    alerts, notes = judge(s, c, bar(T0, o=101.8, h=101.95, l=101.7, c=101.8), real=True)    # Schwab: never reached 102
    assert alerts == [] and notes == [{"alert": a, "result": "not confirmed"}]


def test_confirmation_checks_the_same_claim_not_just_the_level_name():
    c = Clock(T0 + 63)
    s = BarSignals(clock=c)
    (a,), _ = judge(s, c, bar(T0, o=101.8, h=102.2, l=101.7, c=101.8), real=False, ticks=True)    # rejected BELOW 102
    c.t += 30
    opposite = bar(T0, o=102.3, h=102.4, l=101.9, c=102.3)                 # Schwab: it HELD above 102
    alerts, notes = judge(s, c, opposite, real=True)
    assert notes == [{"alert": a, "result": "not confirmed"}]
    # a moved target does not change what the early alert claimed
    c2 = Clock(T0 + 63)
    s2 = BarSignals(clock=c2)
    (b,), _ = judge(s2, c2, bar(T0, o=101.8, h=102.2, l=101.7, c=101.8), real=False, ticks=True)
    moved = Pos("AMD", "LONG", POS.key, entry=100.0, rps=1.0, stop=99.0, target=105.0)
    c2.t += 30
    _, notes = judge(s2, c2, bar(T0, o=101.8, h=102.2, l=101.7, c=101.8), real=True, pos=moved)
    assert notes == [{"alert": b, "result": "confirmed"}]


def test_an_early_surge_needs_volume_that_can_be_trusted():
    c = Clock(T0 + 63)
    assert s_judge(c, vol_ok=False) == ([], [])
    assert len(s_judge(c, vol_ok=True)[0]) == 1


def s_judge(c, vol_ok):
    return BarSignals(clock=c).judge(POS, bar(T0, v=8000), False, False, session(), S, vol_ok)


def test_waiting_alerts_are_settled_even_when_the_position_is_gone():
    c = Clock(T0 + 63)
    s = BarSignals(clock=c)
    (a,), _ = judge(s, c, bar(T0, v=8000), real=False)
    assert s.reconcile(lambda sym, t: None, lambda sym: session()) == []           # nothing yet
    c.t += 60
    real = bar(T0, v=8200)
    assert s.reconcile(lambda sym, t: real if (sym, t) == ("AMD", T0) else None, lambda sym: session()) == [
        {"alert": a, "result": "confirmed"}]
    assert s.reconcile(lambda sym, t: real, lambda sym: session()) == []           # once
    s2 = BarSignals(clock=c)
    c.t = T0 + 63
    (b,), _ = judge(s2, c, bar(T0, v=8000), real=False)
    c.t += sig.CONFIRM_UNTIL + 60
    assert s2.reconcile(lambda sym, t: None, lambda sym: []) == [{"alert": b, "result": "not checked"}]
    assert s2.waiting(POS.key) == []


def test_a_restart_keeps_the_rejection_cooldown():
    c = Clock(T0 + 65)
    s = BarSignals({f"{POS.key}|rejection": T0 + 30}, clock=c)
    assert judge(s, c, bar(T0, o=101.8, h=102.2, l=101.7, c=101.8)) == ([], [])


def test_old_candles_outside_hours_cooldown_and_switches():
    c = Clock(T0 + 60 + sig.JUDGE_UNTIL + 1)
    s = BarSignals(clock=c)
    assert judge(s, c, bar(T0, v=8000)) == ([], [])                       # too old: history, not news
    c.t = T0 + 61
    assert judge(BarSignals(clock=c), c, bar(T0, v=8000), real=False) == ([], [])          # 1 s after the minute: too soon
    pre = int(datetime(2026, 11, 3, 9, 0, tzinfo=ET).timestamp())
    assert judge(BarSignals(clock=Clock(pre + 65)), None, bar(pre, v=8000)) == ([], [])    # premarket
    off = clean_settings({"rules": {"volume_surge": False, "rejection": False}})
    assert judge(BarSignals(clock=Clock(T0 + 65)), None, bar(T0, v=8000), settings=off) == ([], [])
    c = Clock(T0 + 65)
    s = BarSignals(clock=c)
    more = session() + [bar(T0, v=8000)]
    assert len(judge(s, c, bar(T0, v=8000))[0]) == 1
    c.t = T0 + 125
    assert judge(s, c, bar(T0 + 60, v=9000), candles=more) == ([], [])    # inside the 5 minute cooldown
    c.t = T0 + 65 + sig.COOLDOWN + 60
    t2 = int((c.t - 65) // 60) * 60
    quiet = session() + [bar(T0 + 60 * i) for i in range(0, 8)]
    assert len(judge(s, c, bar(t2, v=9000), candles=quiet)[0]) == 1
    restart = BarSignals({f"{POS.key}|volume_surge": T0 + 60}, clock=Clock(T0 + 65))
    assert judge(restart, None, bar(T0, v=8000)) == ([], [])              # fired just before a restart


def test_settings_for_the_candle_rules():
    assert (S["surge_x"], S["surge_min"], S["wick_pct"]) == (3.0, 5000, 50)
    assert S["rules"]["volume_surge"] is True and S["rules"]["rejection"] is True
    assert clean_settings({"surge_x": 5, "surge_min": 0, "wick_pct": 60})["surge_x"] == 5.0
    for bad in ({"surge_x": 1}, {"surge_min": -1}, {"wick_pct": 10}, {"wick_pct": "50"}):
        with pytest.raises(ValueError):
            clean_settings(bad)


# ---- through the service ----------------------------------------------------------------------

def test_service_judges_the_finished_minute_and_notes_the_confirmation(tmp_path):
    from tests.test_watch import FRESH, STATE, quotes, service
    w, c, sent, store = service(tmp_path, telegram=True, surge_min=0)
    c.t = float(T0 - 30)
    w.on_poll(STATE, quotes(c, 100.0), FRESH)                             # the position is known, bars exist
    w.bars.history_done("AMD", {"candles": [{"datetime": x["t"] * 1000, "open": x["o"], "high": x["h"], "low": x["l"],
                                             "close": x["c"], "volume": x["v"]} for x in session()]})
    _polls(w, c, STATE, FRESH, quotes)                                    # 8,000 shares inside the 10:30 minute
    assert w.view()["alerts"] == []
    c.t = float(T0 + 63)
    w.on_poll(STATE, quotes(c, 100.3, trade_ago=20), FRESH)               # the minute is over
    (a,) = w.view()["alerts"]
    assert a["rule"] == "volume_surge" and a["early"] is True and a["note"] is None and a["delivery"] == "waiting"
    assert store.watch_alerts_recent(5, 0)[0]["rule"] == "volume_surge"
    text, done = w.tg._q.get_nowait()
    w.tg._deliver(text, done)                                             # Telegram took the alert itself
    w.history_done("AMD", {"candles": [{"datetime": T0 * 1000, "open": 100.0, "high": 100.3, "low": 100.0,
                                        "close": 100.3, "volume": 1200}]})
    assert w.view()["alerts"][0]["note"] == "NOT confirmed by Schwab's candle"
    texts = []
    while not w.tg._q.empty():
        texts.append(w.tg._q.get_nowait()[0])
    assert texts[-1] == "AMD: the early volume surge alert of 10:30 was NOT confirmed by Schwab's candle."


def _seed(w):
    w.bars.history_done("AMD", {"candles": [{"datetime": x["t"] * 1000, "open": x["o"], "high": x["h"], "low": x["l"],
                                             "close": x["c"], "volume": x["v"]} for x in session()]})


def _polls(w, c, STATE, FRESH, quotes):
    """The quote read every 3 s from 10:29:30 to 10:30:57: 8,000 shares trade inside the 10:30 minute."""
    for at in range(-27, 58, 3):
        c.t = float(T0 + at)
        q = quotes(c, 100.0 if at < 40 else 100.3)
        q["AMD"]["quote"]["totalVolume"] = 9000 if at < 0 else 100_000 if at < 5 else 100_000 + min(8000, (at - 2) * 250)
        w.on_poll(STATE, q, FRESH)


def _early_surge(tmp_path, **settings):
    """A service with one early volume surge alert on AMD's 10:30 candle."""
    from tests.test_watch import FRESH, STATE, quotes, service
    w, c, sent, store = service(tmp_path, surge_min=0, **settings)
    c.t = float(T0 - 30)
    w.on_poll(STATE, quotes(c, 100.0), FRESH)
    _seed(w)
    _polls(w, c, STATE, FRESH, quotes)
    c.t = float(T0 + 63)
    w.on_poll(STATE, quotes(c, 100.3, trade_ago=20), FRESH)
    assert len(w.view()["alerts"]) == 1
    return w, c, STATE, FRESH, quotes


def test_no_telegram_correction_for_an_alert_telegram_never_got(tmp_path):
    w, c, *_ = _early_surge(tmp_path)                                      # Telegram off when it fired
    w.save_settings({**w.settings(), "telegram": True})
    w.history_done("AMD", {"candles": [{"datetime": T0 * 1000, "open": 100.0, "high": 100.3, "low": 100.0,
                                        "close": 100.3, "volume": 1200}]})
    assert w.view()["alerts"][0]["note"] == "NOT confirmed by Schwab's candle" and w.tg._q.empty()


def test_an_early_alert_is_settled_during_a_stale_data_pause(tmp_path):
    w, c, STATE, FRESH, quotes = _early_surge(tmp_path)
    c.t += sig.CONFIRM_UNTIL + 60
    w.on_poll(STATE, quotes(c, 100.3), {**FRESH, "account": False})        # stale: no new alerts, but this is settled
    assert w.view()["alerts"][0]["note"] == "Schwab's candle never arrived: not checked"


def test_a_gap_in_the_volume_readings_gives_no_early_surge(tmp_path):
    from tests.test_watch import FRESH, STATE, quotes, service
    w, c, _, _ = service(tmp_path, surge_min=0)
    c.t = float(T0 - 30)
    w.on_poll(STATE, quotes(c, 100.0), FRESH)
    _seed(w)
    c.t = float(T0 + 40)                                                  # nothing read for 70 s, then 99,000 more shares
    q = quotes(c, 100.3)
    q["AMD"]["quote"]["totalVolume"] = 108_000
    w.on_poll(STATE, q, FRESH)
    c.t = float(T0 + 63)
    w.on_poll(STATE, quotes(c, 100.3, trade_ago=20), FRESH)
    assert w.view()["alerts"] == []


def test_an_early_alert_is_settled_after_the_position_closed(tmp_path):
    w, c, STATE, FRESH, quotes = _early_surge(tmp_path)
    c.t += 10
    w.on_poll({"positions": []}, {}, FRESH)                                # closed: its candles are dropped
    assert w.view()["alerts"][0]["note"] is None
    c.t += sig.CONFIRM_UNTIL + 60
    w.on_poll({"positions": []}, {}, FRESH)
    assert w.view()["alerts"][0]["note"] == "Schwab's candle never arrived: not checked"


def test_candles_from_before_the_position_never_alert(tmp_path):
    from tests.test_watch import FRESH, STATE, quotes, service
    w, c, _, _ = service(tmp_path, surge_min=0)
    c.t = float(T0 + 63)                                                   # first sight of the position: after 10:30 ended
    w.on_poll(STATE, quotes(c, 100.0), FRESH)
    _seed(w)
    w.history_done("AMD", {"candles": [{"datetime": T0 * 1000, "open": 100.0, "high": 100.3, "low": 100.0,
                                        "close": 100.3, "volume": 9000}]})
    assert w.view()["alerts"] == []


def test_service_does_not_judge_candles_while_paused_or_muted(tmp_path):
    from tests.test_watch import FRESH, STATE, quotes, service
    for how in ("paused", "muted", "closed"):
        w, c, _, _ = service(tmp_path / how, surge_min=0)
        c.t = float(T0 - 30)
        w.on_poll(STATE, quotes(c, 100.0), FRESH)
        w.bars.history_done("AMD", {"candles": [{"datetime": x["t"] * 1000, "open": x["o"], "high": x["h"], "low": x["l"],
                                                 "close": x["c"], "volume": x["v"]} for x in session()]})
        if how == "muted":
            w.mute("AMD|LONG|t1", True)
        c.t = float(T0 + 63)
        flags = {**FRESH, "orders": False} if how == "paused" else {**FRESH, "regular": False} if how == "closed" else FRESH
        w.on_poll(STATE, quotes(c, 100.0), flags)
        w.history_done("AMD", {"candles": [{"datetime": T0 * 1000, "open": 100.0, "high": 100.3, "low": 100.0,
                                            "close": 100.3, "volume": 9000}]})
        assert w.view()["alerts"] == [], how
