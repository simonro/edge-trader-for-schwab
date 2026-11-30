"""Base candles (1 minute) into the candles of a longer timeframe. Pure: lists in, lists out.

A candle never crosses a session boundary in New York time: 04:00 (premarket opens), 09:30 (the
regular session opens), 16:00 (it closes) and 20:00 (after hours end). So a 1-hour candle of the
regular session runs 09:30 to 10:30, and the last one of the day is the half hour 15:30 to 16:00.
A day that closed early (13:00 after Thanksgiving) is told by the caller (closes: day -> the minute
of the day the regular session ended); a day nobody told about is taken as a full day.
Every candle carries what the studies need (the sums for VWAP, its New York day, its session), in
fields that start with "_" and never leave the server.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MINUTE = 60
PRE, REGULAR, POST, NIGHT = "pre", "regular", "post", "night"
OPEN, CLOSE = 570, 960                # 09:30 and 16:00 as minutes of the New York day

# Timeframes the Charts window offers. Intraday ones are made from base candles; "D" and "W" come
# from Schwab's daily candles (daily.py).
INTRADAY = {"1m": 1, "2m": 2, "3m": 3, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "1h": 60}
DAILY = ("D", "W")
TIMEFRAMES = (*INTRADAY, *DAILY)


@lru_cache(maxsize=16384)
def _offset(hour: int) -> int:
    """New York's offset from UTC, in seconds, for the UTC hour that starts at hour * 3600."""
    return int(datetime.fromtimestamp(hour * 3600, ET).utcoffset().total_seconds())


def et_minute(t: int | float) -> tuple[int, int]:
    """(New York day as days since 1970, minute of that day) for an epoch time."""
    local = int(t) + _offset(int(t) // 3600)
    return local // 86400, (local % 86400) // 60


def session(minute_of_day: int, close: int = CLOSE) -> tuple[int, str]:
    """(start minute, name) of the session a New York minute of the day belongs to. close: the minute
    the regular session ended that day."""
    m = minute_of_day
    if m < 240:
        return 0, NIGHT
    if m < OPEN:
        return 240, PRE
    if m < close:
        return OPEN, REGULAR
    if m < 1200:
        return close, POST
    return 1200, NIGHT


def bucket(t: int, minutes: int, closes: dict | None = None) -> int:
    """Start (epoch seconds) of the candle of `minutes` length that holds base minute t."""
    if minutes <= 1:
        return int(t) // MINUTE * MINUTE
    day, m = et_minute(t)
    start, _ = session(m, closes.get(day, CLOSE) if closes else CLOSE)
    into = (m - start) % minutes
    return (int(t) // MINUTE - into) * MINUTE


def aggregate(base: list[dict], minutes: int, closes: dict | None = None) -> list[dict]:
    """base: candles of one minute each, oldest first ({"t","o","h","l","c","v"}, "approx" when built
    here). Returns the candles of `minutes` length, oldest first. A candle is approx when any minute
    in it is. closes: {New York day: minute the regular session ended} for days that closed early."""
    out: list[dict] = []
    cur = None
    for c in base:
        day, m = et_minute(c["t"])
        start, seg = session(m, closes.get(day, CLOSE) if closes else CLOSE)
        t = c["t"] - ((m - start) % minutes) * MINUTE if minutes > 1 else c["t"]
        tp = (c["h"] + c["l"] + c["c"]) / 3.0
        v = c["v"]
        if cur is not None and cur["t"] == t:
            if c["h"] > cur["h"]:
                cur["h"] = c["h"]
            if c["l"] < cur["l"]:
                cur["l"] = c["l"]
            cur["c"] = c["c"]
            cur["v"] += v
            cur["_pv"] += tp * v
            cur["_pv2"] += tp * tp * v
            if c.get("approx"):
                cur["approx"] = True
            continue
        cur = {"t": t, "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": v,
               "_pv": tp * v, "_pv2": tp * tp * v, "_day": day, "_seg": seg}
        if c.get("approx"):
            cur["approx"] = True
        if seg != REGULAR:
            cur["x"] = 1                      # outside the regular session: the page shades it
        out.append(cur)
    return out


def public(bar: dict) -> dict:
    """The candle as the page gets it: without the private study fields."""
    return {k: v for k, v in bar.items() if not k.startswith("_")}


# ---- daily and weekly ---------------------------------------------------------------------------

def day_time(d: date) -> int:
    """A daily candle's time for the page: midnight UTC of its date (the chart shows the date)."""
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def weekly(days: list[dict]) -> list[dict]:
    """Daily candles ({"t" = day_time, ...}) into weeks that start on Monday."""
    out: list[dict] = []
    cur, cur_week = None, None
    for c in days:
        d = datetime.fromtimestamp(c["t"], timezone.utc).date()
        week = d.toordinal() - d.weekday()
        if cur is not None and week == cur_week:
            cur["h"], cur["l"] = max(cur["h"], c["h"]), min(cur["l"], c["l"])
            cur["c"] = c["c"]
            cur["v"] += c["v"]
            if c.get("approx"):
                cur["approx"] = True
            continue
        cur_week = week
        cur = {"t": day_time(date.fromordinal(week)), "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": c["v"],
               "_day": week, "_seg": REGULAR}
        if c.get("approx"):
            cur["approx"] = True
        out.append(cur)
    return out
