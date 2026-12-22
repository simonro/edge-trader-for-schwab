"""1-minute candles for the charts: held stocks and the symbols a Charts window shows. Pure: trades
and Schwab candles in, candles out.

Two kinds of candle live side by side, per minute:
    real    from Schwab's price history (the poller fetches it, a few requests a minute at most)
    built   from the prices this app saw (the 3 s quote read or the relay's ticks): the last trade
            price for open / high / low / close, the change of the day volume for volume
A built candle is approximate (it only knows the prints it saw) and is marked so; Schwab's candle
replaces it once the minute is over and the next history read arrives. Nothing here is used by
the alert rules: this is a picture, not a signal.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

_ET = ZoneInfo("America/New_York")
VOLUME_GAP = 10.0               # seconds this app may go without a volume reading before a difference is a gap

MINUTE = 60
SEED_DAYS = 5                   # the first history read of a symbol (Schwab allows 1, 2, 3, 4, 5 or 10)
BUILT_KEEP = 120                # built candles kept per symbol: the bridge until Schwab's candles arrive
KEEP_MINUTES = SEED_DAYS * 960  # that many sessions with extended hours
SEED_RETRY = 30.0               # seconds before a failed history read is asked again
VIEWED_EVERY = 60.0             # the stock in the focused chart: once a minute
VISIBLE_EVERY = 120.0           # other symbols on screen, oldest first (the request budget decides the real pace)
OTHER_EVERY = 300.0             # every other symbol kept
AFTER_CLOSE = 4.0               # ask this long after a minute ends, so its candle is complete
VIEWED_FOR = 15.0               # a symbol counts as "on screen" this long after the page asked for it


def _minute(t: float) -> int:
    return int(t // MINUTE) * MINUTE


def parse_history(data) -> list[dict] | None:
    """Schwab price_history JSON -> [{"t", "o", "h", "l", "c", "v"}], oldest first; None when unreadable."""
    if not isinstance(data, dict) or not isinstance(data.get("candles"), list):
        return None
    out = {}
    for c in data["candles"]:
        try:
            t = _minute(float(c["datetime"]) / 1000.0)
            o, h, l, cl, v = (float(c[k]) for k in ("open", "high", "low", "close", "volume"))
        except (KeyError, TypeError, ValueError):
            continue
        if not (o > 0 and h > 0 and l > 0 and cl > 0) or h < l or v < 0:
            continue
        out[t] = {"t": t, "o": o, "h": h, "l": l, "c": cl, "v": v}
    return [out[t] for t in sorted(out)]


class _Sym:
    def __init__(self):
        self.real: dict[int, dict] = {}
        self.built: dict[int, dict] = {}
        self.day_volume: float | None = None      # the highest day volume seen (both sources feed it)
        self.vol_seen: float | None = None        # when this app last got ANY volume reading (epoch seconds)
        self.vol_day = None                       # the New York date it belongs to
        self.last_trade: tuple | None = None
        self.newest: float | None = None          # the newest trade time seen (epoch seconds)
        self.rev = 0                              # grows whenever Schwab's candles changed
        self.sorted_real: list | None = None      # Schwab's candles oldest first, made once per change
        self.seeded = False
        self.fetched_at: float | None = None      # mono, last good history read
        self.tried_at: float | None = None        # mono, last try
        self.error: str | None = None


class BarStore:
    def __init__(self, clock=time.time, mono=time.monotonic):
        self._clock, self._mono = clock, mono
        self._lock = threading.Lock()
        self._syms: dict[str, _Sym] = {}
        self._viewed: dict[str, float] = {}       # symbols in a focused chart -> when last said
        self._visible: dict[str, float] = {}      # other symbols on screen -> when last said
        self._held: set[str] = set()              # open positions: the alerts need their candles

    # ---- which symbols ---------------------------------------------------------------------

    def keep(self, symbols, chart=()) -> None:
        """Held stocks and the symbols a chart shows have candles: everything else is dropped."""
        with self._lock:
            self._held = set(symbols)
            want = self._held | set(chart)
            for s in [s for s in self._syms if s not in want]:
                del self._syms[s]
            for s in want:
                self._syms.setdefault(s, _Sym())

    def viewed(self, symbol: str) -> None:
        with self._lock:
            self._viewed = {symbol: self._mono()}

    def on_screen(self, focused, visible) -> None:
        """What the Charts windows show right now: the focused symbols are read first and most often."""
        with self._lock:
            now = self._mono()
            self._viewed = {s: now for s in focused}
            self._visible = {s: now for s in visible if s not in self._viewed}

    def has(self, symbol: str) -> bool:
        with self._lock:
            return symbol in self._syms

    # ---- built candles ---------------------------------------------------------------------

    def on_trade(self, symbol: str, price, day_volume, traded: float, source: str = "schwab") -> None:
        """One last-trade observation. traded: the trade's time, epoch seconds. source: "schwab" (the
        3 s quote read) or "scanner" (relayed ticks, which see far more of a minute's prints)."""
        try:
            price = float(price)
            traded = float(traded)
        except (TypeError, ValueError):
            return
        if not price > 0:
            return
        vol = float(day_volume) if isinstance(day_volume, (int, float)) and not isinstance(day_volume, bool) else None
        with self._lock:
            s = self._syms.get(symbol)
            if s is None or abs(self._clock() - traded) > 120:      # not held, or a time that makes no sense
                return
            # When the day volume was last read here, before this reading. Unchanged readings count:
            # they prove nothing traded in between.
            seen_before, now = s.vol_seen, self._clock()
            if vol is not None:
                s.vol_seen = now
            if s.last_trade == (price, vol, traded):
                return                                               # the same observation again
            s.last_trade = (price, vol, traded)
            if s.newest is None or traded > s.newest:
                s.newest = traded                                    # an older print never makes the chart look fresher
            t = _minute(traded)
            b = s.built.get(t)
            if b is None:
                b = s.built[t] = {"t": t, "o": price, "h": price, "l": price, "c": price, "v": 0.0,
                                  "_first": traded, "_last": traded, "_src": set(), "_volbad": False}
            else:
                # The quote read and the relay can report out of order: open and close follow the
                # trades' own times, not the order they arrived in.
                b["h"], b["l"] = max(b["h"], price), min(b["l"], price)
                if traded >= b["_last"]:
                    b["c"], b["_last"] = price, traded
                if traded < b["_first"]:
                    b["o"], b["_first"] = price, traded
            b["_src"].add(source)
            if vol is not None:
                # The day volume only grows within a day. Two sources report it at different moments, so
                # only a new high adds volume, and a smaller number is ignored. A new day starts a new
                # count. A candle is marked (_volbad) when its volume cannot be trusted as THIS minute's:
                # the first count of the day landed in it, or this app had no volume reading for over
                # VOLUME_GAP before this one (the difference may hold another minute's volume: which
                # minute it belongs to is unknown).
                day = datetime.fromtimestamp(traded, _ET).date()
                if s.day_volume is None or day != s.vol_day:
                    s.day_volume, s.vol_day = vol, day
                    b["_volbad"] = True
                elif vol > s.day_volume:
                    if seen_before is None or now - seen_before > VOLUME_GAP:
                        b["_volbad"] = True
                    b["v"] += vol - s.day_volume
                    s.day_volume = vol
            if len(s.built) > BUILT_KEEP:                            # built candles are only a bridge
                for old in sorted(s.built)[:-BUILT_KEEP]:
                    del s.built[old]

    # ---- real candles ----------------------------------------------------------------------

    def history_want(self) -> str | None:
        """The symbol whose history should be read next, or None. Never more than one at a time;
        the poller decides whether it has the budget. Order: a held or focused symbol without candles,
        the focused symbol each minute, a held stock that is due (the alerts need Schwab's candles),
        then chart symbols without candles, then the other charts by who waited longest."""
        with self._lock:
            now, wall = self._mono(), self._clock()
            on_screen = {s for s, t in self._viewed.items() if now - t <= VIEWED_FOR}
            visible = {s for s, t in self._visible.items() if now - t <= VIEWED_FOR}

            def where(sym):
                return 0 if sym in on_screen else (1 if sym in visible else 2)

            best, best_rank = None, None
            for sym, s in self._syms.items():
                if s.tried_at is not None and s.fetched_at != s.tried_at and now - s.tried_at < SEED_RETRY:
                    continue                                         # failed a moment ago
                held, at = sym in self._held, where(sym)
                if not s.seeded:
                    rank = (0 if held or at == 0 else 3, at, s.tried_at or 0.0)
                else:
                    age = now - (s.fetched_at or 0.0)
                    # Focused: also right after each minute ends, so its real candle arrives soon.
                    fetched_wall = wall - age
                    if at == 0 and (age >= VIEWED_EVERY or (wall - _minute(wall) >= AFTER_CLOSE
                                                            and fetched_wall < _minute(wall) + AFTER_CLOSE and age >= 20)):
                        tier = 1
                    elif held and age >= OTHER_EVERY:
                        tier = 2
                    elif at == 1 and age >= VISIBLE_EVERY:
                        tier = 4
                    elif age >= OTHER_EVERY:
                        tier = 5
                    else:
                        continue
                    rank = (tier, 0, s.fetched_at or 0.0)
                if best_rank is None or rank < best_rank:
                    best, best_rank = sym, rank
            if best is not None:
                self._syms[best].tried_at = now
            return best

    def first_read_waiting(self) -> bool:
        """True while a symbol on screen has no candles from Schwab yet and may be asked for now."""
        with self._lock:
            now = self._mono()
            for sym, s in self._syms.items():
                seen = max(self._viewed.get(sym, float("-inf")), self._visible.get(sym, float("-inf")))
                if not s.seeded and now - seen <= VIEWED_FOR and (s.tried_at is None or now - s.tried_at >= SEED_RETRY):
                    return True
            return False

    def history_range(self, symbol: str) -> dict:
        """What to ask Schwab for: SEED_DAYS the first time, then only the last half hour (Schwab
        answers that with today so far)."""
        with self._lock:
            s = self._syms.get(symbol)
            seeded = bool(s and s.seeded)
        return {"seed": not seeded, "minutes": 30 if seeded else None, "days": None if seeded else SEED_DAYS}

    def history_done(self, symbol: str, data) -> None:
        candles = parse_history(data)
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return
            if candles is None:
                s.error = "Schwab's candles could not be read"
                return
            now_min = _minute(self._clock())
            changed = not s.seeded
            for c in candles:
                if c["t"] < now_min:                                 # a finished minute: Schwab's candle is final
                    if s.real.get(c["t"]) != c:
                        s.real[c["t"]] = c
                        changed = True
                    s.built.pop(c["t"], None)
            # A built minute that Schwab's answer covers (it has later candles) but does not contain: Schwab
            # has no candle for it and never will. It leaves the chart's forming part (the charts would
            # otherwise redo everything after it at every request, all day) but is kept for the alerts.
            if candles:
                first, last = candles[0]["t"], candles[-1]["t"]
                for t in [t for t in s.built if first <= t < last and t < now_min and t not in s.real]:
                    if not s.built[t].get("_orphan"):
                        s.built[t]["_orphan"] = True
                        changed = True
            if changed:
                s.rev += 1
                s.sorted_real = None
            # An answer without a single candle, for a symbol nothing was ever seen of: say so, an
            # empty chart must not look like a quiet one.
            s.seeded = True
            s.error = None if (candles or s.real or s.built) else "Schwab has no candles for this symbol"
            s.fetched_at = s.tried_at = self._mono()
            if len(s.real) > KEEP_MINUTES:
                # Whole New York days only: a day cut in the middle would give wrong first candles and
                # a wrong volume for that day.
                keys = sorted(s.real)
                cut_day = datetime.fromtimestamp(keys[len(keys) - KEEP_MINUTES - 1], _ET).date()
                for old in keys:
                    if datetime.fromtimestamp(old, _ET).date() > cut_day:
                        break
                    del s.real[old]
                s.sorted_real = None

    # ---- for the candle alerts (signals.py) ---------------------------------------------------

    def judged(self, symbol: str, t: int) -> dict | None:
        """The candle of minute t once that minute is over: Schwab's when it is in, else the built one.
        ticks: the built candle saw relayed ticks (its high and low can be trusted more)."""
        with self._lock:
            s = self._syms.get(symbol)
            if s is None or t + MINUTE > self._clock():
                return None
            if t in s.real:
                return {"bar": dict(s.real[t]), "real": True, "ticks": False, "vol_ok": True}
            b = s.built.get(t)
            if b is None:
                return None
            return {"bar": {k: v for k, v in b.items() if not k.startswith("_")}, "real": False,
                    "ticks": "scanner" in b["_src"], "vol_ok": not b["_volbad"]}

    def candles(self, symbol: str) -> list[dict]:
        """Every candle known for the symbol, oldest first (Schwab's where there is one)."""
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return []
            out = dict(s.real)
            for t, b in s.built.items():
                if t not in out:
                    out[t] = {**{k: v for k, v in b.items() if not k.startswith("_")}, "approx": True,
                              "volbad": b["_volbad"]}
            return [out[t] for t in sorted(out)]

    # ---- for the charts (companion/charts) ------------------------------------------------------

    def snapshot(self, symbol: str) -> dict | None:
        """Everything a chart needs, or None for a symbol not kept. real: Schwab's candles oldest first
        (the list is shared: never change it). built: candles made here that Schwab has not confirmed."""
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return None
            if s.sorted_real is None:
                s.sorted_real = [s.real[t] for t in sorted(s.real)]
            built = [{**{k: v for k, v in b.items() if not k.startswith("_")}, "approx": True}
                     for t, b in sorted(s.built.items()) if t not in s.real and not b.get("_orphan")]
            now = self._mono()
            return {"rev": s.rev, "real": s.sorted_real, "built": built, "seeded": s.seeded, "error": s.error,
                    "age_s": None if s.fetched_at is None else round(now - s.fetched_at, 1),
                    "seen_age_s": None if s.newest is None else round(max(0.0, self._clock() - s.newest), 1),
                    "ticks": bool(built) and "scanner" in s.built[built[-1]["t"]]["_src"]}

    # ---- for the page ----------------------------------------------------------------------

    def view(self, symbol: str, after: int = 0) -> dict:
        """Candles with t >= after, oldest first. approx marks a candle built here, not Schwab's."""
        with self._lock:
            s = self._syms.get(symbol)
            if s is None:
                return {"held": False, "candles": []}
            out = {t: c for t, c in s.real.items() if t >= after}
            for t, b in s.built.items():
                if t >= after and t not in s.real:
                    out[t] = {**{k: v for k, v in b.items() if not k.startswith("_")}, "approx": True}
            now = self._mono()
            return {"held": True, "seeded": s.seeded, "error": s.error, "rev": s.rev,
                    "age_s": None if s.fetched_at is None else round(now - s.fetched_at, 1),
                    # Age of the newest trade this app has seen for the symbol: the chart's own freshness.
                    "seen_age_s": None if s.newest is None else round(max(0.0, self._clock() - s.newest), 1),
                    "now": int(self._clock()), "candles": [out[t] for t in sorted(out)]}
