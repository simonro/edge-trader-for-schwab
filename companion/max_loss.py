"""Global per-trade max loss guard for intraday stocks and ETFs (MAX_TRADE_LOSS in .env).

Closes an open intraday stock or ETF at market, once, when its unrealized loss on a fresh
real-time quote hits -MAX_TRADE_LOSS on two distinct quotes at least 1 s apart. Pauses (never
sends) outside regular hours, on stale/delayed/wide/crossed quotes, while fills are catching up,
or when an exit order or manual close just ran. A used trigger never re-arms on the same trade,
and an app stop mid-close recovers to CHECK on startup.
"""
from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from datetime import datetime, timezone

from .bracket import asset_of
from .orders import LIVE, STOP_TYPES
from .pnl import session_day
from .store import Store, now_iso

log = logging.getLogger("companion.max_loss")

MAX_AGE_MS = 15_000.0        # ms a real-time quote may be old (Schwab's quoteTime)
CLOCK_SKEW_MS = 5_000.0      # ms a quote timestamp may sit ahead of the local clock
MAX_SPREAD_FRAC = 0.15       # bid/ask spread above 15% of mark pauses the watch
CONFIRM_GAP_MS = 1_000.0     # ms between the first and confirming breach quote
OBS_STALE_SEC = 10.0         # s without looking before a pending first breach resets
RECENT_FILL_MS = 60_000.0    # ms a followed equity fill pauses the symbol while /transactions catches up
EXIT_HOLDOFF_MS = 30_000.0   # ms a filled stop/market exit or manual close holds off auto-close
LIMIT_HOLDOFF_MS = 15_000.0  # ms a filled limit exit holds off auto-close
NO_TS_HOLDOFF_SEC = 30.0     # s cap on holding off a filled exit that has no timestamp
SEEN_TTL_SEC = 3_600.0       # s before pruning timestamp-less fill tracking entries
_POSITIVE_FILL_RE = re.compile(r"\b(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9]\d*)/")

SCHEMA = """
create table if not exists max_loss (
    trigger_key text primary key, day text, symbol text, side text, opened text,
    state text, detail text, order_id integer, created text, updated text);
"""

_BAD_LIMIT: str | None = None


def limit_config() -> tuple[float | None, str | None]:
    """Parse MAX_TRADE_LOSS as (limit_usd, error_text). Unset/empty/0 returns (None, None)."""
    global _BAD_LIMIT
    raw = os.environ.get("MAX_TRADE_LOSS", "").strip()
    if not raw:
        return None, None
    try:
        val = float(raw)
    except ValueError:
        val = -1.0
    if not math.isfinite(val) or val < 0:
        if raw != _BAD_LIMIT:
            _BAD_LIMIT = raw
            log.warning("ignoring invalid MAX_TRADE_LOSS=%r (expected a positive dollar amount)", raw)
        return None, f"MAX_TRADE_LOSS={raw!r} is not a valid positive number (guard is off)"
    return (val, None) if val > 0 else (None, None)


def configured_limit() -> float | None:
    """Optional global dollar max loss for intraday stocks from MAX_TRADE_LOSS (unset/0 = off)."""
    return limit_config()[0]


def fmt_dollars(v: float) -> str:
    """Format a dollar cap without losing cents (e.g. $5,000 or $125.50)."""
    return f"${v:,.0f}" if float(v).is_integer() else f"${v:,.2f}"


