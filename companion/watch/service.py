"""Glue: takes what the poller saw, feeds the rules, keeps the alert feed, talks to Telegram.

Holds no trader and no Schwab client. on_poll() runs on the poller thread and must be quick: it
copies a few numbers and evaluates the rules; network work (Telegram, the relay) is on other threads.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque

from datetime import datetime, timedelta, timezone

from .bars import BarStore
from .engine import BAR_RULES, RULE_LABEL, Engine, clean_settings, is_stock, positions_from_state
from .signals import CONFIRMED, NOT_CHECKED, BarSignals, et

log = logging.getLogger("companion.watch")

SETTING = "watch_settings"
FEED = 100
L1_STALE = 10.0             # seconds: an older quote read shows as stale, never as live
PAUSE_NOTICE_AFTER = 30.0   # a pause this long is told on Telegram
NOTICE_RETRY = 60.0         # a notice that was not delivered is tried again after this long
HEALTH_EVERY = 5.0


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


class Watch:
    def __init__(self, store, telegram, relay=None, mono=time.monotonic, clock=time.time):
        self.store, self.tg, self.relay = store, telegram, relay
        self._mono, self._clock = mono, clock
        try:
            settings = clean_settings(json.loads(store.get_setting(SETTING) or "{}"))
        except (ValueError, TypeError):
            settings = clean_settings({})
        fired = store.watch_fired(clock() - 60 * 86400)
        self.engine = Engine(settings, fired, clock=clock, mono=mono)
        self.signals = BarSignals(fired, clock=clock)
        self._positions: tuple = ()
        self._first_seen: dict[str, float] = {}      # position key -> when this app first saw it
        self.bars = BarStore(clock=clock, mono=mono)
        self._lock = threading.Lock()
        # Candle alerts are judged from two threads (each poll, and when a history read arrives on
        # the history thread): one at a time, so a minute is never judged twice.
        self._bar_lock = threading.RLock()
        self._quotes: dict[str, dict] = {}
        self._held: tuple[str, ...] = ()
        self._feed: deque[dict] = deque(maxlen=FEED)
        for a in reversed(store.watch_alerts_recent(FEED, clock() - 86400)):
            self._feed.append(a)
        self._unread: set[str] = set()       # held stocks whose stop / target orders could not be read
        self._blind: dict[str, str] = {}     # held stocks the rules cannot see right now, and why
        self._carried: set[str] = set()      # symbols private mode hides, from the same state as everything else
        # Optional (companion/charts). chart_symbols(): the symbols a chart shows, most wanted first:
        # they get candles and relayed ticks like a held stock, and no alert rule ever sees them.
        # chart_quotes(quotes, flags): called with every poll's raw quotes, before the rules.
        # chart_keep(): the symbols whose candles are kept a while longer (a chart closed a moment ago).
        self.chart_symbols = None
        self.chart_quotes = None
        self.chart_keep = None
        self._stop = threading.Event()
        # Telegram notices: what was DELIVERED last ("on" | "paused" | None), not what was tried.
        self._told: str | None = None
        self._notice_busy = False
        self._notice_gen = 0
        self._notice_at = 0.0
        self._notice_retry_at = 0.0
        self._paused_since: float | None = None

    # ---- settings --------------------------------------------------------------------------

    def settings(self) -> dict:
        return self.engine.settings

    def save_settings(self, raw) -> dict:
        """Everything but the muted list, which only mute() changes (the page may not know every key)."""
        s = clean_settings({**raw, "muted": self.engine.settings["muted"]} if isinstance(raw, dict) else raw)
        self.store.set_setting(SETTING, json.dumps(s))
        self.engine.set_settings(s)
        return s

    def mute(self, key: str, on: bool) -> dict:
        muted = set(self.engine.settings["muted"])
        (muted.add if on else muted.discard)(key)
        s = clean_settings({**self.engine.settings, "muted": sorted(muted)})
        self.store.set_setting(SETTING, json.dumps(s))
        self.engine.set_settings(s)
        return s

    # ---- from the poller -------------------------------------------------------------------

    def on_poll(self, st: dict, quotes: dict, flags: dict) -> None:
        """One rebuild of the dashboard state. flags: account / orders / quotes fresh, regular session."""
        chart = self._chart(self.chart_keep or self.chart_symbols)
        self.bars.keep(self._held, chart)    # a chart never waits for the account read
        if self.chart_quotes is not None:
            try:
                self.chart_quotes(quotes, flags)
            except Exception:
                log.exception("chart quotes failed")
        stale = [n for n in ("account", "orders", "quotes") if not flags.get(n)]
        ok = not stale and bool(st.get("positions") is not None)
        reason = None if ok else (f"{' and '.join(stale)} data is stale" if stale else "no position data")
        positions = positions_from_state(st) if ok else ()
        if st.get("positions") is not None:
            carried = {p.get("symbol") for p in st["positions"] if p.get("held") != "INTRADAY"}
            with self._lock:
                self._carried = carried
                self._unread = {p.get("symbol") for p in st["positions"]
                                if p.get("protection") == "UNKNOWN" and is_stock(p)}
        self.engine.on_state(positions, ok, reason, bool(flags.get("regular")))
        if not ok:
            self._settle()                   # early alerts are still settled, or said to be unchecked
            return
        now, now_ms = self._mono(), self._clock() * 1000.0
        held = tuple(p.symbol for p in positions)
        view: dict[str, dict] = {}
        for sym in held:
            entry = quotes.get(sym) if isinstance(quotes.get(sym), dict) else {}
            q = entry.get("quote") if isinstance(entry.get("quote"), dict) else {}
            view[sym] = {"bid": _num(q.get("bidPrice")), "ask": _num(q.get("askPrice")),
                         "bid_size": _num(q.get("bidSize")), "ask_size": _num(q.get("askSize")),
                         "last": _num(q.get("lastPrice")), "last_size": _num(q.get("lastSize")),
                         "volume": _num(q.get("totalVolume")), "trade_ms": _num(q.get("tradeTime")),
                         "quote_ms": _num(q.get("quoteTime")), "realtime": entry.get("realtime") is not False,
                         "read_at": now}
        blind = {s: ("delayed quote" if not v["realtime"] else "no quote from Schwab")
                 for s, v in view.items() if not v["realtime"] or v["last"] is None or v["trade_ms"] is None}
        seen_now = self._clock()
        self._first_seen = {p.key: self._first_seen.get(p.key, seen_now) for p in positions}
        with self._lock:
            self._quotes, self._held, self._blind, self._positions = view, held, blind, positions
        self.bars.keep(held, chart)
        for sym, v in view.items():
            if sym in blind:
                continue
            self.bars.on_trade(sym, v["last"], v["volume"], v["trade_ms"] / 1000.0)      # the chart's forming candle
            if self.relay is not None and self.relay.fresh(sym):
                continue                       # ticks are arriving for it: one price source per symbol
            self.emit(self.engine.on_price(sym, v["last"], ("rest", v["trade_ms"], v["last"]),
                                           (now_ms - v["trade_ms"]) / 1000.0, "schwab"))
        self.bar_checks()

    # ---- from the relay --------------------------------------------------------------------

    def carried(self) -> set[str]:
        """Private mode hides these (positions held from before today), as of the last poll seen here."""
        with self._lock:
            return set(self._carried)

    def _chart(self, source=None) -> tuple[str, ...]:
        source = source or self.chart_symbols
        if source is None:
            return ()
        try:
            return tuple(source())
        except Exception:
            log.exception("chart symbols failed")
            return ()

    def wanted(self) -> list[str]:
        """The symbols to lease at the Scanner relay: held stocks first, then what the charts show."""
        with self._lock:
            held = list(self._held)
        return list(dict.fromkeys([*held, *self._chart()]))

    def on_tick(self, symbol: str, price, obs_id, age_s: float, traded: float | None = None, volume=None) -> None:
        if traded is not None:
            self.bars.on_trade(symbol, price, volume, traded, "scanner")
        with self._lock:
            held = symbol in self._held
        if held:                               # the alert rules only ever see held stocks
            self.emit(self.engine.on_price(symbol, price, obs_id, age_s, "scanner", traded))

    # ---- chart history: the poller makes the request, this only says which and takes the answer ----

    def history_want(self) -> tuple[str, dict] | None:
        """(symbol, price_history arguments) for the next read of 1-minute candles, or None."""
        sym = self.bars.history_want()
        if sym is None:
            return None
        args = {"periodType": "day", "frequencyType": "minute", "frequency": 1, "needExtendedHoursData": True}
        rng = self.bars.history_range(sym)
        end = datetime.fromtimestamp(self._clock(), timezone.utc)
        if rng["seed"]:
            # With no endDate Schwab stops at the PREVIOUS session's close: today would be missing
            # (seen live 2026-11-23). With it, the period is the earlier sessions plus today so far.
            args.update(period=rng["days"], endDate=end + timedelta(minutes=1))
        else:
            # Schwab takes startDate by the day: this returns today from the premarket on (live 2026-11-23).
            args.update(startDate=end - timedelta(minutes=rng["minutes"]), endDate=end + timedelta(minutes=1))
        return sym, args

    def history_done(self, symbol: str, data) -> None:
        self.bars.history_done(symbol, data)
        self.bar_checks()                    # Schwab's candle may confirm an early alert, or be one itself

    # ---- candle alerts: volume surge and rejection (signals.py) ---------------------------------

    def bar_checks(self) -> None:
        """Judge the minute that just ended for every watched stock, and any earlier candle whose
        early alert still waits for Schwab's candle. Reads memory only."""
        with self._bar_lock:
            self._bar_checks()

    def _bar_checks(self) -> None:
        s = self.engine.settings
        if any(s["rules"].get(r) for r in BAR_RULES) and self.engine.health()["state"] == "watching":
            with self._lock:
                positions = self._positions
            last = int(self._clock() // 60) * 60 - 60
            for pos in positions:
                if pos.key in s["muted"]:
                    continue
                # Only candles of minutes this position was open in: a seeded candle from before it
                # is history, not news. Every finished minute still young enough to alert, and any waiting.
                start = max(pos.opened or 0.0, 0.0) or self._first_seen.get(pos.key, self._clock())
                candles = None
                for t in sorted({last - 120, last - 60, last, *self.signals.waiting(pos.key)}):
                    if t + 60 <= start:
                        continue
                    j = self.bars.judged(pos.symbol, t)
                    if j is None or not self.signals.wants(pos.key, t, j["real"]):
                        continue
                    if candles is None:
                        candles = self.bars.candles(pos.symbol)
                    alerts, notes = self.signals.judge(pos, j["bar"], j["real"], j["ticks"], candles, s, j["vol_ok"])
                    self.emit(alerts)
                    for n in notes:
                        self._confirm(n["alert"], n["result"])
        self._settle()

    def _settle(self) -> None:
        """Early alerts still waiting are settled whatever happened since (a pause, a mute, the position
        closed): confirmed, not confirmed, or said to be unchecked when Schwab's candle never came."""

        def real_bar(sym: str, t: int):
            j = self.bars.judged(sym, t)
            return j["bar"] if j and j["real"] else None

        with self._bar_lock:
            for n in self.signals.reconcile(real_bar, self.bars.candles):
                self._confirm(n["alert"], n["result"])

    def _confirm(self, a: dict, result: str) -> None:
        """Schwab's candle arrived (or never did) for an early alert: say so on the feed, and on
        Telegram only when it did NOT confirm and Telegram was sent the alert itself."""
        a["note"] = {CONFIRMED: "confirmed by Schwab's candle", NOT_CHECKED: "Schwab's candle never arrived: not checked"}.get(
            result, "NOT confirmed by Schwab's candle")
        if result not in (CONFIRMED, NOT_CHECKED) and a.get("told") and self.tg.configured:
            when = et(a["bar"]).strftime("%H:%M")
            self.tg.enqueue(f"{a['symbol']}: the early {RULE_LABEL.get(a['rule'], a['rule'])} alert of {when} "
                            "was NOT confirmed by Schwab's candle.")

    def on_gap(self, symbol: str) -> None:
        self.engine.reset_symbol(symbol)

    # ---- alerts ----------------------------------------------------------------------------

    def emit(self, alerts: list[dict]) -> None:
        for a in alerts:
            try:
                a["id"] = self.store.log_watch_alert(a)
            except Exception:
                log.exception("alert not logged")
                a["id"] = None
            want = self.engine.settings["telegram"]
            a["delivery"] = "waiting" if want and self.tg.configured else ("not set up" if want else "off")
            with self._lock:
                self._feed.append(a)
            if want and self.tg.configured:
                self.tg.enqueue(a["text"], done=lambda s, a=a: self._delivered(a, s))

    def _delivered(self, a: dict, status: str) -> None:
        a["delivery"] = status
        if status == "sent":
            a["told"] = True                     # Telegram has this alert: a later correction belongs there too
        if a.get("id") is not None:
            try:
                self.store.set_watch_delivery(a["id"], status)
            except Exception:
                log.exception("delivery not recorded")

    # ---- health and its Telegram notices ---------------------------------------------------

    def start(self) -> None:
        self.tg.start()
        if self.relay is not None:
            self.relay.start()
        threading.Thread(target=self._health_loop, name="watch-health", daemon=True).start()

    def stop(self) -> None:
        """A clean shutdown says so. A killed or crashed app cannot: silence is then the only sign."""
        self._stop.set()
        if self.relay is not None:
            self.relay.stop()
        if self._told and self.engine.settings["telegram"]:
            self.tg.send_now("Edge Trader is closing. Alerts are off.")      # one try, 5 s at most
        self.tg.stop()

    def _health_loop(self) -> None:
        while not self._stop.wait(HEALTH_EVERY):
            try:
                self.health_step()
            except Exception:
                log.exception("watch health failed")

    def health_step(self) -> None:
        """Tell Telegram when the rules start, pause (30 s or more, also right after a start) and
        resume. A notice counts only once Telegram took it; until then it is tried again every minute."""
        if not (self.engine.settings["telegram"] and self.tg.configured):
            self._paused_since = None
            return
        h = self.engine.health()
        now = self._mono()
        with self._lock:
            blind = set(self._blind)
        if h["state"] == "watching" and h["symbols"] and set(h["symbols"]) <= blind:
            h = {**h, "state": "paused", "reason": "every held stock has a delayed or missing quote"}
        if h["state"] == "watching":
            self._paused_since = None
            if self._told != "on":
                self._notice("on", "Edge Trader alerts resumed." if self._told == "paused" else "Edge Trader alerts on.")
        elif h["state"] == "paused":
            if self._paused_since is None:
                self._paused_since = now
            elif self._told != "paused" and now - self._paused_since >= PAUSE_NOTICE_AFTER:
                self._notice("paused", f"Edge Trader alerts PAUSED: {h['reason']}. Prices are not being watched.")
        else:                                  # idle or closed: nothing to watch, nothing to say
            self._paused_since = None

    def _notice(self, told: str, text: str) -> None:
        now = self._mono()
        if self._notice_busy and now - self._notice_at > NOTICE_RETRY:
            self._notice_busy = False          # no answer in a minute: give that one up
            self._notice_gen += 1
        if self._notice_busy or now < self._notice_retry_at:
            return
        self._notice_busy, self._notice_at = True, now
        gen = self._notice_gen

        def done(status: str) -> None:
            if gen != self._notice_gen:
                return                         # an answer to a notice already given up
            self._notice_busy = False
            if status == "sent":
                self._told = told
            else:
                self._notice_retry_at = self._mono() + NOTICE_RETRY

        self.tg.enqueue(text, done=done)

    # ---- for the page ----------------------------------------------------------------------

    def view(self, hidden: set[str] | None = None) -> dict:
        """What the page shows. hidden is None normally. In private mode it is the set of symbols the
        page must not show, and then only symbols that are open and shown appear anywhere here:
        an alert of a position that is hidden, or was and has closed, never shows."""
        private = hidden is not None
        hidden = hidden or set()
        now, now_ms = self._mono(), self._clock() * 1000.0
        with self._lock:
            quotes, feed = dict(self._quotes), list(self._feed)
            blind = {**{s: "stop and target not known" for s in self._unread}, **self._blind}
        l1 = {}
        for sym, v in quotes.items():
            if sym in hidden:
                continue
            read_age = now - v["read_at"]
            row = {k: v[k] for k in ("bid", "ask", "bid_size", "ask_size", "last", "last_size", "volume")}
            row.update(source="schwab", read_age_s=round(read_age, 1),
                       trade_age_s=None if v["trade_ms"] is None else round(max(0.0, (now_ms - v["trade_ms"]) / 1000.0), 1),
                       quote_age_s=None if v["quote_ms"] is None else round(max(0.0, (now_ms - v["quote_ms"]) / 1000.0), 1),
                       delayed=not v["realtime"], stale=read_age > L1_STALE)
            tick = self.relay.live(sym) if self.relay is not None else None
            if tick and tick.get("last") is not None:
                # The relay knows the last trade, its size and the day volume; the bid and ask stay Schwab's.
                row.update(last=tick["last"], last_size=tick.get("size"), source="scanner", tick_age_s=tick["age_s"],
                           volume=tick["volume"] if tick.get("volume") is not None else row["volume"])
            l1[sym] = row
        h = self.engine.health()
        h["symbols"] = [s for s in h["symbols"] if s not in hidden]
        h["keys"] = {s: k for s, k in h["keys"].items() if s not in hidden}
        h["prices"] = {s: v for s, v in h["prices"].items() if s not in hidden}
        h["muted"] = [k for k in h["muted"] if k.split("|")[0] not in hidden]
        h["blind"] = {s: why for s, why in blind.items() if s not in hidden}
        shown = set(h["symbols"])
        shown_keys = set(h["keys"].values())
        ok = (lambda s: s in shown) if private else (lambda s: True)
        # An alert belongs to one position (its key): an old hidden position's alert must not show
        # because the same symbol is open again.
        ok_alert = (lambda a: a.get("key") in shown_keys) if private else (lambda a: True)
        relay = self.relay.status() if self.relay is not None else {"configured": False}
        for k in ("symbols", "refused"):
            if isinstance(relay.get(k), dict):
                relay[k] = {s: v for s, v in relay[k].items() if ok(s)}
        return {"health": h, "l1": l1,
                "alerts": [{k: a.get(k) for k in ("id", "at", "symbol", "rule", "text", "price", "level", "source", "delivery", "early", "note")}
                           for a in reversed(feed) if ok_alert(a)][:40],
                "settings": self.shown_settings(shown_keys if private else None),
                "telegram": self.tg.status(), "relay": relay}

    def shown_settings(self, shown_keys: set[str] | None = None) -> dict:
        """The settings as the page may see them: in private mode only the mutes of positions that
        are open and shown (shown_keys), so a hidden or closed position's key never appears."""
        s = self.engine.settings
        if shown_keys is None:
            return s
        return {**s, "muted": [k for k in s["muted"] if k in shown_keys]}

    def shown_keys(self, hidden: set[str] | None) -> set[str] | None:
        if hidden is None:
            return None
        return {k for s, k in self.engine.health()["keys"].items() if s not in hidden}

