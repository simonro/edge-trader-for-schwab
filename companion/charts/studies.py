"""Study math. Pure: candles in (as agg.aggregate makes them), numbers out.

Every study is a small object that takes one candle at a time (add) and can be copied, so the
finished part of a chart is calculated once and only the forming candles are redone each second.
A study answers a list of values, one per line it draws; None means "no value for this candle".
"""
from __future__ import annotations

import copy
import math
from collections import deque

from .agg import MINUTE, REGULAR, et_minute

MAX_LEN = 500
MAX_STUDIES = 8
COLORS = ("#d6a52b", "#4c8dff", "#c678dd", "#56b6c2", "#e06c75", "#98c379", "#e5c07b", "#abb2bf")
BAND_CHOICES = (1.0, 2.0, 3.0)


class Vwap:
    """Volume weighted average price of the day, from 09:30 New York time (anchor "rth") or from the
    first premarket candle (anchor "day", as thinkorswim draws it with extended hours on). Bands:
    that many volume weighted standard deviations above and below."""

    def __init__(self, anchor: str = "rth", bands: tuple[float, ...] = ()):
        self.anchor, self.bands = anchor, tuple(bands)
        self.lines = ["vwap"] + [f"{'up' if s > 0 else 'dn'}{abs(b):g}" for b in self.bands for s in (1, -1)]
        self._day, self._pv, self._pv2, self._v = None, 0.0, 0.0, 0.0

    def add(self, bar: dict) -> list:
        none = [None] * len(self.lines)
        seg = bar.get("_seg")
        if "_pv" not in bar or seg == "night" or (self.anchor == "rth" and seg != REGULAR):
            return none                                  # daily and weekly candles have no VWAP
        if bar.get("_day") != self._day:
            self._day, self._pv, self._pv2, self._v = bar.get("_day"), 0.0, 0.0, 0.0
        self._pv += bar.get("_pv", 0.0)
        self._pv2 += bar.get("_pv2", 0.0)
        self._v += bar["v"]
        if not self._v > 0:
            return none
        vwap = self._pv / self._v
        out = [vwap]
        if self.bands:
            sd = math.sqrt(max(0.0, self._pv2 / self._v - vwap * vwap))
            for b in self.bands:
                out += [vwap + b * sd, vwap - b * sd]
        return out


class Ema:
    def __init__(self, length: int):
        self.length, self.lines = length, ["ema"]
        self._k, self._v, self._n = 2.0 / (length + 1), None, 0

    def add(self, bar: dict) -> list:
        c = bar["c"]
        self._v = c if self._v is None else self._v + self._k * (c - self._v)
        self._n += 1
        return [self._v if self._n >= self.length else None]       # no line before it has enough candles


class Sma:
    def __init__(self, length: int):
        self.length, self.lines = length, ["sma"]
        self._win: deque[float] = deque()
        self._sum = 0.0

    def add(self, bar: dict) -> list:
        self._win.append(bar["c"])
        self._sum += bar["c"]
        if len(self._win) > self.length:
            self._sum -= self._win.popleft()
        return [self._sum / self.length if len(self._win) == self.length else None]


class Atr:
    """Average true range, Wilder's smoothing. No value until `length` candles were seen."""

    def __init__(self, length: int = 14):
        self.length, self.lines = length, ["atr"]
        self._prev, self._n, self._sum, self._v = None, 0, 0.0, None

    def add(self, bar: dict) -> list:
        tr = bar["h"] - bar["l"]
        if self._prev is not None:
            tr = max(tr, abs(bar["h"] - self._prev), abs(bar["l"] - self._prev))
        self._prev = bar["c"]
        self._n += 1
        if self._v is None:
            self._sum += tr
            if self._n == self.length:
                self._v = self._sum / self.length
        else:
            self._v = (self._v * (self.length - 1) + tr) / self.length
        return [self._v]

    @property
    def value(self):
        return self._v


