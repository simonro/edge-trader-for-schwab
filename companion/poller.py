"""The one background poller. REST only (Schwab allows one streamer per user; another app may own it).

Request schedule, per minute (Schwab allows about 120 for everything, shared with any other app
using the same Schwab login):
    account + positions   every 5 s   12
    orders entered today  every 5 s   12
    orders, 59-day sweep  every 30 s   4   (status WORKING + PENDING_ACTIVATION: older
                                            GTC orders; an unfiltered 59-day query times out)
    transactions today    every 10 s   6
    quotes (batched)      every 3 s   20   (open positions, working orders and the symbols the
                                            charts show, one request)
    transactions, 3 days  every 10 min     (late corrections to earlier sessions)
    order_details         as needed        (orders that drop out of the working set)
    price_history         0 to 4           (chart candles, optional watch and charts packages: only
                                            while under 58 requests in the minute (67 for the first
                                            read of a chart on screen), shed first; on
                                            its own thread with its own read-only client, so a slow
                                            read never holds up the polls above)
                                     ----
                                     ~54
    ticket quotes (outside this limiter) every 5 s while a ticket window has focus, else every
    30 s: up to ~12 more. Order actions are on top, at most one at a time.
Enforced, not just scheduled: every request goes through one limiter (MAX_PER_MIN),
schwabdev's internal retries are disabled (companion/schwab.py), and a 429 pauses
ALL companion requests. Each endpoint keeps its own last-success time.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from . import schwab
from .orders import TERMINAL, pending_orders, terminal_ids
from .pnl import ET, fills_from_transactions, session_day
from .store import Store, now_iso
from .view import build_state, ticket_pnl

log = logging.getLogger("companion.poller")

LOOKBACK_DAYS = 60         # transaction history for FIFO basis of carried positions
TXN_CAP = 3000             # Schwab's max transactions per response
ORDER_SWEEP_DAYS = 59      # orders endpoint accepts at most ~60 days
SWEEP_STATUSES = ("WORKING", "PENDING_ACTIVATION")
MAX_PER_MIN = 70           # hard ceiling for this app, leaves room for other apps on the same login
HISTORY_HEADROOM = 12      # chart candles are asked only while this many requests of the minute are unused
HISTORY_FIRST = 3          # ... and this many for a chart on screen that has no candles at all yet
HISTORY_EVERY = 2.0        # seconds between two chart reads at the very least
HISTORY_LIMITED = 300.0    # after any 429: no chart reads for this long
QUOTE_SYMBOLS = 200        # symbols in the one batched quote read
DETAILS_PER_SWEEP = 3
# GTC exits of an earlier day (see _gtc_due). Read again slowly: each read is out of the minute's budget.
NEW_GTC_PER_SWEEP = 8      # not read yet since the start: these do not wait in line
GTC_PER_SWEEP = 4
GTC_EVERY = 90.0           # a held symbol's, while nothing happens
GTC_STALE = 270.0          # not read for this long: its position shows protection UNKNOWN
GTC_DAYS = 185             # how far back the saved ones are looked up: Schwab lets a GTC order work about 180 days
GONE_AFTER = 300.0         # "no such order" for this long before a saved one is let go
RECHECK_AFTER = 10.0       # seconds after an action on the symbol until a read is sure to show its result

INTERVALS = {"account": 5, "orders_today": 5, "orders_sweep": 30, "transactions": 10,
             "quotes": 3, "corrections": 600, "hours": 1800}


def _retry_after(value: str | None) -> float:
    if not value:
        return 30.0
    try:
        return max(1.0, float(value))
    except ValueError:
        try:
            return max(1.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError):
            return 30.0


class Poller:
    def __init__(self, store: Store | None = None):
        self.store = store or Store()
        self.client = None
        self.account_hash: str | None = None
        self.linked: list[dict] = []      # the login's accounts, for the header menu (never sent whole to the page)
        self.linked_count = 0             # linked accounts: the header names the account only when there are several
        self._fatal_account_error: bool = False
        self.account: dict | None = None
        self.orders_today: dict[int, dict] = {}
        self.orders_sweep: dict[int, dict] = {}
        self.orders_followed: dict[int, dict] = {}   # final state of vanished orders
        self.followed_at: dict[int, float] = {}      # when each followed order was last asked
        self.followed_ok: dict[int, float] = {}      # ... and when it last answered
        self.follow_fails: dict[int, int] = {}       # failed reads in a row
        self.follow_gone: dict[int, tuple[int, float]] = {}      # "no such order" answers in a row, since when
        self.gtc_open: dict[int, dict] = self._gtc_saved()       # orders with an unfinished GTC part, last copy
        self.spread_follow: list[int] = []           # companion spread orders to ask about (private)
        self.quotes: dict = {}
        self.trail_best: dict[int, float] = {}   # trailing stop order id -> best price seen
        self.hours: dict = {}       # today's and the next regular session (Schwab, holidays and early closes)
        self.trader = None   # set by the app; the poller never sends orders (Auto B/E hands its one move to it)
        # Optional observer (companion/watch): called with each rebuilt state, the raw quotes and what is
        # fresh. It reads; it gets no client and no trader, and its errors never break the rebuild.
        self.watch = None
        # Optional, lowest priority (companion/watch chart): (want, done). want() names a symbol and the
        # price_history arguments, or None; done(symbol, json or None) takes the answer. One request at
        # a time, only with budget to spare, shed first: it never takes a slot the core polls need.
        self.watch_history = None
        # Optional: () -> True while a chart on screen still has no candles from Schwab (its first read may
        # use the last of the budget: a ticket being filled in would otherwise keep the chart empty).
        self.watch_history_first = None
        self._next_history = 0.0
        self._hclient = None         # the history thread's own read-only client
        self._hthread: threading.Thread | None = None
        # Optional (companion/charts): () -> symbols a chart shows. They ride the batched quote read
        # (no extra request) and are kept out of the evidence store.
        self.extra_quotes = None
        self._chart_only: set[str] = set()
        self._no_extra_until = 0.0       # after a quote read with extra symbols failed: core symbols only
        # The last quote read that was really sent: (when, the symbols it asked for). With nothing to
        # quote no request goes out, and self.quotes then holds an OLD answer: nobody may take it for new.
        self.quotes_read: tuple[float, frozenset] | None = None
        # Every order id ever seen finished. Schwab's WORKING sweep can return a frozen
        # stand-alone copy of an order that actually filled inside an OCO.
        self.terminal: set[int] = terminal_ids(self.store.all_orders())
        self._recent_filled_orders: dict[int, tuple[float, dict]] = {}  # oid -> (seen_mono, order) for 60s
        self.history_complete = False
        self.fresh: dict[str, dict] = {k: {"ok_at": None, "error": None, "interval": v}
                                       for k, v in INTERVALS.items()}
        self.fresh["backfill"] = {"ok_at": None, "error": None, "interval": None}
        self.state: dict = {"booting": True, "status": "starting"}
        self.status = "starting"
        self.last_rebuild: str | None = None
        self._next = {k: 0.0 for k in INTERVALS}
        self._sent: deque[float] = deque()
        self._sent_lock = threading.Lock()       # the request window is shared by three kinds of thread
        self._cooldown_until = 0.0
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ---- lifecycle -----------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="schwab-poller", daemon=True)
        self._thread.start()
        self._hthread = threading.Thread(target=self._history_loop, name="schwab-history", daemon=True)
        self._hthread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> dict:
        with self._lock:
            return self.state

    # ---- requests --------------------------------------------------------

    def _throttle(self) -> None:
        """Block until a request fits under MAX_PER_MIN and any 429 cooldown is over."""
        while not self._stop.is_set():
            with self._sent_lock:
                now = time.monotonic()
                while self._sent and now - self._sent[0] > 60:
                    self._sent.popleft()
                wait = max(self._cooldown_until - now,
                           (self._sent[0] + 60 - now) if len(self._sent) >= MAX_PER_MIN else 0)
                if wait <= 0:
                    self._sent.append(now)
                    return
            self._stop.wait(min(wait, 1.0))

    def _used(self) -> int:
        """Requests sent in the last minute, by every thread."""
        with self._sent_lock:
            now = time.monotonic()
            return sum(1 for t in self._sent if now - t <= 60)

    def note_external_request(self, retry_after=None) -> None:
        """Order traffic from the trader: counted in the same per-minute window (without blocking
        an order), and a 429 on it pauses the poller's own requests."""
        with self._sent_lock:
            self._sent.append(time.monotonic())
        if retry_after is not None:
            self._cooldown_until = time.monotonic() + _retry_after(str(retry_after))

    def cooldown_left(self) -> float:
        return max(0.0, self._cooldown_until - time.monotonic())

    def _call(self, name: str, fn):
        """One HTTP request. Returns parsed JSON, or None on any failure (never raises)."""
        self._throttle()
        started = now_iso()
        fr = self.fresh.setdefault(name, {"ok_at": None, "error": None, "interval": None})
        try:
            r = fn()
            if r.status_code == 429:
                wait = _retry_after(r.headers.get("Retry-After"))
                self._cooldown_until = time.monotonic() + wait
                fr["error"] = f"rate limited, all requests paused {wait:.0f}s"
                self.store.log_request(name, started, False, 429, r.text[:300])
                return None
            if r.status_code != 200:
                fr["error"] = f"HTTP {r.status_code}"
                self.store.log_request(name, started, False, r.status_code, r.text[:300])
                return None
            data = r.json() if r.content else None
        except Exception as e:  # network, auth, permission, bad JSON
            fr["error"] = repr(e)[:200]
            self.store.log_request(name, started, False, None, repr(e)[:300])
            log.warning("%s failed: %r", name, e)
            return None
        return data            # a read that worked is not logged: only failures are worth a row

    def _ok(self, name: str) -> None:
        """Mark an endpoint fresh only after its data was validated and stored."""
        self.fresh[name]["ok_at"] = now_iso()
        self.fresh[name]["error"] = None

    def _connect(self) -> bool:
        try:
            client = schwab.make_client()
        except Exception as e:
            self.status = f"auth: {e}"
            return False
        self.client = client
        accts = self._call("account", lambda: client.linked_accounts())
        if not accts or not isinstance(accts, list):
            self.client = None   # retry discovery next time; never poll without an account
            self.status = "could not list linked accounts"
            return False
        self.linked = [a for a in accts if isinstance(a, dict)]   # the header menu lists these (last 4 only)
        if not schwab.configured_account() and not (isinstance(accts[0], dict) and accts[0].get("hashValue")):
            self.client = None   # a bad answer, not a setting: retry discovery next time
            self.status = "could not list linked accounts"
            return False
        if len(accts) > 1 and not schwab.configured_account():
            log.warning("%d linked accounts: the companion uses the first one (set SCHWAB_ACCOUNT in .env to pick)", len(accts))
        try:
            chosen = schwab.select_account(accts)
        except ValueError as e:
            self.client = None
            self._fatal_account_error = True
            self.status = f"account: {e}"
            return False
        h = chosen["hashValue"]
        err = self.store.check_or_bind_account(h, str(chosen.get("accountNumber") or ""))
        if err:
            self.client = None
            self._fatal_account_error = True
            self.status = err
            return False
        self.account_hash = h
        self.linked_count = len(accts)
        if self.trader is not None:
            self.trader.expected_hash = self.account_hash      # orders only to the account shown
        return True

    def _fetch_transactions(self, name: str, start: datetime, end: datetime) -> bool:
        """Store all TRADE transactions in [start, end); halve a range that hits the cap."""
        data = self._call(name, lambda: self.client.transactions(self.account_hash, start, end, "TRADE"))
        if data is None or not isinstance(data, list):
            return False
        if len(data) >= TXN_CAP and end - start > timedelta(hours=1):
            mid = start + (end - start) / 2
            return self._fetch_transactions(name, start, mid) and self._fetch_transactions(name, mid, end)
        self.store.save_transactions(data)
        return True

    def _backfill(self) -> bool:
        end = datetime.now(timezone.utc)
        t0 = end - timedelta(days=LOOKBACK_DAYS)
        while t0 < end and not self._stop.is_set():
            t1 = min(t0 + timedelta(days=10), end)
            if not self._fetch_transactions("backfill", t0, t1):
                self.fresh["backfill"]["error"] = "backfill incomplete, retrying"
                return False
            t0 = t1
        self._ok("backfill")
        return True

    def _session_start_utc(self) -> datetime:
        # Futures session for "today" opened at 18:00 ET yesterday; equities are inside it.
        et_midnight = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
        return (et_midnight - timedelta(hours=6)).astimezone(timezone.utc)

    def _poll(self, name: str) -> bool:
        h = self.account_hash
        now = datetime.now(timezone.utc)
        if name == "account":
            data = self._call(name, lambda: self.client.account_details(h, fields="positions"))
            if not isinstance(data, dict) or "securitiesAccount" not in data:
                return False
            self.account = data
            self.store.save_positions(data)
            self._record_prev_session(data)
        elif name == "orders_today":
            data = self._call(name, lambda: self.client.account_orders(h, self._session_start_utc(), now))
            if not isinstance(data, list):
                return False
            self.store.save_orders(data)
            self.terminal |= terminal_ids(data)
            self.orders_today = {o["orderId"]: o for o in data}
            self._gtc_update(data)
            self._follow(self._gtc_due(touched_only=True))
        elif name == "orders_sweep":
            self._sweep_at = time.monotonic()
            found: dict[int, dict] = {}
            for status in SWEEP_STATUSES:
                data = self._call(name, lambda st=status: self.client.account_orders(
                    h, now - timedelta(days=ORDER_SWEEP_DAYS), now, status=st))
                if not isinstance(data, list):
                    return False
                found.update({o["orderId"]: o for o in data})
            self.store.save_orders(list(found.values()))
            self.terminal |= terminal_ids(list(found.values()))
            vanished = [oid for oid in self.orders_sweep
                        if oid not in found and oid not in self.orders_today]
            self.orders_sweep = found
            # Orders followed earlier while still live are asked again, oldest first, so a stop that
            # was cancelled later never keeps counting as protection.
            self._gtc_update([*found.values(), *self.orders_today.values()])
            gtc = self._gtc_due()
            stale = sorted((oid for oid in self.orders_followed if oid not in found and oid not in self.orders_today
                            and oid not in self.gtc_open),
                           key=lambda o: self.followed_at.get(o, 0.0))      # least recently asked first
            # A companion spread's own orders come first: their final fills settle the spread.
            spread = [o for o in self.spread_follow if o not in found and o not in self.orders_today]
            self._follow(list(dict.fromkeys(gtc + (spread + vanished + stale)[:DETAILS_PER_SWEEP])))
        elif name == "transactions":
            if not self._fetch_transactions(name, self._session_start_utc() - timedelta(hours=1), now):
                return False
        elif name == "hours":
            if not self._fetch_hours(name, now):
                return False
        elif name == "corrections":
            if not self._fetch_transactions(name, now - timedelta(days=3), now):
                return False
        elif name == "quotes":
            syms = self._quote_symbols()
            if syms:
                data = self._call(name, lambda: self.client.quotes(syms))
                if not isinstance(data, dict):
                    if self._chart_only:
                        # The read carried symbols a chart or a lookup added. Whatever went wrong, the
                        # next reads ask for the positions and orders alone: their quotes come first.
                        self._no_extra_until = time.monotonic() + 30.0
                    return False
                self.quotes = data
                self.quotes_read = (time.monotonic(), frozenset(syms))
                # Symbols only a chart asked for are a picture, not evidence: they are not stored.
                self.store.save_quotes({k: v for k, v in data.items()
                                        if isinstance(v, dict) and k not in self._chart_only and k != "errors"})
        self._ok(name)
        return True

    def _gtc_saved(self) -> dict[int, dict]:
        """The saved orders with an unfinished GTC part: after a restart, a stop that went on working
        overnight is known (and asked about) before any list read has answered."""
        from .trading import _has_open
        since = (datetime.now(timezone.utc) - timedelta(days=GTC_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
        return {o["orderId"]: o for o in self.store.gtc_orders(since) if _has_open(o, gtc=True)}

    def _gtc_update(self, seen: list[dict]) -> None:
        """Keep the list of orders with an unfinished GTC part."""
        from .trading import _has_open
        for o in seen:
            if _has_open(o, gtc=True, known=self.terminal):
                self.gtc_open[o["orderId"]] = o
            else:
                self.gtc_open.pop(o["orderId"], None)

    def _held(self) -> set[str]:
        return {(p.get("instrument") or {}).get("symbol") for p in
                ((self.account or {}).get("securitiesAccount") or {}).get("positions") or []}

    def _gtc_hidden(self) -> list[int]:
        """GTC orders that neither list read returned. They work under a bracket entry that is FILLED
        itself, so a read by status may not list them, and today's read starts too late."""
        return [oid for oid in list(self.gtc_open) if oid not in self.orders_sweep and oid not in self.orders_today]

    def _gtc_due(self, touched_only: bool = False) -> list[int]:
        """Which of those to read now: after an action on their symbol, when never read (a failed read
        waits longer each time), then each again on a slow turn. Held symbols and the longest waiting
        first, so one that cannot be read never keeps the others out."""
        from .trading import order_symbols
        now, held = time.monotonic(), self._held()
        touched = getattr(self.trader, "touched", None) or {}
        due = []
        for oid in self._gtc_hidden():
            syms, asked = order_symbols(self.gtc_open.get(oid) or {}), self.followed_at.get(oid)
            mine = bool(syms & held)
            act = max((touched.get(s, 0.0) for s in syms), default=0.0)
            acted = bool(act) and (asked is None or asked < act + RECHECK_AFTER)
            fails = self.follow_fails.get(oid, 0)
            wait = (min(30 * 2 ** fails, 60 if mine else 600) if fails else GTC_EVERY if mine else 300.0) - 5
            if acted or (not touched_only and (asked is None or now - asked >= wait)):
                due.append((not acted, not mine, asked or 0.0, -oid, oid))
        new = sum(1 for d in due if self.followed_at.get(d[-1]) is None)
        return [d[-1] for d in sorted(due)][:max(GTC_PER_SWEEP, min(new, NEW_GTC_PER_SWEEP))]

    def _gtc_unread(self) -> dict[int, set[str]]:
        """GTC orders whose state is not known now: never read since the start, or not for a while.
        Their positions must show protection UNKNOWN, never "no stop" and never an old "full"."""
        from .trading import order_symbols
        now = time.monotonic()
        return {oid: order_symbols(self.gtc_open.get(oid) or {}) for oid in self._gtc_hidden()
                if oid not in self.orders_followed or now - self.followed_ok.get(oid, float("-inf")) > GTC_STALE}

    def _unread_symbols(self) -> set[str]:
        return {s for syms in self._gtc_unread().values() for s in syms}

    def _sweep_due(self) -> bool:
        """An action touched a symbol that has older working orders: read those again right after it, and
        once more when it must be over. Else a stop it cancelled would count as protection until the next sweep."""
        from .trading import order_symbols
        touched = getattr(self.trader, "touched", None) or {}
        at, now = getattr(self, "_sweep_at", None), time.monotonic()
        if at is None or not touched:
            return False
        older = [o for oid, o in self.orders_sweep.items() if oid not in self.orders_today]
        act = max((touched.get(s, 0.0) for o in older for s in order_symbols(o)), default=0.0)
        return bool(act) and any(at < act + s <= now for s in (3.0, RECHECK_AFTER))

    def _mark_unread(self, st: dict) -> None:
        unread = self._gtc_unread()
        never = {s for oid, syms in unread.items() if oid not in self.orders_followed for s in syms}
        stale = {s for oid, syms in unread.items() if oid in self.orders_followed for s in syms}
        for p in st.get("positions") or []:
            if p.get("symbol") in stale or (p.get("symbol") in never and p.get("protection") != "FULL"):
                p["protection"], p["exit_tif"] = "UNKNOWN", "UNKNOWN"

    def _follow(self, order_ids: list[int]) -> None:
        """Orders that left the working set: fetch their final state, and keep the ones still working (a
        filled entry whose stop or target still works counts as working)."""
        from .trading import _has_open, _nodes
        for oid in order_ids:
            self.followed_at[oid] = time.monotonic()
            data = self._call("order_details", lambda o=oid: self.client.order_details(self.account_hash, o))
            if isinstance(data, dict) and data.get("orderId") == oid:
                self.follow_fails.pop(oid, None)
                self.follow_gone.pop(oid, None)
                self.followed_ok[oid] = time.monotonic()
                self.store.save_orders([data])
                self.terminal |= terminal_ids([data])
                self._gtc_update([data])
                if _has_open(data, known=self.terminal):
                    self.orders_followed[oid] = data
                else:
                    self.orders_followed.pop(oid, None)
                    if any(n.get("status") == "FILLED" or float(n.get("filledQuantity") or 0) > 0 for n in _nodes([data])):
                        self._recent_filled_orders[oid] = (time.monotonic(), data)
                continue
            self.follow_fails[oid] = self.follow_fails.get(oid, 0) + 1
            # "No such order" (404, or 400 for an id of another account), every time, for minutes: let it go.
            # Anything else (an outage, a rate limit) proves nothing and starts this count over.
            if self.fresh["order_details"]["error"] not in ("HTTP 404", "HTTP 400"):
                self.follow_gone.pop(oid, None)
                continue
            n, first = self.follow_gone.get(oid, (0, time.monotonic()))
            self.follow_gone[oid] = (n + 1, first)
            if n + 1 >= 3 and time.monotonic() - first >= GONE_AFTER:
                log.warning("order %s: Schwab does not know it (asked %d times), no longer followed", oid, n + 1)
                self.gtc_open.pop(oid, None)
                self.orders_followed.pop(oid, None)
                self.follow_gone.pop(oid, None)

    def _record_prev_session(self, data: dict) -> None:
        day = session_day(datetime.now(timezone.utc), "EQUITY").isoformat()
        rows: dict[str, tuple[float, float | None]] = {}
        for p in (data.get("securitiesAccount") or {}).get("positions") or []:
            sym = (p.get("instrument") or {}).get("symbol")
            prev = float(p.get("previousSessionLongQuantity") or 0) - float(p.get("previousSessionShortQuantity") or 0)
            if not sym or abs(prev) < 1e-9:
                continue
            qty = float(p.get("longQuantity") or 0) - float(p.get("shortQuantity") or 0)
            untouched = abs(qty - prev) < 1e-9 and not float(p.get("currentDayCost") or 0)
            # Schwab's average describes yesterday's inventory only while nothing traded today.
            rows[sym] = (prev, float(p["averagePrice"]) if untouched and p.get("averagePrice") else None)
        if rows:
            self.store.save_prev_session(day, rows)

    def _quote_symbols(self) -> list[str]:
        syms: set[str] = set()
        acct = (self.account or {}).get("securitiesAccount") or {}
        for p in acct.get("positions") or []:
            s = (p.get("instrument") or {}).get("symbol")
            if s:
                syms.add(s)
        for o in self._merged_orders():
            if o.get("status") in TERMINAL or o.get("orderId") in self.terminal:
                continue
            for leg in o.get("orderLegCollection") or []:
                syms.add(leg["instrument"]["symbol"])
            for ch in o.get("childOrderStrategies") or []:
                for leg in ch.get("orderLegCollection") or []:
                    syms.add(leg["instrument"]["symbol"])
        core = sorted(syms)[:QUOTE_SYMBOLS]
        extra: list[str] = []
        if self.extra_quotes is not None and time.monotonic() >= getattr(self, "_no_extra_until", 0.0):
            try:
                extra = [s for s in self.extra_quotes() if isinstance(s, str) and s not in syms]
            except Exception:
                log.exception("chart quote symbols failed")
        extra = extra[:max(0, QUOTE_SYMBOLS - len(core))]
        self._chart_only = set(extra)
        return core + extra

    def _merged_orders(self) -> list[dict]:
        merged = dict(self.orders_followed)
        merged.update(self.orders_sweep)
        merged.update(self.orders_today)   # the 5 s call is fresher
        return list(merged.values())

    def order_snapshot(self) -> list[dict]:
        """What an order action starts from: the merged orders plus the last copy of GTC orders that could
        not be read. The trader reads those again itself and sends nothing when it cannot either."""
        known = dict(self.gtc_open)          # one copy: the poller thread changes it meanwhile
        merged = {oid: known[oid] for oid in self._gtc_hidden() if oid in known}
        merged.update({o["orderId"]: o for o in self._merged_orders()})
        return list(merged.values())

    def _fresh(self, name: str) -> bool:
        """Last call succeeded and is younger than 3 polling intervals."""
        f = self.fresh[name]
        if f["error"] or not f["ok_at"]:
            return False
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(f["ok_at"])).total_seconds()
        return age <= f["interval"] * 3

    def _regular_session(self) -> bool:
        """Inside today's regular session: Schwab's own hours when known (holidays, early closes),
        else the plain 9:30 to 16:00 weekday rule. Same answer the trader's order checks get."""
        from .trading import market_open
        return market_open()

    def _fetch_hours(self, name: str, now: datetime) -> bool:
        """Today's regular session and the next one that has not ended (up to a week ahead, so a
        weekend or holiday costs a few calls every 30 min)."""
        today = now.astimezone(ET).date()
        out: dict = {"today": None, "next": None}
        for i in range(7):
            d = today + timedelta(days=i)
            data = self._call(name, lambda d=d: self.client.market_hours(["equity"], date=d.isoformat()))
            if not isinstance(data, dict):
                return False
            eq = next(iter((data.get("equity") or {}).values()), None)
            if not isinstance(eq, dict) or not isinstance(eq.get("isOpen"), bool):
                return False                 # an answer without isOpen is not a holiday: keep what we had
            reg = (eq.get("sessionHours") or {}).get("regularMarket") or []
            if eq["isOpen"] and not (reg and reg[0].get("start") and reg[-1].get("end")):
                return False                 # open, but no session times: unreadable, not closed
            if eq["isOpen"]:
                try:
                    o, c = datetime.fromisoformat(reg[0]["start"]), datetime.fromisoformat(reg[-1]["end"])
                except (TypeError, ValueError):
                    return False
                if o.tzinfo is None or c.tzinfo is None:
                    return False             # a time without its offset is unreadable
            sess = {"date": d.isoformat(), "open": reg[0]["start"], "close": reg[-1]["end"]} if eq["isOpen"] else None
            if i == 0:
                out["today"] = sess
                from .trading import set_market_hours
                set_market_hours(today.isoformat(), sess)   # the order checks get today even if the next-day read fails
            if sess and datetime.fromisoformat(sess["close"]) > now:
                out["next"] = sess
                break
        self.hours = out
        return True

    def _orders_fresh(self) -> bool:
        return self._fresh("orders_today") and self._fresh("orders_sweep")

    # ---- loop ------------------------------------------------------------

    def _rebuild(self) -> None:
        since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
        day = session_day(datetime.now(timezone.utc), "EQUITY").isoformat()
        txns = self.store.transactions_since(since)
        st = build_state(account=self.account, orders=self._merged_orders(),
                         txns=txns, quotes=self.quotes,
                         prev_session=self.store.load_prev_session(day),
                         freshness=self.fresh, history_complete=self.history_complete,
                         orders_fresh=self._orders_fresh(), auth_hours_left=schwab.auth_hours_left(),
                         known_terminal=self.terminal)
        self._mark_unread(st)
        self.last_rebuild = now_iso()
        if self.linked_count < 2:
            st["account"] = None          # one account: nothing to tell apart, and no digits on screen
        st["status"] = self.status
        st["last_rebuild"] = self.last_rebuild
        st["market_hours"] = self.hours
        if st.get("summary") and not self._fresh("transactions"):
            st["summary"]["realized"]["complete"] = False
            st["summary"]["realized"]["stale"] = True
        if self.trader is not None:
            today = list(self.orders_today.values())
            self.trader.reconcile(today)
            positions = {}
            for p in ((self.account or {}).get("securitiesAccount") or {}).get("positions") or []:
                sym = (p.get("instrument") or {}).get("symbol")
                if sym:
                    positions[sym] = float(p.get("longQuantity") or 0) - float(p.get("shortQuantity") or 0)
            if self.trader.spreads:
                # Companion spreads: persist fills, judge each one against the account, show them.
                fresh = self._orders_fresh() and self._fresh("account") and self.account is not None
                merged = self._merged_orders()
                st["spreads"] = [self.trader.spreads.view(sp) for sp in self.trader.spreads.reconcile(
                                     merged, positions if fresh else None, datetime.now(ET).date(), fresh,
                                     observation=(self.fresh["account"]["ok_at"],
                                                  self.fresh["orders_sweep"]["ok_at"]))]
                self.spread_follow = self.trader.spreads.to_follow(merged)
                st["spreads"] = self.trader.spreads.watch_stops(st["spreads"], self.quotes, self._regular_session())
                midnight = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
                st["spreads_closed"] = [self.trader.spreads.view(sp) for sp in self.trader.spreads.closed_since(
                    midnight.astimezone(timezone.utc).isoformat())]
                # The journal keys a spread's entry on its own fills (open workbench and Closed today row).
                self.trader.spreads.attach_fill_ids(st["spreads"] + st["spreads_closed"])
                try:        # verticals opened in thinkorswim: one row each on the page, nothing reserved
                    st["outside_spreads"] = self.trader.spreads.outside(merged, st.get("positions") or [],
                                                                        datetime.now(ET).date())
                except Exception:
                    log.exception("recognizing outside spreads failed")
                    st["outside_spreads"] = []
            st["trading"] = self.trader.status()
            st["brackets"] = self.trader.brackets(
                today, pending_orders(self._merged_orders(), self.terminal), positions,
                self._orders_fresh() and self._fresh("account"), self._unread_symbols())
            ticket_pnl(st["brackets"], st.get("positions") or [], st.get("closed") or [])
            self._add_r_and_log(st, today, txns)
            self._auto_be(st)
            self._rest_rebuild(st)
            self._max_loss(st)
        self._trail_estimates(st)
        if self.watch is not None:
            try:
                self.watch(st, self.quotes, {"account": self._fresh("account"), "orders": self._orders_fresh(),
                                             "quotes": self._fresh("quotes"), "regular": self._regular_session()})
            except Exception:
                log.exception("watch observer failed")
        with self._lock:
            self.state = st

    def _trail_estimates(self, st: dict) -> None:
        """Where each Schwab trailing stop sits now. Schwab's own stop price when it reports one;
        otherwise the best mark seen since we first saw the order, minus the offset. Seen from
        polls only, so the estimate never runs ahead of the real stop (it can lag behind it)."""
        from decimal import Decimal
        from .bracket import ticks_for, trail_level
        live_ids = set()
        for p in st.get("positions") or []:
            t = p.get("trail")
            if not t:
                continue
            live_ids.add(t["order_id"])
            raw = (self.quotes.get(p["symbol"]) or {}).get("quote") or {}
            px = {"MARK": raw.get("mark") or raw.get("lastPrice"), "LAST": raw.get("lastPrice"),
                  "BID": raw.get("bidPrice"), "ASK": raw.get("askPrice")}.get((t.get("basis") or "MARK").upper())
            # A quote from before the order was entered could be a better price the trail never
            # saw: only quotes stamped after entry count.
            qt = raw.get("tradeTime") if (t.get("basis") or "MARK").upper() == "LAST" else raw.get("quoteTime")
            try:
                entered = datetime.strptime(t.get("entered") or "", "%Y-%m-%dT%H:%M:%S%z").timestamp() * 1000
            except ValueError:
                entered = None
            if entered is None or not qt or qt < entered:
                px = None
            best = self.trail_best.get(t["order_id"])
            if px:
                better = best is None or (px > best if p["side"] == "LONG" else px < best)
                best = px if better else best
                self.trail_best[t["order_id"]] = best
            if t.get("schwab_stop") is not None:
                t.update({"level": t["schwab_stop"], "estimated": False, "best": best})
            elif best and t.get("offset") and t.get("whole"):
                spec = {"offset": Decimal(str(t["offset"])), "link": t.get("link") or "VALUE"}
                pen = ((self.quotes.get(p["symbol"]) or {}).get("reference") or {}).get("isPennyPilot")
                tk = ticks_for(p.get("asset_type"), p.get("underlying"), pen if isinstance(pen, bool) else None)
                lvl = float(trail_level(Decimal(str(best)), spec, p["side"], tk))
                t.update({"level": lvl, "estimated": True, "best": best})
                p["stop_price"] = lvl          # ruler and P&L at stop use the estimate, flagged
                if p.get("avg_price"):
                    d = 1 if p["side"] == "LONG" else -1
                    p["pnl_at_stop"] = (lvl - p["avg_price"]) * p["qty"] * d * (p.get("multiplier") or 1)
        for oid in list(self.trail_best):
            if oid not in live_ids:
                del self.trail_best[oid]

    def _auto_be(self, st: dict) -> None:
        """Tickets sent with Auto B/E: show where each one fires, and when the mark touches +1R
        (frozen R of the ticket that opened the position) claim it and hand the one stop move to the
        trader in its own thread. The poller itself never waits on an order."""
        from .trading import market_open
        live = (self._fresh("quotes") and self._fresh("account") and self._fresh("transactions")
                and self._orders_fresh() and market_open())
        now_ms = time.time() * 1000
        store = self.trader.store
        today = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        if getattr(self, "_be_day", None) != today:
            for tid in store.expire_auto_be(today.isoformat()):
                log.info("Auto B/E of ticket %s expired: its day ended", tid)
            self._be_day = today
        if not getattr(self, "_be_recovered", False):     # the app stopped in the middle of a move
            for tid, sym in store.auto_be_sending():
                text = "the app stopped while moving the stop to break-even: it MAY have moved. Check thinkorswim."
                if store.set_auto_be(tid, "FAILED", text, only_from="SENDING"):
                    store.log_action("auto_be", sym, None, "FAILED", text)
            self._be_recovered = True         # only now: a busy file is tried again on the next turn
        for p in st.get("positions") or []:
            r = p.get("r")
            ab = self.trader.store.auto_be(r["ticket_id"]) if r else None
            if not ab:
                continue
            long = p["side"] == "LONG"
            trigger = round(r["entry"] + r["rps"] if long else r["entry"] - r["rps"], 4)
            p["auto_be"] = {"state": ab["state"], "trigger": trigger, "detail": ab["detail"]}
            if ab["state"] != "PENDING" or not live:
                continue
            entry = self.quotes.get(p["symbol"]) or {}
            q = entry.get("quote") or {}
            mark = q.get("mark")
            if entry.get("realtime") is False:
                continue
            try:   # only a real-time quote from after the entry fill and under 15 s old counts
                filled = datetime.strptime(r.get("first_fill") or "", "%Y-%m-%dT%H:%M:%S%z").timestamp() * 1000
            except ValueError:
                continue
            qt = q.get("quoteTime")
            if not mark or not qt or qt < filled or now_ms - qt > 15_000:
                continue
            if mark < trigger - 1e-9 if long else mark > trigger + 1e-9:
                continue
            if not self.trader.store.set_auto_be(r["ticket_id"], "SENDING", f"mark {mark:g} touched +1R {trigger:g}",
                                                 only_from="PENDING"):
                continue
            p["auto_be"]["state"] = "SENDING"
            threading.Thread(target=self.trader.auto_breakeven, name=f"auto-be-{p['symbol']}", daemon=True,
                             args=(r["ticket_id"], p["symbol"], p["side"], r["entry"],
                                   self.order_snapshot(), set(self.terminal))).start()

    def _rest_rebuild(self, st: dict) -> None:
        """"Keep working" partial limits (Simon, 2026-12-21): when Schwab's order list shows one FILLED,
        claim it and hand the one stop + target send to the trader in its own thread. One that ended any
        other way, filled after the session, or was left SENDING by a stopped app becomes SKIPPED or
        CHECK here, with nothing sent. Each position carries its latest row today (`rest_rebuild`) so
        the page can say what happens and what happened. Errors never break the rebuild."""
        from .trading import market_open
        store = self.trader.store
        try:
            def mark(row, state, text):
                if store.set_rest_rebuild(row["order_id"], state, text, only_from=row["state"]):
                    store.log_action("rest_rebuild", row["symbol"], row["order_id"], state, text)
            if not getattr(self, "_rest_recovered", False):
                self._rest_recovered = True
                for row in store.rest_rebuilds("SENDING"):      # the app stopped while it was sending
                    mark(row, "CHECK", f"The app stopped while putting the stop back on {row['symbol']}: it MAY have "
                                       "been sent. Check thinkorswim.")
            today = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            rows = store.rest_rebuilds("PENDING")
            live = self._fresh("account") and self._orders_fresh()
            is_open = market_open()
            by_id = {o.get("orderId"): o for o in self._merged_orders()}
            for row in rows:
                oid, sym = row["order_id"], row["symbol"]
                o = by_id.get(oid)
                stt = (o or {}).get("status")
                if row["created"] < today.isoformat():
                    mark(row, "CHECK", f"The Keep working limit on {sym} was not seen filled the day it was sent: "
                                       "no stop was put back. Check that it has a stop.")
                elif stt == "REPLACED":
                    mark(row, "CHECK", f"The Keep working limit on {sym} was changed outside the app: its stop will "
                                       f"NOT come back by itself. {sym} has NO STOP: set one.")
                elif stt in TERMINAL and stt != "FILLED":
                    mark(row, "SKIPPED", f"The Keep working limit on {sym} ended {stt}: no stop was put back.")
                elif stt == "FILLED" and not is_open:
                    mark(row, "CHECK", f"The Keep working limit on {sym} filled at the close: the stop was NOT put "
                                       f"back. {sym} has NO STOP: set one.")
                elif stt == "FILLED" and live:
                    if store.set_rest_rebuild(oid, "SENDING", "limit filled", only_from="PENDING"):
                        threading.Thread(target=self.trader.rest_rebuild, name=f"rest-rebuild-{sym}", daemon=True,
                                         args=(oid, self.order_snapshot(), set(self.terminal))).start()
            latest = {r["symbol"]: r for r in store.rest_rebuilds(since=today.isoformat())}
            for p in st.get("positions") or []:
                r = latest.get(p["symbol"])
                if r:
                    p["rest_rebuild"] = {"state": r["state"], "stop": r["stop"], "target": r["target"],
                                         "detail": r["detail"], "order_id": r["order_id"]}
        except Exception:
            log.exception("rest rebuild check failed")

    def _max_loss(self, st: dict) -> None:
        """Evaluate intraday stock/ETF MAX_TRADE_LOSS and start one-shot close threads."""
        from .max_loss import RECENT_FILL_MS, configured_limit, recent_filled_equity_symbols, today_et
        from .trading import _nodes, market_open
        try:
            mono_now = time.monotonic()
            for oid, (seen_at, _) in list(self._recent_filled_orders.items()):
                if mono_now - seen_at > RECENT_FILL_MS / 1000.0:
                    self._recent_filled_orders.pop(oid, None)
            limit = configured_limit()
            if limit is None:
                if st.get("trading") is not None:
                    st["trading"]["max_loss_paused"] = None
                self.trader.max_loss.clear_breach()
                return
            day = today_et()
            global_pause: str | None = None
            if not market_open():
                global_pause = "market closed"
            elif self.cooldown_left() > 0:
                global_pause = "Schwab 429 pause"
            elif not self._fresh("quotes"):
                global_pause = "quotes stale"
            elif not self._fresh("account"):
                global_pause = "account data stale"
            elif not self._orders_fresh():
                global_pause = "order data stale"
            elif not self._fresh("transactions"):
                global_pause = "fill history stale"
            if st.get("trading") is not None:
                st["trading"]["max_loss_paused"] = global_pause
            if global_pause:
                self.trader.max_loss.clear_breach()
            now_ms = time.time() * 1000
            snap_by_id = {o["orderId"]: o for o in self.order_snapshot() if o.get("orderId") is not None}
            recent_items = list(self._recent_filled_orders.items())
            for oid, (_, o) in recent_items:
                cur = snap_by_id.get(oid)
                if cur is None or any(n.get("status") not in TERMINAL for n in _nodes([cur])):
                    snap_by_id[oid] = o
            extra_pending = recent_filled_equity_symbols([o for _, (_, o) in recent_items], now_ms)
            orders_for_ml = list(snap_by_id.values())
            unres = set((st.get("trading") or {}).get("unresolved") or ())
            triggered = self.trader.max_loss.evaluate(
                st, limit, day, global_pause=global_pause, quotes=self.quotes,
                now_ms=now_ms, unresolved=unres, pending_syms=extra_pending)
            for tkey, sym, side in triggered:
                threading.Thread(
                    target=self.trader.auto_max_loss, name=f"max-loss-{sym}", daemon=True,
                    args=(tkey, sym, side, orders_for_ml, set(self.terminal)),
                ).start()
        except Exception:
            log.exception("max loss check failed")

    def _add_r_and_log(self, st: dict, orders_today: list[dict], txns: list[dict]) -> None:
        """Live R on each position (frozen basis from the companion ticket) and a per-symbol
        action log: tickets sent, cancels/closes requested and confirmed, and fills."""
        basis = self.trader.r_basis(orders_today)

        def owns(b: dict, p: dict) -> bool:
            # The ticket's entry fill must be what opened the CURRENT position (same flat-to-flat
            # trade). A later reopen in thinkorswim must not inherit an old trade's R.
            if not (b.get("first_fill") and p.get("opened")):
                return False
            try:
                a = datetime.strptime(b["first_fill"], "%Y-%m-%dT%H:%M:%S%z")
                o = datetime.fromisoformat(p["opened"])
            except ValueError:
                return False
            return abs((a - o).total_seconds()) <= 5

        resets = self.trader.store.r_resets()
        for p in st.get("positions") or []:
            top = basis.get(p["symbol"])
            b = next((c for c in ([top, *top["alts"]] if top else [])
                      if c["side"] == p["side"] and owns(c, p)), None)
            # Add Shares recalculated 1R for this position (same symbol, side and open time).
            rs = resets.get((p["symbol"], p["side"], p.get("opened"))) if p.get("opened") else None
            if rs:
                rps = abs(rs["entry"] - rs["stop"]) if rs["stop"] is not None else 0
                b = ({"side": p["side"], "entry": rs["entry"], "stop": rs["stop"], "rps": rps, "added": True,
                      "ticket_id": (b or {}).get("ticket_id"), "first_fill": (b or {}).get("first_fill") or p["opened"]}
                     if rps > 0 else None)
            if b and p.get("last"):
                direction = 1 if p["side"] == "LONG" else -1
                b = {k: v for k, v in b.items() if k != "alts"}
                p["r"] = {**b, "live_r": (float(p["last"]) - b["entry"]) * direction / b["rps"]}
            else:
                p["r"] = None
        start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        log_by: dict[str, list[dict]] = {}

        def add(sym, when, text, kind):
            log_by.setdefault(sym, []).append({"t": when, "text": text, "kind": kind})

        for t in self.trader.store.tickets_since(start.isoformat()):
            add(t["symbol"], t["created"], f"Ticket {t['side']} {t['qty']} @ {t['limit_price']} "
                f"stop {t['stop']} target {t['target']}: {t['status']}", "ticket")
        for a in self.store.actions_since(start.isoformat()):
            if a["symbol"]:
                kind = "auto B/E" if a["kind"] == "auto_be" else a["kind"].replace("_", " ")
                add(a["symbol"], a["created"], f"{kind} "
                    f"{a['order_id'] or ''}: {a['status']} {a['detail'] or ''}".strip(), "action")
        today = session_day(datetime.now(timezone.utc), "EQUITY")
        for f in fills_from_transactions(txns):
            if f.asset_type != "FUTURE" and f.day == today:
                add(f.symbol, f.time.isoformat(), f"Fill {'bought' if f.qty > 0 else 'sold'} "
                    f"{abs(f.qty):g} @ {f.price:g}", "fill")
        for rows in log_by.values():
            rows.sort(key=lambda r: r["t"])
        st["action_log"] = log_by

    def _run(self) -> None:
        backfill_next = 0.0
        while not self._stop.is_set():
            try:
                if self.client is None:
                    if self._fatal_account_error:
                        self._publish_status()
                        self._stop.wait(60)
                        continue
                    if not self._connect():
                        self._publish_status()
                        self._stop.wait(60 if self._fatal_account_error else 30)
                        continue
                    self.status = "loading 60 days of fills"
                    self._publish_status()

                if not self.history_complete and time.monotonic() >= backfill_next:
                    self.history_complete = self._backfill()
                    backfill_next = time.monotonic() + 60
                self.status = "live" if self.history_complete else "live, fill history incomplete"

                left = schwab.auth_hours_left()
                if left is None or left < schwab.SAFETY_HOURS:
                    # Keep serving cached data, clearly stale; never trigger an interactive login.
                    self.status = ("Schwab login expiring: click Sign in to Schwab (top right) or run login.bat. "
                                   "Edge Trader reconnects by itself, no restart.")
                    self.client = None
                    self._hclient = None
                    self._publish_status()
                    self._stop.wait(60)
                    continue

                changed = False
                self.store.flush_late()
                if self._sweep_due():
                    self._next["orders_sweep"] = 0.0
                for name, every in INTERVALS.items():
                    if time.monotonic() >= self._next[name]:
                        self._next[name] = time.monotonic() + every
                        try:
                            changed |= self._poll(name)
                        except Exception as e:
                            self.fresh[name]["error"] = repr(e)[:200]
                            log.exception("poll %s failed", name)
                if changed:
                    try:
                        self._rebuild()
                    except Exception as e:
                        log.exception("rebuild failed")
                        self.status = f"display not updating: {e!r}"[:200]
                        self._publish_status()
            except Exception as e:   # the thread must never die silently
                log.exception("poller loop error")
                self.status = f"poller error: {e!r}"[:200]
                self._publish_status()
                self._stop.wait(5)
            self._stop.wait(0.5)

    def _history_loop(self) -> None:
        """The charts' own thread: a slow price_history read waits here, never in the core loop."""
        while not self._stop.wait(0.5):
            self._history_step()

    def _history_api(self):
        """A read-only client of this thread's own (the same allowlist as the poller's), made when
        first needed. None when it cannot be made: the charts then simply get no new candles."""
        if self._hclient is None:
            try:
                self._hclient = schwab.make_client()
            except Exception as e:
                log.warning("chart history client not available: %r", e)
        return self._hclient

    def _history_step(self) -> None:
        """At most one price_history read for the charts, and only when the minute has room for it."""
        if self.watch_history is None or self.client is None or time.monotonic() < self._next_history:
            return
        self._next_history = time.monotonic() + HISTORY_EVERY
        try:
            if self.cooldown_left() > 0:
                # Schwab answered 429 to something (a poll, an order, a chart read): the pictures wait
                # for minutes, well beyond the pause every request takes.
                self._next_history = time.monotonic() + HISTORY_LIMITED
                return
            used = self._used() + 1
            if used > MAX_PER_MIN - HISTORY_FIRST:
                return                       # optional work is skipped, never queued
            if used > MAX_PER_MIN - HISTORY_HEADROOM and not (self.watch_history_first and self.watch_history_first()):
                return
            client = self._history_api()
            if client is None:
                return
            want, done = self.watch_history
            ask = want()
            if not ask:
                return
            sym, args = ask
            data = self._call("history", lambda: client.price_history(sym, **args))
            if data is None and str(self.fresh.get("history", {}).get("error") or "").startswith("rate limited"):
                # Schwab said stop (the limit is shared with other apps on this login): the pictures
                # wait for minutes, well beyond the pause every request already takes.
                self._next_history = time.monotonic() + HISTORY_LIMITED
            done(sym, data if isinstance(data, dict) else None)
        except Exception:
            log.exception("chart history step failed")

    def _publish_status(self) -> None:
        with self._lock:
            st = dict(self.state)
            st["status"] = self.status
            if self.status not in ("starting", "loading 60 days of fills"):
                st.pop("booting", None)
            st["auth_hours_left"] = schwab.auth_hours_left()
            st["freshness"] = self.fresh
            st["last_rebuild"] = self.last_rebuild
            self.state = st
