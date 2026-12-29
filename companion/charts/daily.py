"""Daily candles for the D and W timeframes. Pure: Schwab's daily history and quotes in, candles out.

Finished days come from Schwab's price history (one read per symbol, refreshed now and then). Today's
candle is made from the quote's day fields once the regular session has opened, and is marked approx:
it is the day so far, not a finished candle.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

from .agg import ET, REGULAR, day_time, et_minute

REFRESH = 1800.0            # seconds between two daily reads of a symbol
RETRY = 60.0                # after a failed read
YEARS = 2


def parse_daily(data) -> list[dict] | None:
    """Schwab price_history JSON (daily) -> candles by New York date, oldest first; None when unreadable."""
    if not isinstance(data, dict) or not isinstance(data.get("candles"), list):
        return None
    out = {}
    for c in data["candles"]:
        try:
            d = datetime.fromtimestamp(float(c["datetime"]) / 1000.0, ET).date()
            o, h, l, cl, v = (float(c[k]) for k in ("open", "high", "low", "close", "volume"))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        if not (o > 0 and h > 0 and l > 0 and cl > 0) or h < l or v < 0:
            continue
        t = day_time(d)
        out[t] = {"t": t, "o": o, "h": h, "l": l, "c": cl, "v": v, "_day": t // 86400, "_seg": REGULAR}
    return [out[t] for t in sorted(out)]


class _Sym:
    def __init__(self):
        self.days: list[dict] = []
        self.rev = 0
        self.seeded = False
        self.fetched_at: float | None = None
        self.fetched_wall: float | None = None    # clock time of the last good read
        self.tried_at: float | None = None
        self.error: str | None = None
        self.today: dict | None = None


class DailyStore:
    def __init__(self, clock=time.time, mono=time.monotonic):
        self._clock, self._mono = clock, mono
        self._lock = threading.Lock()
        self._syms: dict[str, _Sym] = {}

    def keep(self, symbols) -> None:
        """Only symbols with a D or W cell open have daily candles."""
        with self._lock:
            want = set(symbols)
            for s in [s for s in self._syms if s not in want]:
                del self._syms[s]
            for s in want:
                self._syms.setdefault(s, _Sym())

    def pending(self) -> list[str]:
        """Symbols kept that have no daily candles yet."""
        with self._lock:
            return [k for k, s in self._syms.items() if not s.seeded]

    def first_read_waiting(self) -> bool:
        """True while a D or W chart has no daily candles yet and may be asked for now."""
        with self._lock:
            now = self._mono()
            return any(not s.seeded and (s.tried_at is None or now - s.tried_at >= RETRY) for s in self._syms.values())

    def want(self) -> str | None:
        """The symbol whose daily history should be read next, or None."""
        with self._lock:
            now = self._mono()
            best, best_rank = None, None
            for sym, s in self._syms.items():
                failed = s.tried_at is not None and s.fetched_at != s.tried_at
                if failed and now - s.tried_at < RETRY:
                    continue
                if s.seeded and now - (s.fetched_at or 0.0) < REFRESH:
                    continue
                rank = (1 if s.seeded else 0, s.tried_at or 0.0)
                if best_rank is None or rank < best_rank:
                    best, best_rank = sym, rank
            if best is not None:
                self._syms[best].tried_at = now
            return best

    @staticmethod
    def args() -> dict:
        return {"periodType": "year", "period": YEARS, "frequencyType": "daily", "frequency": 1}

    def done(self, symbol: str, data) -> None:
        days = parse_daily(data)
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return
            if days is None:
                s.error = "Schwab's daily candles could not be read"
                return
            if not days and not s.seeded:
                s.error = "Schwab has no daily candles for this symbol"
            else:
                s.error = None
            if days != s.days:
                s.days, s.rev = days, s.rev + 1
            s.seeded = True
            s.fetched_at = s.tried_at = self._mono()
            s.fetched_wall = self._clock()

    def on_quote(self, symbol: str, quote: dict) -> None:
        """quote: Schwab's quote fields. Today's candle so far, only from a regular-session trade of today."""
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return
            try:
                o, h, l, c = (float(quote[k]) for k in ("openPrice", "highPrice", "lowPrice", "lastPrice"))
                v = float(quote.get("totalVolume") or 0.0)
                traded = float(quote["tradeTime"]) / 1000.0
            except (KeyError, TypeError, ValueError):
                return
            now = self._clock()
            day, minute = et_minute(now)
            t_day, t_min = et_minute(traded)
            if t_day != day or not 570 <= t_min < 960 or not (o > 0 and l > 0 and h >= l and c > 0):
                return                               # an after-hours print is not part of the day's candle
            t = day * 86400
            s.today = {"t": t, "o": o, "h": max(h, c), "l": min(l, c), "c": c, "v": v, "_day": day, "_seg": REGULAR,
                       "approx": True}

    def snapshot(self, symbol: str) -> dict | None:
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return None
            day, _ = et_minute(self._clock())
            days = s.days
            cut = len(days)
            while cut and days[cut - 1]["_day"] >= day:
                cut -= 1
            today = s.today if s.today and s.today["_day"] == day else None
            if cut < len(days):
                # Schwab has a candle for today. It is the day's candle only when it was READ after the
                # close (an afternoon read is older than the quote's candle). Otherwise the quote's
                # candle stays, and Schwab's stands in, marked as forming, when there is none.
                read = et_minute(s.fetched_wall) if s.fetched_wall is not None else (None, 0)
                if read[0] == day and read[1] >= 965:
                    today = dict(days[-1])
                elif today is None:
                    today = {**days[-1], "approx": True}
            return {"rev": s.rev, "days": days[:cut] if cut < len(days) else days, "today": today, "seeded": s.seeded,
                    "error": s.error, "age_s": None if s.fetched_at is None else round(self._mono() - s.fetched_at, 1)}
