"""Glue for the Charts workspace: which symbols the windows show, their candles and study lines,
drawn levels, layouts and the active symbol.

Holds no trader and no Schwab client. It reads the candle store of the watch package, tells the poller
which symbols to add to its one batched quote read and which price history to read next (the poller
makes the request, on its own budget), and answers the page's feed. Nothing here places, changes or
cancels an order.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import levels as lv
from . import series as sr
from .agg import CLOSE, DAILY, INTRADAY, OPEN, TIMEFRAMES, et_minute
from .daily import DailyStore
from .layouts import WINDOWS, clean_all, clean_layout, starter
from .studies import clean_specs
from .symbols import Leases, clean_symbol

log = logging.getLogger("companion.charts")

LEVELS_SETTING = "chart_levels"
LAYOUTS_SETTING = "charts_layouts"
CLOSES_SETTING = "chart_closes"
MAX_CELLS = 6
QUOTE_STALE = 10.0          # seconds: an older quote read shows as stale, never as live
ACTIVE_SOURCES = ("trade", "charts", "ticket", "pad", "chart")
LINK_SOURCES = ("chart", "pad", "ticket")     # the symbol link of the charts, the Pad and the main ticket: on without the Charts windows
HOLDERS = ("pad", "ticket")                   # the windows with a stop box of their own


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class Charts:
    def __init__(self, watch, store, clock=time.time, mono=time.monotonic, hours=None):
        """hours(): the poller's market hours ({"today": {"close": iso time}}), or None."""
        self.watch, self.store = watch, store
        self._hours = hours
        self.bars = watch.bars
        self._clock, self._mono = clock, mono
        self.daily = DailyStore(clock=clock, mono=mono)
        self.leases = Leases(mono=mono)
        self._lease_lock = threading.Lock()          # the poller, the relay and the pages all ask
        self._lock = threading.Lock()                # one feed is calculated at a time
        self._series: dict[tuple[str, str], sr.Series] = {}
        self._daily_syms: dict[str, set[str]] = {}   # window -> symbols with a D or W cell
        self._quotes: dict[str, dict] = {}
        self._invalid: set[str] = set()
        self._specs: dict[str, list] = {}            # studies of a cell, checked once per different text
        self._spec_lock = threading.Lock()
        self._asked: tuple[str, str] | None = None   # the history read on its way: ("min" | "day", symbol)
        self._daily_turn = False
        self.active = {"symbol": None, "seq": 0, "source": None}
        # The stop price of the symbol link: double-clicked on the Chart window's chart, or what the Pad's
        # stop box holds. A number in a box and a line on a chart: never an order.
        self.stop = {"symbol": None, "price": None, "seq": 0, "source": None}       # the chart's proposal
        self.held = {k: {"symbol": None, "price": None, "seq": 0} for k in HOLDERS}   # what each stop box holds
        self._active_at = self._stop_at = mono()     # when each was last said: the windows judge by its age
        self._held_at = {k: mono() for k in HOLDERS}
        try:
            self.levels = lv.clean(json.loads(store.get_setting(LEVELS_SETTING) or "{}"))
        except (ValueError, TypeError):
            self.levels = {}
        self.levels_rev = 1
        # Days whose regular session ended early (New York day -> minute of the day), learned from
        # Schwab's hours on the day itself and remembered, so a half day stays a half day on the chart.
        try:
            raw = json.loads(store.get_setting(CLOSES_SETTING) or "{}")
            self.closes = {int(k): int(v) for k, v in raw.items() if OPEN < int(v) < CLOSE} if isinstance(raw, dict) else {}
        except (ValueError, TypeError):
            self.closes = {}
        self.closes_rev = 0
        try:
            self.layouts = clean_all(json.loads(store.get_setting(LAYOUTS_SETTING) or "{}"))
        except (ValueError, TypeError):
            self.layouts = {}

    # ---- symbols: for the poller, the relay and the candle store ---------------------------------

    def symbols(self) -> list[str]:
        """Every symbol a chart shows, the most wanted first."""
        with self._lease_lock:
            return self.leases.symbols()

    def note_hours(self) -> None:
        """Today's regular close from Schwab's hours: an early close is remembered (poller thread)."""
        try:
            today = ((self._hours() if self._hours else None) or {}).get("today")
            if not isinstance(today, dict) or not today.get("close"):
                return
            day, minute = et_minute(datetime.fromisoformat(today["close"]).timestamp())
        except (ValueError, TypeError, AttributeError):
            return
        if OPEN < minute < CLOSE and self.closes.get(day) != minute:
            with self._lock:
                self.closes = {**{d: m for d, m in self.closes.items() if d > day - 400}, day: minute}
                self.closes_rev += 1
                text = json.dumps({str(d): m for d, m in self.closes.items()})
            self.store.set_setting(CLOSES_SETTING, text)       # written outside the lock: the feed never waits for the disk

    def kept(self) -> list[str]:
        """The symbols whose candles the store keeps (on screen now, or until a few minutes ago)."""
        with self._lease_lock:
            return self.leases.kept()

    def on_quotes(self, quotes: dict, flags: dict) -> None:
        """Every poll's raw quotes (poller thread): the forming candle and the quote line of each
        chart symbol. A delayed quote never builds a candle."""
        now = self._mono()
        self.note_hours()
        bad = (quotes.get("errors") or {}).get("invalidSymbols") if isinstance(quotes.get("errors"), dict) else None
        view: dict[str, dict] = {}
        for sym in self.symbols():
            entry = quotes.get(sym) if isinstance(quotes.get(sym), dict) else None
            if entry is None:
                continue
            q = entry.get("quote") if isinstance(entry.get("quote"), dict) else {}
            row = {"bid": _num(q.get("bidPrice")), "ask": _num(q.get("askPrice")), "last": _num(q.get("lastPrice")),
                   "volume": _num(q.get("totalVolume")), "trade_ms": _num(q.get("tradeTime")),
                   "realtime": entry.get("realtime") is not False, "read_at": now, "fresh": bool(flags.get("quotes"))}
            view[sym] = row
            if row["realtime"] and row["last"] is not None and row["trade_ms"] is not None:
                self.bars.on_trade(sym, row["last"], row["volume"], row["trade_ms"] / 1000.0)
                self.daily.on_quote(sym, q)
        with self._lock:
            # Kept per symbol with the time it was read: a row that stops arriving shows as stale.
            self._quotes = {**{k: v for k, v in self._quotes.items() if now - v["read_at"] < 120}, **view}
            # What Schwab calls unknown in THIS answer: a symbol it knows again is not kept on the list.
            self._invalid = {s for s in bad if isinstance(s, str)} if isinstance(bad, list) else set()

    # ---- price history: the poller makes the request, this only says which ---------------------

    def _tell_on_screen(self) -> None:
        with self._lease_lock:
            focused, visible = self.leases.focused(), self.leases.visible()
        self.bars.on_screen(focused, visible)

    def history_first(self) -> bool:
        """A chart on screen still has no candles from Schwab."""
        self._tell_on_screen()
        return self.bars.first_read_waiting() or self.daily.first_read_waiting()

    def history_want(self) -> tuple[str, dict] | None:
        self._tell_on_screen()
        if self._daily_turn:
            got = self._want_daily()
            if got:
                return got
        ask = self.watch.history_want()
        if ask:
            self._asked, self._daily_turn = ("min", ask[0]), True
            return ask
        return self._want_daily()

    def _want_daily(self) -> tuple[str, dict] | None:
        sym = self.daily.want()
        if sym is None:
            return None
        self._asked, self._daily_turn = ("day", sym), False
        end = datetime.fromtimestamp(self._clock(), timezone.utc)
        return sym, {**self.daily.args(), "endDate": end + timedelta(minutes=1)}

    def history_done(self, symbol: str, data) -> None:
        asked, self._asked = self._asked, None
        if asked == ("day", symbol):
            self.daily.done(symbol, data)
        else:
            self.watch.history_done(symbol, data)

    # ---- the page's feed -------------------------------------------------------------------------

    def _clean_specs(self, raw) -> list[dict]:
        text = json.dumps(raw, sort_keys=True)[:4000]
        with self._spec_lock:
            got = self._specs.get(text)
            if got is None:
                if len(self._specs) > 200:
                    self._specs.clear()
                got = self._specs[text] = clean_specs(raw)
            return got

    def feed(self, body: dict, held=()) -> dict:
        """One window's request, about once a second: what its cells show and what each one has.
        Renews the window's symbols. Raises ValueError on a request this version cannot read."""
        win = body.get("win")
        cells = body.get("cells")
        if win not in WINDOWS or not isinstance(cells, list) or len(cells) > MAX_CELLS:
            raise ValueError("unknown chart window or too many cells")
        asked = []
        unknown: dict[str, str] = {}
        for c in cells:
            if not isinstance(c, dict) or not isinstance(c.get("id"), str) or len(c["id"]) > 20:
                raise ValueError("a cell needs an id")
            sym, tf = clean_symbol(c.get("symbol")), c.get("tf")
            if tf not in TIMEFRAMES:
                raise ValueError("unknown timeframe")
            if sym is None and isinstance(c.get("symbol"), str) and c["symbol"].strip():
                # Something was typed that is not a chart symbol (a future, an option, a typo): say so,
                # the cell must not wait for candles that will never come.
                unknown[c["id"]] = c["symbol"].strip().upper()[:12]
            asked.append((c["id"], sym, tf, self._clean_specs(c.get("studies")),
                          c.get("key") if isinstance(c.get("key"), str) else None))
        syms = [s for _, s, _, _, _ in asked if s]
        focused = clean_symbol(body.get("focused"))
        with self._lease_lock:
            refused = self.leases.renew(win, syms, focused, body.get("visible") is not False, held)
            self._daily_syms[win] = {s for _, s, tf, _, _ in asked if s and tf in DAILY and s not in refused}
            kept = set(self.leases.symbols())
            daily = set().union(*self._daily_syms.values()) & kept
        self.daily.keep(daily)                       # only symbols with a D or W cell open have daily candles
        now = self._clock()
        relay = self.watch.relay
        out: dict[str, dict] = {}
        with self._lock:
            for key in [k for k in self._series if k[0] not in kept and k[0] not in held]:
                del self._series[key]
            for cid, sym, tf, specs, client_key in asked:
                if sym is None:
                    out[cid] = ({"symbol": unknown[cid], "refused": "not a stock, ETF or index symbol"}
                                if cid in unknown else {"empty": True})
                    continue
                if sym in refused:
                    out[cid] = {"symbol": sym, "refused": refused[sym]}
                    continue
                snap = self.daily.snapshot(sym) if tf in DAILY else self.bars.snapshot(sym)
                if snap is None:
                    # Asked a moment ago: the next poll starts its candles.
                    out[cid] = {"symbol": sym, "tf": tf, "waiting": True, "invalid": sym in self._invalid}
                    continue
                series = self._series.setdefault((sym, tf), sr.Series())
                if tf in DAILY:
                    ans = sr.daily(series, snap, tf, specs, client_key, now)
                else:
                    ans = sr.intraday(series, snap, tf, specs, client_key, now, self.closes, self.closes_rev)
                q = self._quotes.get(sym)
                # Scanner only while it really is this symbol's price source (live AND ticks coming), as the
                # candle store and the alert rules count it; a "live" symbol that sends nothing is the 3 s read.
                live = relay.live(sym) if relay is not None and relay.fresh(sym) else None
                quote = None
                if q is not None:
                    read_age = self._mono() - q["read_at"]
                    quote = {"bid": q["bid"], "ask": q["ask"], "last": q["last"], "delayed": not q["realtime"],
                             "read_age_s": round(read_age, 1), "stale": read_age > QUOTE_STALE or not q["fresh"],
                             "trade_age_s": None if q["trade_ms"] is None else round(max(0.0, now - q["trade_ms"] / 1000.0), 1)}
                    if live and live.get("last") is not None:
                        quote.update(last=live["last"], ticks=True)
                ans.update(symbol=sym, tf=tf, seeded=snap["seeded"], error=snap["error"], age_s=snap["age_s"],
                           seen_age_s=snap.get("seen_age_s"), invalid=sym in self._invalid, quote=quote,
                           source="scanner" if live else "schwab", levels=self.levels.get(sym, []))
                out[cid] = ans
        return {"now": int(now), "active": dict(self.active), "levels_rev": self.levels_rev, "cells": out,
                "relay": bool(relay is not None and relay.status().get("available")), "intraday": list(INTRADAY)}

    # ---- active symbol ---------------------------------------------------------------------------

    def set_active(self, symbol, source) -> dict:
        sym = clean_symbol(symbol)
        if sym is None or source not in ACTIVE_SOURCES:
            raise ValueError("not a chart symbol")
        # The link's two windows also count when the other one says the same symbol.
        if sym != self.active["symbol"] or (source in LINK_SOURCES and source != self.active["source"]):
            self.active = {"symbol": sym, "seq": self.active["seq"] + 1, "source": source}
            self._active_at = self._mono()
        return dict(self.active)

    def link(self) -> dict:
        """What the Chart window and the Pad read: the linked symbol and stop, each with its age."""
        now = self._mono()
        return {**self.active, "age_s": round(now - self._active_at, 1),
                "stop": {**self.stop, "age_s": round(now - self._stop_at, 1)},
                "held": {k: {**v, "age_s": round(now - self._held_at[k], 1)} for k, v in self.held.items()}}

    def set_stop(self, symbol, price, source) -> dict:
        """The link's stop price for a symbol (None: no stop). From a chart it is a proposal (a price that
        was double-clicked); from the Pad or the ticket it is what that window's stop box holds. Raises
        ValueError on anything else."""
        sym = clean_symbol(symbol)
        if sym is None or source not in LINK_SOURCES:
            raise ValueError("not a chart symbol")
        if price is not None:
            price = _num(price)
            if price is None or not (0 < price < 1_000_000):
                raise ValueError("not a price")
            price = round(price, 4)
        now = self._mono()
        if source == "chart":
            # Every double-click is a new proposal, also at the same price: the windows take it once.
            self.stop = {"symbol": sym, "price": price, "seq": self.stop["seq"] + 1, "source": source}
            self._stop_at = now
            return dict(self.stop)
        old = self.held[source]
        if (sym, price) != (old["symbol"], old["price"]):
            old = self.held[source] = {"symbol": sym, "price": price, "seq": old["seq"] + 1}
        self._held_at[source] = now                  # said again: a holder repeats its stop while it is open
        return {**old, "source": source}

    # ---- drawn levels ----------------------------------------------------------------------------

    def level(self, op, symbol, level_id=None, price=None) -> dict:
        """add / move / delete one drawn level. Raises ValueError with a sentence the page can show."""
        with self._lock:
            if op == "add":
                lv.add(self.levels, symbol, price)
            elif op == "move":
                lv.move(self.levels, symbol, level_id, price)
            elif op == "delete":
                lv.remove(self.levels, symbol, level_id)
            else:
                raise ValueError("unknown level action")
            self.levels_rev += 1
            text = json.dumps(self.levels)
            out = {"ok": True, "levels_rev": self.levels_rev, "symbol": clean_symbol(symbol),
                   "levels": list(self.levels.get(clean_symbol(symbol), []))}
        self.store.set_setting(LEVELS_SETTING, text)
        return out

    # ---- layouts ---------------------------------------------------------------------------------

    def layout(self, win) -> dict:
        if win not in WINDOWS:
            raise ValueError("unknown chart window")
        return self.layouts.get(win) or starter(win)

    def save_layout(self, win, raw) -> dict:
        if win not in WINDOWS:
            raise ValueError("unknown chart window")
        layout = clean_layout(raw)
        with self._lock:
            self.layouts[win] = layout
            text = json.dumps(self.layouts)
        self.store.set_setting(LAYOUTS_SETTING, text)
        return layout