def clean_specs(raw) -> list[dict]:
    """The studies of a cell as saved in a layout: known kinds and sane numbers only. Raises
    ValueError on anything else (a layout is untrusted input)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_STUDIES:
        raise ValueError(f"at most {MAX_STUDIES} studies per chart")
    out = []
    for i, s in enumerate(raw):
        if not isinstance(s, dict):
            raise ValueError("a study must be an object")
        kind = s.get("kind")
        color = s.get("color")
        if color is None:
            color = COLORS[i % len(COLORS)]
        if not (isinstance(color, str) and len(color) == 7 and color[0] == "#"
                and all(ch in "0123456789abcdefABCDEF" for ch in color[1:])):
            raise ValueError("a study color must look like #rrggbb")
        if kind == "vwap":
            anchor = s.get("anchor", "rth")
            if anchor not in ("rth", "day"):
                raise ValueError("VWAP starts at the regular open (rth) or with the premarket (day)")
            bands = s.get("bands") or []
            if not isinstance(bands, list) or any(b not in BAND_CHOICES for b in bands) or len(set(bands)) != len(bands):
                raise ValueError("VWAP bands are 1, 2 or 3 standard deviations")
            out.append({"kind": "vwap", "anchor": anchor, "bands": sorted(float(b) for b in bands), "color": color.lower()})
        elif kind in ("ema", "sma"):
            n = s.get("length")
            if isinstance(n, bool) or not isinstance(n, int) or not 2 <= n <= MAX_LEN:
                raise ValueError(f"a moving average length is a whole number from 2 to {MAX_LEN}")
            out.append({"kind": kind, "length": n, "color": color.lower()})
        else:
            raise ValueError(f"unknown study: {str(kind)[:20]}")
    keys = [spec_key(s) for s in out]
    if len(set(keys)) != len(keys):
        raise ValueError("the same study is listed twice")
    return out


def spec_key(spec: dict) -> str:
    """One name per different calculation (the color is not part of it)."""
    if spec["kind"] == "vwap":
        return "vwap:" + spec["anchor"] + ":" + ",".join(f"{b:g}" for b in spec["bands"])
    return f"{spec['kind']}:{spec['length']}"


def make(spec: dict):
    if spec["kind"] == "vwap":
        return Vwap(spec["anchor"], tuple(spec["bands"]))
    return (Ema if spec["kind"] == "ema" else Sma)(spec["length"])


def clone(study):
    return copy.deepcopy(study)


def default_specs(daily: bool = False) -> list[dict]:
    if daily:
        return clean_specs([{"kind": "sma", "length": 50}, {"kind": "sma", "length": 100}, {"kind": "sma", "length": 200}])
    return clean_specs([{"kind": "vwap"}, {"kind": "ema", "length": 8, "color": "#4c8dff"}])


# ---- relative volume -------------------------------------------------------------------------------

def day_volumes(base: list[dict]) -> dict[int, list[tuple[int, float]]]:
    """Base candles by New York day: [(minute of the day, volume so far that day)], oldest first."""
    out: dict[int, list[tuple[int, float]]] = {}
    for c in base:
        day, m = et_minute(c["t"])
        rows = out.setdefault(day, [])
        rows.append((m, (rows[-1][1] if rows else 0.0) + c["v"]))
    return out


def _upto(rows: list[tuple[int, float]], minute: int) -> float:
    lo, hi = 0, len(rows)
    while lo < hi:
        mid = (lo + hi) // 2
        if rows[mid][0] <= minute:
            lo = mid + 1
        else:
            hi = mid
    return rows[lo - 1][1] if lo else 0.0


def rvol(prior: dict[int, list[tuple[int, float]]], today: int, today_volume: float, now_t: float,
         max_days: int = 10) -> tuple[float, int] | None:
    """Today's volume so far against the average of the earlier days at the same time of day.
    Returns (ratio, days used), or None with fewer than 2 earlier days or nothing to compare with."""
    _, m = et_minute(now_t - MINUTE)                 # the last finished minute
    days = sorted(d for d in prior if d < today)[-max_days:]
    vols = [_upto(prior[d], m) for d in days]
    vols = [v for v in vols if v > 0]
    if len(vols) < 2 or not today_volume > 0:
        return None
    return today_volume / (sum(vols) / len(vols)), len(vols)
