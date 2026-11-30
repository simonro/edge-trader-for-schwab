"""Which symbols the open Charts windows show right now. Pure.

A window says what it shows about once a second (the feed). A symbol nobody has asked for in LEASE
seconds is dropped: its candles are forgotten and it leaves the quote read and the Scanner relay.
Held symbols are always kept and never count against the cap.
"""
from __future__ import annotations

import re
import time

LEASE = 30.0
FOCUS_FOR = 300.0           # the last focused chart stays the focused one this long without news
RECENT_FOR = 600.0          # candles of a symbol are kept this long after its last chart closed
CAP = 20                    # chart symbols that are not held, over all windows
MAX_WINDOWS = 6             # "main" plus the floating Charts windows
SYMBOL = re.compile(r"^(?:[A-Z]{1,5}(?:[./][A-Z]{1,2})?|\$[A-Z]{1,6}(?:\.[A-Z]{1,2})?)$")


def clean_symbol(raw) -> str | None:
    """A stock, ETF or index symbol in Schwab's spelling ($SPX), else None. Options and futures have
    no chart here."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().upper()
    return s if SYMBOL.match(s) else None


class Leases:
    def __init__(self, mono=time.monotonic, cap: int = CAP):
        self._mono, self.cap = mono, cap
        self._wins: dict[str, dict] = {}      # window -> {"at", "symbols": {sym: at}, "visible"}
        self._focus: tuple[str, float] | None = None     # ONE focused symbol over all windows, and when it was said
        self._recent: dict[str, float] = {}   # symbol -> when a window last showed it

    def renew(self, win: str, symbols: list[str], focused: str | None, visible: bool, held=()) -> dict[str, str]:
        """One window's feed: the symbols of its cells. focused: the symbol of the chart the user is
        working in, said only by the window that has the keyboard (None otherwise). Returns {symbol:
        why it was refused}."""
        now = self._mono()
        self._expire(now)
        if win not in self._wins and len(self._wins) >= MAX_WINDOWS:
            return {s: "too many chart windows are open" for s in symbols}
        w = self._wins.setdefault(win, {"symbols": {}})
        held = set(held)
        others = {s for k, v in self._wins.items() if k != win for s in v["symbols"]} - held
        mine: dict[str, float] = {}
        refused: dict[str, str] = {}
        for s in symbols:
            if s in mine:
                continue
            if s in held or s in others or s in w["symbols"] or len(others | (set(mine) - held)) < self.cap:
                mine[s] = now
            else:
                refused[s] = f"{self.cap} chart symbols at most: close a chart first"
        w.update(at=now, symbols=mine, visible=bool(visible))
        if focused in mine and visible:
            self._focus = (focused, now)
        for s in mine:
            self._recent[s] = now
        return refused

    def _expire(self, now: float) -> None:
        for k in [k for k, v in self._wins.items() if now - v.get("at", now) > LEASE]:
            del self._wins[k]
        for s in [s for s, t in self._recent.items() if now - t > RECENT_FOR]:
            del self._recent[s]

    def symbols(self) -> list[str]:
        """Every leased symbol, the most wanted first: focused in a visible window, then visible, then
        the rest. The order decides who gets the Scanner's ticks and the next history read."""
        self._expire(self._mono())
        focus = self.focused()
        rank: dict[str, int] = {}
        for w in self._wins.values():
            for s in w["symbols"]:
                r = 2 if not w["visible"] else (0 if s in focus else 1)
                rank[s] = min(rank.get(s, 9), r)
        return sorted(rank, key=lambda s: (rank[s], s))

    def focused(self) -> list[str]:
        """The one focused symbol, while a visible window still shows it."""
        now = self._mono()
        self._expire(now)
        if self._focus is None or now - self._focus[1] > FOCUS_FOR:
            return []
        sym = self._focus[0]
        return [sym] if any(w["visible"] and sym in w["symbols"] for w in self._wins.values()) else []

    def kept(self) -> list[str]:
        """The symbols whose candles are kept: on screen now, or until a moment ago (so flipping
        through symbols does not read the same history again and again). At most cap of the latter."""
        live = self.symbols()
        gone = sorted((s for s in self._recent if s not in live), key=lambda s: -self._recent[s])[:self.cap]
        return [*live, *gone]

    def visible(self) -> list[str]:
        self._expire(self._mono())
        return sorted({s for w in self._wins.values() if w["visible"] for s in w["symbols"]})