def _parse_dt(v) -> tuple[datetime, float] | None:
    """Parse an ISO-8601 timestamp to (aware_dt, epoch_ms), or None (safe on Windows datetime.min)."""
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("+0000", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ms = dt.timestamp() * 1000
        return (dt, ms) if math.isfinite(ms) and ms > 0 else None
    except (TypeError, ValueError, OSError):
        return None


def epoch_ms(v) -> float | None:
    """Parse an ISO-8601 timestamp to epoch milliseconds, or None."""
    parsed = _parse_dt(v)
    return parsed[1] if parsed else None


def opened_today(opened: str | None, day: str) -> float | None:
    """Epoch ms of `opened` only when it parses cleanly and falls on ET equity session `day`."""
    parsed = _parse_dt(opened)
    if not parsed:
        return None
    return parsed[1] if session_day(parsed[0], "EQUITY").isoformat() == day else None


def stock_open_pnl(side: str, qty: float, avg_price: float, price: float) -> float | None:
    """Unrealized stock P&L at `price`, or None when any input is missing or non-positive."""
    if not all(math.isfinite(x) and x > 0 for x in (qty, avg_price, price)):
        return None
    return (price - avg_price) * qty * (1.0 if side == "LONG" else -1.0)


def max_loss_price(side: str, qty: float, avg_price: float, limit_usd: float) -> float | None:
    """Stock price where unrealized open P&L hits -limit_usd, or None if unreachable (<= 0)."""
    if not all(math.isfinite(x) and x > 0 for x in (qty, avg_price, limit_usd)):
        return None
    px = avg_price - (1.0 if side == "LONG" else -1.0) * (limit_usd / qty)
    return round(px, 4) if px > 0 else None


def fresh_stock_quote(mark, bid, ask, quote_time, realtime, now_ms: float,
                      opened_ms: float | None = None) -> tuple[float | None, float | None, str | None]:
    """Validate a real-time two-sided stock quote; returns (mark, qt_ms, pause_reason)."""
    if realtime is not True:
        return None, None, "delayed quote"
    try:
        qt, mk, b, a = float(quote_time), float(mark), float(bid), float(ask)
    except (TypeError, ValueError):
        return None, None, "no valid quote"
    if not all(math.isfinite(x) and x > 0 for x in (qt, mk, b, a)):
        return None, None, "no valid quote"
    if b > a or (a - b) > mk * MAX_SPREAD_FRAC:
        return None, None, "wide or crossed quote"
    if now_ms - qt > MAX_AGE_MS:
        return None, None, "stale quote"
    if qt - now_ms > CLOCK_SKEW_MS:
        return None, None, "quote clock skew"
    min_tol = 0.01 if b >= 1.0 else 0.0001
    tol = min(0.10, max(min_tol, min(0.05, mk * 0.005), (a - b) * 0.1))
    if mk < b - tol or mk > a + tol:
        return None, None, "mark outside bid/ask"
    if opened_ms is not None and qt < opened_ms:
        return None, None, "waiting for quote after entry"
    return mk, qt, None


def today_et() -> str:
    return session_day(datetime.now(timezone.utc), "EQUITY").isoformat()


def _order_nodes(orders: list[dict]):
    for o in orders:
        yield o
        yield from _order_nodes(o.get("childOrderStrategies") or [])


def _order_fill_times(order: dict) -> list[str]:
    return [e["time"] for a in order.get("orderActivityCollection") or [] if a.get("executionType") == "FILL"
            for e in a.get("executionLegs") or [] if e.get("time")]


def recent_filled_equity_symbols(orders: list[dict], now_ms: float) -> set[str]:
    """Equity symbols with a fill in `orders` within the last 60s (fail-safe pause while /transactions catches up)."""
    syms: set[str] = set()
    for n in _order_nodes(orders):
        if n.get("status") != "FILLED" and float(n.get("filledQuantity") or 0) <= 0:
            continue
        times = [p for t in _order_fill_times(n) if (p := _parse_dt(t))]
        close_p = _parse_dt(n.get("closeTime")) if not times else None
        recent = (any(now_ms - p[1] <= RECENT_FILL_MS for p in times) if times
                  else (now_ms - close_p[1] <= RECENT_FILL_MS if close_p is not None else True))
        if recent:
            for l in n.get("orderLegCollection") or []:
                ins = l.get("instrument") or {}
                if asset_of(ins) == "EQUITY" and ins.get("symbol"):
                    syms.add(ins["symbol"])
    return syms


def recent_exit_order(orders: list[dict], symbol: str, side: str, opened_ms: float | None,
                      now_ms: float, seen_filled: dict[object, float] | None = None,
                      now_mono: float | None = None) -> str | None:
    """Hold off max-loss selling if a stop/market/limit exit for this trade is working or just filled."""
    def is_exit(leg: dict) -> bool:
        if (leg.get("instrument") or {}).get("symbol") != symbol or leg.get("positionEffect") == "OPENING":
            return False
        instr = leg.get("instruction")
        if side == "LONG":
            return instr in ("SELL", "SELL_TO_CLOSE")
        return instr in ("BUY_TO_COVER", "BUY_TO_CLOSE") or (instr == "BUY" and leg.get("positionEffect") == "CLOSING")

    for o in _order_nodes(orders):
        legs = o.get("orderLegCollection") or []
        if not any(is_exit(l) for l in legs):
            continue
        otype = o.get("orderType") or ""
        st = o.get("status") or ""
        filled = float(o.get("filledQuantity") or 0)
        if otype == "MARKET" and st in LIVE | {"PENDING_CANCEL", "PENDING_REPLACE"}:
            return "a market close order is already working"
        if st == "FILLED" or filled > 0:
            ts_vals = [ms for t in _order_fill_times(o) if (ms := epoch_ms(t)) is not None]
            ts_ms = max(ts_vals) if ts_vals else epoch_ms(o.get("closeTime"))
            if ts_ms is not None:
                if opened_ms is not None and ts_ms < opened_ms:
                    continue
                window = EXIT_HOLDOFF_MS if otype in STOP_TYPES | {"MARKET"} else LIMIT_HOLDOFF_MS
                if now_ms - ts_ms <= window:
                    return f"a {otype.lower() or 'close'} exit just filled"
            else:
                key = o.get("orderId") if o.get("orderId") is not None else (symbol, otype, filled, opened_ms)
                if seen_filled is not None and now_mono is not None:
                    first_seen = seen_filled.setdefault(key, now_mono)
                    if now_mono - first_seen > NO_TS_HOLDOFF_SEC:
                        continue
                return f"a {otype.lower() or 'close'} exit already filled"
    return None


def recent_close_action(store: Store, symbol: str, opened_ms: float | None, now_ms: float) -> str | None:
    """Hold off if a manual Close or partial ran moments ago while /accounts may still show old shares."""
    since = datetime.fromtimestamp((now_ms - EXIT_HOLDOFF_MS) / 1000, tz=timezone.utc).isoformat(timespec="milliseconds")
    skip_sending: set[str] = set()
    for a in reversed(store.actions_since(since)):
        if a.get("symbol") != symbol:
            continue
        kind, st = a.get("kind"), a.get("status")
        if kind == "close" and st == "RESOLVED_MANUALLY":
            return None
        if kind not in ("close", "partial"):
            continue
        c_ms = epoch_ms(a.get("created"))
        if opened_ms is not None and c_ms is not None and c_ms < opened_ms:
            continue
        if st in ("SENT", "FILLED", "UNKNOWN"):
            return f"a manual {kind} just ran"
        if st == "SENDING":
            if kind in skip_sending:
                skip_sending.discard(kind)
                continue
            return f"a manual {kind} just ran"
        if st == "REPLACED":
            return f"a manual {kind} was replaced"
        if st in ("RESTING", "CANCELED", "EXPIRED"):
            if _POSITIVE_FILL_RE.search(a.get("detail") or ""):
                return f"a manual {kind} just filled"
            skip_sending.add(kind)
            continue
        if st in ("REJECTED", "RATE_LIMITED", "FLAT", "DONE", "CHECK", "FINAL"):
            skip_sending.add(kind)
            continue
        return f"a manual {kind} just ran"
    return None


class MaxLoss:
    """Per-trade one-shot max-loss state on the companion's SQLite store."""

    _COLS = ("trigger_key", "day", "symbol", "side", "opened", "state", "detail", "order_id", "created", "updated")

    def __init__(self, store: Store):
        self.store = store
        self._backoff_lock = threading.Lock()
        self._backoff: dict[str, tuple[int, float, str]] = {}   # trigger_key -> (fail_tries, not_before_mono, reason)
        self._obs: dict[str, tuple[int, float, float]] = {}     # trigger_key -> (count, last_qt_ms, first_qt_ms)
        self._looked: dict[str, float] = {}                     # trigger_key -> last monotonic observation time
        self._seen_filled_at: dict[object, float] = {}          # key -> first monotonic time seen filled without ts
        day, ts = today_et(), now_iso()
        with store._lock, store._con:
            store._con.executescript(SCHEMA)
            rows = store._con.execute(
                "select trigger_key, symbol, order_id from max_loss where state = 'SENDING'").fetchall()
            for tkey, sym, oid in rows:
                msg = (f"The app stopped while closing {sym} on max loss: it MAY have been sent. "
                       "Check thinkorswim, then Dismiss.")
                store._con.execute(
                    "update max_loss set day = ?, state = 'CHECK', detail = ?, updated = ? "
                    "where trigger_key = ? and state = 'SENDING'", (day, msg, ts, tkey))
                store._con.execute(
                    "insert into actions values (?,?,?,?,?,?)", (ts, "max_loss", sym, oid, "CHECK", msg))

    def get(self, tkey: str) -> dict | None:
        with self.store._lock:
            row = self.store._con.execute(
                f"select {','.join(self._COLS)} from max_loss where trigger_key = ?", (tkey,)).fetchone()
        return dict(zip(self._COLS, row)) if row else None

    def _rows_for_day(self, day: str) -> list[dict]:
        with self.store._lock:
            rows = self.store._con.execute(
                f"select {','.join(self._COLS)} from max_loss where day = ? order by created, rowid",
                (day,)).fetchall()
        return [dict(zip(self._COLS, r)) for r in rows]

    def find(self, tkey: str | None, day: str, rows: list[dict] | None = None) -> dict | None:
        """Exact match for this trade's one-shot record."""
        if not tkey:
            return None
        rows = self._rows_for_day(day) if rows is None else rows
        for r in rows:
            if r["trigger_key"] == tkey:
                return r
        return None

    def confirm_breach(self, tkey: str, qt_ms: float, now_mono: float | None = None) -> bool:
        """Require two distinct quote timestamps at least CONFIRM_GAP_MS apart before firing."""
        with self._backoff_lock:
            now = time.monotonic() if now_mono is None else now_mono
            looked = self._looked.get(tkey, now)
            self._looked[tkey] = now
            n, last_qt, first_qt = self._obs.get(tkey, (0, 0.0, qt_ms))
            if n and now - looked > OBS_STALE_SEC:
                n, last_qt, first_qt = 0, 0.0, qt_ms
            if qt_ms > last_qt:
                n, last_qt = n + 1, qt_ms
            self._obs[tkey] = (n, last_qt, first_qt)
            if n >= 2 and (last_qt - first_qt) >= CONFIRM_GAP_MS:
                self._obs.pop(tkey, None)
                return True
            return False

    def clear_breach(self, tkey: str | None = None) -> None:
        """Reset pending two-quote confirmation for one trade, or all trades when `tkey` is None."""
        with self._backoff_lock:
            if tkey is None:
                self._obs.clear()
                self._looked.clear()
            else:
                self._obs.pop(tkey, None)
                self._looked.pop(tkey, None)

    def pause_reason(self, tkey: str) -> str | None:
        """Active cooldown reason for `tkey`, or None once the backoff window has elapsed."""
        with self._backoff_lock:
            hit = self._backoff.get(tkey)
            if hit and hit[2] and time.monotonic() < hit[1]:
                return hit[2]
            return None

    def holdoff_reason(self, orders: list[dict], symbol: str, side: str,
                       opened_ms: float | None, now_ms: float) -> str | None:
        """Check broker orders and recent local actions for a concurrent/recent exit."""
        now_mono = time.monotonic()
        with self._backoff_lock:
            for old_key, first in list(self._seen_filled_at.items()):
                if now_mono - first > SEEN_TTL_SEC:
                    self._seen_filled_at.pop(old_key, None)
            reason = recent_exit_order(orders, symbol, side, opened_ms, now_ms,
                                       seen_filled=self._seen_filled_at, now_mono=now_mono)
        return reason or recent_close_action(self.store, symbol, opened_ms, now_ms)

    def claim(self, tkey: str, day: str, symbol: str, side: str, opened: str | None, detail: str) -> bool:
        """Atomically claim one max-loss close if not already claimed or cooling down."""
        with self._backoff_lock:
            hit = self._backoff.get(tkey)
            if hit and time.monotonic() < hit[1]:
                return False
        ts = now_iso()
        with self.store._lock, self.store._con:
            cur = self.store._con.execute(
                "insert or ignore into max_loss values (?,?,?,?,?,?,?,?,?,?)",
                (tkey, day, symbol, side, opened, "SENDING", detail[:1000], None, ts, ts))
        return cur.rowcount == 1

    def _delete_sending(self, tkey: str) -> None:
        with self.store._lock, self.store._con:
            self.store._con.execute("delete from max_loss where trigger_key = ? and state = 'SENDING'", (tkey,))

    def _update_state(self, tkey: str, state: str, msg: str, order_id: int | None, ts: str) -> None:
        with self.store._lock, self.store._con:
            self.store._con.execute(
                "update max_loss set state = ?, detail = ?, order_id = coalesce(?, order_id), updated = ? "
                "where trigger_key = ?", (state, msg, order_id, ts, tkey))

    def release(self, tkey: str, reason: str = "", count_failure: bool = True,
                state: str = "RELEASED") -> dict:
        """Release an unsent SENDING claim with backoff; keep watching as long as nothing was sent."""
        with self._backoff_lock:
            self._obs.pop(tkey, None)
            if count_failure:
                tries = self._backoff.get(tkey, (0, 0.0, ""))[0] + 1
                self._backoff[tkey] = (tries, time.monotonic() + min(5.0 * tries, 30.0), reason)
            else:
                wait = 5.0 if state == "HELD_OFF" else 2.0
                self._backoff[tkey] = (0, time.monotonic() + wait, reason)
        self.store.keep_trying(self._delete_sending, tkey)
        return {"ok": False, "state": state, "message": reason}

    def finish(self, tkey: str, symbol: str, state: str, detail: str,
               order_id: int | None = None, ok: bool = False) -> dict:
        """Record the terminal outcome of a claimed max-loss trigger and log it to `actions`."""
        with self._backoff_lock:
            self._backoff.pop(tkey, None)
            self._obs.pop(tkey, None)
            self._looked.pop(tkey, None)
        ts, msg = now_iso(), detail[:1000]
        self.store.keep_trying(self._update_state, tkey, state, msg, order_id, ts)
        self.store.log_action("max_loss", symbol, order_id, state, msg)
        if state != "DONE":
            log.warning("MAX LOSS %s %s: %s", symbol, state, msg)
        return {"ok": ok, "state": state, "order_id": order_id, "message": msg}

    def dismiss(self, tkey: str) -> bool:
        """Dismiss a CHECK/FAILED/SKIPPED alert without touching `resolve_close` or re-arming the key."""
        with self.store._lock, self.store._con:
            cur = self.store._con.execute(
                "update max_loss set state = 'DISMISSED', updated = ? "
                "where trigger_key = ? and state in ('CHECK', 'FAILED', 'SKIPPED')", (now_iso(), tkey))
        return cur.rowcount == 1

    def resolve_checks(self, symbol: str) -> None:
        """Clear CHECK rows for `symbol` after the user resolved its broker close. Queued behind any
        CHECK write still waiting on a busy file, so the resolved alert cannot come back."""
        self.store.keep_trying(self._resolve_checks, symbol)

    def _resolve_checks(self, symbol: str) -> None:
        with self.store._lock, self.store._con:
            self.store._con.execute(
                "update max_loss set state = 'DISMISSED', updated = ? "
                "where symbol = ? and state = 'CHECK'", (now_iso(), symbol))

    def alerts(self, unresolved: set[str]) -> list[dict]:
        """Un-dismissed CHECK rows (across days) not already shown by unresolved_symbols()."""
        with self.store._lock:
            rows = self.store._con.execute(
                "select trigger_key, symbol, detail from max_loss where state = 'CHECK' order by created, rowid"
            ).fetchall()
        return [{"key": r[0], "symbol": r[1], "detail": r[2]} for r in rows if r[1] not in unresolved]

    def done_today(self, day: str) -> list[dict]:
        """Completed DONE triggers for `day`, so voice can announce them after the position closes."""
        with self.store._lock:
            rows = self.store._con.execute(
                "select trigger_key, symbol from max_loss where state = 'DONE' and day = ? order by created, rowid",
                (day,)).fetchall()
        return [{"key": r[0], "symbol": r[1]} for r in rows]

    def evaluate(self, st: dict, limit: float, day: str, *,
                 global_pause: str | None = None, quotes: dict | None = None,
                 now_ms: float | None = None, unresolved: set[str] | None = None,
                 pending_syms: set[str] | None = None) -> list[tuple[str, str, str]]:
        """Single-pass annotation, two-quote confirmation, and atomic claim for intraday stocks/ETFs.
        Returns newly claimed (trigger_key, symbol, side) tuples for dispatch."""
        rows = self._rows_for_day(day)
        triggered: list[tuple[str, str, str]] = []
        now_ms = time.time() * 1000 if now_ms is None else now_ms
        for p in st.get("positions") or []:
            if p.get("asset_type") != "EQUITY" or p.get("held") != "INTRADAY":
                continue
            sym, side = p["symbol"], p["side"]
            qty, avg = float(p.get("qty") or 0), float(p.get("avg_price") or 0)
            opened = p.get("opened")
            opened_ms = opened_today(opened, day)
            if opened_ms is None:
                p["max_loss"] = {"key": None, "limit": limit, "trigger": None, "state": "PAUSED",
                                 "detail": "open time not from today" if opened else "open time not confirmed today"}
                continue
            tkey = f"{sym}|{side}|{opened}"
            existing = self.find(tkey, day, rows=rows)
            trig_px = max_loss_price(side, qty, avg, limit)
            if existing is not None:
                p["max_loss"] = {
                    "key": existing["trigger_key"], "limit": limit, "trigger": trig_px,
                    "state": existing["state"], "detail": existing["detail"],
                }
                continue
            pause = global_pause
            if not pause and (p.get("ledger") not in (None, "MATCH") or p.get("fills_pending")
                              or (pending_syms and sym in pending_syms)):
                pause = "fills catching up"
            if not pause and avg <= 0:
                pause = "missing average price"
            if not pause and unresolved and sym in unresolved:
                pause = "another order on this symbol is unclear"
            if not pause:
                pause = self.pause_reason(tkey)
            mark = qt_ms = None
            if not pause and quotes is not None:
                entry = quotes.get(sym) or {}
                q = entry.get("quote") or {}
                mark, qt_ms, pause = fresh_stock_quote(q.get("mark"), q.get("bidPrice"), q.get("askPrice"),
                                                       q.get("quoteTime"), entry.get("realtime"), now_ms, opened_ms)
            if pause:
                self.clear_breach(tkey)
                p["max_loss"] = {"key": tkey, "limit": limit, "trigger": trig_px, "state": "PAUSED", "detail": pause}
                continue
            p["max_loss"] = {"key": tkey, "limit": limit, "trigger": trig_px, "state": "ARMED", "detail": None}
            if mark is None or qt_ms is None:
                continue
            pnl = stock_open_pnl(side, qty, avg, mark)
            if pnl is None or pnl > -limit + 1e-9:
                self.clear_breach(tkey)
                continue
            if not self.confirm_breach(tkey, qt_ms):
                continue
            detail = f"mark {mark:g}, open P&L {pnl:,.2f} <= -{fmt_dollars(limit)}"
            if not self.claim(tkey, day, sym, side, opened, detail):
                continue
            p["max_loss"]["state"] = "SENDING"
            p["max_loss"]["detail"] = detail
            triggered.append((tkey, sym, side))
        return triggered
