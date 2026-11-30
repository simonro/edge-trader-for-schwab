"""One chart's candles and study lines, kept between two requests of the page. Pure.

A chart has a settled part (candles that only change when Schwab's history changes) and a forming
part (the candles that hold minutes built here, redone at every request). The settled part and the
study state at its end are calculated once per `key`; the page is sent the whole chart when the key
changed, and only the forming part otherwise.
"""
from __future__ import annotations

from bisect import bisect_left

from . import studies as st
from .agg import INTRADAY, aggregate, bucket, et_minute, public, weekly

MAX_BARS = 3000             # candles sent to the page per chart (studies are calculated over everything kept)


class Series:
    def __init__(self):
        self.key = None
        self.bars: list[dict] = []           # settled candles, with the private study fields
        self.pub: list[dict] = []            # the same, as the page gets them
        self.studies: dict[str, tuple] = {}  # spec key -> (study at the end of the settled part, its values)
        self.atr = None
        self.day_vol: dict = {}

    def settle(self, key, bars: list[dict], base: list[dict] | None = None) -> None:
        self.key, self.bars = key, bars
        self.pub = [public(b) for b in bars]
        self.studies = {}
        self.atr = st.Atr(14)
        for b in bars:
            self.atr.add(b)
        self.day_vol = st.day_volumes(base) if base is not None else {}

    def study(self, spec: dict) -> tuple:
        k = st.spec_key(spec)
        got = self.studies.get(k)
        if got is None:
            s = st.make(spec)
            got = self.studies[k] = (s, [s.add(b) for b in self.bars])
        return got

    def answer(self, tail: list[dict], specs: list[dict], client_key, now: float, base_tail: list[dict] | None = None) -> dict:
        """What the page gets. tail: the forming candles (may be empty). client_key: the key the page
        says it has; when it is this chart's key only the forming part is sent."""
        key = self._key_text()
        reset = client_key != key
        n_tail = len(tail)
        keep = max(0, MAX_BARS - n_tail)
        cut = max(0, len(self.pub) - keep) if reset else len(self.pub)
        candles = self.pub[cut:] + [public(b) for b in tail]
        out_studies = {}
        for spec in specs:
            study, values = self.study(spec)
            live = st.clone(study) if tail else study
            tail_values = [live.add(b) for b in tail]
            rows = [[b["t"], *v] for b, v in zip(self.bars[cut:], values[cut:])] + [[b["t"], *v] for b, v in zip(tail, tail_values)]
            out_studies[st.spec_key(spec)] = {"lines": study.lines, "points": rows}
        atr = st.clone(self.atr) if self.atr is not None else st.Atr(14)
        last_atr = None
        for b in tail:
            last_atr = atr.add(b)[0]
        if not tail and self.bars:
            last_atr = atr.value
        labels = {"atr": last_atr}
        if base_tail is not None:
            labels["rvol"] = self._rvol(base_tail, now)
        return {"key": key, "reset": reset, "from": tail[0]["t"] if tail else None, "candles": candles,
                "studies": out_studies, "labels": labels, "total": len(self.pub) + n_tail}

    def _key_text(self) -> str:
        return ":".join("" if x is None else str(x) for x in self.key) if isinstance(self.key, tuple) else str(self.key)

    def _rvol(self, base_tail: list[dict], now: float):
        today, _ = et_minute(now)
        rows = self.day_vol.get(today)
        vol = (rows[-1][1] if rows else 0.0) + sum(c["v"] for c in base_tail if et_minute(c["t"])[0] == today)
        got = st.rvol(self.day_vol, today, vol, now)
        return None if got is None else {"x": round(got[0], 2), "days": got[1]}


def intraday(series: Series, snap: dict, tf: str, specs: list[dict], client_key, now: float,
             closes: dict | None = None, closes_rev: int = 0) -> dict:
    """snap: BarStore.snapshot() of the symbol ("rev", "real" = Schwab's base candles oldest first,
    "built" = base candles built here that Schwab has not confirmed, oldest first). closes: days that
    closed early (agg.aggregate); closes_rev changes whenever that table does."""
    minutes = INTRADAY[tf]
    real, built = snap["real"], snap["built"]
    t0 = bucket(built[0]["t"], minutes, closes) if built else None
    key = (snap["rev"], t0, tf, closes_rev)
    at = len(real) if t0 is None else bisect_left(real, t0, key=lambda c: c["t"])
    if series.key != key:
        series.settle(key, aggregate(real[:at], minutes, closes), real[:at])
    base_tail = sorted([*real[at:], *built], key=lambda c: c["t"]) if built else []
    return series.answer(aggregate(base_tail, minutes, closes), specs, client_key, now, base_tail)


def _monday(day: int) -> int:
    """The Monday of a day's week, both as days since 1970 (day 0 was a Thursday)."""
    return day - ((day + 3) % 7)


def daily(series: Series, snap: dict, tf: str, specs: list[dict], client_key, now: float) -> dict:
    """snap: DailyStore.snapshot() ("rev", "days" = finished daily candles, "today" = today's candle
    so far or None)."""
    days, today = snap["days"], snap["today"]
    if tf == "W":
        # The week that holds today is the forming part: its earlier days are settled, but its candle is not.
        last = days[-1]["_day"] if days else None
        ref = today["_day"] if today else last
        week = None if ref is None else _monday(ref)
        split = len(days) if week is None else bisect_left(days, week, key=lambda c: c["_day"])
        key = (snap["rev"], split, tf)
        if series.key != key:
            series.settle(key, weekly(days[:split]))
        tail = weekly([*days[split:], *([today] if today else [])])
        if tail and week == _monday(et_minute(now)[0]) and not tail[-1].get("approx"):
            tail[-1] = {**tail[-1], "approx": True}                   # this week is not over: its candle is forming
    else:
        key = (snap["rev"], len(days), tf)
        if series.key != key:
            series.settle(key, days)
        tail = [today] if today else []
    return series.answer(tail, specs, client_key, now)
