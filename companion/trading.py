"""The order ticket service: one click = one Schwab bracket (entry + stop + target).

Safety that is engineering, not coaching:
- Off until the user arms it in the dashboard (persisted). It never places orders on its own, with
  two opt-in exceptions: Auto B/E moves a ticket's stop to break-even once at +1R (auto_breakeven),
  and MAX_TRADE_LOSS (unset/0 = off in .env) closes an intraday stock/ETF once when real-time loss
  hits the configured dollar cap (auto_max_loss).
- Separate Schwab client that can only preview and place; it cannot cancel or replace.
- Intent is written to SQLite BEFORE sending; a ticket id can be sent once (double clicks).
- One submission at a time. A timeout or 5xx is UNKNOWN, never retried: new submissions wait
  until the poller finds the order or the user marks it resolved after checking thinkorswim.
- Fresh quote at click time. Within LOCK_R of the risk per share (at least LOCK_MIN_TICKS), the
  click sends exactly what the ticket showed (shares, limit, stop, targets); if price moved further
  against the entry, or the stop is now at or through the bid / ask, nothing is sent and the
  ticket shows the new numbers.
- Regular hours only (stops do not trigger outside them).
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from . import schwab
from .bracket import (EQUITY, INSIDE_MODES, MIN_STOP_TICKS, MODE_TXT, Plan, _to_tick, asset_of, bracket_order, fmt, inside_ok,
                      inside_price, plan, put_call, tick, ticks_for)
from .max_loss import (MaxLoss, configured_limit, fmt_dollars, fresh_stock_quote,
                       limit_config, opened_today, stock_open_pnl, today_et)
from .orders import LIVE, TERMINAL, PendingOrder, pending_orders, stop_coverage, terminal_ids
from .pnl import ET
from .store import Store, now_iso
from .view import position_held

try:                      # optional feature (companion/spreads); the app runs without it
    from .spreads.spreads import SpreadBook
except ImportError:
    SpreadBook = None

log = logging.getLogger("companion.trading")

LOCK_R = Decimal("0.1")       # the click keeps the displayed plan while price moved <= 0.1R against it
LOCK_MIN_TICKS = 2            # ...and at least 2 ticks (2 cents above $1; 2 option ticks for an option)
NO_STOP_LOCK = Decimal("0.001")   # no stop, no R: the lock is 0.1% of the price instead
RISK_CHOICES = (250, 375, 500, 750)      # defaults; the user edits them with the gear on the ticket
EXPIRATIONS_TTL = 300.0       # the option chain picker's expiry list, seconds
CHAIN_STRIKES = (10, 20, 40)      # the strike-count choices on the option ticket, plus "all"


def chain_strikes(v) -> int | str:
    """A strike count for the option chain: "all", or a number from 4 to 100 (default 16)."""
    if isinstance(v, str) and v.strip().lower() == "all":
        return "all"
    try:
        n = int(v or 16)
    except (TypeError, ValueError):
        n = 16
    return max(4, min(n, 100))


CHAIN_TTL = 5.0               # one expiry's strikes (bid / ask move; the click re-quotes anyway)
UNDERLYING_RE = re.compile(r"^\$?[A-Z][A-Z0-9./]{0,9}$")
# Schwab's market data names indexes with a "$" ($SPX); a bare SPX on /chains is a 400.
# A stop leg in one of these has been live at Schwab (ACCEPTED/QUEUED may still be rejected).
WORKED = frozenset({"WORKING", "AWAITING_STOP_CONDITION", "PENDING_REPLACE", "PENDING_CANCEL",
                    "FILLED", "CANCELED", "REPLACED", "EXPIRED"})
INDEX_ROOTS = frozenset({"SPX", "NDX", "RUT", "XSP", "VIX", "DJX", "OEX", "XND", "MRUT"})
OCC_RE = re.compile(r"^[A-Z0-9.]{1,6} {0,5}\d{6}[CP]\d{8}$")


def _dec(v) -> Decimal | None:
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


def _mask_account(obj):
    if isinstance(obj, dict):
        return {k: ("***" if k == "accountNumber" else _mask_account(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_account(v) for v in obj]
    return obj


OPENING_INSTRUCTIONS = {"SELL_SHORT", "BUY_TO_OPEN", "SELL_TO_OPEN"}


def unfilled_entry(o: dict) -> tuple[bool, str]:
    """Is this top-level order an entry that has not filled at all? Only those may be cancelled.

    A partly filled entry is refused: cancelling a partly filled bracket could also cancel the
    stop that protects the shares already bought.
    """
    if o.get("orderStrategyType") not in ("SINGLE", "TRIGGER"):
        return False, f"not a single entry or bracket ({o.get('orderStrategyType')})"
    if o.get("status") not in LIVE:
        return False, f"not working ({o.get('status')})"
    legs = o.get("orderLegCollection") or []
    if not legs:
        return False, "order has no legs"
    for leg in legs:
        effect, instr = leg.get("positionEffect"), leg.get("instruction")
        if effect == "CLOSING" or (effect != "OPENING" and instr not in OPENING_INSTRUCTIONS):
            return False, "not an entry (it closes or reduces a position)"
    filled = o.get("filledQuantity")
    if not isinstance(filled, (int, float)) or filled != filled or filled < 0:
        return False, "Schwab did not report a fill count, so it cannot be shown unfilled"
    if filled > 0:
        return False, f"already {filled:g} filled: cancel the rest in thinkorswim"
    if any(a.get("executionType") == "FILL" for a in o.get("orderActivityCollection") or []):
        return False, "Schwab shows executions on it"
    # A bracket whose stop or target is already live has (some) fills, whatever the count says.
    # Only the leaf stop/target orders are checked: they wait in AWAITING_PARENT_ORDER until the
    # entry fills (the OCO container's own status is not documented).
    for oco in o.get("childOrderStrategies") or []:
        for kid in oco.get("childOrderStrategies") or ([oco] if oco.get("orderType") else []):
            if kid.get("status") in LIVE:
                return False, "its stop or target is already live, so part of it filled"
    return True, ""


# Statuses an older order can still execute from; Resolve reads each over the 59-day window.
RESOLVE_SWEEP = ("WORKING", "PENDING_ACTIVATION", "QUEUED", "ACCEPTED", "AWAITING_PARENT_ORDER",
                 "AWAITING_CONDITION", "AWAITING_STOP_CONDITION", "PENDING_REPLACE", "PENDING_CANCEL")


def _nodes(orders: list[dict]):
    """Every order node in the trees, children included."""
    for o in orders:
        yield o
        yield from _nodes(o.get("childOrderStrategies") or [])


def _all_symbols(o: dict) -> set[str]:
    """Every contract in an order tree (legs of the order and of all its children)."""
    out = {(leg.get("instrument") or {}).get("symbol") for leg in o.get("orderLegCollection") or []}
    for ch in o.get("childOrderStrategies") or []:
        out |= _all_symbols(ch)
    return {x for x in out if x}


def _protect_mismatch(x: dict, expect) -> bool:
    """True when the stuck entry is no longer what the user confirmed on the page (filled count, stop,
    trailing offset, target). Protect fill then sends nothing; it only ever refuses."""
    if not isinstance(expect, dict):
        return True

    def same(a, b) -> bool:
        if a is None or b is None:
            return a is None and b is None
        try:
            return abs(float(a) - float(b)) < 1e-6
        except (TypeError, ValueError):
            return False
    return not (same(x["filled"], expect.get("filled")) and same(x["stop"], expect.get("stop"))
                and same((x["trail"] or {}).get("offset"), expect.get("trail_offset"))
                and same(x["target"], expect.get("target")))


def _symbol(o: dict) -> str | None:
    legs = o.get("orderLegCollection") or []
    return (legs[0].get("instrument") or {}).get("symbol") if legs else None


OPENING = frozenset({"BUY", "SELL_SHORT", "BUY_TO_OPEN", "SELL_TO_OPEN"})


def _when(v) -> datetime:
    """A ticket's or an order's time ("...+00:00" or Schwab's "...+0000") for sorting; unknown sorts first."""
    try:
        d = datetime.fromisoformat(str(v).replace("+0000", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _replacement(tree: dict, orders: list[dict]) -> dict | None:
    """The order that replaced a REPLACED one (an edit in thinkorswim). Schwab gives no link
    field: the new order is entered the second the old one closes, same symbol and instruction.
    Returns None unless exactly one order fits."""
    try:
        closed = datetime.strptime(tree.get("closeTime") or "", "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
    legs = tree.get("orderLegCollection") or [{}]
    hits = []
    for o in orders:
        ol = o.get("orderLegCollection") or [{}]
        if (o.get("orderId") == tree.get("orderId") or _symbol(o) != _symbol(tree)
                or ol[0].get("instruction") != legs[0].get("instruction")):
            continue
        try:
            entered = datetime.strptime(o.get("enteredTime") or "", "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            continue
        if abs((entered - closed).total_seconds()) <= 2:
            hits.append(o)
    return hits[0] if len(hits) == 1 else None


# Today's regular session as Schwab reports it (the poller refreshes it every 30 min):
# {"date": ET date, "session": {"open", "close"} or None on a market holiday}. Unknown until the
# first read; then the plain weekday 9:30 to 16:00 ET rule applies alone.
_SCHWAB_DAY: dict | None = None


def set_market_hours(day: str, session: dict | None) -> None:
    """Record Schwab's regular session for ET date `day` (None: the market is closed that day)."""
    global _SCHWAB_DAY
    _SCHWAB_DAY = {"date": day, "session": session}


def _schwab_session(day: str) -> tuple[bool, tuple[datetime, datetime] | None]:
    """(known, (open, close)) for ET date `day` from Schwab's hours; known False when Schwab's
    hours for that day are not loaded or unreadable, (True, None) on a day Schwab says is closed."""
    d = _SCHWAB_DAY
    if not d or d.get("date") != day:
        return False, None
    s = d.get("session")
    if not s:
        return True, None
    try:
        o, c = datetime.fromisoformat(s["open"]), datetime.fromisoformat(s["close"])
    except (KeyError, TypeError, ValueError):
        return False, None
    if o.tzinfo is None or c.tzinfo is None:
        return False, None                    # a time without its offset is unreadable, not a session
    return True, (o, c)


def market_open(now: datetime | None = None) -> bool:
    """Inside the regular session: weekdays 9:30 to 16:00 ET, narrowed by Schwab's own hours for
    today when the poller has read them (market holidays, early closes like the day after
    Thanksgiving). Never wider than 9:30 to 16:00."""
    now = now or datetime.now(timezone.utc)
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return False
    minutes = et.hour * 60 + et.minute
    if not 9 * 60 + 30 <= minutes < 16 * 60:
        return False
    known, sess = _schwab_session(et.date().isoformat())
    if not known:
        return True
    return sess is not None and sess[0] <= now < sess[1]


def _day_close(day: datetime) -> datetime:
    """The regular close of ET day `day`: 16:00, or the earlier close Schwab reports for it."""
    close = day.replace(hour=16, minute=0, second=0, microsecond=0)
    known, sess = _schwab_session(day.date().isoformat())
    if known and sess and sess[1].astimezone(ET) < close:
        close = sess[1].astimezone(ET)
    return close


def _session_day_for(t: datetime) -> str:
    """The ET date of the session that arming given at `t` is for: today until today's close (16:00, or
    the earlier close Schwab reports), else the next weekday. Fixed at arming time, so a later hours
    refresh for another day can never move it."""
    t = t.astimezone(ET)
    if t.weekday() < 5 and t < _day_close(t):
        return t.date().isoformat()
    d = t + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.date().isoformat()


def _session_close_after(t: datetime) -> datetime:
    """The first regular close after ET time `t` (arming given after a close, or overnight, lasts to the
    next session's close; an early close Schwab reports for that day counts)."""
    return _close_of(_session_day_for(t))


def _close_of(day: str) -> datetime:
    """The regular close of ET date `day` (16:00, or the earlier close Schwab reports for it)."""
    y, m, d = map(int, day.split("-"))
    return _day_close(datetime(y, m, d, 12, tzinfo=ET))


def regular_hours_text(now: datetime | None = None) -> str:
    """The refusal text for an order outside the regular session, with today's real hours."""
    et = (now or datetime.now(timezone.utc)).astimezone(ET)
    known, sess = _schwab_session(et.date().isoformat())
    if known and sess is None and et.weekday() < 5:
        return "The market is closed today (Schwab's hours)."
    if known and sess:
        c = sess[1].astimezone(ET)
        if (c.hour, c.minute) < (16, 0):
            return f"Regular hours only (9:30 to {c.hour % 12 or 12}:{c.minute:02d} ET today, early close)."
    return "Regular hours only (9:30 to 16:00 ET)."


class _Throttled:
    """Stand-in response for a read skipped during a 429 pause (nothing was sent)."""
    status_code = 429
    headers: dict = {}
    text = "skipped during a rate-limit pause"
    content = b""

    def json(self):
        return {}

    def raise_for_status(self):
        raise RuntimeError("Schwab rate limit pause: try again in a few seconds")


def _basis_price(q: dict, basis: str):
    """The quote a Schwab trailing stop follows."""
    return {"MARK": q.get("mark") or q.get("last"), "LAST": q.get("last"), "BID": q.get("bid"),
            "ASK": q.get("ask")}.get((basis or "MARK").upper())


def _trail_txt(spec: dict) -> str:
    off = spec["offset"]
    d = Decimal(str(off))
    # Cents when the distance is whole cents (always for options), sub-penny stocks keep 4 decimals.
    dist = f"{off:g}%" if spec["link"] == "PERCENT" else f"${d:.2f}" if d == d.quantize(Decimal("0.01")) else f"${fmt(d)}"
    return f"trailing {dist} from {spec['basis'].lower()}"


def _gtc(duration: str | None) -> bool:
    return str(duration or "").upper() in ("GOOD_TILL_CANCEL", "GTC")


def _exit_tif(pend: list, symbol: str, side: str, pick: str = "DAY") -> str:
    """The duration a rebuilt exit keeps: GTC when any of the position's working stop/target was GTC
    (a carried position must not lose its overnight protection to a DAY rebuild), else DAY. `pick` (the
    page's Day / GTC choice) only counts when no stop or target is working: working exits are followed."""
    mine = [p for p in pend
            if p.symbol == symbol and p.live and p.exits(side) and p.role in ("STOP", "TARGET")]
    if not mine:
        return pick
    return "GOOD_TILL_CANCEL" if any(_gtc(p.duration) for p in mine) else "DAY"


# Actions whose open outcome blocks the symbol until Schwab shows it final or the user presses Resolve.
OUTCOME_KINDS = ("close", "partial", "add", "protect", "exits")

_EXIT_INSTR = {"SELL", "BUY_TO_COVER", "SELL_TO_CLOSE", "BUY_TO_CLOSE"}


class Unread(RuntimeError):
    """An older exit order of the symbol could not be read, so nothing was sent."""


BE_UNREAD_MAX = 5  # times an Auto B/E waits for an unreadable older order before it gives up
OLDER_MAX = 8      # older orders of one symbol read again before an action


def pick_tif(value, asset: str | None = "EQUITY") -> tuple[str, str | None]:
    """(Schwab duration, why not) for a Day / GTC choice from the page. Stocks only; anything that is
    not exactly DAY or GTC refuses instead of falling back to Day."""
    v = "DAY" if value in (None, "") else value
    if v not in ("DAY", "GTC"):
        return "DAY", "The exits must be Day or GTC. Nothing was sent."
    if v == "GTC" and asset != "EQUITY":
        return "DAY", "GTC exits are for stocks only here. Nothing was sent."
    return ("GOOD_TILL_CANCEL" if v == "GTC" else "DAY"), None


def _has_open(o: dict, symbol: str | None = None, gtc: bool = False, known: set | None = None,
              dead: bool = False, exits: bool = False) -> bool:
    """Does this order tree still hold an unfinished order (on the symbol; GTC only)? A filled bracket
    entry is finished itself while its stop and target go on working under it. Under an order that was
    cancelled, rejected, expired or replaced (`dead`) only a child that really works counts: one left
    waiting for that parent never will. `known`: order ids already seen finished elsewhere.
    `exits`: only orders that close something count (stops and targets), not entries."""
    st = o.get("status")
    if (o.get("orderLegCollection") and (st in LIVE if dead else st not in TERMINAL)
            and o.get("orderId") not in (known or ()) and (not gtc or _gtc(o.get("duration")))
            and any((symbol is None or (l.get("instrument") or {}).get("symbol") == symbol)
                    and (not exits or l.get("instruction") in _EXIT_INSTR
                         or (l.get("instruction") == "BUY" and l.get("positionEffect") != "OPENING")) for l in o["orderLegCollection"])):
        return True
    dead = dead or (st in TERMINAL and st != "FILLED")
    return any(_has_open(ch, symbol, gtc, known, dead, exits) for ch in o.get("childOrderStrategies") or [])


def order_symbols(o: dict) -> set[str]:
    """Every symbol in an order tree."""
    out = {(l.get("instrument") or {}).get("symbol") for l in o.get("orderLegCollection") or []} - {None}
    for ch in o.get("childOrderStrategies") or []:
        out |= order_symbols(ch)
    return out


def _units(asset: str | None) -> tuple[str, str]:
    """(word, short) for the position's size in messages."""
    return ("contracts", "ct") if asset == "OPTION" else ("shares", "sh")


def _occ_root(symbol: str) -> str:
    """The root of an OCC option symbol ("SPY   261120C00600000" -> "SPY")."""
    return symbol[:6].strip() if len(symbol) > 15 else symbol


def _odd_deliverable(q: dict, symbol: str = "") -> str | None:
    """Why an option is an adjusted contract (after a split, merger or spin-off), or None when it
    is standard. Adjusted contracts deliver something other than 100 shares of one underlying, so
    their prices do not compare with the regular chain and the ticket refuses them. Fails closed:
    only "100 <underlying>" (either order, "(Cash)" allowed for a cash-settled index like
    "100 $SPX(Cash)") or no deliverables at all counts as standard, and an OCC root ending in a
    digit (AAPL1) is an adjusted root."""
    root = _occ_root(symbol) if symbol else ""
    if root and root[-1].isdigit():
        return f"adjusted root {root}"
    d = q.get("deliverables")
    if d is None or (isinstance(d, str) and not d.strip()):
        return None
    if not isinstance(d, str):
        return f"deliverables {str(d)[:60]!r}"
    und = (q.get("underlying") or root or "").upper().strip().lstrip("$")
    parts = [x.lstrip("$").removesuffix("(CASH)") for x in d.upper().split()]
    if und and len(parts) == 2 and sorted(parts) == sorted(["100", und]):
        return None
    return f"deliverables {d.strip()[:60]!r}"


_ENTRY_INSTR = {"LONG": ("BUY", "BUY_TO_OPEN"), "SHORT": ("SELL_SHORT", "SELL_TO_OPEN")}


def _fill_times(order: dict) -> list[str]:
    """Execution times of an order's own fills (not its children's)."""
    return [e["time"] for a in order.get("orderActivityCollection") or [] if a.get("executionType") == "FILL"
            for e in a.get("executionLegs") or [] if e.get("time")]


def _foreign_entry(orders: list[dict], symbol: str, side: str, since: str, own: set[int]) -> int | None:
    """The id of an order outside `own` that filled an entry on `symbol` in `side`'s direction at or
    after `since` (an ISO time; "" means any time in `orders`), or None."""
    def walk(o):
        legs = o.get("orderLegCollection") or []
        if (o.get("orderId") not in own and float(o.get("filledQuantity") or 0) > 0
                and any((l.get("instrument") or {}).get("symbol") == symbol
                        and l.get("instruction") in _ENTRY_INSTR[side] for l in legs)
                and (not _fill_times(o) or any(ft >= since for ft in _fill_times(o)))):   # no time: counts
            return o.get("orderId")
        for ch in o.get("childOrderStrategies") or []:
            hit = walk(ch)
            if hit:
                return hit
        return None
    for o in orders:
        hit = walk(o)
        if hit:
            return hit
    return None


def _option_id(ins: dict) -> tuple[str | None, str | None]:
    """(underlying without "$", CALL | PUT) of a position's option instrument, from Schwab's
    fields or else from the OCC symbol (index roots SPXW / NDXP -> SPX / NDX). None where
    neither says."""
    m = re.match(r"^([A-Z0-9.]{1,6}) *\d{6}([CP])\d{8}$", (ins.get("symbol") or "").upper())
    root = m.group(1) if m else None
    if root and len(root) > 1 and root[:-1] in INDEX_ROOTS and root[-1] in "WP":
        root = root[:-1]
    und = (ins.get("underlyingSymbol") or "").upper().lstrip("$") or root
    pc = ins.get("putCall") or ({"C": "CALL", "P": "PUT"}[m.group(2)] if m else None)
    return und, pc


def _market_symbol(underlying: str) -> str:
    """The symbol Schwab's chain endpoints expect: SPX -> $SPX, anything else unchanged."""
    sym = (underlying or "").upper().strip()
    return "$" + sym if sym in INDEX_ROOTS else sym


def _greek(v, lo: float, hi: float):
    """Schwab sends -999 (and the odd absurd value) when it has no greek: show nothing then."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(x, 3) if lo <= x <= hi else None


def parse_chain(body: dict, pc: str) -> dict:
    """One expiry of Schwab's option chain as compact rows for the picker, by strike."""
    rows = []
    for _exp, strikes in (body.get("callExpDateMap" if pc == "CALL" else "putExpDateMap") or {}).items():
        for _k, contracts in (strikes or {}).items():
            for c in contracts or []:
                bid, ask = c.get("bid") or 0, c.get("ask") or 0
                mark = c.get("mark") or ((bid + ask) / 2 if bid and ask else None)
                mult = c.get("multiplier")
                rows.append({
                    "symbol": c.get("symbol"), "description": c.get("description"),
                    "strike": c.get("strikePrice"), "bid": bid, "ask": ask, "mark": mark, "last": c.get("last"),
                    "delta": _greek(c.get("delta"), -1.0, 1.0), "iv": _greek(c.get("volatility"), 0.0, 1000.0),
                    "oi": c.get("openInterest"), "volume": c.get("totalVolume"),
                    "spread_pct": round((ask - bid) / mark * 100, 1) if mark and ask >= bid > 0 else None,
                    "itm": bool(c.get("inTheMoney")), "dte": c.get("daysToExpiration"),
                    "penny": bool(c.get("pennyPilot") or c.get("isPennyPilot")),
                    "standard": not (c.get("nonStandard") or c.get("mini")) and (mult in (None, 100, 100.0)),
                })
    rows = [r for r in rows if r["symbol"] and r["strike"] is not None]
    rows.sort(key=lambda r: r["strike"])
    und = body.get("underlying") or {}
    return {"underlying_price": body.get("underlyingPrice") or und.get("mark") or und.get("last"),
            "underlying_name": und.get("description"), "rows": rows}


PART_MODES = ("mid", "market", "ask", "bid", "bidplus", "askminus")   # partial / add price modes


def _offset_error(mode, offset) -> str | None:
    """A bad Ask / Bid price offset, said before anything is read or sent (None when fine). The
    stocks-only rule is checked again where the asset is known (_send_partial)."""
    from .bracket import price_offset
    if mode not in ("ask", "bid"):
        return None
    err = price_offset(offset)[1]
    return f"{err[0].upper()}{err[1:]}. Nothing was sent." if err else None


def chart_expect_mismatch(expect, kind: str, side: str, qty: float, stops: list, targets: list) -> str | None:
    """A stop or target move dragged on a chart, checked on the FRESH read the order is built from
    (the dashboard's own state can be seconds old). expect: what the chart showed when the line was
    dragged ({"kind", "side", "qty", "from"}). stops / targets: the live exit orders of the position
    just read from Schwab. None when they still are what the chart showed, else why nothing is sent.
    Never a trailing stop, never one of several targets."""
    import math
    if not isinstance(expect, dict) or expect.get("kind") != kind:
        return "Nothing sent: the chart's request could not be read."
    try:
        want_qty, was = float(expect.get("qty")), float(expect.get("from"))
    except (TypeError, ValueError):
        return "Nothing sent: the chart's request could not be read."
    if not (math.isfinite(want_qty) and math.isfinite(was)):
        return "Nothing sent: the chart's request could not be read."
    if expect.get("side") != side or abs(abs(qty) - want_qty) > 1e-9:
        return "Nothing sent: the position is not what the chart showed any more (side or size changed)."
    if any(str(p.order_type).startswith("TRAILING") for p in stops):
        return "Nothing sent: this position has a trailing stop now. Change it in the workbench."
    if kind == "stop":
        prices = [p.stop for p in stops if p.stop is not None]
        if not stops or len(prices) != len(stops):
            return "Nothing sent: the stop the chart showed is not working any more."
        now = min(prices) if side == "LONG" else max(prices)       # the one the dashboard shows
    else:
        if len(targets) != 1 or targets[0].price is None:
            return "Nothing sent: the chart only moves a single target. Use the workbench."
        now = targets[0].price
    if abs(float(now) - was) > 1e-6:
        return f"Nothing sent: the {kind} is at {float(now):g} now, not at {was:g} as the chart showed."
    return None


def quote_fields(sym: str, entry: dict) -> dict:
    """One symbol's entry of Schwab's quotes answer, as the ticket reads it."""
    q, ref = entry.get("quote") or {}, entry.get("reference") or {}
    asset = asset_of({"assetType": entry.get("assetMainType")})
    underlying = ref.get("underlying") or (_occ_root(sym) if asset == "OPTION" else None)
    penny = ref.get("isPennyPilot")
    return {"symbol": sym, "found": bool(q), "bid": q.get("bidPrice"), "ask": q.get("askPrice"),
            "last": q.get("lastPrice"), "mark": q.get("mark"), "change_pct": q.get("netPercentChange"),
            "name": ref.get("description"), "exchange": ref.get("exchangeName"),
            "asset_type": asset, "underlying": underlying, "multiplier": ref.get("multiplier"),
            "is_penny": penny if isinstance(penny, bool) else None, "realtime": entry.get("realtime"),
            "quote_time": q.get("quoteTime"),
            "deliverables": ref.get("deliverables"), "put_call": put_call(sym) if asset == "OPTION" else None,
            "expiration": (f"{ref['expirationYear']:04d}-{ref['expirationMonth']:02d}-{ref['expirationDay']:02d}"
                           if all(isinstance(ref.get(k), int) for k in ("expirationYear", "expirationMonth",
                                                                      "expirationDay")) else None),
            "strike": ref.get("strikePrice"),
            "ticks": ticks_for(asset, underlying, penny if isinstance(penny, bool) else None)}


def part_of(size, pct) -> int:
    """Whole shares in a percent of a size, rounded down (0.29 of 100 is 29, not the 28 of plain floats)."""
    return int(round(float(size) * float(pct or 0), 6))


def original_part(original: dict, pct, size: float, units: str) -> tuple[int, str | None]:
    """(count, why not) for a partial that is a percent of the original size. The count must be the one the
    button showed, and it closes the trade only when the button said so."""
    base = original.get("size")
    if not isinstance(base, (int, float)) or base <= 0:
        return 0, ("The original size of this trade is not known right now, so a percent of it cannot be worked out. "
                   "Nothing sent.")
    shown = original.get("n")
    try:
        frac = float(pct)
        if isinstance(shown, bool) or not isinstance(shown, int):
            raise ValueError
    except (TypeError, ValueError):
        return 0, "The partial's size could not be read. Nothing sent."
    if not 0 < frac < 1:
        return 0, "A percent of the original must be between 0 and 100. Nothing sent."
    if size > base + 1e-9:
        return 0, f"The position grew to {size:g} {units}, past the original {base:g} on screen. Nothing sent. Click again in a moment."
    n = part_of(base, frac)
    if n < 1:
        return 0, f"{frac * 100:g}% of the original {base:g} {units} is less than 1. Nothing sent."
    if n != shown:
        return 0, (f"{frac * 100:g}% of the original is now {n} {units}, not the {shown} the button showed. "
                   "Nothing sent. Check the button and click again.")
    if n > size:
        return 0, f"{frac * 100:g}% of the original is {n} {units}, but only {size:g} are left. Nothing sent."
    if (n >= size) != (original.get("closes") is True):
        return 0, (f"The position changed: {size:g} {units} are left, so {n} "
                   + ("would now close all of it" if n >= size else "no longer closes it")
                   + ". Nothing sent. Check the button and click again.")
    return n, None


class Trader:
    expected_hash: str | None = None   # set by the poller: orders only ever go to the shown account
    on_request = None                  # set by the poller: counts order traffic in its limiter
    cooldown_left = None               # set by the poller: seconds left of a 429 pause
    _waited_for = 0.0                  # the 429 pause this trader already waited on

    def __init__(self, store: Store):
        self.rest_tries: dict[int, int] = {}     # rest rebuild order id -> waits (Schwab not caught up, a read failed)
        self.be_unread: dict[str, int] = {}      # ticket id -> Auto B/E tries that met an unreadable order
        self.touched: dict[str, float] = {}      # symbol -> when an action last read its orders (monotonic)
        self.store = store
        self._client = None
        self._hash: str | None = None
        self._send_lock = threading.Lock()
        self._quote_cache: dict[str, tuple[float, dict]] = {}
        self.spreads = SpreadBook(store) if SpreadBook else None
        self.max_loss = MaxLoss(store)

    # ---- plumbing ----------------------------------------------------------

    def _ensure(self):
        if self._client is not None and self.expected_hash and self._hash != self.expected_hash:
            raise RuntimeError("the dashboard switched accounts: restart the companion before trading")
        if self._client is None:
            client = schwab.make_trading_client()
            r = client.linked_accounts()
            r.raise_for_status()
            hashes = [a.get("hashValue") for a in r.json()]
            if self.expected_hash:
                if self.expected_hash not in hashes:
                    raise RuntimeError("the account shown on the dashboard is not linked to this login")
                self._hash = self.expected_hash
            else:
                if len(hashes) != 1:
                    raise RuntimeError("several linked accounts and the dashboard has not picked one yet")
                saved = self.store.get_setting("account_hash")
                if saved and saved != hashes[0]:
                    raise RuntimeError(f"data/{getattr(self.store, 'path', None) and self.store.path.name or 'companion.db'} belongs to a different Schwab account")
                self._hash = hashes[0]
            self._client = client
        return self._client

    @property
    def armed(self) -> bool:
        """Arming lasts for the session it was given in: it lapses at the 16:00 ET close (the
        earlier close Schwab reports on a half day) and on every restart (app startup calls arm(False))."""
        if self.store.get_setting("trading_armed", "0") != "1":
            return False
        at = self.store.get_setting("trading_armed_at")
        if not at:
            return False
        armed_at = datetime.fromisoformat(at).astimezone(ET)
        # The session this arming is for, fixed when it was given (bound to that arming's time).
        tag, _, day = (self.store.get_setting("trading_armed_for") or "").partition("|")
        try:
            close = _close_of(day) if day and tag == at else _session_close_after(armed_at)
        except ValueError:
            close = _session_close_after(armed_at)
        if datetime.now(ET) >= close:
            self.arm(False, reason="session close")
            return False
        return True

    def arm(self, on: bool, reason: str = "dashboard") -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.store.set_setting("trading_armed", "1" if on else "0")
        self.store.set_setting("trading_armed_at" if on else "trading_disarmed_at", now)
        if on:
            self.store.set_setting("trading_armed_for", f"{now}|{_session_day_for(datetime.fromisoformat(now))}")
        self.store.set_setting("trading_arm_log", (f"{now} {'ARM' if on else 'DISARM'} ({reason})\n"
                                                   + (self.store.get_setting("trading_arm_log", "") or ""))[:4000])
        log.warning("trading %s (%s)", "ARMED" if on else "disarmed", reason)

    def _logged(self, endpoint: str, fn):
        """Run one Schwab request and record it in the same requests log as the poller."""
        started = now_iso()
        if endpoint not in ("place_order", "cancel_order", "replace_order") and self.cooldown_left:
            # During a 429 pause: status polling and quotes are not sent at all (the action then
            # treats the outcome as not confirmed and protects conservatively); the position read
            # that a rebuild needs waits at most 5 s, so a stop is never held back for long.
            left = self.cooldown_left()
            if left > 0:
                if endpoint in ("order_details", "ticket_quote", "option_expirations", "option_chain"):
                    return _Throttled()
                end = time.monotonic() + left
                if abs(end - self._waited_for) > 2.0:      # wait once per pause, at most 5 s
                    self._waited_for = end
                    time.sleep(min(left, 5.0))
        if self.on_request:
            self.on_request(None)
        try:
            r = fn()
        except Exception as e:
            self.store.log_request(endpoint, started, False, None, repr(e)[:300])
            raise
        if r.status_code == 429 and self.on_request:
            self.on_request(r.headers.get("Retry-After") or "30")
        ok = r.status_code in (200, 201)
        detail = None if ok else (f"Retry-After={r.headers.get('Retry-After')} " + r.text[:250])
        self.store.log_request(endpoint, started, ok, r.status_code, detail)
        return r

    def quote(self, symbol: str, max_age: float = 1.0) -> dict:
        sym = symbol.upper().strip()
        hit = self._quote_cache.get(sym)
        if hit and time.monotonic() - hit[0] < max_age:
            return hit[1]
        r = self._logged("ticket_quote", lambda: self._ensure().quotes([sym]))
        r.raise_for_status()
        out = quote_fields(sym, (r.json() or {}).get(sym) or {})
        self._quote_cache[sym] = (time.monotonic(), out)
        return out

    def _ticks(self, symbol: str, asset: str | None, q: dict | None = None) -> str:
        """The price grid for an action on this position. A stock never needs a quote for it; an
        option uses its quote's penny flag, and the nickel grid (valid everywhere) without one."""
        if asset != "OPTION":
            return EQUITY
        if q is None:
            try:
                q = self.quote(symbol)
            except Exception:
                q = {}
        if q.get("asset_type") == "OPTION" or q.get("is_penny") is not None:
            return ticks_for("OPTION", q.get("underlying") or _occ_root(symbol), q.get("is_penny"))
        return ticks_for("OPTION", _occ_root(symbol), None)

    def make_plan(self, req: dict, fresh: bool = False, q: dict | None = None, limit_override=None) -> Plan:
        """Asset, multiplier and price grid always come from Schwab's quote, never from the page."""
        q = q or self.quote(req["symbol"], max_age=0 if fresh else 1.0)
        asset = "OPTION" if q.get("asset_type") == "OPTION" else "EQUITY"
        mult = q.get("multiplier") or (100 if asset == "OPTION" else 1)
        odd = _odd_deliverable(q, req["symbol"]) if asset == "OPTION" else None
        p = plan(req["symbol"], req["side"], req["stop"], req["risk"], req.get("r", 2),
                 q.get("bid"), q.get("ask"), split=req.get("split") or 0, t1_r=req.get("t1_r") or 1,
                 entry=req.get("entry") or "cross", target_price=req.get("target_price"),
                 t1_price=req.get("t1_price"), stop_type=req.get("stop_type") or "fixed",
                 trail_unit=req.get("trail_unit") or "R", trail_value=req.get("trail_value") or 1,
                 trail_basis=req.get("trail_basis") or "MARK", limit_override=limit_override,
                 asset=asset, multiplier=mult, ticks=q.get("ticks") or ticks_for(asset),
                 size_mode=req.get("size_mode") or "risk", qty=req.get("qty"),
                 target=req.get("targets", 1) not in (0, "0"), limit_price=req.get("limit_price"),
                 entry_offset=req.get("entry_offset"))
        if p.entry in INSIDE_MODES and q.get("realtime") is False and not p.errors:
            p.errors.append("Bid+ and Ask- need a real-time quote (this one is delayed)")
        if odd:
            # Schwab's real deliverables format is unconfirmed: the reason is shown so a wrong refusal is easy to spot.
            p.errors.insert(0, f"non-standard contract ({odd}): not traded from the ticket")
        return p

    # ---- option chain picker (only on a click in the ticket's Option mode) ---------------------

    def expirations(self, underlying: str) -> list[dict]:
        sym = (underlying or "").upper().strip()
        if not UNDERLYING_RE.match(sym):
            raise ValueError("type a stock or ETF symbol")
        key = ("exp", sym)
        hit = self._quote_cache.get(key)
        if hit and time.monotonic() - hit[0] < EXPIRATIONS_TTL:
            return hit[1]
        r = self._logged("option_expirations",
                         lambda: self._ensure().option_expiration_chain(_market_symbol(sym)))
        r.raise_for_status()
        rows = [{"date": e.get("expirationDate"), "dte": e.get("daysToExpiration"),
                 "type": e.get("expirationType"), "standard": e.get("standard", True) is not False}
                for e in (r.json() or {}).get("expirationList") or [] if e.get("expirationDate")]
        rows.sort(key=lambda e: e["date"])
        self._quote_cache[key] = (time.monotonic(), rows)
        return rows

    def chain(self, underlying: str, expiration: str, put_call_: str, strikes=16) -> dict:
        """strikes: how many strikes around the money (CHAIN_STRIKES), or "all" for every strike
        of that expiry (Schwab's strikeCount left out)."""
        sym = (underlying or "").upper().strip()
        pc = (put_call_ or "").upper().strip()
        if not UNDERLYING_RE.match(sym):
            raise ValueError("type a stock or ETF symbol")
        if pc not in ("CALL", "PUT"):
            raise ValueError("pick Calls or Puts")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", expiration or ""):
            raise ValueError("pick an expiry")
        strikes = chain_strikes(strikes)
        key = ("chain", sym, expiration, pc, strikes)
        hit = self._quote_cache.get(key)
        if hit and time.monotonic() - hit[0] < CHAIN_TTL:
            return hit[1]
        r = self._logged("option_chain", lambda: self._ensure().option_chains(
            _market_symbol(sym), contractType=pc, includeUnderlyingQuote=True, fromDate=expiration,
            toDate=expiration, **({} if strikes == "all" else {"strikeCount": strikes})))
        r.raise_for_status()
        out = parse_chain(r.json() or {}, pc)
        out.update({"underlying": sym, "expiration": expiration, "put_call": pc})
        self._quote_cache[key] = (time.monotonic(), out)
        return out

    # ---- actions -----------------------------------------------------------

    def preview(self, req: dict) -> dict:
        p = self.make_plan(req)
        out = {"plan": p.as_dict()}
        if not p.ok:
            return out
        tif, bad = pick_tif(req.get("exit_tif"), p.asset)
        if bad:
            return {**out, "error": bad}
        order = bracket_order(p, tif)
        out["order"] = order
        try:
            r = self._logged("preview_order", lambda: self._ensure().preview_order(self._hash, order))
            body = r.json() if r.content and "json" in r.headers.get("Content-Type", "") else r.text[:2000]
            out["schwab_preview"] = {"http": r.status_code, "body": _mask_account(body)}
        except Exception as e:
            out["schwab_preview"] = {"error": repr(e)[:300]}
        return out

    def submit(self, req: dict, orders: list[dict] | None = None, known_terminal: set[int] | None = None) -> dict:
        """Send exactly the plan the ticket displayed, or nothing.

        req carries the displayed plan's own inputs (symbol, side, stop, risk, r) and outputs
        (expected_limit, expected_qty, expected_target) plus one ticket id per intent.
        """
        ticket_id = str(req.get("ticket_id") or "")
        if len(ticket_id) < 8:
            return {"ok": False, "error": "missing ticket id"}
        prior = self.store.get_ticket(ticket_id)
        if prior:   # same intent clicked again (double click, lost response): report, never resend
            return {"ok": prior["status"] == "ACCEPTED", "status": prior["status"], "duplicate": True,
                    "ticket_id": ticket_id, "order_id": prior["order_id"],
                    "error": None if prior["status"] == "ACCEPTED" else
                    f"This ticket was already sent: {prior['status']}. Check thinkorswim."}
        if not self.armed:
            return {"ok": False, "error": "Trading is not armed. Use the ARM switch on the ticket."}
        if not market_open():
            return {"ok": False, "error": regular_hours_text()}
        pending = self.store.open_tickets()
        if pending:
            t = pending[0]
            return {"ok": False, "error": f"Previous order ({t['symbol']} {t['qty']}) is not confirmed "
                    "yet. Check thinkorswim, then press Resolve.", "blocked_by": t["ticket_id"]}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "error": "Another submission is in progress."}
        state = {"sent": False}
        try:
            return self._submit_locked(req, ticket_id, state, orders or [], known_terminal or set())
        except Exception as e:
            log.exception("submit failed")
            if not state["sent"]:
                return {"ok": False, "error": f"Not sent: {e}"[:300]}
            self._safe_update(ticket_id, "UNKNOWN", detail=repr(e)[:500])
            return {"ok": False, "status": "UNKNOWN", "ticket_id": ticket_id,
                    "error": "Error after sending. The order MAY be live: check thinkorswim."}
        finally:
            self._send_lock.release()

    def _safe_update(self, ticket_id: str, status: str, **kw) -> bool:
        try:
            self.store.update_ticket(ticket_id, status, **kw)
            return True
        except Exception:
            log.exception("could not record ticket %s as %s", ticket_id, status)
            return False

    def _submit_locked(self, req: dict, ticket_id: str, state: dict, orders: list[dict] | None = None,
                       known_terminal: set[int] | None = None) -> dict:
        try:
            exp_limit = Decimal(str(req.get("expected_limit") or 0))
            exp_target = Decimal(str(req.get("expected_target") or 0))
            exp_qty = int(req.get("expected_qty") or 0)
        except Exception:
            exp_limit = exp_target = Decimal(0)
            exp_qty = 0
        if not (exp_limit.is_finite() and exp_target.is_finite()) or exp_limit <= 0 or exp_target < 0 or exp_qty <= 0:
            return {"ok": False, "error": "ticket is missing the displayed plan; review and click again"}
        q = self.quote(req["symbol"], max_age=0)
        now = self.make_plan(req, q=q)          # what a fresh ticket would show
        if not now.limit:
            return {"ok": False, "error": "; ".join(now.errors) or "no valid quote", "plan": now.as_dict()}
        # The plan the ticket showed, re-sized at the displayed entry price and checked against the
        # current bid / ask (the stop must still be on the right side of the market).
        p = self.make_plan(req, q=q, limit_override=exp_limit)
        if not p.ok:
            return {"ok": False, "error": "; ".join(p.errors), "plan": now.as_dict()}
        blocked = self._blocked(p.symbol, self._ensure()) or self._spread_gate([p.symbol])
        if blocked:
            return {"ok": False, "error": blocked["error"]}
        # A held symbol with working exits: Schwab cancels them when this entry goes in, and the new
        # bracket covers only its own shares, so the shares already held would lose their stop.
        held_err = self._held_with_exits(p.symbol, orders or [], known_terminal or set())
        if held_err:
            return {"ok": False, "error": held_err, "plan": now.as_dict()}
        # Lock: a move against the entry up to 0.1R keeps the displayed plan. For a limit entry the
        # displayed limit caps the fill, so the risk cannot exceed what the ticket showed, and a
        # move in favour fills at a better price. A Mkt entry has no price cap: the lock only
        # refuses when the quote already sits more than 0.1R worse, and the fill can slip beyond.
        f, unit_w = p.f, ("contracts" if p.option else "shares")
        # Without a stop there is no R: the lock is 0.1% of the price (at least the 2 ticks).
        lock = max(LOCK_R * p.per_share if p.per_share else exp_limit * NO_STOP_LOCK,
                   LOCK_MIN_TICKS * tick(exp_limit, p.ticks))
        long = p.side == "LONG"
        against = now.limit - exp_limit if long else exp_limit - now.limit
        if against > lock:
            return {"ok": False, "error": f"Price moved: entry is now {f(now.limit)} (ticket showed "
                    f"{f(exp_limit)}, more than {f(lock)} away). Review and click again.",
                    "plan": now.as_dict()}
        # Bid+ / Ask- promise a price INSIDE the spread. The lock above only catches a move against
        # the entry; a quote that moved the other way would leave the shown limit through the market.
        if p.entry in INSIDE_MODES and not inside_ok(exp_limit, Decimal(str(q.get("bid") or 0)),
                                                     Decimal(str(q.get("ask") or 0)), p.entry, long, p.ticks):
            return {"ok": False, "error": f"Price moved: {f(exp_limit)} is no longer a {MODE_TXT[p.entry]} price "
                    f"(now {f(now.limit)}). Review and click again.", "plan": now.as_dict()}
        # After a move in favour the fill comes nearer the stop: keep the minimum stop distance
        # from where it would fill now, not from the displayed price.
        room = (now.limit - p.stop if long else p.stop - now.limit) if p.stop else None
        if room is not None and room < MIN_STOP_TICKS * tick(now.limit, p.ticks):
            return {"ok": False, "error": f"Price is within {MIN_STOP_TICKS} ticks of the stop {f(p.stop)}. "
                    "Review and click again.", "plan": now.as_dict()}
        if p.size_mode == "qty" and p.qty != exp_qty:
            return {"ok": False, "error": f"The ticket now says {p.qty} {unit_w} (it showed {exp_qty}). "
                    "Review and click again.", "plan": now.as_dict()}
        if p.qty < exp_qty:
            return {"ok": False, "error": f"Size changed to {p.qty} {unit_w} (ticket showed {exp_qty}). "
                    "Review and click again.", "plan": now.as_dict()}
        if not p.has_stop and not req.get("confirm_no_stop"):
            # The page asks "Send without a stop?" on every click; a request without that answer is refused.
            return {"ok": False, "error": "Sending without a stop needs your confirmation. Click again and confirm.",
                    "plan": now.as_dict()}
        # Never more shares (contracts) than displayed; recompute the numbers for that size.
        p.qty = exp_qty
        p.planned_risk = p.per_share * p.qty * p.multiplier
        p.notional = p.limit * p.qty * p.multiplier
        # Same entry price and inputs give the same targets; a difference means the ticket's
        # inputs changed after it was displayed.
        if not p.has_target and exp_target:
            return {"ok": False, "error": "Ticket showed a target but the plan has none. Review.", "plan": now.as_dict()}
        if p.has_target and p.target != exp_target:
            return {"ok": False, "error": f"Target is now {f(p.target)} (ticket showed {f(exp_target) if exp_target else 'none'}). "
                    "Review and click again.", "plan": now.as_dict()}
        if p.two_targets:
            p.qty1 = int((p.qty * p.split).to_integral_value(rounding=ROUND_FLOOR))
            exp_qty1 = int(req.get("expected_qty1") or 0)
            exp_t1 = Decimal(str(req.get("expected_target1") or 0))
            if p.qty1 != exp_qty1 or p.qty1 < 1 or p.qty - p.qty1 < 1:
                return {"ok": False, "error": f"Split changed to {p.qty1}/{p.qty - p.qty1} {unit_w}. "
                        "Review and click again.", "plan": now.as_dict()}
            if p.target1 != exp_t1:
                return {"ok": False, "error": f"Target 1 is now {f(p.target1)}. Review and click again.",
                        "plan": now.as_dict()}
        elif req.get("expected_qty1"):
            return {"ok": False, "error": "Ticket showed two targets but the plan has one. Review.",
                    "plan": now.as_dict()}
        if p.trail:
            exp_off = Decimal(str(req.get("expected_trail_offset") or 0))
            if p.trail["offset"] != exp_off:
                return {"ok": False, "error": f"Trail distance is now {p.trail['offset']}. Review and click again.",
                        "plan": now.as_dict()}
            # The trail starts from Schwab's basis price after the fill: a wider spread or a moved
            # basis can start it further away than the ticket showed with the same distance.
            exp_start = _dec(req.get("expected_trail_start"))
            if exp_start is None or exp_start <= 0:
                return {"ok": False, "error": "Ticket is missing the trail start: reload the page.",
                        "plan": now.as_dict()}
            looser = exp_start - p.trail_start if long else p.trail_start - exp_start
            if looser > lock:
                return {"ok": False, "error": f"The trail would now start at {f(p.trail_start)} (ticket showed "
                        f"{f(exp_start)}). Review and click again.", "plan": now.as_dict()}
        elif req.get("expected_trail_offset"):
            return {"ok": False, "error": "Ticket showed a trailing stop but the plan has a fixed one. Review.",
                    "plan": p.as_dict()}
        tif, bad = pick_tif(req.get("exit_tif"), p.asset)     # the stop and target only: the entry is always DAY
        if bad:
            return {"ok": False, "error": bad, "plan": now.as_dict()}
        order = bracket_order(p, tif)
        if p.option and p.trail:
            # Schwab does not document trailing stops on options: its preview decides first.
            refused = self._preview_refusal(self._ensure(), order)
            if refused:
                rejected, why = refused
                head = (f"Schwab does not accept a trailing stop on this option: {why}" if rejected else
                        f"Schwab's preview did not confirm the trailing stop ({why})")
                return {"ok": False, "error": head.rstrip(".") + ". Nothing was sent: use a fixed stop or Auto B/E.",
                        "plan": now.as_dict()}
        intent = {"ticket_id": ticket_id, "symbol": p.symbol, "side": p.side, "qty": p.qty,
                  "limit": f(p.limit), "stop": f(p.stop) if p.stop else "", "target": f(p.target) if p.has_target else "",
                  "risk": float(p.planned_risk), "request": order}
        if p.stop_type == "autobe":
            self.store.add_auto_be(ticket_id, p.symbol)     # the user's consent for one stop move
        if not self.store.insert_ticket(intent):
            return {"ok": False, "error": "This ticket was already sent. Check thinkorswim."}
        log.warning("PLACE %s %s %s @ %s stop %s target %s", p.side, p.qty, p.symbol, p.limit,
                    p.stop, p.target)
        state["sent"] = True
        try:
            r = self._logged("place_order", lambda: self._ensure().place_order(self._hash, order))
        except Exception as e:   # timeout, connection reset: the order may or may not exist
            self._safe_update(ticket_id, "UNKNOWN", detail=repr(e)[:500])
            return {"ok": False, "status": "UNKNOWN", "ticket_id": ticket_id,
                    "error": "No answer from Schwab. The order MAY be live: check thinkorswim."}
        if r.status_code in (200, 201):
            tail = r.headers.get("Location", "").rstrip("/").split("/")[-1]
            oid = int(tail) if tail.isdigit() else None
            status = "ACCEPTED" if oid else "ACCEPTED_UNTRACKED"
            if not self._safe_update(ticket_id, status, order_id=oid):
                # The ticket stays SENDING (which blocks new tickets) until reconciled.
                return {"ok": False, "status": "UNKNOWN", "ticket_id": ticket_id, "order_id": oid,
                        "error": "Schwab accepted the order but the companion could not record it. "
                                 "Check thinkorswim."}
            return {"ok": True, "status": status, "order_id": oid, "ticket_id": ticket_id,
                    "plan": p.as_dict()}
        if r.status_code == 429:
            # Throttled before Schwab looked at the order: nothing was placed, a retry is safe
            # (it gets a new ticket id, so the record of this attempt stays intact).
            ra = r.headers.get("Retry-After")
            self._safe_update(ticket_id, "RATE_LIMITED", detail=f"Retry-After={ra} {r.text[:800]}")
            return {"ok": False, "status": "RATE_LIMITED", "ticket_id": ticket_id, "retry_after": ra,
                    "error": "Schwab throttled the order request (HTTP 429): nothing was placed. "
                             + (f"Retry in {ra} s." if ra else "Click again to retry.")}
        if 400 <= r.status_code < 500:
            # Schwab refused it: nothing was placed.
            self._safe_update(ticket_id, "REJECTED", detail=r.text[:1000])
            return {"ok": False, "status": "REJECTED", "ticket_id": ticket_id,
                    "error": f"Schwab rejected the order (HTTP {r.status_code}): {r.text[:300]}"}
        self._safe_update(ticket_id, "UNKNOWN", detail=f"HTTP {r.status_code}: {r.text[:500]}")
        return {"ok": False, "status": "UNKNOWN", "ticket_id": ticket_id,
                "error": f"Schwab answered HTTP {r.status_code}. The order MAY be live: check thinkorswim."}

    # ---- cancel unfilled entries -------------------------------------------

    def cancel_entry(self, order_id: int) -> dict:
        """Cancel one unfilled entry (and, for a bracket, its waiting stop and target)."""
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "order_id": order_id, "error": "Another order action is in progress."}
        try:
            return self._cancel_locked(int(order_id))
        except Exception as e:
            log.exception("cancel failed")
            return {"ok": False, "order_id": order_id, "error": f"Cancel failed: {e}"[:300]}
        finally:
            self._send_lock.release()

    def _cancel_locked(self, order_id: int) -> dict:
        client = self._ensure()
        r = self._logged("order_details", lambda: client.order_details(self._hash, order_id))
        if r.status_code != 200:
            return {"ok": False, "order_id": order_id, "error": f"Could not read the order (HTTP {r.status_code})."}
        o = r.json()
        sym = _symbol(o)
        gate = self._spread_gate(_all_symbols(o), order_id=order_id, symbol=sym)
        if gate:
            return gate
        ok, why = unfilled_entry(o)
        if not ok:
            self.store.log_action("cancel_entry", sym, order_id, "REFUSED", why)
            return {"ok": False, "order_id": order_id, "symbol": sym, "error": f"Not cancelled: {why}."}
        self.store.log_action("cancel_entry", sym, order_id, "SENDING")
        try:
            r = self._logged("cancel_order", lambda: client.cancel_order(self._hash, order_id))
        except Exception as e:
            self.store.log_action("cancel_entry", sym, order_id, "UNKNOWN", repr(e))
            return {"ok": False, "order_id": order_id, "symbol": sym,
                    "error": "No answer from Schwab: the entry may or may not be cancelled. Check thinkorswim."}
        if r.status_code not in (200, 201, 204):
            # Typical: it filled a moment before the cancel arrived.
            self.store.log_action("cancel_entry", sym, order_id, "REJECTED", f"HTTP {r.status_code} {r.text[:300]}")
            return {"ok": False, "order_id": order_id, "symbol": sym,
                    "error": f"Schwab refused the cancel (HTTP {r.status_code}). It may have filled: check positions."}
        # Confirm: only CANCELED with zero fills counts as done. Up to ~3 s of read-only checks.
        status, filled, final = "UNCONFIRMED", None, {}
        for _ in range(10):
            time.sleep(0.25)
            after = self._logged("order_details", lambda: client.order_details(self._hash, order_id))
            if after.status_code != 200:
                continue
            final = after.json()
            status = final.get("status", "UNCONFIRMED")
            fq = final.get("filledQuantity")
            filled = float(fq) if isinstance(fq, (int, float)) else None
            if status in ("CANCELED", "FILLED", "REJECTED", "EXPIRED") or (filled or 0) > 0:
                break
        self.store.log_action("cancel_entry", sym, order_id, status, f"filled {filled}")
        if (filled or 0) > 0:
            # A fill beat the cancel. Say whether the filled shares still have a live stop.
            stops = [k for oco in final.get("childOrderStrategies") or []
                     for k in oco.get("childOrderStrategies") or [] if k.get("orderType") == "STOP"]
            live_stop = any(k.get("status") in LIVE for k in stops)
            what = ("Its stop is live." if live_stop else
                    "NO LIVE STOP on those shares: fix it in thinkorswim now." if stops else
                    "It had no attached stop: check the position.")
            return {"ok": False, "order_id": order_id, "symbol": sym, "status": status,
                    "error": f"{filled:g} shares filled before the cancel. {what}"}
        if status == "CANCELED" and filled == 0:
            return {"ok": True, "order_id": order_id, "symbol": sym, "status": status, "error": None}
        return {"ok": False, "order_id": order_id, "symbol": sym, "status": status,
                "error": f"Cancel requested; Schwab still shows {status}. It can fill until Schwab "
                         "confirms. Watch Pending orders or check thinkorswim."}

    def cancel_all_entries(self, orders: list[dict]) -> dict:
        """Cancel every unfilled entry in the given (top-level) orders, one at a time."""
        targets = [o["orderId"] for o in orders if unfilled_entry(o)[0]]
        results = [self.cancel_entry(oid) for oid in targets]
        return {"ok": all(r["ok"] for r in results), "count": len(targets), "results": results}

    # ---- Protect fill: a partly filled bracket whose exits still wait at Schwab ----------------

    def protect_fill(self, order_id: int, orders: list[dict], known_terminal: set[int],
                     expect: dict | None = None) -> dict:
        """Cancel the UNFILLED rest of a partly filled bracket entry, then put one exit OCO (its stop +
        its farthest target) on the shares that filled. Schwab keeps a TRIGGER's exits waiting until
        the entry is fully filled, so the filled part had no working stop. On the user's click only;
        never buys more. See docs/PROTECT_FILL_PLAN.md."""
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "order_id": order_id, "error": "Another order action is in progress."}
        try:
            return self._protect_locked(int(order_id), orders, known_terminal, expect)
        except Exception as e:
            log.exception("protect fill failed")
            return {"ok": False, "order_id": order_id, "error": f"Protect fill failed: {e}"[:300]}
        finally:
            self._send_lock.release()

    @staticmethod
    def _exit_order(symbol: str, side: str, asset: str, n, stop: Decimal | None, trail: dict | None,
                    target: Decimal | None, duration: str) -> dict:
        """The one exit order Protect fill sends (the same shape _create_stop builds)."""
        from .bracket import stop_leg
        instr = {("EQUITY", True): "SELL", ("EQUITY", False): "BUY_TO_COVER",
                 ("OPTION", True): "SELL_TO_CLOSE", ("OPTION", False): "BUY_TO_CLOSE"}[(asset, side == "LONG")]
        leg = [{"instruction": instr, "quantity": n, "instrument": {"symbol": symbol, "assetType": asset}}]
        tk = ticks_for(asset)
        limit = None if target is None else {
            "orderStrategyType": "SINGLE", "orderType": "LIMIT", "session": "NORMAL", "duration": duration,
            "price": fmt(target, tk), "orderLegCollection": leg}
        if trail is None and stop is None:
            return limit
        st = stop_leg(trail or stop, leg, duration=duration, ticks=tk)
        return st if limit is None else {"orderStrategyType": "OCO", "childOrderStrategies": [limit, st]}

    def _protect_locked(self, order_id: int, orders: list[dict], known_terminal: set[int],
                        expect: dict | None = None) -> dict:
        from .orders import _leaves, stuck_entries
        client = self._ensure()
        r = self._logged("order_details", lambda: client.order_details(self._hash, order_id))
        if r.status_code != 200:
            return {"ok": False, "order_id": order_id, "error": f"Could not read the entry (HTTP {r.status_code})."}
        o = r.json()
        sym = _symbol(o)
        gate = self._spread_gate(_all_symbols(o), order_id=order_id, symbol=sym)
        if gate:
            return gate
        # First: an open outcome on this symbol (an unclear protect included) stays until Resolve.
        # Nothing below may log a row that would settle it.
        blocked = self._blocked(sym, client)
        if blocked:
            return blocked

        def refuse(why: str) -> dict:
            # Its own kind: a refusal sent nothing, so it must never block the symbol or settle a block.
            self.store.log_action("protect_refused", sym, order_id, "REJECTED", why)
            return {"ok": False, "order_id": order_id, "symbol": sym, "error": f"{why} Nothing was sent."}

        rows = stuck_entries([o])
        if not rows:
            if o.get("status") == "FILLED":
                return {"ok": True, "order_id": order_id, "symbol": sym, "message":
                        "The entry filled completely: Schwab has made its stop and targets live. Nothing was sent."}
            return refuse("This entry is no longer partly filled with waiting exits.")
        x = rows[0]
        if not x["protectable"]:
            return refuse(f"Not protected here: {x['why']}. Fix it in thinkorswim.")
        if expect is not None and _protect_mismatch(x, expect):
            return refuse("The entry changed since you confirmed (fills, stop or target): press Protect fill again.")
        side, asset = x["side"], x["asset"]
        unit_w, us = _units(asset)
        held, _ = self._position(client, sym)
        if abs(held) > 1e-9 and (held > 0) != (side == "LONG"):
            return refuse(f"Schwab shows {sym} held the other way ({held:g}).")
        if abs(held) > x["filled"] + 1e-9:
            return refuse(f"You hold {abs(held):g} {sym}, more than this entry filled ({x['filled']:g}). "
                          "New exits would make Schwab cancel the other shares' orders: set them in thinkorswim.")
        fresh = self._fresh_orders(client, orders)
        others = [p for p in pending_orders(fresh, terminal_ids(fresh) | known_terminal)
                  if p.live and p.group_id != order_id and p.symbol == sym]
        if others:
            return refuse(f"{sym} has {len(others)} other working order(s); new exits would make Schwab cancel them.")
        stop = None if x["stop"] is None else Decimal(str(x["stop"]))
        trail = None if x["trail"] is None else {**x["trail"], "offset": Decimal(str(x["trail"]["offset"]))}
        target = None if x["target"] is None else Decimal(str(x["target"]))
        dur = x["duration"]

        def count(v: float):
            return int(v) if float(v).is_integer() else v

        # Preview first: if Schwab would refuse the new exits, nothing is cancelled.
        refused = self._preview_refusal(client, self._exit_order(sym, side, asset, count(x["filled"]), stop,
                                                                 trail, target, dur))
        if refused:
            rejected, why = refused
            return refuse(("Schwab's preview refused the new exits: " if rejected else
                           "Schwab's preview did not confirm the new exits: ") + why.rstrip(".") + ".")

        self.store.log_action("protect", sym, order_id, "SENDING",
                              f"cancel the unfilled {x['remaining']:g} of {x['qty']:g}, then exits on {x['filled']:g}")
        log.warning("PROTECT FILL %s cancel rest of %s (%g of %g filled)", sym, order_id, x["filled"], x["qty"])
        unclear = ("The rest may still fill, and Schwab would then make the old stop and targets live. "
                   "Check thinkorswim, then press Resolve.")
        try:
            c = self._logged("cancel_order", lambda: client.cancel_order(self._hash, order_id))
            code = c.status_code
        except Exception as e:
            c, code = None, None
            log.warning("protect cancel: no answer (%r)", e)
        if code is not None and 400 <= code < 500:
            # A real refusal (typical: the rest filled a moment before the cancel, so the exits went live).
            self.store.log_action("protect", sym, order_id, "REJECTED", f"cancel HTTP {code} {c.text[:200]}")
            return {"ok": False, "order_id": order_id, "symbol": sym,
                    "error": f"Schwab refused the cancel (HTTP {code}). The rest may have filled: "
                             "check the position and its exits. Nothing else was sent."}
        # Accepted, no answer, or a server error: the cancel MAY have gone through. Only Schwab's own
        # status decides. The bracket's waiting exits must be final too, or the new exits could double them.
        status, final, kids_done = "UNCONFIRMED", {}, False
        for _ in range(20):
            time.sleep(0.25)
            a = self._logged("order_details", lambda: client.order_details(self._hash, order_id))
            if a.status_code != 200:
                continue
            final = a.json()
            status = final.get("status", "UNCONFIRMED")
            kids_done = all(k.get("status") in TERMINAL for k in _leaves(final))
            if status == "FILLED" or (status in TERMINAL and kids_done):
                break
        if status == "FILLED":
            self.store.log_action("protect", sym, order_id, "FINAL", "the rest filled before the cancel")
            return {"ok": True, "order_id": order_id, "symbol": sym, "message":
                    "The rest filled before the cancel: Schwab made the bracket's own stop and targets live. "
                    "Nothing else was sent; check them on the position."}
        if status != "CANCELED" or not kids_done:
            what = (f"Schwab still shows {status}" if status != "CANCELED"
                    else "the entry is cancelled but Schwab does not show its stop and targets cancelled")
            self.store.log_action("protect", sym, order_id, "UNKNOWN", f"cancel not confirmed: {what}")
            return {"ok": False, "order_id": order_id, "symbol": sym, "unresolved_close": True,
                    "error": f"Cancel requested; {what}. No exits were sent. " + unclear}
        try:
            return self._protect_after_cancel(client, x, final, sym, order_id, side, asset, stop, trail, target, dur)
        except Exception as e:
            log.exception("protect fill after the cancel")
            msg = (f"The unfilled rest of the {sym} entry WAS cancelled (with its waiting stop and targets), then "
                   f"something failed ({type(e).__name__}): new exits may or may not be working. "
                   "Check thinkorswim now, then press Resolve.")
            self.store.log_action("protect", sym, order_id, "UNKNOWN", msg)
            return {"ok": False, "order_id": order_id, "symbol": sym, "error": msg, "unresolved_close": True}

    def _protect_after_cancel(self, client, x: dict, final: dict, sym: str, order_id: int, side: str, asset: str,
                              stop, trail, target, dur) -> dict:
        unit_w, us = _units(asset)
        filled = float(final.get("filledQuantity") or 0)
        # Schwab's position can lag the fills: wait for it before protecting, never more than is there.
        now_qty, _ = self._position(client, sym)
        for _ in range(10):
            if abs(abs(now_qty) - filled) < 1e-9 or (abs(now_qty) > 1e-9 and (now_qty > 0) != (side == "LONG")):
                break
            if self.cooldown_left and self.cooldown_left() > 0:
                break
            time.sleep(0.5)
            now_qty, _ = self._position(client, sym)
        head = f"Cancelled the unfilled rest of the {sym} entry ({filled:g} of {x['qty']:g} filled)."
        if abs(now_qty) < 1e-9 or (now_qty > 0) != (side == "LONG"):
            gone = "no position" if abs(now_qty) < 1e-9 else f"{abs(now_qty):g} the other way"
            msg = head + f" WARNING: Schwab now shows {gone}: no exits were sent. Check thinkorswim now, then press Resolve."
            self.store.log_action("protect", sym, order_id, "UNKNOWN", msg)
            return {"ok": False, "order_id": order_id, "symbol": sym, "error": msg, "unresolved_close": True}
        protect = min(abs(now_qty), filled)
        uncovered = filled - protect if protect < filled - 1e-9 else 0.0
        if abs(abs(now_qty) - filled) > 1e-9:
            head += f" CHECK: Schwab shows {abs(now_qty):g} {us}, the entry filled {filled:g}; protecting {protect:g}."
        n = int(protect) if float(protect).is_integer() else protect
        maybe = False                  # an exit answer that MAY have placed the order: blocks until Resolve
        if trail or stop is not None:
            res = self._create_stop(client, sym, side, protect, asset, stop, [], set(), target=target,
                                    rebuild=True, trail=trail, duration=dur, exits_gone=True)
            maybe = not res.get("ok") and "MAY" in str(res.get("error") or "")
        else:
            instr = {("EQUITY", True): "SELL", ("EQUITY", False): "BUY_TO_COVER",
                     ("OPTION", True): "SELL_TO_CLOSE", ("OPTION", False): "BUY_TO_CLOSE"}[(asset, side == "LONG")]
            try:
                p = self._place_exit(client, sym, instr, asset, n, target, dur)
                code = p.status_code
            except Exception:
                code = None
            tgt_txt = fmt(target, ticks_for(asset))
            if code in (200, 201):
                first = f"Target {tgt_txt} on {protect:g} {unit_w}. "
            elif code is None or code >= 500:
                maybe = True
                first = f"No clear answer to the target {tgt_txt} (HTTP {code}): it MAY be working. "
            else:
                first = f"Schwab refused the target (HTTP {code}). "
            res = {"ok": False, "message": first + "There is NO STOP (the ticket had none): use Set stop."}
        msg = head + " " + (res.get("message") or res.get("error") or "")
        if x["dropped"]:
            msg += (" Target " + ", ".join(fmt(Decimal(str(t)), ticks_for(asset)) for t in x["dropped"])
                    + " was dropped (Schwab takes one exit OCO): use Partial for it.")
        if uncovered:
            msg += f" {uncovered:g} {unit_w} may have NO STOP: check thinkorswim, then press Resolve."
        if not res.get("ok") and (trail or stop is not None):
            msg += f" CHECK: the {protect:g} {unit_w} may have no stop. Use Move stop or thinkorswim."
        if maybe:
            msg += " Check thinkorswim, then press Resolve."
        final_st = "UNKNOWN" if uncovered or maybe else "DONE" if res.get("ok") else "CHECK"
        self.store.log_action("protect", sym, order_id, final_st, msg[:900])
        good = bool(res.get("ok")) and not uncovered
        return {"ok": good, "order_id": order_id, "symbol": sym, "message": msg,
                "error": None if good else msg, "unresolved_close": bool(uncovered or maybe)}

    # ---- symbol-level actions: cancel all of a symbol's orders, close the position ----------

    @staticmethod
    def _cancel_targets(symbol: str, orders: list[dict], known_terminal: set[int]) -> tuple[list[int], list[int]]:
        """Walk every order tree (descendants of finished parents included) and return
        (order ids to cancel so nothing stays working for this symbol, ids refused because they
        also involve another instrument, e.g. an option spread). A live order with legs is
        cancelled as a whole, which takes its waiting children with it; an OCO container has no
        legs, so its live stop/target leaves are cancelled one by one."""
        terminal = terminal_ids(orders) | known_terminal
        targets: list[int] = []
        mixed: list[int] = []

        def syms(node) -> set[str]:
            out = {(leg.get("instrument") or {}).get("symbol") for leg in node.get("orderLegCollection") or []}
            for ch in node.get("childOrderStrategies") or []:
                out |= syms(ch)
            return out

        def visit(node, covered: bool) -> None:
            oid = node.get("orderId")
            own = {(leg.get("instrument") or {}).get("symbol") for leg in node.get("orderLegCollection") or []}
            live = (bool(own) and node.get("status") in LIVE and oid not in terminal)
            if live and symbol in own and not covered:
                if syms(node) - {symbol}:
                    if oid not in mixed:
                        mixed.append(oid)
                    return
                if oid not in targets:
                    targets.append(oid)
                covered = True
            for ch in node.get("childOrderStrategies") or []:
                visit(ch, covered)

        for o in orders:
            visit(o, False)
        return targets, mixed

    def _fresh_orders(self, client, snapshot: list[dict] | None = None, symbol: str | None = None,
                      missed: list | None = None, known: set[int] | None = None) -> list[dict]:
        """Today's orders read now (one call), merged over the poller's snapshot, which already
        holds older working GTC orders from its 59-day sweep. Fresh data wins. With a symbol, its older
        unfinished stops and targets (GTC, from an earlier day) are read again too, one call each: the
        poller's copy can be a minute old and still show a stop that was replaced or cancelled. One that
        cannot be read raises, so nothing is sent on an old copy; a cancel passes `missed` instead and
        gets those ids there (it still cancels what it can see)."""
        if symbol:
            self.touched[symbol] = time.monotonic()      # the poller reads this symbol's older orders again soon
        now = datetime.now(timezone.utc)
        et_midnight = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
        start = (et_midnight - timedelta(hours=6)).astimezone(timezone.utc)
        r = self._logged("account_orders", lambda: client.account_orders(self._hash, start, now))
        if r.status_code != 200:
            raise RuntimeError(f"could not read current orders (HTTP {r.status_code})")
        found = {o["orderId"]: o for o in snapshot or [] if o.get("orderId") is not None}
        today = {o["orderId"]: o for o in r.json() or []}
        older = [oid for oid, o in found.items() if oid not in today and _has_open(o, symbol, known=known, exits=True)] if symbol else []
        found.update(today)
        if len(older) > OLDER_MAX and missed is None:
            raise Unread(f"{symbol} has {len(older)} older working orders, too many to check here: "
                               "use thinkorswim. Nothing was sent")
        for i, oid in enumerate(older):
            node, why = None, "not asked"
            if i < OLDER_MAX:
                try:
                    d = self._logged("order_details", lambda o=oid: client.order_details(self._hash, o))
                    node, why = (d.json() if d.status_code == 200 else None), f"HTTP {d.status_code}"
                except Exception as e:
                    why = type(e).__name__
            if isinstance(node, dict) and node.get("orderId") == oid:
                found[oid] = node
            elif missed is not None:
                missed.append(oid)
            else:
                raise Unread(f"an older {symbol} order ({oid}) could not be read ({why}), so its stop or "
                                   "target is not known. Nothing was sent; try again")
        return list(found.values())

    def _cancel_fast(self, client, symbol: str, orders: list[dict], known_terminal: set[int]) -> dict:
        """Send every cancel for the symbol at once, then confirm with one or two fresh reads."""
        targets, mixed = self._cancel_targets(symbol, orders, known_terminal)
        sent: dict[int, int | None] = {}
        for oid in targets:
            try:
                c = self._logged("cancel_order", lambda o=oid: client.cancel_order(self._hash, o))
                sent[oid] = c.status_code
            except Exception as e:
                sent[oid] = None
                self.store.log_action("cancel_order", symbol, oid, "UNKNOWN", repr(e))
        status: dict[int, str] = {}
        for _ in range(3):
            if not sent:
                break
            time.sleep(0.35)
            fresh = {o["orderId"]: o for o in self._fresh_orders(client)}
            for oid in sent:
                node = fresh.get(oid) or self._find_in(fresh.values(), oid)
                if node is None:   # older than today: ask for it directly
                    try:
                        r = self._logged("order_details", lambda o=oid: client.order_details(self._hash, o))
                        node = (r.json() if r.status_code == 200 else None) or {}
                    except Exception:
                        node = {}            # no answer: that cancel stays unconfirmed, the others still count
                status[oid] = node.get("status", "UNCONFIRMED")
            if all(s in TERMINAL for s in status.values()):
                break
        results = [{"order_id": oid, "status": status.get(oid, "UNCONFIRMED"), "http": code}
                   for oid, code in sent.items()]
        for x in results:
            self.store.log_action("cancel_order", symbol, x["order_id"], x["status"], f"http {x['http']}")
        pending = [x for x in results if x["status"] not in TERMINAL]
        return {"ok": not pending and not mixed, "results": results, "pending": pending,
                "mixed": mixed, "still_working": [x["order_id"] for x in pending]}

    @staticmethod
    def _find_in(orders, oid: int) -> dict | None:
        def walk(o):
            if o.get("orderId") == oid:
                return o
            for ch in o.get("childOrderStrategies") or []:
                hit = walk(ch)
                if hit:
                    return hit
            return None
        for o in orders:
            hit = walk(o)
            if hit:
                return hit
        return None

    def cancel_symbol_orders(self, symbol: str, orders: list[dict], known_terminal: set[int]) -> dict:
        """Cancel every working order for this symbol (entries, stops, targets). Position stays."""
        symbol = symbol.upper().strip()
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            client = self._ensure()
            missed: list = []
            res = self._cancel_fast(client, symbol, self._fresh_orders(client, orders, symbol, missed, known_terminal), known_terminal)
            n = len(res["results"])
            parts = [f"No working {symbol} orders." if n == 0 else
                     f"{symbol}: {n - len(res['pending'])} of {n} orders cancelled."]
            if res["pending"]:
                parts.append("Some are still working: check thinkorswim.")
            if res["mixed"]:
                parts.append(f"{len(res['mixed'])} order(s) also involve another contract (spread): "
                             "not cancelled, do it in thinkorswim.")
            if missed:
                res["ok"] = False
                parts.append(f"{len(missed)} older order(s) could not be read: check thinkorswim.")
            if n and not missed:
                parts.append(f"The {symbol} position has no stop from these orders now.")
            res["message"] = " ".join(parts)
            if not res["ok"]:
                res["error"] = res["message"]
            res["symbol"] = symbol
            return res
        except Exception as e:
            log.exception("cancel symbol failed")
            return {"ok": False, "symbol": symbol, "error": f"Cancel failed: {e}"[:300]}
        finally:
            self._send_lock.release()

    def _positions(self, client) -> list[dict]:
        r = self._logged("account_details", lambda: client.account_details(self._hash, fields="positions"))
        r.raise_for_status()
        return ((r.json() or {}).get("securitiesAccount") or {}).get("positions") or []

    def _held_with_exits(self, symbol: str, orders: list[dict], known_terminal: set[int]) -> str | None:
        """Why a new ticket must not go in on `symbol`, or None: the account holds it AND it has working
        orders (a fresh read merged over the poller's snapshot, which holds older GTC orders from its
        59-day sweep). Schwab would cancel those orders when the entry enters."""
        client = self._ensure()
        held, asset = self._position(client, symbol)
        if abs(held) < 1e-9:
            return None
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        working = [o for o in pending_orders(fresh, terminal_ids(fresh) | known_terminal)
                   if o.symbol == symbol and o.live]
        if not working:
            return None
        if asset == "OPTION":
            return (f"You already hold {abs(held):g} {symbol} with {len(working)} working order(s). A new ticket would "
                    "make Schwab cancel them and leave those contracts without a stop. Use Cancel orders on the position "
                    "first, send the ticket, then set one stop and target for the whole size. Nothing was sent.")
        return (f"You already hold {abs(held):g} {symbol} with {len(working)} working order(s). A new ticket would make "
                "Schwab cancel them and leave those shares without a stop. Use Add shares on the position (one stop "
                "for the whole size), or cancel its orders first. Nothing was sent.")

    def _position(self, client, symbol: str, positions: list[dict] | None = None) -> tuple[float, str | None]:
        for p in self._positions(client) if positions is None else positions:
            ins = p.get("instrument") or {}
            if ins.get("symbol") == symbol:
                return (float(p.get("longQuantity") or 0) - float(p.get("shortQuantity") or 0),
                        asset_of(ins))
        return 0.0, None

    @staticmethod
    def _leg_risk(symbol: str, qty: float, asset: str | None, positions: list[dict],
                  mixed: list[int]) -> str | None:
        """Why closing (part of) this position may split a spread or uncover a short, or None.
        An option leg is suspect when the account also holds the opposite side of the same type
        (call or put) on the same underlying: closing the long leaves that short uncovered,
        closing the short leaves the long alone. Long shares are suspect next to short calls
        (covered calls), short shares next to short puts. A working multi-leg order on the
        contract is suspect too. Positions alone cannot prove a pairing, so this asks, it never
        decides; the close itself is still one order on this symbol only."""
        def net(p):
            return float(p.get("longQuantity") or 0) - float(p.get("shortQuantity") or 0)

        def same(a, b):          # unknown on either side counts as a match: ask rather than miss
            return a is None or b is None or a == b

        me = next((p.get("instrument") or {} for p in positions
                   if (p.get("instrument") or {}).get("symbol") == symbol), {"symbol": symbol})
        if asset == "OPTION":
            und, pc = _option_id(me)
        else:
            und, pc = symbol.upper().lstrip("$"), None
        others = []
        for p in positions:
            ins = p.get("instrument") or {}
            n = net(p)
            if ins.get("symbol") == symbol or ins.get("assetType") != "OPTION" or abs(n) < 1e-9:
                continue
            o_und, o_pc = _option_id(ins)
            if not same(o_und, und):
                continue
            if asset == "OPTION":
                hit = same(o_pc, pc) and (n > 0) != (qty > 0)
            elif asset == "EQUITY":
                hit = n < 0 and same(o_pc, "CALL" if qty > 0 else "PUT")
            else:
                hit = False
            if hit:
                others.append((ins.get("symbol"), n))
        if not others and not mixed:
            return None
        held = ", ".join(f"{'LONG' if n > 0 else 'SHORT'} {abs(n):g} {s}" for s, n in others)
        if others and (asset == "EQUITY" or qty > 0) and any(n < 0 for _, n in others):
            why = f"You also hold {held}: closing {symbol} can leave that short UNCOVERED."
        elif others:
            why = f"You also hold {held}: this looks like one leg of a spread, closing it leaves the other leg alone."
        else:
            why = ""
        if mixed:
            why = (why + " " if why else "") + (f"{len(mixed)} working multi-leg order(s) include {symbol} "
                                                "(a spread order): Schwab may cancel or split them.")
        return why

    def close_position(self, symbol: str, orders: list[dict], known_terminal: set[int],
                       confirm_leg: bool = False) -> dict:
        """One market order for the whole position. Schwab cancels the symbol's other working
        orders (stop, target) itself when it enters (previewOrder warning, 2026-10-22), the way
        thinkorswim's Flatten works; the companion checks afterwards and cleans up anything left."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._close_locked(symbol, orders, known_terminal, confirm_leg)
        except Exception as e:
            log.exception("close failed")
            return {"ok": False, "symbol": symbol, "error": f"Close failed: {e}. Check thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    # RESTING: a "Keep working" partial limit, left working on purpose. Its outcome is not open, so it
    # never needs Resolve; _resting_gate refuses every action but Close and Cancel orders while it works.
    SETTLED = {"FLAT", "RATE_LIMITED", "REJECTED", "RESOLVED_MANUALLY", "DONE", "CHECK", "FINAL", "RESTING"}

    def _unresolved_close(self, symbol: str, client=None) -> dict | None:
        """The latest close or partial for this symbol, if its outcome is still open: SENDING /
        UNKNOWN (no answer), or a Schwab status that is not final (WORKING, QUEUED, SENT...). An
        open Schwab status is asked again first; once Schwab says it is final, it stops blocking.
        Until then no new close, partial, stop, target or trail is sent for the symbol. Looks back
        30 days, not just today: an unclear close before an overnight hold must still block."""
        start = datetime.now(timezone.utc) - timedelta(days=30)
        acts = [a for a in self.store.actions_since(start.isoformat())
                if a["kind"] in OUTCOME_KINDS and a["symbol"] == symbol]
        if not acts:
            return None
        last = acts[-1]
        st = last["status"]
        if st in ("SENDING", "UNKNOWN"):
            return last
        if st in TERMINAL or st in self.SETTLED:
            return None
        oid = last.get("order_id")
        if oid and client is not None:
            try:
                d = self._logged("order_details", lambda: client.order_details(self._hash, oid))
                now_st = d.json().get("status") if d.status_code == 200 else None
            except Exception:
                now_st = None
            if now_st in TERMINAL:
                self.store.log_action(last["kind"], symbol, oid, now_st, "final status, checked again at Schwab")
                return None
        return last

    def _resting_gate(self, symbol: str, client) -> dict | None:
        """A "Keep working" partial limit still at Schwab: every other action on the symbol is refused
        (Close and Cancel orders excepted). The app reads that lone closing LIMIT as a target, so a
        rebuild, Set target, Set stop or another partial would treat it as one, and Schwab's handling
        of a lone limit when another order enters is not documented: the exits could add up to more
        than the position. Checked at Schwab each time; an unreadable answer refuses."""
        start = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        rows = [a for a in self.store.actions_since(start)
                if a["symbol"] == symbol and a["kind"] in ("partial", "keep_working")]
        rest = next((a for a in reversed(rows) if a["status"] == "RESTING" and a.get("order_id")), None)
        if not rest:
            return None
        oid = rest["order_id"]
        if any(a["order_id"] == oid and a["created"] > rest["created"] for a in rows):
            return None                        # its final status was already seen
        try:
            d = self._logged("order_details", lambda: client.order_details(self._hash, oid))
            st = d.json().get("status") if d.status_code == 200 else None
        except Exception:
            st = None
        if st in TERMINAL:
            # Its own kind: as a "partial" it would be the newest outcome on the symbol and hide an earlier
            # Close that never got an answer (_unresolved_close looks at the latest one).
            self.store.log_action("keep_working", symbol, oid, st, "Keep working limit: final status at Schwab")
            return None
        return {"ok": False, "symbol": symbol,
                "error": (f"A Keep working limit for {symbol} is still working at Schwab" if st else
                          f"Could not read the Keep working limit for {symbol} at Schwab")
                         + ". Nothing sent. Press Cancel orders first (or Close), then try again."}

    def _blocked(self, symbol: str, client, resting: bool = True) -> dict | None:
        if resting:
            gate = self._resting_gate(symbol, client)
            if gate:
                return gate
        prior = self._unresolved_close(symbol, client)
        if not prior:
            return None
        return {"ok": False, "symbol": symbol, "unresolved_close": True,
                "error": f"A previous {symbol} {prior['kind']} ({prior['created'][11:19]} UTC, {prior['status']}) has an "
                         "open outcome. Check thinkorswim, then press Resolve before sending another order for it."}

    def _spread_gate(self, symbols, **extra) -> dict | None:
        """Refuse any single-leg action on a contract an active companion spread holds: a leg is
        never closed, stopped, targeted, trailed or cancelled alone (confirm_leg does not bypass
        this). Only the spread's own actions may touch it, or the user resolves the spread first."""
        sp = self.spreads.owner_of(symbols) if self.spreads else None
        if not sp:
            return None
        legs = " / ".join(l["symbol"].strip() for l in sp["legs"])
        return {"ok": False, **extra, "spread_id": sp["spread_id"],
                "error": f"That contract is a leg of a companion spread ({sp['kind']} {legs}, {sp['state']}). "
                         "Use the spread's own actions, or Resolve the spread first. Nothing was sent."}

    def resolve_spread(self, spread_id: str, orders: list[dict] | None = None) -> dict:
        """The user checked thinkorswim: release a spread that is BROKEN, EXPIRED_CHECK, NEEDS_ACTION or
        UNKNOWN (its contracts are free for single-leg actions again). Sends nothing. Refused while
        any working order (a fresh read) touches one of its contracts: an order replaced in
        thinkorswim gets a new id Schwab does not link to the old one."""
        sp = self.spreads.get(spread_id) if self.spreads else None
        if not sp:
            return {"ok": False, "error": "No such spread."}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "error": "Another order action is in progress."}
        try:
            client = self._ensure()
            fresh = self._fresh_orders(client, orders or [])
            # Older working orders too (a GTC replaced days ago), read now, never from a cache.
            now = datetime.now(timezone.utc)
            for status in RESOLVE_SWEEP:
                r = self._logged("account_orders", lambda st=status: client.account_orders(
                    self._hash, now - timedelta(days=59), now, status=st))
                if r.status_code != 200:
                    return {"ok": False, "spread_id": spread_id,
                            "error": f"Could not read older working orders (HTTP {r.status_code}): nothing released."}
                fresh += r.json() or []
            legs = {l["symbol"] for l in sp["legs"]}
            terminal = terminal_ids(fresh)
            live = sorted({o.get("orderId") for o in _nodes(fresh)
                           if o.get("orderId") not in terminal and o.get("status") not in TERMINAL
                           and _all_symbols({"orderLegCollection": o.get("orderLegCollection")}) & legs})
            if live:
                return {"ok": False, "spread_id": spread_id,
                        "error": f"Working order(s) {', '.join(map(str, live))} still touch this spread's "
                                 "contracts: cancel them in thinkorswim first, then Resolve."}
            ok, why = self.spreads.resolve(spread_id)
        except Exception as e:
            log.exception("resolve spread failed")
            return {"ok": False, "spread_id": spread_id, "error": f"Could not check the orders: {e}"[:300]}
        finally:
            self._send_lock.release()
        if ok:
            self.store.log_action("spread", None, None, "RESOLVED_MANUALLY", spread_id)
        return {"ok": ok, "spread_id": spread_id, "error": why}

    def resolve_close(self, symbol: str) -> None:
        """the user checked thinkorswim after an unclear close or partial; allow orders again."""
        sym = symbol.upper().strip()
        self.store.log_action("close", sym, None, "RESOLVED_MANUALLY", "resolved by the user")
        self.max_loss.resolve_checks(sym)

    def _guard_leg(self, symbol: str, qty: float, asset: str | None, positions: list[dict],
                   orders: list[dict], known_terminal: set[int]) -> dict | None:
        """Refuse (until the user confirms) a close or partial that may split a spread or uncover a
        short. `orders` should be a fresh read for an option (working multi-leg orders on it).
        A spread order still on its way out (PENDING_CANCEL / PENDING_REPLACE) counts: it can fill."""
        terminal = terminal_ids(orders) | known_terminal
        mixed: list[int] = []

        def visit(node) -> None:
            syms = {(leg.get("instrument") or {}).get("symbol") for leg in node.get("orderLegCollection") or []}
            if (symbol in syms and syms - {symbol} and node.get("orderId") not in terminal
                    and node.get("status") in LIVE | {"PENDING_CANCEL", "PENDING_REPLACE"}):
                mixed.append(node.get("orderId"))
            for ch in node.get("childOrderStrategies") or []:
                visit(ch)

        for o in orders:
            visit(o)
        why = self._leg_risk(symbol, qty, asset, positions, mixed)
        if not why:
            return None
        log.warning("LEG GUARD %s: %s", symbol, why)
        return {"ok": False, "symbol": symbol, "needs_confirm": True, "error": why + " Nothing was sent."}

    def _close_locked(self, symbol: str, orders: list[dict], known_terminal: set[int],
                      confirm_leg: bool = False, positions: list[dict] | None = None) -> dict:
        client = self._ensure()
        blocked = self._blocked(symbol, client, resting=False)   # Close takes a Keep working limit off too
        if blocked:
            return blocked
        positions = self._positions(client) if positions is None else positions
        qty, asset = self._position(client, symbol, positions)
        if abs(qty) < 1e-9:
            # Flat already: just make sure nothing is left working for the symbol.
            missed: list = []
            res = self._cancel_fast(client, symbol, self._fresh_orders(client, orders, symbol, missed, known_terminal),
                                    known_terminal)
            res["ok"] = res["ok"] and not missed
            self.store.log_action("close", symbol, None, "FLAT", f"nothing to close, {len(res['results'])} orders cancelled")
            return {"ok": res["ok"], "symbol": symbol, "message": f"{symbol} is already flat."
                    + (f" Cancelled {len(res['results'])} leftover order(s)." if res["results"] else ""),
                    "error": None if res["ok"] else "Some leftover orders are still working or could not be read: "
                                                  "check thinkorswim."}
        instr = {("EQUITY", True): "SELL", ("EQUITY", False): "BUY_TO_COVER",
                 ("OPTION", True): "SELL_TO_CLOSE", ("OPTION", False): "BUY_TO_CLOSE"}.get((asset, qty > 0))
        if not instr:
            return {"ok": False, "symbol": symbol, "error": f"Cannot close a {asset} position here."}
        if not confirm_leg:
            # Spread orders hold options: read them fresh only then, so a stock close stays as fast.
            seen = self._fresh_orders(client, orders) if asset == "OPTION" else orders
            guard = self._guard_leg(symbol, qty, asset, positions, seen, known_terminal)
            if guard:
                return guard
        size = abs(qty)
        order = {"orderStrategyType": "SINGLE", "orderType": "MARKET", "session": "NORMAL",
                 "duration": "DAY",
                 "orderLegCollection": [{"instruction": instr, "quantity": int(size) if size == int(size) else size,
                                         "instrument": {"symbol": symbol, "assetType": asset}}]}
        self.store.log_action("close", symbol, None, "SENDING", f"{instr} {size:g} MARKET")
        log.warning("CLOSE %s %s %s MARKET", instr, size, symbol)
        try:
            r = self._logged("place_order", lambda: client.place_order(self._hash, order))
        except Exception as e:
            self.store.log_action("close", symbol, None, "UNKNOWN", repr(e))
            return {"ok": False, "symbol": symbol, "unresolved_close": True,
                    "error": "No answer from Schwab on the close. It MAY have been sent (and your stop/target "
                             "cancelled by Schwab): check thinkorswim now."}
        if r.status_code == 429:
            self.store.log_action("close", symbol, None, "RATE_LIMITED", r.text[:300])
            return {"ok": False, "symbol": symbol,
                    "error": "Schwab throttled the close (HTTP 429): nothing was sent. Your stop/target are still working."}
        if r.status_code >= 500:
            self.store.log_action("close", symbol, None, "UNKNOWN", f"HTTP {r.status_code} {r.text[:300]}")
            return {"ok": False, "symbol": symbol, "unresolved_close": True,
                    "error": f"Schwab answered HTTP {r.status_code}: the close MAY have been sent. Check thinkorswim now."}
        if r.status_code not in (200, 201):
            self.store.log_action("close", symbol, None, "REJECTED", f"HTTP {r.status_code} {r.text[:300]}")
            return {"ok": False, "symbol": symbol,
                    "error": f"Schwab refused the close (HTTP {r.status_code}): {r.text[:200]}. "
                             "Your stop/target should still be working: check thinkorswim."}
        tail = r.headers.get("Location", "").rstrip("/").split("/")[-1]
        oid = int(tail) if tail.isdigit() else None
        final: dict = {}
        if oid:
            for _ in range(10):   # a market order usually fills well within a second
                time.sleep(0.3)
                d = self._logged("order_details", lambda: client.order_details(self._hash, oid))
                if d.status_code == 200:
                    final = d.json()
                    if final.get("status") in TERMINAL:
                        break
        filled = float(final.get("filledQuantity") or 0)
        legs = [e for a in final.get("orderActivityCollection") or [] if a.get("executionType") == "FILL"
                for e in a.get("executionLegs") or []]
        avg = (sum(e["price"] * e["quantity"] for e in legs) / sum(e["quantity"] for e in legs)) if legs else None
        status = final.get("status") or ("UNKNOWN" if oid is None else "SENT")
        self.store.log_action("close", symbol, oid, status,
                              f"{instr} {filled:g}/{size:g}" + (f" @ {avg:.4f}" if avg else ""))
        # Verify afterwards: anything still working for the symbol (Schwab should have cancelled
        # it) is cancelled now, and a flipped position is reported loudly.
        notes = []
        try:
            missed = []          # an older order that cannot be read never stops the clean-up of the others
            leftover = self._cancel_fast(client, symbol, self._fresh_orders(client, orders, symbol, missed, known_terminal),
                                         known_terminal | ({oid} if oid else set()))
            if leftover["results"]:
                notes.append(f"Cancelled {len(leftover['results'])} {symbol} order(s) Schwab had left working.")
            if missed:
                notes.append(f"Could not read {len(missed)} older {symbol} order(s): check thinkorswim for a stop or "
                             "target still working.")
            if not leftover["ok"]:
                notes.append("Some orders are still working: check thinkorswim.")
            after, _ = self._position(client, symbol)
            if abs(after) > 1e-9 and (after > 0) != (qty > 0):
                notes.append(f"WARNING: you are now {'LONG' if after > 0 else 'SHORT'} {abs(after):g} {symbol} "
                             "(a stop likely filled at the same moment). Fix it in thinkorswim now.")
        except Exception as e:
            notes.append(f"Could not verify afterwards ({e}). Check thinkorswim.")
        done = filled >= size - 1e-9
        head = (f"Closed {symbol}: {instr.replace('_', ' ').lower()} {filled:g} @ {avg:.2f}." if done and avg
                else f"Close sent, {filled:g} of {size:g} filled so far (Schwab: {status}).")
        text = " ".join([head] + notes)
        ok = done and not any(n.startswith(("WARNING", "Some", "Could")) for n in notes)
        return {"ok": ok, "symbol": symbol, "order_id": oid, "filled": filled, "qty": size, "avg": avg,
                "unresolved_close": not done and status not in TERMINAL,
                "message": text, "error": None if ok else text}

    # ---- move stop (B/E or any price) ------------------------------------------------------

    def move_stop(self, symbol: str, new_stop, orders: list[dict], known_terminal: set[int],
                  expect: dict | None = None, tif=None) -> dict:
        """Change the stop price of every live stop protecting this position, keeping each one
        inside its OCO (Schwab replace = PUT on the stop order). Quantity and everything else stay
        the same. Afterwards: verify the new stop is working and each OCO's target still is."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._move_stop_locked(symbol, new_stop, orders, known_terminal, expect=expect, tif=tif)
        except Exception as e:
            log.exception("move stop failed")
            return {"ok": False, "symbol": symbol, "error": f"Move stop failed: {e}. Check thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    def be_price(self, symbol: str, orders_today: list[dict], position_avg: float | None) -> float | None:
        """Break-even = the companion ticket's entry fill if it opened this position, else
        Schwab's average price."""
        b = self.r_basis(orders_today).get(symbol.upper().strip())
        return b["entry"] if b else position_avg

    def _move_stop_locked(self, symbol: str, new_stop, orders: list[dict], known_terminal: set[int],
                          only: str | None = None, allowed: set[int] | None = None, expect: dict | None = None,
                          tif=None) -> dict:
        """only = "LONG" | "SHORT": the automatic B/E move. Then nothing but an in-place replace of
        fixed stops on that side, each one inside the ticket's own order tree (allowed): no stop
        created, no trail rebuilt, and a stop that is already at or past the new price (checked on
        the final read of each stop) is left alone."""
        from .bracket import _to_tick
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked
        qty, asset = self._position(client, symbol)
        if abs(qty) < 1e-9:
            return {"ok": False, "symbol": symbol, "error": f"No open {symbol} position."}
        side = "LONG" if qty > 0 else "SHORT"
        if only and side != only:
            return {"ok": False, "symbol": symbol, "error": f"The position is {side} now, not {only}. Not moved."}
        pick, bad = pick_tif(tif, asset)
        if bad:
            return {"ok": False, "symbol": symbol, "error": bad}
        q = self.quote(symbol, max_age=0)
        tk = self._ticks(symbol, asset, q)
        unit, us = _units(asset)

        def f(v) -> str:
            return fmt(v, tk)
        price = Decimal(str(new_stop))
        # An off-grid stop goes to the tighter tick, never the looser one (long up, short down).
        price = _to_tick(price, ROUND_CEILING if side == "LONG" else ROUND_FLOOR, tk)
        if price <= 0:
            return {"ok": False, "symbol": symbol, "error": "Enter a stop price above 0."}
        bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
        if side == "LONG" and bid and price >= bid:
            return {"ok": False, "symbol": symbol,
                    "error": f"Stop {f(price)} is at or above the bid {f(bid)}: it would trigger now. Not moved."}
        if side == "SHORT" and ask and price <= ask:
            return {"ok": False, "symbol": symbol,
                    "error": f"Stop {f(price)} is at or below the ask {f(ask)}: it would trigger now. Not moved."}
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        terminal = terminal_ids(fresh) | known_terminal
        from .orders import pending_orders
        stops = [p for p in pending_orders(fresh, terminal)
                 if p.symbol == symbol and p.role == "STOP" and p.live and p.legs == 1 and p.exits(side)]
        if expect is not None:
            # A move dragged on a chart: the fresh read must still show the position and the stop the
            # chart showed. No stop created, no trailing stop replaced, from a chart.
            why = chart_expect_mismatch(expect, "stop", side, qty, stops, [])
            if why:
                return {"ok": False, "symbol": symbol, "error": why}
        if only and (not stops or any(p.order_type.startswith("TRAILING") for p in stops)):
            return {"ok": False, "symbol": symbol, "error": "No fixed stop to move (none, or a trailing stop). Not moved."}
        if only and any(p.order_id not in (allowed or set()) for p in stops):
            return {"ok": False, "symbol": symbol, "error": "A working stop is not from this ticket's order. Not moved."}
        if not stops:
            res = self._create_stop(client, symbol, side, qty, asset, price, fresh, terminal,
                                    duration=_exit_tif(pending_orders(fresh, terminal), symbol, side, pick))
            lone = [p for p in pending_orders(fresh, terminal)
                    if p.symbol == symbol and p.role == "TARGET" and p.live and p.exits(side)]
            if len(lone) == 1 and lone[0].price is not None:
                self._offer_swap(client, res, symbol, side, qty, price, Decimal(str(lone[0].price)), orders,
                                 known_terminal, tk, _exit_tif(lone, symbol, side, pick))
            return res
        if any(p.order_type.startswith("TRAILING") for p in stops):
            # A trailing stop cannot be replaced by a fixed one in place: send one new OCO (fixed
            # stop + the kept target); Schwab drops the trailing exits as it enters.
            pend = pending_orders(fresh, terminal)
            if any(p.symbol == symbol and p.live and p.role not in ("STOP", "TARGET") for p in pend):
                return {"ok": False, "symbol": symbol,
                        "error": f"{symbol} has other working orders that Schwab would cancel. Do this in thinkorswim."}
            _, target = self._exit_plan(pend, symbol, side, 0)
            self.store.log_action("move_stop", symbol, None, "SENDING", f"trailing -> fixed {f(price)}")
            return self._create_stop(client, symbol, side, abs(qty), asset, price, [], set(),
                                     target=Decimal(str(target)) if target is not None else None, rebuild=True,
                                     duration=_exit_tif(pend, symbol, side))
        over = sum(p.qty for p in stops) - abs(qty)
        for _ in range(3):       # a target just filled: Schwab takes its stop off (or cuts it) a moment later
            if over <= 1e-9 or len(stops) < 2:
                break
            time.sleep(0.4)
            fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
            terminal = terminal_ids(fresh) | known_terminal
            now_qty, _ = self._position(client, symbol)
            now_stops = [p for p in pending_orders(fresh, terminal)
                         if p.symbol == symbol and p.role == "STOP" and p.live and p.legs == 1 and p.exits(side)]
            if (abs(now_qty) < 1e-9 or (now_qty > 0) != (qty > 0) or not now_stops
                    or not {p.order_id for p in now_stops} <= {p.order_id for p in stops}
                    or any(p.order_type.startswith("TRAILING") for p in now_stops)):
                return {"ok": False, "symbol": symbol,
                        "error": f"{symbol} changed while its stop was being moved. Nothing was sent: look again."}
            qty, stops = now_qty, now_stops
            over = sum(p.qty for p in stops) - abs(qty)
        had_oco = any(p.oco_id is not None for p in stops)
        old_targets = {p.order_id for p in pending_orders(fresh, terminal)
                       if p.symbol == symbol and p.role == "TARGET" and p.live and p.exits(side)}
        had_targets = bool(old_targets)
        if over > 1e-9 and len(stops) > 1 and only:       # the poller looks again: nothing was sent
            raise Unread(f"the {symbol} stops cover {sum(p.qty for p in stops):g} {unit}, {abs(qty):g} are held "
                         "(a target just filled?). Nothing was sent")
        if over > 1e-9 and len(stops) > 1:
            return {"ok": False, "symbol": symbol,
                    "error": f"The working stops cover {sum(p.qty for p in stops):g} {unit}, you hold {abs(qty):g}. Moving "
                             "them would sell more than you have. Nothing was sent: check thinkorswim."}
        results = []
        for p in stops:
            r = self._logged("order_details", lambda o=p.order_id: client.order_details(self._hash, o))
            cur = r.json() if r.status_code == 200 else {}
            if cur.get("status") not in LIVE:
                results.append({"order_id": p.order_id, "ok": False, "unclear": bool(cur.get("status")),
                                "note": f"stop is {cur.get('status')}"})
                continue
            if only:
                was = _dec(cur.get("stopPrice"))
                if cur.get("orderType") not in ("STOP", "STOP_LIMIT") or was is None:
                    results.append({"order_id": p.order_id, "ok": False, "note": f"it is a {cur.get('orderType')} order now"})
                    continue
                if was >= price if side == "LONG" else was <= price:
                    results.append({"order_id": p.order_id, "ok": False, "note": f"already at {f(was)}, not loosened"})
                    continue
            legs = cur.get("orderLegCollection") or []

            def held_qty(l):
                """The old stop's size, never more than what is held now (its target may have sold part)."""
                v = float(l.get("quantity") or 0)
                v = min(v, abs(qty)) if len(stops) == 1 else v
                return int(v) if v.is_integer() else v
            body = {
                "orderStrategyType": "SINGLE", "orderType": cur.get("orderType", "STOP"),
                "session": cur.get("session", "NORMAL"), "duration": cur.get("duration", "DAY"),
                "stopPrice": f(price),
                "orderLegCollection": [{"instruction": l.get("instruction"),
                                        "quantity": held_qty(l),
                                        "instrument": {"symbol": (l.get("instrument") or {}).get("symbol"),
                                                       "assetType": asset_of(l.get("instrument"), "EQUITY")}}
                                       for l in legs],
            }
            if cur.get("orderType") == "STOP_LIMIT" and cur.get("price") is not None:
                body["price"] = cur.get("price")
            self.store.log_action("move_stop", symbol, p.order_id, "SENDING",
                                  f"{f(Decimal(str(cur.get('stopPrice') or 0)))} -> {f(price)}")
            try:
                rr = self._logged("replace_order", lambda o=p.order_id, b=body: client.replace_order(self._hash, o, b))
            except Exception as e:
                self.store.log_action("move_stop", symbol, p.order_id, "UNKNOWN", repr(e))
                results.append({"order_id": p.order_id, "ok": False, "unclear": True, "note": "no answer from Schwab"})
                continue
            if rr.status_code not in (200, 201):
                self.store.log_action("move_stop", symbol, p.order_id, "REJECTED", f"HTTP {rr.status_code} {rr.text[:200]}")
                results.append({"order_id": p.order_id, "ok": False, "unclear": rr.status_code >= 500,
                                 "note": f"Schwab refused (HTTP {rr.status_code}): {rr.text[:150]}"})
                continue
            tail = rr.headers.get("Location", "").rstrip("/").split("/")[-1]
            results.append({"order_id": p.order_id, "ok": True, "new_id": int(tail) if tail.isdigit() else None})
        # Verify: each new stop working at the new price, and the OCO's target still working.
        time.sleep(0.6)
        after = self._fresh_orders(client)
        # A stop inside a bracket or OCO of an earlier day (GTC) is not under today's orders: read its
        # tree, first in the list, so the new stop is seen with the target it is linked to.
        here = {o.get("orderId") for o in after}
        for gid in {p.group_id for p in stops} - here:
            d = self._logged("order_details", lambda o=gid: client.order_details(self._hash, o))
            tree = d.json() if d.status_code == 200 else None
            if isinstance(tree, dict) and tree.get("orderId") == gid:
                after.insert(0, tree)
        live_stops = [p for p in pending_orders(after, terminal_ids(after))
                      if p.symbol == symbol and p.role == "STOP" and p.live and p.exits(side)]
        live_targets = [p for p in pending_orders(after, terminal_ids(after))
                        if p.symbol == symbol and p.role == "TARGET" and p.live and p.exits(side)]
        at_new = [p for p in live_stops if p.stop is not None and abs(Decimal(str(p.stop)) - price) < Decimal("0.00001")]
        moved = sum(1 for x in results if x["ok"])
        # The OCO check only applies when the stop was in an OCO before the move.
        oco_kept = (not had_oco) or (bool(at_new) and all(p.oco_id is not None for p in at_new))
        covered = sum(p.qty for p in at_new)
        tq = sum(p.qty for p in live_targets)
        # Schwab clearly refused every move and the old stops still work: nothing changed, so no OCO warning.
        still = {p.order_id for p in live_stops}
        untouched = (moved == 0 and all(p.order_id in still for p in stops)
                     and not any(x.get("unclear") for x in results)
                     and old_targets <= {p.order_id for p in live_targets})
        notes = [f"Stop moved to {f(price)} on {covered:g} of {abs(qty):g} {unit}."]
        if untouched:
            old = ", ".join(sorted({f(Decimal(str(p.stop))) for p in stops if p.stop is not None}))
            notes = [f"Stop NOT moved to {f(price)}: the old stop{f' at {old}' if old else ''} is still working"
                     + (" with its target." if live_targets else ".")]
        elif had_oco:
            if live_targets and oco_kept:
                notes.append(f"OCO kept: target(s) still working ({tq:g} {us}) and linked to the stop.")
            elif live_targets:
                notes.append("WARNING: the new stop is NOT linked to the target (OCO broken): fix in thinkorswim.")
            else:
                notes.append("WARNING: the target is no longer working after the move. Check thinkorswim.")
        elif had_targets and not live_targets:
            notes.append("WARNING: a target was working before and is gone now. Check thinkorswim.")
        for x in results:
            if not x["ok"]:
                notes.append(f"Stop {x['order_id']} not moved: {x['note']}.")
        ok = (moved == len(stops) and covered >= abs(qty) - 1e-9 and oco_kept
              and (bool(live_targets) or not had_targets))
        self.store.log_action("move_stop", symbol, None, "DONE" if ok else "CHECK",
                              " ".join(notes)[:900])
        return {"ok": ok, "symbol": symbol, "stop": f(price), "moved": moved, "of": len(stops),
                "oco_kept": oco_kept, "message": " ".join(notes), "error": None if ok else " ".join(notes)}

    # ---- auto B/E: the ticket's one stop move at +1R ------------------------------------------

    def auto_breakeven(self, ticket_id: str, symbol: str, side: str, entry: float,
                       orders: list[dict], known_terminal: set[int]) -> dict:
        """Move the stop to break-even once, for a ticket sent with Auto B/E (the user's consent for
        this one move). The poller calls it after claiming the ticket (PENDING -> SENDING), so it
        never runs twice. Only "another action holds the lock" or "market closed" put it back to
        PENDING (nothing was sent); every other outcome is final, never retried."""
        symbol = symbol.upper().strip()
        long = side == "LONG"
        be = _to_tick(Decimal(str(entry)), ROUND_CEILING if long else ROUND_FLOOR)   # never below entry
        tk = EQUITY

        def done(state: str, text: str, ok: bool = False) -> dict:
            self.store.keep_trying(self.store.set_auto_be, ticket_id, state, text)
            self.store.log_action("auto_be", symbol, None, state, text)
            return {"ok": ok, "state": state, "message": text}

        if not market_open():
            self.store.keep_trying(self.store.set_auto_be, ticket_id, "PENDING", "market closed", only_from="SENDING")
            return {"ok": False, "state": "PENDING"}
        if not self._send_lock.acquire(timeout=10):
            self.store.keep_trying(self.store.set_auto_be, ticket_id, "PENDING", "another order action was running", only_from="SENDING")
            return {"ok": False, "state": "PENDING"}
        try:
            if (self.store.auto_be(ticket_id) or {}).get("state") == "SKIPPED":
                return {"ok": False, "state": "ENDED"}      # ended while it waited (an add): nothing to do
            if any(r["symbol"] == symbol for r in self.store.rest_rebuilds("PENDING") + self.store.rest_rebuilds("SENDING")):
                # A Keep working limit is working or its stop is about to come back: wait for that stop.
                self.store.keep_trying(self.store.set_auto_be, ticket_id, "PENDING", "waiting for the Keep working limit", only_from="SENDING")
                return {"ok": False, "state": "PENDING"}
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return done("SKIPPED", gate["error"])
            client = self._ensure()
            qty, asset = self._position(client, symbol)
            if abs(qty) < 1e-9 or (qty > 0) != long:
                return done("SKIPPED", f"no {side.lower()} {symbol} position any more")
            if asset == "OPTION":          # an option's B/E must sit on its own price grid
                tk = self._ticks(symbol, asset)
                be = _to_tick(Decimal(str(entry)), ROUND_CEILING if long else ROUND_FLOOR, tk)
            fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
            terminal = terminal_ids(fresh) | known_terminal
            # Only stops inside this ticket's own order tree (Schwab keeps a replaced stop there),
            # or in an exit OCO the companion itself rebuilt for it (new target, partial, set
            # stop): a re-entry or a stop rebuilt in thinkorswim is not what the user consented to move.
            t = self.store.get_ticket(ticket_id) or {}
            allowed: set[int] = set()

            def walk(o):
                if o.get("orderId") is not None:
                    allowed.add(o["orderId"])
                for ch in o.get("childOrderStrategies") or []:
                    walk(ch)
            roots = ([t["order_id"]] if t.get("order_id") else []) + self.store.auto_be_orders(ticket_id)
            first_fill = ""
            for i, oid in enumerate(roots):
                tree = self._find_in(fresh, oid)
                for _ in range(10):
                    if not tree or tree.get("status") != "REPLACED":
                        break
                    tree = _replacement(tree, fresh)
                if tree:
                    walk(tree)
                    if i == 0 and t.get("order_id"):
                        first_fill = min(_fill_times(tree), default="")
            # The position must still be the one the ticket opened: an entry fill on the symbol
            # from any other order since (an add, or a close and re-entry in thinkorswim) means
            # the user's consent no longer covers it. Unknown fill time: all of today's fills count.
            # Older GTC entries come from the poller's sweep and can be up to a sweep old: re-read
            # every entry on the symbol that still looks open (usually none) before trusting it.
            # Every node counts: an entry can sit inside an older OCO or TRIGGER group.
            open_entries: list[int] = []

            def entries(o):
                legs = o.get("orderLegCollection") or []
                if (o.get("orderId") is not None and o.get("orderId") not in allowed and o.get("status") in LIVE
                        and any((l.get("instrument") or {}).get("symbol") == symbol
                                and l.get("instruction") in _ENTRY_INSTR[side] for l in legs)):
                    open_entries.append(o["orderId"])
                for ch in o.get("childOrderStrategies") or []:
                    entries(ch)
            for o in fresh:
                entries(o)
            reread = []
            for oid in dict.fromkeys(open_entries):
                rr = self._logged("order_details", lambda o=oid: client.order_details(self._hash, o))
                if rr.status_code != 200:
                    return done("SKIPPED", f"could not re-read entry order {oid} on {symbol}: left as it is")
                reread.append(rr.json() or {})
            foreign = _foreign_entry(fresh + reread, symbol, side, first_fill, allowed)
            if foreign:
                return done("SKIPPED", f"the position was added to or re-entered by order {foreign} "
                                       "after this ticket's fill: left as it is")
            stops = [p for p in pending_orders(fresh, terminal)
                     if p.symbol == symbol and p.role == "STOP" and p.live and p.exits(side)]
            if not stops:
                return done("SKIPPED", "no working stop to move")
            if any(p.order_id not in allowed for p in stops):
                return done("SKIPPED", "the working stop is not from this ticket's order (a new trade, or a "
                                       "stop rebuilt in a new OCO): left as it is")
            if any(p.order_type.startswith("TRAILING") for p in stops):
                return done("SKIPPED", "the stop is a trailing stop now: left as it is")
            past = [p for p in stops if p.stop is not None
                    and (Decimal(str(p.stop)) >= be if long else Decimal(str(p.stop)) <= be)]
            if len(past) == len(stops):
                return done("DONE", f"stop already at or past B/E {fmt(be, tk)}", ok=True)
            if past:
                return done("SKIPPED", f"a stop is already past B/E {fmt(be, tk)}: moving all would loosen it")
            self.store.log_action("auto_be", symbol, None, "SENDING", f"+1R touched: stop to B/E {fmt(be, tk)}")
            r = self._move_stop_locked(symbol, be, fresh, terminal, only=side, allowed=allowed)
            return done("DONE" if r["ok"] else "FAILED",
                        (r.get("message") or r.get("error") or "")[:900], ok=r["ok"])
        except Unread as e:            # raised before anything is sent: wait and look again, a few times
            n = self.be_unread[ticket_id] = self.be_unread.get(ticket_id, 0) + 1
            if n >= BE_UNREAD_MAX:
                return done("FAILED", f"{e}. Check thinkorswim."[:300])
            self.store.keep_trying(self.store.set_auto_be, ticket_id, "PENDING", str(e)[:300], only_from="SENDING")
            return {"ok": False, "state": "PENDING", "message": str(e)}
        except Exception as e:
            log.exception("auto B/E failed")
            return done("FAILED", f"{e}. Check thinkorswim."[:300])
        finally:
            self._send_lock.release()

    # ---- trailing stop (Schwab-held) -----------------------------------------------------------

    @staticmethod
    def _trail_of(pend: list[PendingOrder], symbol: str, side: str) -> dict | None:
        """The live trailing stop's settings for this position, if its stop is a trailing stop."""
        for p in pend:
            if (p.symbol == symbol and p.live and p.role == "STOP" and p.order_type.startswith("TRAILING")
                    and p.exits(side) and p.trail_offset):
                return {"offset": Decimal(str(p.trail_offset)), "link": p.trail_link or "VALUE",
                        "basis": p.trail_basis or "MARK"}
        return None

    def set_trail(self, symbol: str, unit: str, value, basis: str, orders: list[dict], known_terminal: set[int],
                  rbasis: dict | None, prior_trail_level=None, tif=None) -> dict:
        """Replace the position's exits with one OCO: the kept target + a Schwab TRAILING_STOP for the
        whole size. A trail that starts looser than the current stop is allowed (the user's call,
        2026-10-25) and reported in the result."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._set_trail_locked(symbol, unit, value, basis, orders, known_terminal, rbasis, prior_trail_level, tif)
        except Exception as e:
            log.exception("trail failed")
            return {"ok": False, "symbol": symbol, "error": f"Trail failed: {e}. Check thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    def _set_trail_locked(self, symbol, unit, value, basis, orders, known_terminal, rbasis, prior_trail_level=None,
                          tif=None) -> dict:
        from .bracket import trail_level, trail_spec
        from .orders import pending_orders
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked
        qty, asset = self._position(client, symbol)
        if abs(qty) < 1e-9:
            return {"ok": False, "symbol": symbol, "error": f"No open {symbol} position."}
        if asset not in ("EQUITY", "OPTION"):
            return {"ok": False, "symbol": symbol, "error": f"Trailing stops are not available for a {asset} position here."}
        pick, bad = pick_tif(tif, asset)
        if bad:
            return {"ok": False, "symbol": symbol, "error": bad}
        side = "LONG" if qty > 0 else "SHORT"
        q = self.quote(symbol, max_age=0)
        tk = self._ticks(symbol, asset, q)
        unit_w, us = _units(asset)
        rps = None
        if (unit or "").upper() == "R":
            if not rbasis or rbasis.get("side") != side or not rbasis.get("rps"):
                return {"ok": False, "symbol": symbol,
                        "error": "A trail in R needs the frozen 1R of a companion entry. Use $ or %."}
            rps = Decimal(str(rbasis["rps"]))
        spec, err = trail_spec(unit, value, rps, basis, tk)
        if err:
            return {"ok": False, "symbol": symbol, "error": err}
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        pend = pending_orders(fresh, terminal_ids(fresh) | known_terminal)
        others = [p for p in pend if p.symbol == symbol and p.live and p.role not in ("STOP", "TARGET")]
        if others:
            return {"ok": False, "symbol": symbol,
                    "error": f"{symbol} has other working orders ({len(others)}) that Schwab would cancel. "
                             "Set this trail in thinkorswim."}
        stop, target = self._exit_plan(pend, symbol, side, 0)
        if stop is None and prior_trail_level is not None:
            stop = prior_trail_level          # changing a trail: compare with where it has reached
        ref = Decimal(str(_basis_price(q, spec["basis"]) or 0))
        start = trail_level(ref, spec, side, tk) if ref else None
        looser = (start is not None and stop is not None
                  and (start < Decimal(str(stop)) if side == "LONG" else start > Decimal(str(stop))))
        note = (f" It starts about {fmt(start, tk)}, looser than your stop {fmt(Decimal(str(stop)), tk)} by "
                f"{fmt(abs(start - Decimal(str(stop))), tk)}/{us}." if looser else "")
        self.store.log_action("trail", symbol, None, "SENDING",
                              f"{_trail_txt(spec)}, {abs(qty):g} {us}" + (f", start ~{fmt(start, tk)}" if start else ""))
        # Schwab's API has no documented answer on trailing stops for options: ask its preview
        # first and send nothing it would refuse (the working stop and target stay as they are).
        res = self._create_stop(client, symbol, side, abs(qty), asset, None, [], set(),
                                target=Decimal(str(target)) if target is not None else None, rebuild=True, trail=spec,
                                preview=asset == "OPTION", duration=_exit_tif(pend, symbol, side, pick))
        if res.get("not_sent"):
            self.store.log_action("trail", symbol, None, "REJECTED", res["error"])
            return {"ok": False, "symbol": symbol, "error": res["error"]}
        msg = (res.get("message") or res.get("error") or "Not confirmed: check thinkorswim.") + note
        self.store.log_action("trail", symbol, None, "DONE" if res.get("ok") else "CHECK", msg)
        return {"ok": bool(res.get("ok")), "symbol": symbol, "message": msg, "looser": looser,
                "start": fmt(start, tk) if start else None, "error": None if res.get("ok") else msg}

    # ---- set target (price or R) -----------------------------------------------------------

    def _restart_note(self, symbol: str, side: str, trail: dict, prior_level) -> str:
        """A rebuilt trailing stop starts again from the current price; say when that is
        looser than where the old one had trailed to."""
        from .bracket import trail_level
        if prior_level is None:
            return " The trail restarts from the current price."
        q = self.quote(symbol, max_age=0)
        ref = _basis_price(q, trail["basis"])
        if not ref:
            return " The trail restarts from the current price."
        tk = q.get("ticks") or EQUITY
        start = trail_level(Decimal(str(ref)), trail, side, tk)
        prior = Decimal(str(prior_level))
        looser = start < prior if side == "LONG" else start > prior
        return (f" The trail restarts about {fmt(start, tk)}, looser than the ~{fmt(prior, tk)} it had reached."
                if looser else f" The trail restarts about {fmt(start, tk)}.")

    def _trail_restart_check(self, symbol: str, side: str, asset: str, trail: dict | None, pend: list,
                             info: dict | None, choice: dict | None) -> tuple[dict | None, Decimal | None]:
        """Before an action that rebuilds the exits (Replace target, partial) of a position with a
        trailing stop: a new trailing order starts again from the current price, which can give back
        what the old trail had gained. Nothing is sent until the user picks, for THIS trailing order
        (its id comes back with the choice): "restart" (rebuild the trail) or "fixed" (end the trail,
        a fixed STOP at the level it had reached, at most the level the user approved). Always asked:
        the app's level comes from its own polled marks, so Schwab's real level can be tighter than it
        knows. `info` is the dashboard row's trail (order_id, level, estimated, best). Returns
        (refusal, fixed stop)."""
        from decimal import ROUND_CEILING
        from .bracket import _to_tick, trail_level
        if not trail:
            if (choice or {}).get("choice"):     # chosen for a trail that is gone: never act on what replaced it
                return ({"ok": False, "symbol": symbol,
                         "error": "The trailing stop you chose for is gone (filled, cancelled or replaced). "
                                  "Nothing sent. Check the position's exits, then try again."}, None)
            return None, None
        long = side == "LONG"
        live = next((p for p in pend if p.symbol == symbol and p.live and p.role == "STOP"
                     and p.order_type.startswith("TRAILING") and p.exits(side)), None)
        oid = live.order_id if live else None
        if not (info and oid is not None and str(info.get("order_id")) == str(oid)):
            info = None                          # the row's trail is another order: its level does not count
        q = self.quote(symbol, max_age=0)
        tk = self._ticks(symbol, asset, q)
        # The level it reached, rounded once and the safe way (a long's stop down, a short's up).
        raw = None
        if info and info.get("estimated") is False and info.get("level") is not None:
            raw = Decimal(str(info["level"]))    # Schwab's own number
        elif info and info.get("best") and trail.get("link") in ("VALUE", "PERCENT"):
            best = Decimal(str(info["best"]))
            off = best * trail["offset"] / 100 if trail["link"] == "PERCENT" else trail["offset"]
            raw = best - off if long else best + off
        reached = _to_tick(raw, ROUND_FLOOR if long else ROUND_CEILING, tk) if raw is not None and raw > 0 else None
        c = choice or {}
        changed = ""
        if c.get("choice") in ("restart", "fixed"):
            if oid is None or str(c.get("order")) != str(oid):
                changed = "The trailing order changed since you chose. "
            elif c["choice"] == "restart":
                return None, None
            else:
                try:
                    approved = Decimal(str(c.get("reached")))
                    approved = approved if approved.is_finite() and approved > 0 else None
                except Exception:
                    approved = None
                if reached is None or approved is None:
                    return ({"ok": False, "symbol": symbol,
                             "error": "No trail level known to fix the stop at. Nothing sent. Use Move stop with a price."},
                            None)
                if approved > reached if long else approved < reached:
                    changed = "The trail level the app knows changed since you chose. "
                else:
                    bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
                    through = (long and (not bid or approved >= bid)) or (not long and (not ask or approved <= ask))
                    if through:
                        return ({"ok": False, "symbol": symbol,
                                 "error": f"The trail level {fmt(approved, tk)} is at or through the market "
                                          f"({fmt(bid, tk)} / {fmt(ask, tk)}): the trail may be firing. Nothing sent. "
                                          "Check thinkorswim."}, None)
                    return None, approved
        ref = _basis_price(q, trail["basis"])
        start = trail_level(Decimal(str(ref)), trail, side, tk) if ref else None
        if reached is not None and start is not None:
            looser = start < reached if long else start > reached
            what = (f"The trailing stop has reached about {fmt(reached, tk)}. This sends a new OCO, which restarts "
                    f"the trail about {fmt(start, tk)}" +
                    (f" ({abs(reached - start):.2f} looser)." if looser else
                     ". Schwab's real level can be tighter than the app knows (it checks prices every few seconds)."))
        elif reached is not None:
            what = (f"The trailing stop has reached about {fmt(reached, tk)}. This sends a new OCO, which restarts "
                    "the trail from the current price.")
        else:
            what = ("This sends a new OCO, which restarts the trailing stop from the current price"
                    + (f" (about {fmt(start, tk)})" if start is not None else "")
                    + ". The level it had reached is not known, so it cannot be kept as a fixed stop.")
        return ({"ok": False, "symbol": symbol, "needs_trail_choice": True, "trail_order": oid,
                 "reached": fmt(reached, tk) if reached is not None else None,
                 "start": fmt(start, tk) if start is not None else None,
                 "error": changed + what + " Nothing sent yet."}, None)

    def set_target(self, symbol: str, price, r_mult, orders: list[dict], known_terminal: set[int],
                   basis: dict | None, prior_trail_level=None, trail_choice: dict | None = None,
                   trail_info: dict | None = None, expect: dict | None = None, tif=None) -> dict:
        """Put one target on the whole position, at a price or at R x the frozen risk (entry fill
        and original stop of the companion ticket). One fixed stop + one target in one OCO: the target is
        replaced in place (issue 16). Otherwise sent as ONE new OCO with the current stop for the full size;
        Schwab drops the old exits as it enters, so the stop is never removed first.
        With a trailing stop, the user chooses first: see _trail_restart_check."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._set_target_locked(symbol, price, r_mult, orders, known_terminal, basis, prior_trail_level,
                                           trail_choice, trail_info, expect, tif)
        except Exception as e:
            log.exception("set target failed")
            return {"ok": False, "symbol": symbol, "error": f"Set target failed: {e}. Check thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    def _set_target_locked(self, symbol, price, r_mult, orders, known_terminal, basis, prior_trail_level=None,
                           trail_choice=None, trail_info=None, expect=None, tif=None) -> dict:
        from decimal import ROUND_CEILING, ROUND_HALF_UP
        from .bracket import _to_tick
        from .orders import pending_orders
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked
        qty, asset = self._position(client, symbol)
        if abs(qty) < 1e-9:
            return {"ok": False, "symbol": symbol, "error": f"No open {symbol} position."}
        side = "LONG" if qty > 0 else "SHORT"
        q = self.quote(symbol, max_age=0)
        tk = self._ticks(symbol, asset, q)
        unit_w, us = _units(asset)

        def f(v) -> str:
            return fmt(v, tk)
        if r_mult:
            b = basis
            if not b or b.get("side") != side or not b.get("rps"):
                return {"ok": False, "symbol": symbol,
                        "error": "R needs the entry and original stop of a companion ticket. Type a price instead."}
            move = Decimal(str(b["rps"])) * Decimal(str(r_mult))
            raw = Decimal(str(b["entry"])) + (move if side == "LONG" else -move)
            target = _to_tick(raw, ROUND_FLOOR if side == "LONG" else ROUND_CEILING, tk)
        else:
            try:
                target = Decimal(str(price))
                on_grid = target.is_finite() and target > 0 and _to_tick(target, ROUND_HALF_UP, tk) == target
            except Exception:
                return {"ok": False, "symbol": symbol, "error": "Enter a target price."}
            if not on_grid:       # a typed price is sent as typed or not at all, like the ticket
                return {"ok": False, "symbol": symbol,
                        "error": f"Target must be a valid price in "
                                 f"{f(tick(target if target.is_finite() and target > 0 else Decimal(1), tk))} steps."}
        bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
        if target <= 0 or (side == "LONG" and ask and target <= ask) or (side == "SHORT" and bid and target >= bid):
            return {"ok": False, "symbol": symbol,
                    "error": f"Target {f(target)} is at or through the market ({f(bid)} / {f(ask)}): "
                             "it would fill now. Use a partial or Close instead."}
        pick, bad = pick_tif(tif, asset)
        if bad:
            return {"ok": False, "symbol": symbol, "error": bad}
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        pend = pending_orders(fresh, terminal_ids(fresh) | known_terminal)
        if expect is not None:
            # A target dragged on a chart: the fresh read must still show the position and the single
            # target the chart showed, and no trailing stop.
            why = chart_expect_mismatch(
                expect, "target", side, qty,
                [p for p in pend if p.symbol == symbol and p.role == "STOP" and p.live and p.exits(side)],
                [p for p in pend if p.symbol == symbol and p.role == "TARGET" and p.live and p.exits(side)])
            if why:
                return {"ok": False, "symbol": symbol, "error": why}
        others = [p for p in pend if p.symbol == symbol and p.live and p.role not in ("STOP", "TARGET")]
        if others:
            return {"ok": False, "symbol": symbol,
                    "error": f"{symbol} has other working orders ({len(others)}) that Schwab would cancel. "
                             "Set this target in thinkorswim."}
        stop, _ = self._exit_plan(pend, symbol, side, 0)
        trail = self._trail_of(pend, symbol, side)
        label = f"{r_mult:g}R = {f(target)}" if r_mult else f(target)
        refusal, fixed = self._trail_restart_check(symbol, side, asset, trail, pend, trail_info, trail_choice)
        if refusal:
            return refusal
        ended = ""
        if fixed is not None:            # the user chose to end the trail at the level it had reached
            trail, stop = None, fixed
            ended = " The trail ended: the stop is fixed where it had reached."
        if trail:
            self.store.log_action("set_target", symbol, None, "SENDING", f"target {label} + {_trail_txt(trail)}")
            res = self._create_stop(client, symbol, side, abs(qty), asset, None, [], set(), target=target,
                                    rebuild=True, trail=trail, duration=_exit_tif(pend, symbol, side))
            msg = (res["message"] if res.get("closed") else
                   (f"Target set at {label} with the trailing stop ({_trail_txt(trail)}) as one OCO."
                    if res.get("ok") else res.get("error") or res.get("message") or "Not confirmed: check thinkorswim.")
                   + self._restart_note(symbol, side, trail, prior_trail_level))
            self.store.log_action("set_target", symbol, None, "DONE" if res.get("ok") else "CHECK", msg)
            return {"ok": bool(res.get("ok")), "symbol": symbol, "target": f(target), "message": msg,
                    "error": None if res.get("ok") else msg}
        if stop is None:
            # No stop to pair it with: a lone target (the row keeps showing NO STOP SEEN).
            instr = {("EQUITY", True): "SELL", ("EQUITY", False): "BUY_TO_COVER",
                     ("OPTION", True): "SELL_TO_CLOSE", ("OPTION", False): "BUY_TO_CLOSE"}.get((asset, side == "LONG"))
            return self._lone_target(client, symbol, side, abs(qty), asset, instr, target, label,
                                     _exit_tif(pend, symbol, side, pick), pend, tk, unit_w)
        if fixed is None:
            # One fixed stop + one target in the same OCO: change only the target, in place (issue 16:
            # some accounts refuse a new OCO for shares the old exits still hold; Move stop already
            # works this way). Anything else keeps the new-OCO path below.
            inplace = self._replace_target(client, symbol, side, abs(qty), target, label, pend, fresh, tk, unit_w)
            if inplace is not None:
                return inplace
        self.store.log_action("set_target", symbol, None, "SENDING", f"target {label} + stop {stop}, {abs(qty):g} {us}")
        res = self._create_stop(client, symbol, side, abs(qty), asset, Decimal(str(stop)), [], set(),
                                target=target, rebuild=True, duration=_exit_tif(pend, symbol, side))
        msg = (res["message"] if res.get("closed") else
               f"Target set at {label} with stop {stop} for {abs(qty):g} {unit_w} as one OCO." + ended + res.get("note", "")
               if res.get("ok") else res.get("error") or res.get("message") or "Not confirmed: check thinkorswim.")
        self.store.log_action("set_target", symbol, None, "DONE" if res.get("ok") else "CHECK", msg)
        out = {"ok": bool(res.get("ok")), "symbol": symbol, "target": f(target), "message": msg,
               "error": None if res.get("ok") else msg}
        if fixed is None:
            out.update({k: res[k] for k in ("refused", "order_id") if k in res})
            self._offer_swap(client, out, symbol, side, qty, Decimal(str(stop)), target, orders, known_terminal, tk,
                             _exit_tif(pend, symbol, side))
        return out

    # ---- stop + target in one click --------------------------------------------------------------
    # A user report, 2026-12-22: some accounts count a stop (or target) that is still working AND the new stop + target
    # OCO as two sells of the same shares and reject the OCO as oversold. So with one exit working, that
    # exit is cancelled and confirmed gone first, on the user's confirm, and only then does the pair go in.

    def set_exits(self, symbol: str, stop, target, orders: list[dict], known_terminal: set[int], tif=None,
                  swap: dict | None = None) -> dict:
        """One stop + one target for the whole position as one OCO. A blank price keeps the working one.
        With one exit already working nothing is sent until `swap` (what the page's confirm showed) comes back."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._set_exits_locked(symbol, stop, target, orders, known_terminal, tif, swap)
        except Exception as e:
            log.exception("stop + target failed")
            return {"ok": False, "symbol": symbol, "error": f"Stop + target failed: {e}. Check thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    @staticmethod
    def _swap_offer(symbol: str, size: float, old: PendingOrder, stop: Decimal, target: Decimal, tk) -> dict:
        """What the page's confirm shows, and what must still be true when it comes back."""
        was = old.stop if old.role == "STOP" else old.price
        name, px = ("stop" if old.role == "STOP" else "target"), fmt(Decimal(str(was)), tk)
        back = fmt(Decimal(str(was)) if old.role == "STOP" else stop, tk)
        return {"order_id": old.order_id, "qty": size, "price": px, "stop": fmt(stop, tk), "target": fmt(target, tk),
                "text": (f"Replace the working {symbol} {name} {px} with stop {fmt(stop, tk)} + target {fmt(target, tk)} "
                         f"as one OCO on {size:g}?\n\nThe {name} is cancelled first, then the pair goes in: "
                         + ("the position has NO STOP for a few seconds. " if old.role == "STOP" else "")
                         + f"If Schwab refuses the pair, the app sends stop {back} alone.")}

    def _offer_swap(self, client, res: dict, symbol: str, side: str, qty: float, stop: Decimal, target: Decimal,
                    orders: list[dict], known_terminal: set[int], tk, dur: str) -> None:
        """After Set stop / Set target: when Schwab clearly refused the pair (its preview, the send, or a
        rejection just after), add the swap for the page to ask about. Sends nothing; never on an unclear answer."""
        if res.get("ok"):
            return
        try:
            if not res.get("refused"):
                oid = res.get("order_id")
                if not oid or self._exit_outcome(client, oid) != "DEAD":
                    return
            fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
            mine = [p for p in pending_orders(fresh, terminal_ids(fresh) | known_terminal) if p.symbol == symbol]
            if any(not p.live for p in mine):      # still being cancelled or changed: not known yet
                return
            if not mine:            # the refused order took the old exit with it
                res["needs_swap"] = {"order_id": None, "qty": abs(qty), "stop": fmt(stop, tk), "target": fmt(target, tk),
                                     "tif": "GTC" if _gtc(dur) else "DAY",
                                     "text": f"{symbol} has NO working stop or target now. Send stop {fmt(stop, tk)} + "
                                             f"target {fmt(target, tk)} as one {'GTC ' if _gtc(dur) else 'Day '}OCO on {abs(qty):g}?"}
            elif len(mine) == 1 and self._swappable(fresh, mine[0], side, abs(qty)) is None:
                res["needs_swap"] = self._swap_offer(symbol, abs(qty), mine[0], stop, target, tk)
        except Exception:
            log.exception("could not prepare the stop + target swap for %s", symbol)

    def _swappable(self, fresh: list[dict], p: PendingOrder, side: str, size: float) -> str | None:
        """Why this one working order cannot be swapped for a stop + target pair, or None."""
        if p.role not in ("STOP", "TARGET") or not p.exits(side) or p.legs != 1:
            return "it is not a plain stop or target"
        if p.order_type.startswith("TRAILING"):
            return "it is a trailing stop: use Set target, which keeps the trail"
        if p.order_type != ("STOP" if p.role == "STOP" else "LIMIT") or (p.stop if p.role == "STOP" else p.price) is None:
            return f"it is a {p.order_type} order"
        if abs(p.qty - size) > 1e-9:
            return f"it covers {p.qty:g} of {size:g}"
        raw = self._find_in(fresh, p.order_id) or {}
        if (raw.get("session") not in (None, "NORMAL") or raw.get("stopType") not in (None, "STANDARD")
                or raw.get("specialInstruction") or raw.get("stopPriceLinkBasis")):
            return "it has a setting this app does not copy (session, trigger or special instruction)"
        return None

    def _exit_outcome(self, client, oid: int) -> str:
        """Where the exit order just sent stands, asked for about 3 s: LIVE (every leaf working), DEAD (every
        leaf final, nothing filled), FILLED (something filled), UNKNOWN, or UNREAD (never answered)."""
        from .orders import _leaves
        seen = "UNREAD"
        for i in range(8):
            if i:
                time.sleep(0.4)
            try:
                r = self._logged("order_details", lambda: client.order_details(self._hash, oid))
                tree = r.json() if r.status_code == 200 else None
            except Exception:
                tree = None
            if not isinstance(tree, dict) or tree.get("orderId") != oid:
                continue
            leaves = list(_leaves(tree)) or [tree]
            if any(float(x.get("filledQuantity") or 0) > 0 or x.get("status") == "FILLED" for x in leaves):
                return "FILLED"
            sts = [x.get("status") for x in leaves]
            if all(st in TERMINAL and st != "REPLACED" for st in sts):
                return "DEAD"
            if all(st in ("WORKING", "PENDING_ACTIVATION", "AWAITING_STOP_CONDITION") for st in sts):
                return "LIVE"
            seen = "LIVE" if all(st in LIVE for st in sts) else "UNKNOWN"      # accepted or queued: given time to settle
        return seen

    def _set_exits_locked(self, symbol, stop, target, orders, known_terminal, tif, swap) -> dict:
        from decimal import ROUND_HALF_UP
        from .bracket import _to_tick
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked

        def no(why: str, **kw) -> dict:
            return {"ok": False, "symbol": symbol, "error": f"{why} Nothing was sent.", **kw}
        qty, asset = self._position(client, symbol)
        if abs(qty) < 1e-9:
            return no(f"No open {symbol} position.")
        if asset not in ("EQUITY", "OPTION"):
            return no(f"Cannot set exits on a {asset} position here.")
        side, size, long = ("LONG" if qty > 0 else "SHORT"), abs(qty), qty > 0
        pick, bad = pick_tif(tif, asset)
        if bad:
            return {"ok": False, "symbol": symbol, "error": bad}
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        pend = [p for p in pending_orders(fresh, terminal_ids(fresh) | known_terminal) if p.symbol == symbol]
        between = [p for p in pend if not p.live]
        if any(p.status == "AWAITING_PARENT_ORDER" for p in between):
            return no(f"An entry with its own stop or target is waiting on {symbol}: cancel or finish it first.")
        if between:
            return no(f"A {symbol} order is not settled at Schwab yet ({between[0].status}): try again in a few seconds.")
        old = pend[0] if len(pend) == 1 else None
        if len(pend) > 1:
            roles = sorted(p.role for p in pend if p.exits(side))
            return no("A stop and a target are already working: use Move stop or Replace target."
                      if roles == ["STOP", "TARGET"] and len(pend) == 2 else
                      f"{symbol} has {len(pend)} working orders: change its exits in thinkorswim.")
        if old is not None:
            why = self._swappable(fresh, old, side, size)
            if why:
                return no(f"The working {symbol} order cannot be replaced here: {why}.")
            if stop in (None, "") and old.role == "STOP":
                stop = old.stop
            if target in (None, "") and old.role == "TARGET":
                target = old.price
        st, tg = _dec(stop), _dec(target)
        if st is None or not st.is_finite() or st <= 0:
            return no("Type the stop price.")
        if tg is None or not tg.is_finite() or tg <= 0:
            return no("Type the target price.")
        q = self.quote(symbol, max_age=0)
        tk = self._ticks(symbol, asset, q)
        st = _to_tick(st, ROUND_CEILING if long else ROUND_FLOOR, tk)          # tighter, never looser
        if _to_tick(tg, ROUND_HALF_UP, tk) != tg:
            return no(f"Target must be a valid price in {fmt(tick(tg, tk), tk)} steps.")
        bid, ask = _dec(q.get("bid")) or Decimal(0), _dec(q.get("ask")) or Decimal(0)
        if bid <= 0 or ask <= 0:
            return no(f"No bid and ask for {symbol} right now: the prices cannot be checked.")
        if (st >= bid) if long else (st <= ask):
            return no(f"Stop {fmt(st, tk)} is at or through the market ({fmt(bid, tk)} / {fmt(ask, tk)}): it would trigger now.")
        if (tg <= ask) if long else (tg >= bid):
            return no(f"Target {fmt(tg, tk)} is at or through the market ({fmt(bid, tk)} / {fmt(ask, tk)}): it would fill now.")
        dur = _exit_tif(pend, symbol, side, pick)
        if old is None and isinstance(swap, dict) and swap.get("tif") in ("DAY", "GTC"):
            dur = "GOOD_TILL_CANCEL" if swap["tif"] == "GTC" else "DAY"      # what the refused pair was
        if old is not None and swap is None:
            offer = self._swap_offer(symbol, size, old, st, tg, tk)
            return no("One exit is already working.", needs_swap=offer)
        if swap is not None:
            sw = swap if isinstance(swap, dict) else {}
            if _dec(sw.get("qty")) != Decimal(str(size)):
                return no("The position's size changed since you confirmed.")
            if old is None and sw.get("order_id") is not None:
                return no("The working stop or target is gone since you confirmed (filled or cancelled): look again.")
            if old is not None and (sw.get("order_id") != old.order_id or _dec(sw.get("price"))
                                    != Decimal(fmt(Decimal(str(old.stop if old.role == "STOP" else old.price)), tk))):
                return no("The working stop or target changed since you confirmed: look again.")
        if self.cooldown_left and self.cooldown_left() > 0:
            return no("Schwab's rate limit is in effect: try again in a few seconds.")
        n = int(size) if float(size).is_integer() else size
        if old is None:
            refused = self._preview_refusal(client, self._exit_order(symbol, side, asset, n, st, None, tg, dur))
            if refused:
                return no(("Schwab does not accept" if refused[0] else "Schwab's preview did not confirm")
                          + f" stop {fmt(st, tk)} + target {fmt(tg, tk)} on {symbol}: {refused[1].rstrip('.')}. "
                            "The position has NO STOP from this app.")
            self.store.log_action("exits", symbol, None, "SENDING", f"stop {fmt(st, tk)} + target {fmt(tg, tk)} on {size:g}")
            return self._exits_guarded(client, symbol, side, size, asset, st, tg, dur, st, "", tk)
        # The swap: from here on the position may be without its old exit, so every end is logged.
        name = "stop" if old.role == "STOP" else "target"
        was = Decimal(str(old.stop if old.role == "STOP" else old.price))
        self.store.log_action("exits", symbol, old.order_id, "SENDING",
                              f"cancel the {name} {fmt(was, tk)}, then stop {fmt(st, tk)} + target {fmt(tg, tk)} on {size:g}")
        log.warning("SET EXITS %s cancel %s %s first", symbol, name, old.order_id)
        try:
            c = self._logged("cancel_order", lambda: client.cancel_order(self._hash, old.order_id))
            code = c.status_code
        except Exception as e:
            code = None
            log.warning("exits cancel: no answer (%r)", e)
        if code is not None and 400 <= code < 500:
            try:
                a = self._logged("order_details", lambda: client.order_details(self._hash, old.order_id))
                now_st = (a.json() or {}).get("status") if a.status_code == 200 else None
            except Exception:
                now_st = None
            if now_st is None or now_st in LIVE:   # final or on its way out: the reads below decide
                msg = (f"Schwab refused to cancel the {name} {fmt(was, tk)} (HTTP {code}). "
                       + (f"It is still there ({now_st})." if now_st else "Its status could not be read: check thinkorswim.")
                       + " Nothing else was sent.")
                self.store.log_action("exits", symbol, old.order_id, "REJECTED", msg)
                return {"ok": False, "symbol": symbol, "error": msg}
        status, node = "UNCONFIRMED", {}
        for _ in range(20):
            time.sleep(0.25)
            try:
                a = self._logged("order_details", lambda: client.order_details(self._hash, old.order_id))
                node = a.json() if a.status_code == 200 else {}
            except Exception:
                node = {}
            status = node.get("status", "UNCONFIRMED")
            if status in TERMINAL:
                break
        if status == "FILLED":
            msg = f"The {name} {fmt(was, tk)} filled before it could be cancelled: the position should be closed. Nothing else was sent."
            self.store.log_action("exits", symbol, old.order_id, "FINAL", msg)
            return {"ok": False, "symbol": symbol, "error": msg}
        if status not in TERMINAL or status == "REPLACED":
            msg = (f"The cancel of the {name} {fmt(was, tk)} is not confirmed (Schwab shows {status}). The pair was NOT sent; "
                   f"the {name} may or may not be working. Check thinkorswim, then press Resolve.")
            self.store.log_action("exits", symbol, old.order_id, "UNKNOWN", msg)
            return {"ok": False, "symbol": symbol, "error": msg, "unresolved_close": True}
        # Only what filled since the position was read: earlier fills are already out of `size`.
        filled = max(0.0, float(node.get("filledQuantity") or 0) - old.filled)
        return self._exits_guarded(client, symbol, side, size - filled, asset, st, tg, dur,
                                   was if old.role == "STOP" else st,
                                   f"Cancelled the {name} {fmt(was, tk)}"
                                   + (f" ({filled:g} had filled)" if filled else "") + ". ", tk, swapped=True)

    def _exits_guarded(self, client, symbol, side, size, asset, st, tg, dur, back, head, tk, swapped=False) -> dict:
        try:
            return self._send_exits(client, symbol, side, size, asset, st, tg, dur, back, head, tk, swapped)
        except Exception as e:
            log.exception("stop + target after the cancel")
            msg = (head + f"Then something failed ({type(e).__name__}): new exits may or may not be working, the position "
                   "may have NO STOP. Check thinkorswim now, then press Resolve.")
            self.store.log_action("exits", symbol, None, "UNKNOWN", msg)
            return {"ok": False, "symbol": symbol, "error": msg, "unresolved_close": True}

    def _send_exits(self, client, symbol, side, size, asset, st, tg, dur, back, head, tk, swapped) -> dict:
        """The pair on what is held now. When Schwab clearly refuses it after a swap, the stop `back` goes in
        alone. An unclear answer sends nothing more and blocks the symbol until Resolve."""
        def end(status: str, msg: str, ok: bool = False) -> dict:
            msg = (head + msg).strip()
            self.store.log_action("exits", symbol, None, status, msg[:900])
            return {"ok": ok, "symbol": symbol, "message": msg, "error": None if ok else msg,
                    "unresolved_close": status == "UNKNOWN"}
        def held() -> float | None:
            for i in range(5):
                if i:
                    time.sleep(0.4)
                try:
                    return self._position(client, symbol)[0]
                except Exception as e:
                    log.warning("exits: position not read (%r)", e)
            return None

        note = ""
        pair, refused = f"stop {fmt(st, tk)} + target {fmt(tg, tk)}", None
        if swapped:
            now = held()
            for _ in range(5):                 # Schwab's position can lag a fill of the old exit
                if now is None or abs(abs(now) - size) < 1e-9 or abs(now) < 1e-9:
                    break
                time.sleep(0.4)
                now = held()
            if now is None:
                return end("CHECK", "Then the position could not be read, so no new exits were sent. The position has NO STOP "
                                    "from this app: set one now.")
            if abs(now) < 1e-9 or (now > 0) != (side == "LONG"):
                return end("CHECK", f"Schwab now shows {now:g} {symbol}: no exits were sent. Check thinkorswim.")
            if abs(abs(now) - size) > 1e-9:
                want, size = size, min(abs(now), size)
                if size <= 1e-9:
                    return end("CHECK", f"Schwab still shows {abs(now):g} held but the old exit filled all of it: no exits "
                                        "were sent. If the shares are really there they have NO STOP: check thinkorswim now.")
                note = f" CHECK: Schwab shows {abs(now):g} held, {want:g} expected; the exits cover {size:g}."
            n = int(size) if float(size).is_integer() else size
            refused = self._preview_refusal(client, self._exit_order(symbol, side, asset, n, st, None, tg, dur))
        if refused:
            why = ("Schwab does not accept " if refused[0] else "Schwab's preview did not confirm ") + f"{pair}: {refused[1]}"
        else:
            res = self._create_stop(client, symbol, side, size, asset, st, [], set(), target=tg, rebuild=True,
                                    duration=dur, exits_gone=True)
            if res.get("closed"):
                return end("DONE", res["message"] + note, ok=True)
            state = self._sent_state(client, res)
            if state == "LIVE":
                return end("CHECK" if note else "DONE", f"{pair[0].upper()}{pair[1:]} working on {size:g} as one OCO"
                           f"{' (GTC)' if _gtc(dur) else ''}." + res.get("note", "") + note, ok=True)
            if state == "FILLED":
                return end("CHECK", f"Part or all of {pair} filled right away. Check the position and its exits." + note)
            if state == "UNKNOWN":
                return end("UNKNOWN", f"{pair[0].upper()}{pair[1:]} was sent but is not confirmed"
                           + self._legs_txt(client, res.get("order_id")) + ": it MAY be working. Check thinkorswim, then press "
                           "Resolve." + note)
            why = f"Schwab refused {pair}: " + (res.get("reason") or self._schwab_says(client, [], res["order_id"]).strip()
                                                or "no reason given")
        why = why.rstrip(". ") + "."
        if not swapped:
            return end("CHECK", f"The position has NO STOP from this app. {why}")
        alone = self._create_stop(client, symbol, side, size, asset, back, [], set(), rebuild=True, duration=dur,
                                  exits_gone=True)
        state, b = self._sent_state(client, alone), fmt(back, tk)
        if state == "LIVE":
            return end("CHECK", f"Stop {b} is working alone on {size:g}, with NO target. {why}" + (alone.get("note") or "") + note)
        if state == "FILLED":
            return end("CHECK", f"Stop {b} was sent alone and filled right away: check the position. {why}" + note)
        if state == "UNKNOWN":
            return end("UNKNOWN", f"Stop {b} was sent alone but is not confirmed: the position may have NO STOP. Check "
                       f"thinkorswim now, then press Resolve. {why}" + note)
        return end("CHECK", f"The position has NO STOP: set one in thinkorswim NOW. {why} Stop {b} alone was refused too "
                   f"({alone.get('reason') or 'rejected'})." + note)

    def _sent_state(self, client, res: dict) -> str:
        """LIVE / DEAD / FILLED / UNKNOWN for what _create_stop just sent. Schwab can show an order WORKING and
        reject it a moment later, so even a good answer is read once more by id before it counts."""
        if res.get("refused"):
            return "DEAD"
        if res.get("unclear") or not res.get("order_id"):
            return "UNKNOWN"
        time.sleep(1.5)
        state = self._exit_outcome(client, res["order_id"])
        if state != "UNREAD":
            return state
        if not res.get("ok"):
            return "UNKNOWN"
        res["note"] = (res.get("note") or "") + " It could not be read a second time: look at the Stop row."
        return "LIVE"

    def _legs_txt(self, client, oid) -> str:
        """" (stop WORKING, target REJECTED)" for an order whose legs do not agree, or ""."""
        from .orders import _leaves
        try:
            r = self._logged("order_details", lambda: client.order_details(self._hash, oid)) if oid else None
            legs = _leaves(r.json()) if r is not None and r.status_code == 200 else []
        except Exception:
            return ""
        return " (" + ", ".join(f"{'target' if x.get('orderType') == 'LIMIT' else 'stop'} {x.get('status')}"
                                for x in legs) + ")" if legs else ""

    # ---- keep the exits overnight: DAY stop / target re-sent as GTC ----------------------------

    def set_exit_tif(self, symbol: str, tif, orders: list[dict], known_terminal: set[int],
                     expect: dict | None = None) -> dict:
        """Send the position's working stop and target again, at the same prices, as ONE exit that lasts the
        chosen time (DAY or GTC; an OCO when there are both). Schwab drops the old exits as it enters. Stocks,
        fixed stops only; with two targets the farthest one is kept (Simon, 2026-12-17) and the result says so."""
        symbol = symbol.upper().strip()
        if tif not in ("DAY", "GTC"):
            return {"ok": False, "symbol": symbol, "error": "The exits must be Day or GTC. Nothing was sent."}
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._set_exit_tif_locked(symbol, tif, orders, known_terminal, expect)
        except Exception as e:
            log.exception("exit duration change failed")
            return {"ok": False, "symbol": symbol, "error": f"Day / GTC change failed: {e}. Check thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    def _set_exit_tif_locked(self, symbol, tif, orders, known_terminal, expect) -> dict:
        from .orders import pending_orders
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked
        dur, name = ("GOOD_TILL_CANCEL", "GTC") if tif == "GTC" else ("DAY", "Day")

        def no(why: str) -> dict:
            return {"ok": False, "symbol": symbol, "error": why}
        qty, asset = self._position(client, symbol)
        if abs(qty) < 1e-9:
            return no(f"No open {symbol} position.")
        if asset != "EQUITY":
            return no("Day / GTC exits are for stocks only here. Nothing was sent.")
        side, size = "LONG" if qty > 0 else "SHORT", abs(qty)
        long = side == "LONG"
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        pend = [p for p in pending_orders(fresh, terminal_ids(fresh) | known_terminal) if p.symbol == symbol and p.live]
        mine = [p for p in pend if p.role in ("STOP", "TARGET") and p.exits(side)]
        if len(mine) != len(pend):
            return no(f"{symbol} has other working orders ({len(pend) - len(mine)}) that Schwab would cancel. "
                      f"Change the exits to {name} in thinkorswim.")
        if not mine:
            return no(f"No working stop or target to change. Pick {name}, then use Set stop or Set target.")
        if all(_gtc(p.duration) == (tif == "GTC") for p in mine):
            return {"ok": True, "symbol": symbol, "message": f"The exits are already {name}. Nothing was sent.", "error": None}
        stops, targets = [p for p in mine if p.role == "STOP"], [p for p in mine if p.role == "TARGET"]
        if any(p.order_type.startswith("TRAILING") for p in stops):
            return no(f"A trailing stop would restart from the current price. Change it to {name} in thinkorswim. "
                      "Nothing was sent.")
        if any(p.order_type != "STOP" or p.stop is None for p in stops) or any(p.price is None for p in targets):
            return no(f"This kind of exit cannot be re-sent here. Change it to {name} in thinkorswim. Nothing was sent.")
        if any(p.legs != 1 for p in mine) or any(
                group and abs(sum(p.qty for p in group) - size) > 1e-9 for group in (stops, targets)):
            return no("The stops or targets do not cover the whole position. Nothing was sent.")
        for p in mine:          # anything the new order would not carry over: not simplified away
            raw = self._find_in(fresh, p.order_id) or {}
            if (raw.get("session") not in (None, "NORMAL") or raw.get("stopType") not in (None, "STANDARD")
                    or raw.get("specialInstruction") or raw.get("stopPriceLinkBasis")):
                return no("The stop or target has a setting this app does not copy (session, trigger or special "
                          f"instruction). Change it to {name} in thinkorswim. Nothing was sent.")
        if size != int(size):
            return no(f"The position has a fraction of a share. Change its exits to {name} in thinkorswim. Nothing was sent.")
        stop_px = {Decimal(str(p.stop)) for p in stops}
        stop = (max(stop_px) if long else min(stop_px)) if stop_px else None          # never looser
        tgt_all = sorted((Decimal(str(p.price)) for p in targets), reverse=long)       # farthest first
        tgt_px = sorted(set(tgt_all), reverse=long)
        target = tgt_px[0] if tgt_px else None
        if expect is not None:          # what the page showed when the button was pressed
            want = expect if isinstance(expect, dict) else {}
            shown = sorted((d for d in (_dec(x) for x in want.get("targets") or []) if d is not None), reverse=long)
            same = (_dec(want.get("qty")) == Decimal(str(size))
                    and (_dec(want.get("stop")) if want.get("stop") is not None else None) == stop
                    and shown == tgt_all)
            if not same:
                return no("The position, its stop or its target changed since the page showed them. Look again. "
                          "Nothing was sent.")
        q = self.quote(symbol, max_age=0)
        tk = self._ticks(symbol, asset, q)
        bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
        if not (bid > 0 and ask > 0):
            return no(f"No {symbol} bid and ask to check the prices against. Nothing was sent.")
        if stop is not None and (stop >= bid if long else stop <= ask):
            return no(f"The stop {fmt(stop, tk)} is at the market now. Nothing was sent.")
        if target is not None and (target <= ask if long else target >= bid):
            return no(f"The target {fmt(target, tk)} is at the market now. Nothing was sent.")
        what = " + ".join(x for x in (f"stop {fmt(stop, tk)}" if stop is not None else "",
                                      f"target {fmt(target, tk)}" if target is not None else "") if x)
        notes = []
        if len(tgt_px) > 1:
            notes.append(f"Target {', '.join(fmt(t, tk) for t in tgt_px[1:])} dropped: Schwab takes one exit OCO, "
                         f"so the farthest target {fmt(target, tk)} now covers all {size:g} shares.")
        if len(stop_px) > 1:
            notes.append(f"The stops differed: the tighter one, {fmt(stop, tk)}, now covers all {size:g} shares.")
        self.store.log_action("exit_tif", symbol, None, "SENDING", f"{what}, {size:g} sh, -> {name}")
        if stop is None:
            instr = "SELL" if long else "BUY_TO_COVER"
            refused = self._preview_refusal(client, {
                "orderStrategyType": "SINGLE", "orderType": "LIMIT", "session": "NORMAL", "duration": dur,
                "price": fmt(target, tk), "orderLegCollection": [{"instruction": instr, "quantity": int(size),
                                                                 "instrument": {"symbol": symbol, "assetType": asset}}]})
            if refused:
                self.store.log_action("exit_tif", symbol, None, "REJECTED", refused[1])
                return no(f"Schwab's preview did not accept the {name} target ({refused[1]}). Nothing was sent.")
            try:
                r = self._place_exit(client, symbol, instr, asset, int(size), target, dur)
            except Exception as e:
                msg = f"No answer from Schwab: the {name} target MAY have been placed. Check thinkorswim."
                self.store.log_action("exit_tif", symbol, None, "CHECK", repr(e))
                return {"ok": False, "symbol": symbol, "message": msg, "error": msg}
            ok = r.status_code in (200, 201)
            msg = (f"The target {fmt(target, tk)} is {name} now. WARNING: there is no stop." if ok else
                   f"Schwab answered HTTP {r.status_code}: the {name} target MAY have been placed. Check thinkorswim."
                   if r.status_code >= 500 else
                   f"Schwab refused the {name} target (HTTP {r.status_code}): {r.text[:150]}. The old target should "
                   "still be working.")
        else:
            res = self._create_stop(client, symbol, side, size, asset, stop, [], set(), target=target, rebuild=True,
                                    preview=True, duration=dur)
            ok = bool(res.get("ok"))
            msg = (res.get("message") if res.get("closed") else f"Exits are {name} now: {what} for {size:g} shares."
                   + res.get("note", "") if ok else
                   res.get("error") or res.get("message") or "Not confirmed: check thinkorswim.")
        if ok:
            warn = self._exit_tif_after(client, symbol, size, [p.order_id for p in mine])
            if warn:
                ok, msg = False, warn
        if ok and notes:
            msg += " " + " ".join(notes)
        self.store.log_action("exit_tif", symbol, None, "DONE" if ok else "CHECK", msg)
        return {"ok": ok, "symbol": symbol, "message": msg, "error": None if ok else msg}

    def _exit_tif_after(self, client, symbol: str, size: float, old_ids: list) -> str | None:
        """After a Day / GTC re-send: every old exit must be final (Schwab cancels them as the new order enters;
        not proven for a GTC exit of an earlier day) and the position the size the new exit was made for.
        Returns a warning, or None when both hold."""
        live: list = []
        unread: list = []
        for _ in range(8):                      # about 2 s for Schwab to finish the cancels
            live, unread = [], []
            for oid in old_ids:
                r = self._logged("order_details", lambda o=oid: client.order_details(self._hash, o))
                if isinstance(r, _Throttled) or getattr(r, "status_code", 0) != 200:
                    unread.append(oid)
                elif (r.json() or {}).get("status") not in TERMINAL:
                    live.append(oid)
            if not live and not unread:
                break
            time.sleep(0.25)
        if live:
            return (f"WARNING: the new exit was sent but {len(live)} old exit order(s) of {symbol} are still working "
                    f"({', '.join(map(str, live))}). The position may be covered twice: cancel the old ones in "
                    "thinkorswim now.")
        if unread:
            return (f"The new exit was sent, but the old exit order(s) {', '.join(map(str, unread))} could not be "
                    "read to confirm they are gone. Check thinkorswim.")
        try:
            qty, _ = self._position(client, symbol)
        except Exception:
            return "The new exit was sent, but the position could not be read again. Check thinkorswim."
        if abs(abs(qty) - size) > 1e-9:
            return (f"WARNING: {symbol} is now {abs(qty):g} shares, the new exit is for {size:g} (something filled "
                    "meanwhile). Check the stop and target size in thinkorswim now.")
        return None

    # ---- partials --------------------------------------------------------------------------

    def take_partial(self, symbol: str, pct: float | None, shares: float | None,
                     orders: list[dict], known_terminal: set[int], mode: str = "mid",
                     prior_trail_level=None, confirm_leg: bool = False, trail_choice: dict | None = None,
                     trail_info: dict | None = None, offset=None, only_part: bool = False,
                     rest: bool = False, original: dict | None = None) -> dict:
        """Sell (or cover) part of the position at market, then put the stop and target back on
        the shares that are left, at the same prices, as one OCO. With a trailing stop, the user chooses
        first how it comes back (_trail_restart_check).

        Schwab cancels the symbol's working orders when the partial enters (same as thinkorswim),
        so protection is rebuilt right after the fill: about a second without a stop on the
        remaining shares instead of a manual re-entry. 100% (or all shares) is a Close.

        rest (Simon, 2026-12-19, "Keep working" on the page, limit modes only): a limit that has not
        filled after MID_WAIT_S stays working; nothing goes at market and nothing is rebuilt, so the
        position has NO stop until it fills (the page says so before the click). With rest, 100% is
        a limit for the whole position, not a Close.

        original (Simon, 2026-12-27): pct is of the trade's original size, not of what is left. {"size": the
        original now, "n": the count the button showed, "closes": the button said it closes the trade}. Anything
        that no longer matches the fresh position sends nothing."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        bad = _offset_error(mode, offset)
        if bad:
            return {"ok": False, "symbol": symbol, "error": bad}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._partial_locked(symbol, pct, shares, orders, known_terminal,
                                        mode if mode in PART_MODES else "mid", prior_trail_level,
                                        confirm_leg, trail_choice, trail_info, offset, only_part, rest, original)
        except Exception as e:
            log.exception("partial failed")
            return {"ok": False, "symbol": symbol,
                    "error": f"Partial failed: {e}. Check the position and its stop in thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    @staticmethod
    def _exit_plan(pend: list[PendingOrder], symbol: str, side: str, sell: float) -> tuple[float | None, float | None]:
        """(stop, target) to rebuild after selling `sell` shares. The nearest target's shares are
        the ones taken; the rest keep the farthest remaining target and the most protective stop."""
        mine = [p for p in pend if p.symbol == symbol and p.live and p.legs == 1 and p.exits(side)]
        stops = [p.stop for p in mine if p.role == "STOP" and p.stop is not None]
        stop = (max(stops) if side == "LONG" else min(stops)) if stops else None
        targets = sorted(((p.price, p.qty) for p in mine if p.role == "TARGET" and p.price is not None),
                         key=lambda t: t[0], reverse=(side == "SHORT"))   # nearest first
        left = sell
        remaining = []
        for price, q in targets:
            take = min(q, left)
            left -= take
            if q - take > 1e-9:
                remaining.append(price)
        if not remaining and targets:
            remaining = [targets[-1][0]]   # all targeted shares sold: keep the farthest target
        target = remaining[-1] if remaining else None
        return stop, target

    MID_WAIT_S = 3.0      # how long a mid-price partial may rest before the rest goes at market

    def _wait_fill(self, client, oid: int, seconds: float) -> dict:
        final: dict = {}
        for _ in range(max(1, int(seconds / 0.25))):
            time.sleep(0.25)
            d = self._logged("order_details", lambda: client.order_details(self._hash, oid))
            if isinstance(d, _Throttled):
                break                     # rate-limit pause: stop polling, outcome stays unconfirmed
            if d.status_code == 200:
                final = d.json()
                if final.get("status") in TERMINAL:
                    break
        return final

    @staticmethod
    def _fills(final: dict) -> list[tuple[float, float]]:
        return [(float(e["quantity"]), float(e["price"])) for a in final.get("orderActivityCollection") or []
                if a.get("executionType") == "FILL" for e in a.get("executionLegs") or []]

    def _place_exit(self, client, symbol: str, instr: str, asset: str, n: int, price: Decimal | None,
                    duration: str = "DAY"):
        order = {"orderStrategyType": "SINGLE", "orderType": "LIMIT" if price else "MARKET",
                 "session": "NORMAL", "duration": duration,
                 "orderLegCollection": [{"instruction": instr, "quantity": n,
                                         "instrument": {"symbol": symbol, "assetType": asset}}]}
        if price:
            order["price"] = fmt(price, ticks_for(asset))
        return self._logged("place_order", lambda: client.place_order(self._hash, order))

    WORKING_NOW = {"WORKING", "QUEUED", "ACCEPTED", "PENDING_ACTIVATION"}   # "Keep working": surely live

    def _send_partial(self, client, symbol: str, instr: str, asset: str, n: int, mode: str,
                      kind: str = "partial", offset=None, keep_working: bool = False) -> dict:
        """Mid / Ask / Bid: a limit at that price (the mid rounded one tick toward a fill), wait up
        to MID_WAIT_S, cancel what did not fill and send it at market (the shares left have no stop
        while it rests, so the wait stays short). Market: market at once.
        Schwab cancels the stop/target the moment the first order enters, so the wait is time
        without a stop; it is kept short.
        offset (stocks, Ask / Bid only): signed dollars added to that literal price ("ask +0.05").
        A bad offset refuses here, before anything is sent."""
        from .bracket import _to_tick, offset_price, offset_txt, price_offset, tick
        selling = instr.startswith("SELL")
        what = "add" if kind == "add" else "partial"
        price = None
        where = mode
        tk = ticks_for(asset)
        off = Decimal(0)
        if mode in ("ask", "bid"):
            off, err = price_offset(offset, asset)
            if err:
                return {"error": f"{err[0].upper()}{err[1:]}. Nothing was sent; your stop/target should still be working."}
            where = f"{mode}{offset_txt(off)}"
        if mode in INSIDE_MODES:
            # A price inside the spread, or nothing: no usable real-time quote never becomes a market order.
            keep = "Nothing was sent; your stop/target should still be working."
            if asset == "OPTION":
                return {"error": f"Bid+ and Ask- are for stocks. {keep}"}
            q = self.quote(symbol, max_age=0)
            bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
            price = None if q.get("realtime") is False else inside_price(bid, ask, mode, tk)
            where = MODE_TXT[mode]
            if price is None or price <= 0:
                return {"error": f"No usable real-time quote for a {where} price. {keep}"}
        if mode in ("mid", "ask", "bid"):
            q = self.quote(symbol, max_age=0)
            tk = self._ticks(symbol, asset, q)
            bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
            if mode == "mid" and bid > 0 and ask > bid + tick(bid, tk):
                price = _to_tick((bid + ask) / 2, ROUND_FLOOR if selling else "ROUND_CEILING", tk)
            elif mode == "bid" and bid > 0:
                price = offset_price(_to_tick(bid, ROUND_FLOOR, tk), off, ROUND_FLOOR, tk)   # literal bid (takes for a sell, rests for a cover)
            elif mode == "ask" and ask > 0:
                price = offset_price(_to_tick(ask, "ROUND_CEILING", tk), off, "ROUND_CEILING", tk)   # literal ask (rests for a sell, takes for a cover)
            if price is not None and price <= 0:
                return {"error": f"The {where} price is at or below $0. Nothing was sent; your stop/target should still be working."}
            if price is None and off:
                # An offset is a price the user chose: with no quote to add it to, do not fall back to market.
                return {"error": f"No {mode} quote for the {where} price. Nothing was sent; your stop/target should still be working."}
        if keep_working and price is None:
            # "Keep working" means never at market: no limit price (a spread of one tick at the mid,
            # or no quote side) refuses instead.
            return {"error": f"No limit price at the {where} (the quote is too tight or one-sided). Nothing was "
                             "sent; your stop/target should still be working. Pick Bid or Ask, or untick Keep working."}
        how = f"limit {fmt(price, tk)} at the {where}" if price else "market"
        uncertain_rest = False
        self.store.log_action(kind, symbol, None, "SENDING", f"{instr} {n} {how}")
        log.warning("%s %s %s %s %s", kind.upper(), instr, n, symbol, how)
        try:
            r = self._place_exit(client, symbol, instr, asset, n, price)
        except Exception as e:
            self.store.log_action(kind, symbol, None, "UNKNOWN", repr(e))
            return {"unresolved": True,
                    "error": f"No answer from Schwab on the {what}. It MAY have been sent, and Schwab may "
                             "have cancelled your stop/target: check thinkorswim now, then press Resolve."}
        if r.status_code == 429 or 400 <= r.status_code < 500:
            self.store.log_action(kind, symbol, None, "REJECTED", f"HTTP {r.status_code} {r.text[:200]}")
            return {"error": f"Schwab refused the {what} (HTTP {r.status_code}): {r.text[:150]}. "
                             "Nothing was sent; your stop/target should still be working."}
        if r.status_code not in (200, 201):
            self.store.log_action(kind, symbol, None, "UNKNOWN", f"HTTP {r.status_code} {r.text[:200]}")
            return {"unresolved": True,
                    "error": f"Schwab answered HTTP {r.status_code} on the {what}: it MAY have been sent. "
                             "Check thinkorswim now, then press Resolve."}
        tail = r.headers.get("Location", "").rstrip("/").split("/")[-1]
        oid = int(tail) if tail.isdigit() else None
        final = self._wait_fill(client, oid, self.MID_WAIT_S if price else 2.5) if oid else {}
        fills = self._fills(final)
        filled = sum(q for q, _ in fills)
        rest_mode = keep_working
        if (keep_working and price and oid and filled < n - 1e-9 and final.get("status") in self.WORKING_NOW
                and float(final.get("filledQuantity") or 0) <= filled + 1e-9):
            # "Keep working": Schwab says the limit is working and every fill it reports is listed.
            # Leave it; nothing at market. (No status read, or fills not fully listed: the path
            # below cancels it, never sends the rest at market, and the exits are rebuilt as usual.)
            avg = sum(q * p for q, p in fills) / filled if filled else None
            how += ", left working"
            self.store.log_action(kind, symbol, oid, "RESTING", f"{instr} {filled:g}/{n} ({how})")
            return {"filled": filled, "avg": avg, "how": how, "resting": True, "order_id": oid}
        if price and oid and filled < n - 1e-9 and final.get("status") not in TERMINAL:
            # Mid did not fill in time: cancel the rest, then send it at market.
            try:
                self._logged("cancel_order", lambda: client.cancel_order(self._hash, oid))
            except Exception:
                pass
            final = self._wait_fill(client, oid, 1.5)
            fills = self._fills(final)
            filled = sum(q for q, _ in fills)
            # Schwab can report filledQuantity before it lists every execution leg: size the rest
            # from the larger of the two, never from the legs alone (that would oversize the market
            # order). A gap leaves the outcome open (Resolve), since the fill price is incomplete.
            reported = float(final.get("filledQuantity") or 0)
            if reported > filled + 1e-9:
                uncertain_rest = True
            rest = int(n - max(filled, reported))
            if final.get("status") == "REPLACED":
                # Replaced elsewhere (thinkorswim): a successor may be working. Never send the rest.
                uncertain_rest = True
            elif rest_mode and final.get("status") in TERMINAL and rest > 0:
                how += ", rest cancelled (Keep working: nothing at market)"
            elif final.get("status") in TERMINAL and rest > 0:
                rest_ok = False
                try:
                    r2 = self._place_exit(client, symbol, instr, asset, rest, None)
                except Exception:
                    r2 = None
                tail2 = r2.headers.get("Location", "").rstrip("/").split("/")[-1] if r2 is not None and r2.status_code in (200, 201) else ""
                if tail2.isdigit():
                    final2 = self._wait_fill(client, int(tail2), 2.5)
                    fills += self._fills(final2)
                    filled = sum(q for q, _ in fills)
                    legs2 = sum(q for q, _ in self._fills(final2))
                    rest_ok = (final2.get("status") in TERMINAL and final2.get("status") != "REPLACED"
                               and float(final2.get("filledQuantity") or 0) <= legs2 + 1e-9)
                elif r2 is not None and (r2.status_code == 429 or 400 <= r2.status_code < 500):
                    rest_ok = True        # refused: nothing more was sent
                how += f", rest at market after {self.MID_WAIT_S:g} s"
                if not rest_ok:
                    uncertain_rest = True
        if oid and final.get("status") not in TERMINAL and not (price and "rest at market" in how):
            # Still working (a market order that did not report done): cancel what is left so the
            # size is known before protection is rebuilt.
            try:
                self._logged("cancel_order", lambda: client.cancel_order(self._hash, oid))
            except Exception:
                pass
            final = self._wait_fill(client, oid, 1.5)
            fills = self._fills(final) or fills
            filled = sum(q for q, _ in fills)
        if float(final.get("filledQuantity") or 0) > sum(q for q, _ in self._fills(final)) + 1e-9:
            uncertain_rest = True          # filled more than the listed legs: size and price not known yet
        if final.get("status") == "REPLACED":
            uncertain_rest = True          # replaced elsewhere (thinkorswim): a successor may be working
        if not oid or final.get("status") not in TERMINAL or uncertain_rest:
            avg = sum(q * p for q, p in fills) / filled if filled else None
            self.store.log_action(kind, symbol, oid, "UNKNOWN", f"{instr} {filled:g}/{n} ({how}), not final")
            return {"filled": filled, "avg": avg, "how": how, "unresolved": True}
        avg = sum(q * p for q, p in fills) / filled if filled else None
        self.store.log_action(kind, symbol, oid, final.get("status", "SENT"),
                              f"{instr} {filled:g}/{n} ({how})" + (f" @ {avg:.4f}" if avg else ""))
        return {"filled": filled, "avg": avg, "how": how}

    def _partial_locked(self, symbol: str, pct, shares, orders: list[dict], known_terminal: set[int],
                        mode: str = "mid", prior_trail_level=None, confirm_leg: bool = False,
                        trail_choice: dict | None = None, trail_info: dict | None = None, offset=None,
                        only_part: bool = False, rest: bool = False, original: dict | None = None) -> dict:
        from .orders import pending_orders
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked
        positions = self._positions(client)
        qty, asset = self._position(client, symbol, positions)
        if abs(qty) < 1e-9:
            return {"ok": False, "symbol": symbol, "error": f"No open {symbol} position."}
        side = "LONG" if qty > 0 else "SHORT"
        size = abs(qty)
        unit_w, _ = _units(asset)
        one = unit_w[:-1]
        if original is not None:
            if original.get("side") != side:
                return {"ok": False, "symbol": symbol,
                        "error": f"The position is now {side}, not what the button showed. Nothing sent."}
            n, why = original_part(original, pct, size, unit_w)
            if why:
                return {"ok": False, "symbol": symbol, "error": why}
        elif shares:
            n = int(float(shares))
        else:
            n = part_of(size, pct)
        if n < 1:
            return {"ok": False, "symbol": symbol, "error": f"{pct or shares} of {size:g} {unit_w} is less than 1 {one}."}
        rest = bool(rest) and mode != "market"       # "Keep working" applies to limit modes only
        whole = n >= size and rest                   # All as a working limit, not a market Close
        if whole:
            n = int(size) if float(size).is_integer() else size
        if n >= size and only_part:
            # A fixed-count button (the Pad): it must never become a market Close by itself.
            return {"ok": False, "symbol": symbol,
                    "error": f"{n:g} {unit_w} is the whole position ({size:g} held). Nothing sent. Use Close."}
        if n >= size and not whole and (trail_choice or {}).get("choice"):
            # The choice was made for a partial of a trailing position; it is now the whole position.
            return {"ok": False, "symbol": symbol,
                    "error": f"The position changed since you chose ({size:g} {unit_w} left): this would now close "
                             "all of it. Nothing sent. Use Close if that is what you want."}
        off = Decimal(0)
        if mode in ("ask", "bid"):
            from .bracket import offset_txt, price_offset
            off, err = price_offset(offset, asset)          # stocks only: said here, where the asset is known
            if err:
                return {"ok": False, "symbol": symbol, "error": f"{err[0].upper()}{err[1:]}. Nothing was sent."}
        if n >= size and off and not whole:
            # All of it is a Close, and a Close goes at market: the price the user asked for would not apply.
            return {"ok": False, "symbol": symbol,
                    "error": f"{n:g} {unit_w} is the whole position, which closes at market: your {mode}{offset_txt(off)} "
                             "price would not apply. Nothing sent. Use Close, or send fewer."}
        if n >= size and not whole:
            return self._close_locked(symbol, orders, known_terminal, confirm_leg)
        instr = {("EQUITY", True): "SELL", ("EQUITY", False): "BUY_TO_COVER",
                 ("OPTION", True): "SELL_TO_CLOSE", ("OPTION", False): "BUY_TO_CLOSE"}.get((asset, side == "LONG"))
        if not instr:
            return {"ok": False, "symbol": symbol, "error": f"Cannot take a partial on a {asset} position here."}
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        if not confirm_leg:
            guard = self._guard_leg(symbol, qty, asset, positions, fresh, known_terminal)
            if guard:
                return guard
        terminal = terminal_ids(fresh) | known_terminal
        pend = pending_orders(fresh, terminal)
        others = [p for p in pend if p.symbol == symbol and p.live and p.role not in ("STOP", "TARGET")]
        if others:
            return {"ok": False, "symbol": symbol,
                    "error": f"{symbol} has other working orders ({len(others)}) that Schwab would cancel. "
                             "Take this partial in thinkorswim."}
        stop, target = self._exit_plan(pend, symbol, side, n)
        trail = self._trail_of(pend, symbol, side)
        if rest and trail:
            return {"ok": False, "symbol": symbol,
                    "error": "Keep working is not for a trailing stop: the trail would be cancelled and not come back "
                             "while the limit works. Nothing sent. Untick Keep working, or fix the stop first."}
        refusal, fixed = self._trail_restart_check(symbol, side, asset, trail, pend, trail_info, trail_choice)
        if refusal:
            return refusal
        if fixed is not None:            # the user chose to end the trail at the level it had reached
            trail, stop = None, float(fixed)
        tif = _exit_tif(pend, symbol, side)       # GTC exits come back GTC
        old_stop = trail and "a trailing stop" or (fmt(Decimal(str(stop)), ticks_for(asset)) if stop is not None else None)
        sent = self._send_partial(client, symbol, instr, asset, n, mode, offset=offset, keep_working=rest)
        if sent.get("error"):
            return {"ok": False, "symbol": symbol, "error": sent["error"], "unresolved_close": bool(sent.get("unresolved"))}
        filled, avg, how = sent["filled"], sent["avg"], sent["how"]
        if sent.get("resting"):
            done = f", {filled:g} filled so far" + (f" @ {avg:.2f}" if avg else "") if filled else ""
            what = "all" if whole else f"{n:g}"
            # Simon, 2026-12-21 (V: the limit filled and the rest stayed without a stop): when this limit
            # FILLS, the poller puts the same stop (and target) back once on what is left. Ticking Keep
            # working is the consent for that one send. A limit that ends any other way sends nothing.
            again = not whole and stop is not None and sent.get("order_id")
            if again:
                tk = ticks_for(asset)
                try:
                    self.store.add_rest_rebuild(int(sent["order_id"]), symbol, side, n, size,
                                                fmt(Decimal(str(stop)), tk),
                                                fmt(Decimal(str(target)), tk) if target is not None else None, tif)
                except sqlite3.Error:        # not saved: it will not come back, and the message must say so
                    log.exception("could not save the %s stop to put back", symbol)
                    again = False
            msg = (f"Limit to {'sell' if side == 'LONG' else 'buy back'} {what} {symbol} is working ({how}{done}). "
                   "NO STOP while it works: Schwab cancelled the stop and target when it entered"
                   + (f" (your stop was {old_stop})" if old_stop else "") + ". "
                   + "While it works, only Close and Cancel orders are taken for " + symbol + "; "
                   + (f"when it fills, the app puts stop {old_stop}"
                      + (f" and target {fmt(Decimal(str(target)), ticks_for(asset))}" if target is not None else "")
                      + " back on what is left, once (only while the app runs); " if again else
                      "" if whole else "after it fills, set the stop on what is left ("
                      + ("there was none to put back); " if stop is None else "the app could NOT save it to put it back); "))
                   + "if it is cancelled or expires, nothing is put back. Cancel orders takes it off.")
            return {"ok": True, "warn": True, "symbol": symbol, "filled": filled, "avg": avg,
                    "resting": True, "message": msg}
        head = (f"Took {filled:g} of {size:g} {symbol}" + (f" @ {avg:.2f}" if avg else "") + f" ({how})."
                if filled else f"Partial sent ({how}), not filled yet.")
        # Rebuild protection on what is left, at the same levels. Schwab's position can lag the
        # fill: wait for it to show the expected size, never protect more than is surely there,
        # and never send exits for the old side if the position flipped.
        expected = size - filled
        left, _ = self._position(client, symbol)
        # Wait for Schwab's position to show a confirmed fill, but not when the partial's outcome is
        # unconfirmed (one read is enough then: protection is capped below) or during a 429 pause.
        for _ in range(0 if sent.get("unresolved") else 6):
            if abs(left) < 1e-9 or abs(abs(left) - expected) < 1e-9:
                break
            if self.cooldown_left and self.cooldown_left() > 0:
                break
            time.sleep(0.4)
            left, _ = self._position(client, symbol)
        if abs(left) < 1e-9:
            return {"ok": True, "symbol": symbol, "message": head + " Position is now flat."}
        if (left > 0) != (side == "LONG"):
            msg = (head + f" WARNING: the position is now {'LONG' if left > 0 else 'SHORT'} {abs(left):g}: "
                   "no exits were sent. Check thinkorswim now.")
            self.store.log_action("partial", symbol, None, "UNKNOWN", msg)
            return {"ok": False, "symbol": symbol, "error": msg, "unresolved_close": True}
        size_note = ""
        if abs(abs(left) - expected) > 1e-9:
            size_note = (f" CHECK: Schwab shows {abs(left):g} {unit_w}, expected {expected:g}; protecting "
                         f"{min(abs(left), expected):g}.")
        if sent.get("unresolved"):
            # The partial may still fill: protect only what is left even if all of it fills, so the
            # new exits can never be larger than the position.
            expected = size - n
            size_note += (f" The partial is not confirmed final: protecting {min(abs(left), expected):g} {unit_w} (what "
                          "remains even if it fully fills). Check thinkorswim, then press Resolve.")
        if expected < 1e-9:
            return {"ok": False, "symbol": symbol, "unresolved_close": True,
                    "error": head + size_note + " No exits sent."}
        left = min(abs(left), expected)
        head += size_note
        held = self._target_held_back(client, symbol, side, target, sent, orders, known_terminal) if stop is not None or trail else None
        if held:
            # ADSK, 2026-12-21: the partial was not final and the old target still PENDING_CANCEL; the new
            # stop + target OCO was taken in, then REJECTED as oversold, leaving no stop. A lone stop is
            # never counted against the shares: put back the stop alone, the target later by hand.
            head += (f" Target {fmt(Decimal(str(target)), ticks_for(asset))} NOT put back ({held}): Schwab can refuse "
                     "a new target while a sell is still open. Set it again with Set target once the orders settle.")
            target = None
        if trail:
            res = self._create_stop(client, symbol, side, left, asset, None, [], set(),
                                    target=Decimal(str(target)) if target is not None else None, rebuild=True,
                                    trail=trail, duration=tif, exits_gone=True)
            msg = head + " " + (res.get("message") or res.get("error") or "") + self._restart_note(
                symbol, side, trail, prior_trail_level)
            if not res.get("ok"):
                msg += f" CHECK: the {abs(left):g} remaining {unit_w} may have no stop. Use Move stop or thinkorswim."
            return {"ok": bool(res.get("ok")) and filled >= n - 1e-9, "symbol": symbol, "filled": filled, "avg": avg,
                    "message": msg, "error": None if res.get("ok") and filled >= n - 1e-9 else msg}
        if stop is None and target is None:
            return {"ok": filled > 0, "symbol": symbol,
                    "message": head + f" {abs(left):g} {unit_w} left; there was no stop or target to put back."}
        if stop is None:
            # A target-only position: Schwab dropped the target when the partial entered, so put it
            # back on what is left (a lone LIMIT, as Set target does without a stop).
            nleft = int(left) if float(left).is_integer() else left
            tk = ticks_for(asset)
            self.store.log_action("partial", symbol, None, "SENDING", f"target {fmt(Decimal(str(target)), tk)}, no stop")
            try:
                r = self._place_exit(client, symbol, instr, asset, nleft, Decimal(str(target)), tif)
                ok = r.status_code in (200, 201)
                if ok:
                    tgt_txt = f" Target {fmt(Decimal(str(target)), tk)} put back on the {abs(left):g} {unit_w} left."
                elif 400 <= r.status_code < 500:
                    tgt_txt = (f" Schwab refused the target (HTTP {r.status_code}): {r.text[:150]}."
                               " The target is GONE: use Set target.")
                else:                             # a 5xx may still have placed it
                    tgt_txt = (f" Schwab's answer on the target was unclear (HTTP {r.status_code}): it MAY be "
                               "working. Check thinkorswim before using Set target.")
            except Exception as e:
                ok = False
                tgt_txt = (f" No answer from Schwab on the target ({type(e).__name__}): it MAY be working. "
                           "Check thinkorswim.")
            self.store.log_action("partial", symbol, None,
                                  "UNKNOWN" if sent.get("unresolved") else "DONE" if ok else "CHECK", tgt_txt.strip())
            return {"ok": False, "symbol": symbol,
                    "error": head + tgt_txt + f" {abs(left):g} {unit_w} left with NO STOP (there was none before). "
                                              "Use Stop to B/E or Move stop.",
                    "unresolved_close": bool(sent.get("unresolved"))}
        res = self._create_stop(client, symbol, side, left, asset, Decimal(str(stop)), [], set(),
                                target=Decimal(str(target)) if target is not None else None, rebuild=True, duration=tif,
                                exits_gone=True)
        msg = head + " " + (res.get("message") or res.get("error") or "")
        if not res.get("ok"):
            msg += f" CHECK: the {abs(left):g} remaining {unit_w} may have no stop. Use Move stop or thinkorswim."
        return {"ok": bool(res.get("ok")) and filled >= n - 1e-9, "symbol": symbol, "filled": filled, "avg": avg,
                "message": msg, "error": None if res.get("ok") and filled >= n - 1e-9 else msg,
                "unresolved_close": bool(sent.get("unresolved"))}

    def _target_held_back(self, client, symbol: str, side: str, target, sent: dict,
                          orders: list[dict] | None = None, known_terminal: set[int] | None = None) -> str | None:
        """Why the stop goes back alone after a partial, or None to put back stop and target together.
        The target is held back while the partial's outcome is open or any closing limit of this
        position is not final at Schwab yet (the old target PENDING_CANCEL, the partial still working),
        and when the orders cannot be read: one more sell limit over those is what Schwab rejects."""
        if target is None:
            return None
        if sent.get("unresolved"):
            return "the partial is not confirmed final"
        from .orders import pending_orders
        # Audit M2: Schwab often needs a moment to finish the cancels; read up to 4 times, 0.4 s apart
        # (not while requests are paused for a 429), and hold the target back only if it is still open.
        for i in range(4):
            try:
                fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
            except Exception:
                return "the orders could not be read"
            open_ = [p for p in pending_orders(fresh, terminal_ids(fresh) | (known_terminal or set()))
                     if p.symbol == symbol and p.role in ("TARGET", "EXIT") and p.exits(side)]
            if not open_ or i == 3 or (self.cooldown_left and self.cooldown_left() > 0):
                break
            time.sleep(0.4)
        if open_:
            return f"{len(open_)} sell order{'s' if len(open_) > 1 else ''} of {symbol} not final yet" if side == "LONG" \
                else f"{len(open_)} buy-back order{'s' if len(open_) > 1 else ''} of {symbol} not final yet"
        return None

    REST_TRIES = 8     # polls a rest rebuild may wait for Schwab's position or fills to catch up, or for a read

    def rest_rebuild(self, order_id: int, orders: list[dict], known_terminal: set[int]) -> dict:
        """Put the stop (and target) back once after a "Keep working" partial limit FILLED (Simon,
        2026-12-21). The poller claims the row (PENDING -> SENDING) before calling, so it never runs
        twice. Nothing sent yet and something not readable or not caught up (lock held, Schwab not
        FILLED yet, fills or position lagging, a read error) goes back to PENDING, at most REST_TRIES
        times, then CHECK; every outcome after a send is final, never retried. Sends nothing when:
        the limit ended any other way, the position is flat, flipped or larger than before, the
        symbol is blocked, any order is working on it (the user may have set a stop already), or the
        stop is now at or through the market (bid / ask or last)."""
        row = self.store.rest_rebuild(order_id)
        if not row:
            return {"ok": False, "state": "MISSING"}
        symbol, side, n = row["symbol"], row["side"], float(row["n"])
        long = side == "LONG"
        nostop = f" {symbol} has NO STOP: set one."

        def done(state: str, text: str, ok: bool = False) -> dict:
            self.rest_tries.pop(order_id, None)
            self.store.keep_trying(self.store.set_rest_rebuild, order_id, state, text)
            self.store.log_action("rest_rebuild", symbol, order_id, state, text)
            if state != "DONE":
                log.warning("REST REBUILD %s %s: %s", symbol, state, text)
            return {"ok": ok, "state": state, "message": text}

        def later(why: str, counted: bool = True) -> dict:
            if counted:
                k = self.rest_tries[order_id] = self.rest_tries.get(order_id, 0) + 1
                if k >= self.REST_TRIES:
                    return done("CHECK", f"Could not put the stop back on {symbol} ({why}). Nothing was sent." + nostop)
            self.store.keep_trying(self.store.set_rest_rebuild, order_id, "PENDING", why, only_from="SENDING")
            return {"ok": False, "state": "PENDING"}

        if not market_open():
            return later("market closed", counted=False)
        if not self._send_lock.acquire(timeout=10):
            return later("another order action was running", counted=False)
        sending = False
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return done("SKIPPED", gate["error"] + nostop)
            client = self._ensure()
            try:
                d = self._logged("order_details", lambda: client.order_details(self._hash, order_id))
                final = d.json() if getattr(d, "status_code", None) == 200 else {}
            except Exception:
                final = {}
            st = final.get("status")
            if st == "REPLACED":
                return done("CHECK", f"The Keep working limit on {symbol} was changed outside the app: its stop will NOT "
                                     "come back by itself." + nostop)
            if st != "FILLED":
                if st in TERMINAL:
                    return done("SKIPPED", f"The Keep working limit on {symbol} ended {st}: no stop was put back." + nostop)
                return later(f"Schwab status {st or 'not read'}")
            legs = sum(q for q, _ in self._fills(final))
            reported = float(final.get("filledQuantity") or 0)
            if abs(reported - n) > 1e-9 or legs > n + 1e-9:
                return done("CHECK", f"The Keep working limit on {symbol} reads FILLED {reported:g} of {n:g}: no stop "
                                     "was put back." + nostop)
            if legs < n - 1e-9:
                return later("Schwab has not listed every fill yet")
            self.store.log_action("keep_working", symbol, order_id, "FILLED", "Keep working limit filled")
            before = float(row["size_before"])
            expected = before - n
            qty, asset = self._position(client, symbol)
            for _ in range(6):        # Schwab's position can lag the fill (as after any partial)
                if (qty > 0) != long or abs(qty) <= expected + 1e-9 or abs(qty) > before + 1e-9:
                    break
                if self.cooldown_left and self.cooldown_left() > 0:
                    break
                time.sleep(0.4)
                qty, asset = self._position(client, symbol)
            unit_w, _ = _units(asset)
            if abs(qty) < 1e-9:
                return done("SKIPPED", f"{symbol} is flat: nothing to protect.")
            if (qty > 0) != long:
                return done("CHECK", f"{symbol} is now {'LONG' if qty > 0 else 'SHORT'} {abs(qty):g}: no stop was put "
                                     "back. Check thinkorswim now.")
            if abs(qty) > before + 1e-9 or expected < 1e-9:
                return done("CHECK", f"{symbol} shows {abs(qty):g} {unit_w}, more than before the limit ({before:g}): "
                                     "no stop was put back (the position changed)." + nostop)
            if abs(qty) > expected + 1e-9:
                return later(f"Schwab still shows {abs(qty):g} {unit_w}, expected {expected:g}")
            blocked = self._blocked(symbol, client)
            if blocked:
                return done("SKIPPED", blocked["error"] + " No stop was put back.")
            from .orders import pending_orders
            fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
            working = [p for p in pending_orders(fresh, terminal_ids(fresh) | known_terminal)
                       if p.symbol == symbol and p.live]
            if working:
                return done("SKIPPED", f"{symbol} already has {len(working)} working order(s) (set by hand?): nothing "
                                       "was sent. Check that it has a stop.")
            stop = Decimal(row["stop"])
            q = self.quote(symbol, max_age=0)
            bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
            last = Decimal(str(q.get("last") or 0))
            if q.get("realtime") is False or bid <= 0 or ask <= 0:
                return later("no real-time quote")
            if (long and (stop >= bid or (last > 0 and stop >= last))) or \
                    (not long and (stop <= ask or (last > 0 and stop <= last))):
                return done("SKIPPED", f"Stop {row['stop']} is now at or through the market ({bid} x {ask}, last "
                                       f"{last}): it was not put back." + nostop.replace(": set one.", ": set one or close."))
            left = abs(qty)
            sending = True
            res = self._create_stop(client, symbol, side, left, asset, stop, [], set(),
                                    target=Decimal(row["target"]) if row["target"] else None, rebuild=True,
                                    duration=row["tif"] or "DAY", exits_gone=True)
            text = "Keep working limit filled: " + (res.get("message") or res.get("error") or "")
            if res.get("ok"):
                return done("DONE", text, ok=True)
            return done("CHECK", text + f" CHECK: the {left:g} {unit_w} left may have no stop.")
        except Exception as e:
            log.exception("rest rebuild failed")
            if not sending:
                return later(f"read failed: {type(e).__name__}")
            return done("CHECK", f"Putting the stop back on {symbol} failed ({type(e).__name__}): it MAY have been "
                                 "sent. Check thinkorswim.")
        finally:
            self._send_lock.release()

    def auto_max_loss(self, trigger_key: str, symbol: str, side: str,
                      orders: list[dict], known_terminal: set[int]) -> dict:
        """Like auto_breakeven: one-shot market close when an intraday stock's live unrealized loss hits
        -MAX_TRADE_LOSS. Re-verifies market hours, fresh real-time quote, live position, and fresh
        orders under _send_lock before calling _close_locked; keeps watching if nothing was sent."""
        symbol = symbol.upper().strip()
        long = side == "LONG"
        ml = self.max_loss
        if not market_open():
            return ml.release(trigger_key, "market closed", count_failure=False)
        if self.cooldown_left and self.cooldown_left() > 0:
            return ml.release(trigger_key, "Schwab 429 pause")
        if not self._send_lock.acquire(timeout=10):
            return ml.release(trigger_key, "another order action was running")
        sending = False
        post_check = False
        last_oid: int | None = None
        try:
            if not market_open():
                return ml.release(trigger_key, "market closed", count_failure=False)
            row = ml.get(trigger_key)
            if not row or row["state"] != "SENDING":
                return {"ok": False, "state": row["state"] if row else "MISSING"}
            opened_ms = opened_today(row.get("opened"), today_et())
            if opened_ms is None:
                return ml.release(trigger_key, "open time not confirmed today", count_failure=False)
            limit = configured_limit()
            if not limit:
                return ml.release(trigger_key, count_failure=False)
            cap = fmt_dollars(limit)
            client = self._ensure()
            if self._blocked(symbol, client, resting=False):
                return ml.release(trigger_key, "another order on this symbol is unclear")
            # Quote BEFORE live position so _close_locked uses the exact checked position snapshot.
            q = self.quote(symbol, max_age=0)
            mark = fresh_stock_quote(q.get("mark"), q.get("bid"), q.get("ask"), q.get("quote_time"),
                                     q.get("realtime"), time.time() * 1000, opened_ms)[0]
            if mark is None:
                return ml.release(trigger_key, "delayed or stale quote")
            positions = self._positions(client)
            raw = next((p for p in positions if (p.get("instrument") or {}).get("symbol") == symbol), None)
            qty = (float(raw.get("longQuantity") or 0) - float(raw.get("shortQuantity") or 0)) if raw else 0.0
            asset = asset_of(raw.get("instrument")) if raw else None
            if abs(qty) < 1e-9 or (qty > 0) != long:
                return ml.release(trigger_key, f"No {side.lower()} {symbol} position any more.",
                                  count_failure=False)
            if asset != EQUITY or position_held(raw, side, qty) != "INTRADAY":
                return ml.finish(trigger_key, symbol, "SKIPPED",
                                 f"{symbol} is not an intraday stock position. Max-loss guard is OFF for this trade.")
            avg_price = float(raw.get("averagePrice") or 0)
            if avg_price <= 0:
                return ml.release(trigger_key, "missing averagePrice")
            live_pnl = stock_open_pnl(side, abs(qty), avg_price, mark)
            if live_pnl is None or live_pnl > -limit + 1e-9:
                return ml.release(trigger_key, count_failure=False)
            fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
            hold = ml.holdoff_reason(fresh, symbol, side, opened_ms, time.time() * 1000)
            if hold:
                return ml.release(trigger_key, f"holding off ({hold})",
                                  count_failure=False, state="HELD_OFF")
            if not market_open():
                return ml.release(trigger_key, "market closed", count_failure=False)
            sending = True
            res = self._close_locked(symbol, fresh, known_terminal, confirm_leg=False, positions=positions)
            oid, detail = res.get("order_id"), res.get("error") or res.get("message") or "unknown error"
            last_oid = oid
            if res.get("ok"):
                post_check = True
                after_qty, _ = self._position(client, symbol)
                for _ in range(6):
                    if abs(after_qty) < 1e-9 or (after_qty > 0) != long:
                        break
                    if self.cooldown_left and self.cooldown_left() > 0:
                        break
                    time.sleep(0.4)
                    after_qty, _ = self._position(client, symbol)
                if abs(after_qty) > 1e-9:
                    if (after_qty > 0) != long:
                        after_side = "LONG" if after_qty > 0 else "SHORT"
                        return ml.finish(trigger_key, symbol, "CHECK",
                                         f"WARNING: max loss {cap} close flipped {symbol} to {after_side} "
                                         f"{abs(after_qty):g}. Fix in thinkorswim now.", oid)
                    return ml.finish(trigger_key, symbol, "CHECK",
                                     f"Max loss {cap} close filled, but {abs(after_qty):g} {symbol} shares are "
                                     "still open with no stop. Check thinkorswim.", oid)
                return ml.finish(trigger_key, symbol, "DONE",
                                 f"Max loss {cap} hit at {mark:g} ({live_pnl:,.2f}): {detail}", oid, ok=True)
            msg = detail.rstrip(".") + "."
            if res.get("needs_confirm"):
                return ml.finish(trigger_key, symbol, "SKIPPED",
                                 f"Max loss {cap} hit, nothing sent: {msg} Max-loss guard is OFF for this trade.",
                                 oid)
            if oid is None and not res.get("unresolved_close"):
                return ml.finish(trigger_key, symbol, "FAILED",
                                 f"Max loss {cap} close was refused: {msg} "
                                 "Max-loss guard is OFF for this trade: check thinkorswim.", oid)
            return ml.finish(trigger_key, symbol, "CHECK",
                             f"Max loss {cap} close needs check: {msg} "
                             "Max-loss guard is OFF for this trade: check thinkorswim.", oid)
        except Exception as e:
            log.exception("auto max loss failed for %s", symbol)
            if not sending:
                return ml.release(trigger_key, f"read failed: {type(e).__name__}")
            if post_check:
                return ml.finish(trigger_key, symbol, "CHECK",
                                 f"Max loss close filled, could not verify remaining shares ({type(e).__name__}). "
                                 "Check thinkorswim.", last_oid)
            return ml.finish(trigger_key, symbol, "CHECK",
                             f"Max loss close failed ({type(e).__name__}): it MAY have been sent. Check thinkorswim.")
        finally:
            self._send_lock.release()

    # ---- add shares ------------------------------------------------------------------------

    def add_shares(self, symbol: str, shares, mode: str, stop_mode: str, orders: list[dict],
                   known_terminal: set[int], opened: str | None, offset=None) -> dict:
        """Add shares to an open stock position, then put ONE exit OCO back on the whole new size.

        Schwab cancels the symbol's working stop/target the moment the add enters, so the position
        has no stop until the add fills and the exits are rebuilt (Simon's call, 2026-11-06: accepted;
        the wait is short, as for a partial: a limit rests 3 s, then the rest goes at market).
        stop_mode "price": the stop stays where it was (more $ at risk). "risk": the stop moves so
        the $ at risk stays what it was at the current stop: it lands at the share-weighted average
        of the old stop and the add's fill price. 1R is recalculated from the new average entry and
        the new stop (saved per position, `r_resets`). An entry: needs Entries armed."""
        symbol = symbol.upper().strip()
        if not market_open():
            return {"ok": False, "symbol": symbol, "error": regular_hours_text()}
        if not self.armed:
            return {"ok": False, "symbol": symbol, "error": "Adding shares is an entry: arm trading first."}
        try:
            n = int(str(shares).strip())
        except (TypeError, ValueError):
            n = 0
        if n < 1:
            return {"ok": False, "symbol": symbol, "error": "Type how many shares to add."}
        if stop_mode not in ("price", "risk"):
            return {"ok": False, "symbol": symbol, "error": "Pick Keep stop or Keep risk."}
        bad = _offset_error(mode, offset)
        if bad:
            return {"ok": False, "symbol": symbol, "error": bad}
        if not self._send_lock.acquire(blocking=False):
            return {"ok": False, "symbol": symbol, "error": "Another order action is in progress."}
        try:
            gate = self._spread_gate([symbol], symbol=symbol)
            if gate:
                return gate
            return self._add_locked(symbol, n, mode if mode in PART_MODES else "mid",
                                    stop_mode, orders, known_terminal, opened, offset)
        except Exception as e:
            log.exception("add shares failed")
            return {"ok": False, "symbol": symbol,
                    "error": f"Add failed: {e}. Check the position and its stop in thinkorswim."[:300]}
        finally:
            self._send_lock.release()

    @staticmethod
    def keep_risk_stop(side: str, old_qty: float, old_stop: float, add_qty: float, add_avg: float) -> Decimal:
        """The stop that keeps the $ at risk of the position at its current stop after an add:
        old_qty x (avg - stop) = new_qty x (new avg - new stop), which solves to the share-weighted
        average of the old stop and the add's average fill. Rounded to the tick on the tighter side."""
        raw = Decimal(str((old_qty * old_stop + add_qty * add_avg) / (old_qty + add_qty)))
        return _to_tick(raw, ROUND_CEILING if side == "LONG" else ROUND_FLOOR, EQUITY)

    def _add_locked(self, symbol: str, n: int, mode: str, stop_mode: str, orders: list[dict],
                    known_terminal: set[int], opened: str | None, offset=None) -> dict:
        client = self._ensure()
        blocked = self._blocked(symbol, client)
        if blocked:
            return blocked
        positions = self._positions(client)
        row = next((p for p in positions if (p.get("instrument") or {}).get("symbol") == symbol), None)
        qty, asset = self._position(client, symbol, positions)
        if abs(qty) < 1e-9:
            return {"ok": False, "symbol": symbol, "error": f"No open {symbol} position to add to."}
        if asset != "EQUITY":
            return {"ok": False, "symbol": symbol, "error": "Add shares is for stock positions only."}
        side = "LONG" if qty > 0 else "SHORT"
        size = abs(qty)
        try:
            old_avg = float((row or {}).get("averagePrice"))
        except (TypeError, ValueError):
            old_avg = 0.0
        if old_avg <= 0:
            return {"ok": False, "symbol": symbol, "error": "Schwab did not report the position's average price. Nothing sent."}
        fresh = self._fresh_orders(client, orders, symbol, known=known_terminal)
        terminal = terminal_ids(fresh) | known_terminal
        pend = pending_orders(fresh, terminal)
        others = [p for p in pend if p.symbol == symbol and p.live and p.role not in ("STOP", "TARGET")]
        if others:
            return {"ok": False, "symbol": symbol,
                    "error": f"{symbol} has other working orders ({len(others)}) that Schwab would cancel. "
                             "Add in thinkorswim."}
        stop, _ = self._exit_plan(pend, symbol, side, 0)
        targets = sorted({p.price for p in pend if p.symbol == symbol and p.live and p.legs == 1
                          and p.exits(side) and p.role == "TARGET" and p.price is not None},
                         reverse=(side == "SHORT"))
        trail = self._trail_of(pend, symbol, side)
        if stop_mode == "risk" and (trail or stop is None):
            return {"ok": False, "symbol": symbol,
                    "error": ("Keep risk needs a fixed stop; this position has a trailing stop. "
                              if trail else "Keep risk needs a stop; this position has none. ")
                             + "Use Keep stop, or set a stop first. Nothing sent."}
        if stop_mode == "risk" and (stop >= old_avg if side == "LONG" else stop <= old_avg):
            return {"ok": False, "symbol": symbol,
                    "error": f"The stop {stop:g} is at or past your average {old_avg:g}: there is no risk to keep. "
                             "Use Keep stop. Nothing sent."}
        instr = "BUY" if side == "LONG" else "SELL_SHORT"
        sent = self._send_partial(client, symbol, instr, asset, n, mode, kind="add", offset=offset)
        if sent.get("error"):
            return {"ok": False, "symbol": symbol, "error": sent["error"], "unresolved_close": bool(sent.get("unresolved"))}
        try:
            return self._after_add(client, symbol, n, side, size, old_avg, asset, stop, targets, trail,
                                   stop_mode, opened, sent, tif=_exit_tif(pend, symbol, side),
                                   orders=orders, known_terminal=known_terminal)
        except Exception as e:
            # The add went out and Schwab dropped the exits: whatever failed here, the position may
            # be bigger with no stop. Block the symbol until Simon checks and presses Resolve.
            log.exception("rebuilding exits after an add failed")
            msg = (f"The add was sent, then rebuilding the exits failed ({type(e).__name__}: {e}). The position MAY "
                   "have NO STOP: check thinkorswim now, then press Resolve.")[:400]
            self.store.log_action("add", symbol, None, "UNKNOWN", msg)
            return {"ok": False, "symbol": symbol, "error": msg, "unresolved_close": True}

    def _after_add(self, client, symbol: str, n: int, side: str, size: float, old_avg: float, asset: str,
                   stop, targets: list, trail, stop_mode: str, opened: str | None, sent: dict,
                   tif: str = "DAY", orders: list[dict] | None = None, known_terminal: set[int] | None = None) -> dict:
        """After the add: wait for Schwab's position, then one OCO for the whole new size and the new 1R."""
        target = targets[-1] if targets else None          # the farthest target, for the whole new size
        filled, add_avg, how = sent["filled"], sent["avg"], sent["how"]
        added = filled > 1e-9 and bool(add_avg)
        if not added:
            # Nothing filled, but the add entered: Schwab dropped the exits. Put them back as they were.
            filled, stop_mode = 0.0, "price"
        expected = size + filled
        new_avg = (old_avg * size + add_avg * filled) / expected if added else old_avg
        head = (f"Added {filled:g} {symbol} @ {add_avg:.2f} ({how}). Now {side} {expected:g} @ avg {new_avg:.2f}."
                if added else f"The add ({how}) did not fill; putting your exits back on {size:g} shares.")
        # Schwab's position can lag the fill: wait for the new size before protecting it, and never
        # protect more than is surely there.
        now_qty, _ = self._position(client, symbol)
        for _ in range(0 if sent.get("unresolved") else 6):
            if abs(abs(now_qty) - expected) < 1e-9 or (abs(now_qty) > 1e-9 and (now_qty > 0) != (side == "LONG")):
                break
            if self.cooldown_left and self.cooldown_left() > 0:
                break
            time.sleep(0.4)
            now_qty, _ = self._position(client, symbol)
        # Still short of the new size: give Schwab a few more seconds before protecting a smaller size.
        # (Before the direction check below, so a flip seen in these reads is caught too.)
        for _ in range(0 if sent.get("unresolved") else 8):
            if (abs(now_qty) >= expected - 1e-9 or (abs(now_qty) > 1e-9 and (now_qty > 0) != (side == "LONG"))
                    or (self.cooldown_left and self.cooldown_left() > 0)):
                break
            time.sleep(0.6)
            now_qty, _ = self._position(client, symbol)
        if abs(now_qty) < 1e-9 or (now_qty > 0) != (side == "LONG"):
            msg = head + (f" WARNING: Schwab now shows {'no position' if abs(now_qty) < 1e-9 else f'{abs(now_qty):g} the other way'}: "
                          "no exits were sent. Check thinkorswim now.")
            self.store.log_action("add", symbol, None, "UNKNOWN", msg)
            return {"ok": False, "symbol": symbol, "error": msg, "unresolved_close": True}
        protect = min(abs(now_qty), expected)
        # Shares that may be held but are not covered: never a success, and the symbol stays blocked.
        uncovered = expected - protect if protect < expected - 1e-9 else 0.0
        if abs(abs(now_qty) - expected) > 1e-9:
            head += (f" CHECK: Schwab shows {abs(now_qty):g} shares, expected {expected:g}; protecting {protect:g}.")
        if uncovered:
            head += (f" {uncovered:g} shares may have NO STOP: check thinkorswim, then press Resolve.")
        if sent.get("unresolved"):
            head += " The add is not confirmed final: check thinkorswim, then press Resolve."
        new_stop = None if stop is None else Decimal(str(stop))
        stop_note = ""
        if stop_mode == "risk":
            want = self.keep_risk_stop(side, size, float(stop), filled, add_avg)
            try:
                q = self.quote(symbol, max_age=0)
                bid, ask = Decimal(str(q.get("bid") or 0)), Decimal(str(q.get("ask") or 0))
            except Exception:
                bid = ask = None
            through = bid is not None and ((side == "LONG" and bid and want >= bid) or (side == "SHORT" and ask and want <= ask))
            if bid is None:
                stop_note = (f" No fresh quote to check the Keep risk stop {fmt(want, EQUITY)} against the market: the "
                             f"stop stays at {fmt(new_stop, EQUITY)}, so the risk is now larger. Move it yourself if you want.")
            elif through:
                stop_note = (f" Keep risk would put the stop at {fmt(want, EQUITY)}, at or through the market "
                             f"({fmt(bid, EQUITY)} / {fmt(ask, EQUITY)}): the stop stays at {fmt(new_stop, EQUITY)}, "
                             "so the risk is now larger. Move it yourself if you want.")
            else:
                new_stop = want
                stop_note = f" Stop moved to {fmt(want, EQUITY)} to keep the same $ risk."
        ended = []
        if added:
            try:
                ended = self.store.end_auto_be(symbol, "shares added: Auto B/E ends here")
            except sqlite3.Error as e:       # the stop below must still go out
                log.error("Auto B/E of %s not ended yet: %s", symbol, e)
                self.store.keep_trying(self.store.end_auto_be, symbol, "shares added: Auto B/E ends here")
        tgt = Decimal(str(target)) if target is not None else None
        if len(targets) > 1:
            stop_note += f" Your {len(targets)} targets became one at {fmt(tgt, EQUITY)} for the whole position."
        held = (self._target_held_back(client, symbol, side, tgt, sent, orders, known_terminal)
                if tgt is not None and (trail or new_stop is not None) else None)
        if held:          # audit L3: the old target can still be PENDING_CANCEL right after a fast add
            stop_note += (f" Target {fmt(tgt, EQUITY)} NOT put back ({held}): Schwab can refuse a new target while "
                          "a sell is still open. Set it again with Set target once the orders settle.")
            tgt = None
        if trail:
            res = self._create_stop(client, symbol, side, protect, asset, None, [], set(), target=tgt,
                                    rebuild=True, trail=trail, duration=tif, exits_gone=True)
        elif new_stop is not None:
            res = self._create_stop(client, symbol, side, protect, asset, new_stop, [], set(), target=tgt, rebuild=True,
                                    duration=tif, exits_gone=True)
        elif tgt is not None:
            r = self._place_exit(client, symbol, "SELL" if side == "LONG" else "BUY_TO_COVER", asset,
                                 int(protect), tgt, tif)
            ok = r.status_code in (200, 201)
            res = {"ok": False, "message": (f"Target {fmt(tgt, EQUITY)} put back on {protect:g} shares. "
                                            if ok else f"Schwab refused the target (HTTP {r.status_code}). ")
                   + "There is NO STOP (there was none before): use Set stop."}
        else:
            res = {"ok": False, "message": "There was no stop or target to put back: the position has NO STOP."}
        msg = head + stop_note + " " + (res.get("message") or res.get("error") or "")
        if not res.get("ok") and (trail or new_stop is not None):
            msg += f" CHECK: the {protect:g} shares may have no stop. Use Move stop or thinkorswim."
        # 1R is recalculated on the new size: the new average entry and the stop now set (a trailing
        # stop or no stop: no fixed stop, so no R). Auto B/E was consent for the ticket's own
        # position: an add ends it.
        # An add whose outcome is open stays UNKNOWN: that is what blocks the symbol until Resolve.
        final = "UNKNOWN" if sent.get("unresolved") or uncovered else "DONE" if res.get("ok") else "CHECK"
        if not added:
            self.store.log_action("add", symbol, None, final, msg[:900])
            return {"ok": False, "symbol": symbol, "filled": 0, "message": msg, "error": msg,
                    "unresolved_close": bool(sent.get("unresolved"))}
        # R needs a fixed stop that Schwab confirmed, on the risk side of the new average.
        r_stop = float(new_stop) if (new_stop is not None and not trail and res.get("ok")) else None
        if r_stop is not None and (r_stop >= new_avg if side == "LONG" else r_stop <= new_avg):
            r_stop = None
            r_txt = " The stop is at or past the new average: no risk, so R is not set."
        elif r_stop is not None:
            rps = abs(new_avg - r_stop)
            r_txt = f" 1R is now {rps:.2f}/sh = ${rps * protect:,.0f}."
        else:
            r_txt = " No confirmed fixed stop: R is not set."
        if opened:
            self.store.keep_trying(self.store.save_r_reset, symbol, side, opened, new_avg, r_stop)
            msg += r_txt
        else:
            msg += " R was NOT recalculated (the position's open time is not known yet): Live R may be off."
        if ended:
            msg += " Auto B/E ended (the position changed)."
        self.store.log_action("add", symbol, None, final, msg[:900])
        good = bool(res.get("ok")) and filled >= n - 1e-9 and not uncovered
        return {"ok": good, "symbol": symbol, "filled": filled, "avg": add_avg,
                "message": msg, "error": None if good else msg,
                "unresolved_close": bool(sent.get("unresolved") or uncovered)}

    def _create_stop(self, client, symbol: str, side: str, qty: float, asset: str | None,
                     price: Decimal | None, fresh: list[dict], terminal: set[int],
                     target: Decimal | None = None, rebuild: bool = False, trail: dict | None = None,
                     preview: bool = False, duration: str = "DAY", exits_gone: bool = False) -> dict:
        """Create a stop for the whole position. Schwab cancels an instrument's working orders
        when a new order is entered, so an existing single target is re-sent together with the
        new stop as one OCO (the target survives and gets linked).

        rebuild=True (after a partial): Schwab already cancelled the old exits; send exactly
        `target` (if any) + stop for `qty`, without looking at what is working.

        preview=True asks Schwab's order preview first and sends nothing it refuses (the result
        then has not_sent=True). Only for a change that keeps the current exits working until the
        new order enters; never after a partial, where Schwab has already dropped them."""
        from .orders import pending_orders
        instr = {("EQUITY", True): "SELL", ("EQUITY", False): "BUY_TO_COVER",
                 ("OPTION", True): "SELL_TO_CLOSE", ("OPTION", False): "BUY_TO_CLOSE"}.get((asset, side == "LONG"))
        if not instr:
            return {"ok": False, "symbol": symbol, "error": f"Cannot set a stop on a {asset} position here."}
        size = abs(qty)
        n = int(size) if float(size).is_integer() else size
        leg = [{"instruction": instr, "quantity": n, "instrument": {"symbol": symbol, "assetType": asset}}]
        from .bracket import stop_leg
        tk = ticks_for(asset)              # formatting only: the prices are already on their grid
        unit_w, us = _units(asset)
        if not rebuild and any(_gtc(p.duration) for p in pending_orders(fresh, terminal)
                               if p.symbol == symbol and p.live and p.exits(side) and p.role in ("STOP", "TARGET")):
            duration = "GOOD_TILL_CANCEL"     # the kept target was GTC: the new pair keeps it overnight
        stop = stop_leg(trail or price, leg, duration=duration, ticks=tk)
        stop_txt = _trail_txt(trail) if trail else f"stop {fmt(price, tk)}"
        targets = []
        if not rebuild:
            targets = [p for p in pending_orders(fresh, terminal)
                       if p.symbol == symbol and p.role == "TARGET" and p.live and p.exits(side)]
            others = [p for p in pending_orders(fresh, terminal) if p.symbol == symbol and p.live
                      and p.role != "TARGET"]
            if others:
                return {"ok": False, "symbol": symbol,
                        "error": f"{symbol} has other working orders ({len(others)}); a new stop would make Schwab "
                                 "cancel them. Set this stop in thinkorswim."}
            if len(targets) > 1 or (targets and abs(targets[0].qty - size) > 1e-9) or (targets and targets[0].legs != 1):
                return {"ok": False, "symbol": symbol,
                        "error": f"{symbol} has several or partial targets; a new stop would make Schwab cancel "
                                 "them. Set this stop in thinkorswim."}
            if targets:
                target = Decimal(str(targets[0].price))
        over_target = bool(targets)      # a new stop + target OCO on top of the working target
        if target is not None and not exits_gone:
            # Audit M1: every stop + target OCO sent while the old exits still work (Trail, Set target,
            # a trailing stop made fixed) asks Schwab's preview first, for the same oversold reason.
            preview = True
        if over_target:
            # A user report, 2026-12-21 (and V the same day): some accounts count the working target AND the
            # new OCO's target as two sells of the same shares and reject the OCO as oversold, after
            # Schwab may already have dropped the old target. Ask Schwab's preview first, always.
            preview = True
        if target is not None:
            order = {"orderStrategyType": "OCO", "childOrderStrategies": [
                {"orderStrategyType": "SINGLE", "orderType": "LIMIT", "session": "NORMAL",
                 "duration": duration, "price": fmt(target, tk), "orderLegCollection": leg},
                stop]}
            what = f"{stop_txt} + target {fmt(target, tk)} as one OCO"
            targets = targets or [True]
        else:
            order, what = stop, stop_txt
        if preview:
            refused = self._preview_refusal(client, order)
            if refused and over_target:
                rejected, why = refused
                head = (f"Schwab does not accept a {stop_txt} + target OCO on top of the working {symbol} target: {why}"
                        if rejected else
                        f"Schwab's preview did not confirm the {stop_txt} + target OCO on {symbol} ({why})")
                self.store.log_action("create_stop", symbol, None, "REFUSED", f"preview: {why}"[:300])
                return {"ok": False, "symbol": symbol, "not_sent": True, "refused": rejected,
                        "error": head.rstrip(".") + ". Nothing was sent: the target is still working and the position "
                                 "has NO STOP. To set both: cancel the target (Cancel orders), Set stop, then Set target."
                                 + ("" if rejected else " Or try again in a few seconds.")}
            if refused:
                rejected, why = refused
                what_txt = "trailing stop" if trail else "order"
                head = (f"Schwab does not accept this {what_txt} on {symbol}: {why}" if rejected else
                        f"Schwab's preview did not confirm this {what_txt} on {symbol} ({why})")
                return {"ok": False, "symbol": symbol, "not_sent": True, "refused": rejected,
                        "error": head.rstrip(".") + ". Nothing was sent; your current stop and target are still working."}
        self.store.log_action("create_stop", symbol, None, "SENDING", f"{what}, {n} {us}")
        log.warning("CREATE STOP %s %s %s", symbol, n, what)
        try:
            r = self._logged("place_order", lambda: client.place_order(self._hash, order))
        except Exception as e:
            self.store.log_action("create_stop", symbol, None, "UNKNOWN", repr(e))
            return {"ok": False, "symbol": symbol, "unclear": True,
                    "error": "No answer from Schwab: the stop MAY have been placed. Check thinkorswim."}
        if r.status_code >= 500:
            # A server error is not a refusal: the order MAY be live.
            self.store.log_action("create_stop", symbol, None, "UNKNOWN", f"HTTP {r.status_code} {r.text[:200]}")
            return {"ok": False, "symbol": symbol, "unclear": True,
                    "error": f"Schwab answered HTTP {r.status_code}: the {what} MAY have been placed. Check thinkorswim "
                             "before setting it again."}
        if r.status_code not in (200, 201):
            self.store.log_action("create_stop", symbol, None, "REJECTED", f"HTTP {r.status_code} {r.text[:200]}")
            if exits_gone:        # after a partial or an add: Schwab already dropped the old exits
                kept = "The position has NO STOP now: use Move stop or thinkorswim."
            elif rebuild:         # nothing entered, so nothing was cancelled
                kept = "Nothing was entered: your current stop and target should still be working."
            else:
                kept = "Your target is still working." if targets else "The position has no stop."
            return {"ok": False, "symbol": symbol, "refused": True, "reason": f"HTTP {r.status_code} {r.text[:150]}".strip(),
                    "error": f"Schwab refused the stop (HTTP {r.status_code}): {r.text[:150]}. " + kept}
        tail = r.headers.get("Location", "").rstrip("/").split("/")[-1]
        new_id = int(tail) if tail.isdigit() else None
        # Auto B/E follows a stop the companion rebuilt itself (never a trailing one). Linked as
        # soon as Schwab accepts it, so a slow read below cannot lose it; auto_breakeven still
        # checks the stop is live, fixed and not loosened before it moves anything.
        linked = False
        if new_id is not None and not trail:
            since = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            try:                    # bookkeeping never aborts an order Schwab has already taken
                linked = bool(self.store.link_auto_be(symbol, new_id, since.isoformat()))
                if price is not None:
                    self.store.record_stop(symbol, price, new_id)   # r_basis checks it worked before using it
            except sqlite3.Error:
                log.exception("could not record the new %s stop", symbol)
        time.sleep(0.6)
        after = self._fresh_orders(client)
        # Only the order we just sent counts (a delayed read can still show the previous exits).
        live = [p for p in pending_orders(after, terminal_ids(after)) if p.symbol == symbol and p.live
                and p.exits(side) and (new_id is None or p.group_id == new_id)]

        def same_trail(p) -> bool:
            return (p.order_type.startswith("TRAILING") and p.trail_offset is not None
                    and abs(Decimal(str(p.trail_offset)) - trail["offset"]) < Decimal("0.00001")
                    and (p.trail_link or "VALUE") == trail["link"] and (p.trail_basis or "MARK") == trail["basis"])
        new_stops = ([p for p in live if p.role == "STOP" and same_trail(p)] if trail else
                     [p for p in live if p.role == "STOP" and p.stop is not None
                      and abs(Decimal(str(p.stop)) - price) < Decimal("0.00001")])
        if new_id is None:            # without the new order's id an old order could look like it
            new_stops, live = [], []
        covered = sum(p.qty for p in new_stops)
        tgt_ok = not targets or any(p.role == "TARGET" and p.oco_id is not None
                                    and any(s.oco_id == p.oco_id for s in new_stops) for p in live)
        ok = covered >= size - 1e-9 and tgt_ok
        msg = ((f"Trailing stop ({_trail_txt(trail)}) working" if trail else f"Stop created at {fmt(price, tk)}")
               + f" for {covered:g} of {size:g} {unit_w}"
               + (", linked with the target in one OCO" if targets and tgt_ok else "")
               + (", GTC." if _gtc(duration) else ".")
               + ("" if tgt_ok else " WARNING: the target is not working now: check thinkorswim.")
               + ("" if covered >= size - 1e-9 else " Not confirmed yet: check thinkorswim."))
        # A target at or through the market fills as it enters: the new OCO is then already done
        # (target filled, stop cancelled by the OCO), which is a close, not a missing stop.
        tgt_fill = self._filled_target(after, new_id) if new_id is not None and target is not None and not ok else None
        note, closed = "", False
        if tgt_fill:
            filled, avg = tgt_fill
            fill_txt = f"The target {fmt(target, tk)} filled {filled:g} {unit_w}" + (f" @ {avg:g}" if avg else "") + " as it entered"
            if filled >= size - 1e-9:
                # The exit size can be less than the position (a partial whose outcome is open):
                # only a fresh flat position is a close.
                try:
                    left, _ = self._position(client, symbol)
                except Exception:
                    left = None
                if left is not None and abs(left) < 1e-9:
                    ok = closed = True
                    msg = fill_txt + ": position closed."
                else:
                    msg = fill_txt + (f", but {abs(left):g} {unit_w} are still open" if left is not None
                                      else ", and the position could not be read") + ": check their stop in thinkorswim."
            else:
                msg = fill_txt + f" ({filled:g} of {size:g}). Check the stop on the rest in thinkorswim."
        elif linked:
            note = " Auto B/E stays on this stop."
            msg += note
        if not ok and not tgt_fill and new_id is not None:
            says = self._schwab_says(client, after, new_id)
            msg += says
            if says and "REJECTED" in says and not exits_gone:
                msg += (" Schwab may have cancelled the old stop and target as it took this order in: the position "
                        "may have NO STOP. Check thinkorswim now.")
        self.store.log_action("create_stop", symbol, None, "DONE" if ok else "CHECK", msg)
        return {"ok": ok, "symbol": symbol, "stop": fmt(price, tk) if price is not None else None, "created": True,
                "order_id": new_id,
                "trail": bool(trail), "message": msg, "note": note, "closed": closed,
                "error": None if ok else msg}

    def _replace_target(self, client, symbol: str, side: str, size: float, target: Decimal, label: str,
                        pend: list, fresh: list[dict], tk, unit_w: str) -> dict | None:
        """Move the working target to `target` with Schwab's replace, leaving the stop and the OCO as
        they are. None when the exits are not exactly one fixed stop and one limit target, each for
        the whole position and linked in one OCO (the caller then sends a new OCO)."""
        mine = [p for p in pend if p.symbol == symbol and p.live and p.exits(side) and p.role in ("STOP", "TARGET")]
        stops = [p for p in mine if p.role == "STOP"]
        tgts = [p for p in mine if p.role == "TARGET"]
        if len(stops) != 1 or len(tgts) != 1:
            return None
        st, tg = stops[0], tgts[0]
        if (st.order_type != "STOP" or st.stop is None or tg.order_type != "LIMIT" or tg.price is None
                or st.legs != 1 or tg.legs != 1 or st.oco_id is None or st.oco_id != tg.oco_id
                or abs(st.qty - size) > 1e-9 or abs(tg.qty - size) > 1e-9
                or _gtc(st.duration) != _gtc(tg.duration)):      # mixed Day / GTC: the rebuild makes them one
            return None
        f = lambda v: fmt(v, tk)
        r = self._logged("order_details", lambda: client.order_details(self._hash, tg.order_id))
        cur = r.json() if getattr(r, "status_code", 0) == 200 else {}
        if not isinstance(cur, dict) or cur.get("status") not in LIVE or cur.get("orderType") != "LIMIT":
            return None
        raw = self._find_in(fresh, tg.order_id) or cur
        if (cur.get("session") not in (None, "NORMAL") or cur.get("specialInstruction")
                or raw.get("specialInstruction")):
            return None                     # a session or instruction the replace would not carry: new OCO instead
        legs = cur.get("orderLegCollection") or []
        if len(legs) != 1 or abs(float(legs[0].get("quantity") or 0) - size) > 1e-9:
            return None
        if float(cur.get("filledQuantity") or 0) > 0 or (
                cur.get("remainingQuantity") is not None and abs(float(cur["remainingQuantity"]) - size) > 1e-9):
            # Partly filled since the position was read: a replace would sell the full size again.
            msg = (f"The target is partly filled ({float(cur.get('filledQuantity') or 0):g} {unit_w}). "
                   "Nothing was sent: check the position and set the target again.")
            return {"ok": False, "symbol": symbol, "message": msg, "error": msg}
        if _dec(cur.get("price")) == target:
            msg = f"The target is already {f(target)}. Nothing was sent."
            return {"ok": True, "symbol": symbol, "target": f(target), "message": msg, "error": None}
        l0 = legs[0]
        qn = float(l0.get("quantity"))
        body = {"orderStrategyType": "SINGLE", "orderType": "LIMIT", "session": cur.get("session", "NORMAL"),
                "duration": cur.get("duration", "DAY"), "price": f(target),
                "orderLegCollection": [{"instruction": l0.get("instruction"),
                                        "quantity": int(qn) if qn.is_integer() else qn,
                                        "instrument": {"symbol": (l0.get("instrument") or {}).get("symbol"),
                                                       "assetType": asset_of(l0.get("instrument"), "EQUITY")}}]}
        was = _dec(cur.get("price"))
        self.store.log_action("set_target", symbol, tg.order_id, "SENDING",
                              f"replace target {f(was) if was is not None else '?'} -> {label}, stop {f(st.stop)} kept")
        log.warning("REPLACE TARGET %s %s -> %s", symbol, f(was) if was is not None else "?", f(target))
        try:
            rr = self._logged("replace_order", lambda: client.replace_order(self._hash, tg.order_id, body))
        except Exception as e:
            msg = "No answer from Schwab: the target MAY have been changed. Check thinkorswim."
            self.store.log_action("set_target", symbol, tg.order_id, "UNKNOWN", f"{msg} {e!r}"[:900])
            return {"ok": False, "symbol": symbol, "message": msg, "error": msg}
        if rr.status_code >= 500:
            msg = (f"Schwab answered HTTP {rr.status_code}: the target MAY have been changed. "
                   "Check thinkorswim before setting it again.")
            self.store.log_action("set_target", symbol, tg.order_id, "UNKNOWN", msg)
            return {"ok": False, "symbol": symbol, "message": msg, "error": msg}
        if rr.status_code not in (200, 201):
            msg = (f"Schwab refused the new target (HTTP {rr.status_code}): {rr.text[:150]}. "
                   f"Your stop {f(st.stop)} and target {f(was) if was is not None else ''} should still be working.")
            self.store.log_action("set_target", symbol, tg.order_id, "REJECTED", msg[:900])
            return {"ok": False, "symbol": symbol, "message": msg, "error": msg}
        tail = rr.headers.get("Location", "").rstrip("/").split("/")[-1]
        new_id = int(tail) if tail.isdigit() else None
        time.sleep(0.6)
        try:
            after = self._fresh_orders(client)
        except Exception as e:
            msg = (f"Schwab accepted the new target ({label}), but the orders could not be read to confirm it: "
                   "check thinkorswim.")
            self.store.log_action("set_target", symbol, new_id or tg.order_id, "CHECK", f"{msg} {e!r}"[:900])
            return {"ok": False, "symbol": symbol, "message": msg, "error": msg}
        here = {o.get("orderId") for o in after}
        if st.group_id not in here:         # an OCO of an earlier day (GTC): read its tree
            d = self._logged("order_details", lambda: client.order_details(self._hash, st.group_id))
            tree = d.json() if getattr(d, "status_code", 0) == 200 else None
            if isinstance(tree, dict) and tree.get("orderId") == st.group_id:
                after.insert(0, tree)
        now = [p for p in pending_orders(after, terminal_ids(after)) if p.symbol == symbol and p.live and p.exits(side)]
        new_t = [p for p in now if p.role == "TARGET" and p.price is not None
                 and abs(Decimal(str(p.price)) - target) < Decimal("0.00001")
                 and (new_id is None or p.order_id == new_id)]
        stop_now = [p for p in now if p.role == "STOP" and p.order_id == st.order_id]
        linked = bool(new_t) and bool(stop_now) and all(p.oco_id is not None and p.oco_id == stop_now[0].oco_id
                                                        for p in new_t)
        covered = sum(p.qty for p in new_t)
        ok = covered >= size - 1e-9 and linked
        done = self._find_in(after, new_id) if new_id is not None and not ok else None
        if ok:
            msg = f"Target moved to {label} for {covered:g} {unit_w}. Stop {f(st.stop)} unchanged; OCO kept."
        elif isinstance(done, dict) and done.get("status") == "FILLED":
            # A target at or through the market fills as it is replaced; the OCO then cancels the stop.
            try:
                left, _ = self._position(client, symbol)
            except Exception:
                left = None
            if left is not None and abs(left) < 1e-9:
                ok, msg = True, f"The target {f(target)} filled as it entered: position closed."
            else:
                msg = (f"The target {f(target)} filled as it entered"
                       + (f", but {abs(left):g} {unit_w} are still open" if left is not None
                          else ", and the position could not be read") + ": check their stop in thinkorswim.")
        else:
            says = self._schwab_says(client, after, new_id) if new_id is not None else ""
            old = self._find_in(after, tg.order_id)
            old_st = old.get("status") if isinstance(old, dict) else None
            gone = (f" The old target {f(was) if was is not None else ''} is {old_st}: the position may have NO target now."
                    if old_st in TERMINAL else "")
            msg = (f"Target replace sent ({label}), but it is not confirmed working"
                   + ("" if stop_now else " and the stop is not seen working") + "." + says + gone
                   + " Check thinkorswim.")
        self.store.log_action("set_target", symbol, new_id or tg.order_id, "DONE" if ok else "CHECK", msg[:900])
        return {"ok": ok, "symbol": symbol, "target": f(target), "message": msg, "error": None if ok else msg}

    def _lone_target(self, client, symbol: str, side: str, size: float, asset: str, instr: str | None,
                     target: Decimal, label: str, duration: str, pend: list, tk, unit_w: str) -> dict:
        """Set target on a position without a stop. Schwab counts a target still working against the shares:
        it can take the new one in, cancel the old one, then reject the new one. So its preview is asked
        first (nothing is sent past a refusal), and the target counts as set only once it is seen working."""
        if not instr:
            return {"ok": False, "symbol": symbol, "error": f"Cannot set a target on a {asset} position here."}
        old = [p for p in pend if p.symbol == symbol and p.role == "TARGET" and p.live and p.exits(side)]
        n = int(size) if float(size).is_integer() else size
        no_stop = " WARNING: there is no stop: use Stop to B/E or Move stop."

        def out(status: str, msg: str, ok: bool = False, oid=None) -> dict:
            self.store.log_action("set_target", symbol, oid, status, msg[:900])
            return {"ok": ok, "symbol": symbol, "target": fmt(target, tk), "message": msg, "error": None if ok else msg}
        order = {"orderStrategyType": "SINGLE", "orderType": "LIMIT", "session": "NORMAL", "duration": duration,
                 "price": fmt(target, tk),
                 "orderLegCollection": [{"instruction": instr, "quantity": n,
                                         "instrument": {"symbol": symbol, "assetType": asset}}]}
        refused = self._preview_refusal(client, order)
        if refused:
            rejected, why = refused
            tail = (" The old target is still working." + (" To change it: Cancel orders, then Set target." if rejected else "")
                    if old else "")
            return out("REFUSED", (f"Schwab does not accept this target on {symbol}: {why}" if rejected else
                                   f"Schwab's preview did not confirm this target on {symbol} ({why})").rstrip(".")
                       + ". Nothing was sent." + tail)
        self.store.log_action("set_target", symbol, None, "SENDING", f"target {label}, no stop")
        try:
            r = self._logged("place_order", lambda: client.place_order(self._hash, order))
        except Exception as e:
            return out("UNKNOWN", f"No answer from Schwab ({type(e).__name__}): the target MAY have been placed. "
                                  "Check thinkorswim before setting it again.")
        if r.status_code >= 500:
            return out("UNKNOWN", f"Schwab answered HTTP {r.status_code}: the target MAY have been placed. Check "
                                  "thinkorswim before setting it again.")
        if r.status_code not in (200, 201):
            return out("REJECTED", f"Schwab refused the target (HTTP {r.status_code}): {r.text[:150]}"
                       + (". The old target should still be working." if old else ""))
        tail = r.headers.get("Location", "").rstrip("/").split("/")[-1]
        new_id = int(tail) if tail.isdigit() else None
        time.sleep(0.6)
        try:
            after = self._fresh_orders(client)
        except Exception:
            return out("CHECK", f"Schwab took the target {label} in, but the orders could not be read to confirm it: "
                                "check thinkorswim." + no_stop, oid=new_id)
        node = self._find_in(after, new_id) if new_id is not None else None
        if any(p.order_id == new_id and p.live for p in pending_orders(after, terminal_ids(after))):
            return out("DONE", f"Target set at {label} for {size:g} {unit_w}{' (GTC)' if _gtc(duration) else ''}." + no_stop,
                       ok=True, oid=new_id)
        if isinstance(node, dict) and node.get("status") == "FILLED":
            return out("DONE", f"The target {label} filled as it entered. Check the position.", ok=True, oid=new_id)
        says = self._schwab_says(client, after, new_id) if new_id is not None else ""
        gone = [p for p in old if (self._find_in(after, p.order_id) or {}).get("status") in TERMINAL]
        return out("CHECK", f"The target {label} was sent but is not seen working." + says
                   + (" The old target is gone too: the position may have NO target now." if gone else "")
                   + " Check thinkorswim." + no_stop, oid=new_id)

    def _schwab_says(self, client, orders: list[dict], oid: int) -> str:
        """Schwab's own status (and reason) for an order just sent that is not seen working, as one
        sentence, or "" when it cannot be read."""
        tree = self._find_in(orders, oid)
        if tree is None:
            try:
                r = self._logged("order_details", lambda: client.order_details(self._hash, oid))
                tree = r.json() if getattr(r, "status_code", 0) == 200 else None
            except Exception:
                tree = None
        if not isinstance(tree, dict):
            return ""
        nodes, todo = [], [tree]
        while todo:
            n = todo.pop(0)
            if isinstance(n, dict):
                nodes.append(n)
                todo.extend(n.get("childOrderStrategies") or [])
        bad = [n for n in nodes if n.get("status") in ("REJECTED", "CANCELED", "EXPIRED")]
        if not bad:                     # still pending or working: nothing to explain
            return ""
        st, why = bad[0].get("status"), bad[0].get("statusDescription")
        return f" Schwab shows the new order as {st}" + (f": {str(why)[:160]}" if why else "") + "."

    def _filled_target(self, orders: list[dict], oco_id: int) -> tuple[float, float | None] | None:
        """(filled quantity, average price) of the LIMIT target inside the OCO just sent, or None."""
        tree = self._find_in(orders, oco_id)
        for ch in (tree or {}).get("childOrderStrategies") or []:
            if ch.get("orderType") != "LIMIT":
                continue
            filled = float(ch.get("filledQuantity") or 0)
            if filled <= 0:
                return None
            legs = [e for a in ch.get("orderActivityCollection") or [] if a.get("executionType") == "FILL"
                    for e in a.get("executionLegs") or []]
            q = sum(float(e.get("quantity") or 0) for e in legs)
            avg = sum(float(e["price"]) * float(e["quantity"]) for e in legs) / q if q else None
            return filled, avg
        return None

    def _preview_refusal(self, client, order: dict) -> tuple[bool, str] | None:
        """Ask Schwab's order preview about `order`. None = Schwab would accept it; otherwise
        (rejected, reason): rejected=True when Schwab said no, False when the preview gave no clear
        answer (no reply, a rate limit, a server error, an unreadable body). Either way nothing is
        sent: when unsure, refuse."""
        return self._preview_answer(client, order)[0]

    def _preview_answer(self, client, order: dict) -> tuple[tuple[bool, str] | None, dict | None]:
        """One previewOrder call: (refusal as in _preview_refusal, the preview body when Schwab
        accepted the order, else None)."""
        try:
            r = self._logged("preview_order", lambda: client.preview_order(self._hash, order))
        except Exception as e:
            return (False, f"no answer: {type(e).__name__}"), None
        refused = self._read_preview(r)
        return refused, (r.json() if refused is None else None)

    @staticmethod
    def _read_preview(r) -> tuple[bool, str] | None:
        if isinstance(r, _Throttled) or r.status_code == 429:
            return False, "rate limit; try again in a few seconds"
        if 400 <= r.status_code < 500:
            return True, f"HTTP {r.status_code} {r.text[:200]}".strip()
        if r.status_code not in (200, 201):
            return False, f"HTTP {r.status_code}"
        try:
            body = r.json() or {}
        except Exception:
            return False, "its answer could not be read"
        # Only a body shaped like Schwab's preview counts as an answer: {}, null, a list or an
        # unrelated object is unclear, never "no rejects".
        if not isinstance(body, dict):
            return False, "its answer was not a preview"
        result = body.get("orderValidationResult")
        if not isinstance(result, dict) and not isinstance(body.get("orderStrategy"), dict):
            return False, "its answer was not a preview"
        rejects = result.get("rejects", []) if isinstance(result, dict) else []
        if not isinstance(rejects, list):         # "rejects": null or a string is unreadable, not "none"
            return False, "its answer could not be read"
        if rejects:
            msgs = [str(x.get("message") or x.get("activityMessage") or x.get("validationRuleName") or "")
                    for x in rejects if isinstance(x, dict)]
            return True, "; ".join(m for m in msgs if m)[:300] or "the preview lists a rejection"
        return None

    def resolve(self, ticket_id: str) -> None:
        """the user checked thinkorswim; unblock new submissions."""
        self.store.update_ticket(ticket_id, "RESOLVED_MANUALLY", detail="resolved by the user")

    # ---- reconciliation (called by the poller with fresh orders) ------------

    @staticmethod
    def _shape(o: dict):
        """Comparable shape of a bracket: entry (instruction, symbol, qty, limit) and each exit
        OCO as (qty, instruction, target, stop). None if it is not a TRIGGER -> OCO(s) bracket."""
        def num(v):
            try:
                return round(float(v), 4)
            except (TypeError, ValueError):
                return None

        def stop_of(k):
            if k.get("orderType") in ("STOP", "STOP_LIMIT"):
                return num(k.get("stopPrice"))
            if k.get("orderType") == "TRAILING_STOP":
                return ("TRAIL", k.get("stopPriceLinkType"), k.get("stopPriceLinkBasis"), num(k.get("stopPriceOffset")))
            return None

        legs = o.get("orderLegCollection") or []
        if o.get("orderStrategyType") not in ("TRIGGER", "SINGLE") or len(legs) != 1:
            return None
        entry = (legs[0].get("instruction"), (legs[0].get("instrument") or {}).get("symbol"),
                 num(legs[0].get("quantity") or o.get("quantity")), num(o.get("price")))
        if o.get("orderStrategyType") == "SINGLE":
            # An entry sent without stop or target: only an opening order can be a ticket's entry.
            return ((entry, ()) if not o.get("childOrderStrategies") and entry[0] in OPENING_INSTRUCTIONS | {"BUY"}
                    else None)
        exits = []
        for oco in o.get("childOrderStrategies") or []:
            kids = oco.get("childOrderStrategies") or []
            if oco.get("orderStrategyType") == "SINGLE":
                # A stop alone or a target alone under the entry.
                leg = (oco.get("orderLegCollection") or [{}])[0]
                q = num(oco.get("quantity") or leg.get("quantity"))
                if oco.get("orderType") == "LIMIT":
                    exits.append((q, leg.get("instruction"), num(oco.get("price")), None))
                elif stop_of(oco) is not None:
                    exits.append((q, leg.get("instruction"), None, stop_of(oco)))
                else:
                    return None
                continue
            if oco.get("orderStrategyType") != "OCO" or len(kids) != 2:
                return None
            kl = [(k.get("orderLegCollection") or [{}])[0] for k in kids]
            if len({(leg.get("instruction"), (leg.get("instrument") or {}).get("symbol")) for leg in kl}) != 1:
                return None
            qtys = {num(k.get("quantity") or leg.get("quantity")) for k, leg in zip(kids, kl)}
            stops = [num(k.get("stopPrice")) for k in kids if k.get("orderType") == "STOP"] + \
                    [("TRAIL", k.get("stopPriceLinkType"), k.get("stopPriceLinkBasis"), num(k.get("stopPriceOffset")))
                     for k in kids if k.get("orderType") == "TRAILING_STOP"]
            targets = [num(k.get("price")) for k in kids if k.get("orderType") == "LIMIT"]
            if len(qtys) != 1 or len(stops) != 1 or len(targets) != 1:
                return None
            exits.append((qtys.pop(), kl[0].get("instruction"), targets[0], stops[0]))
        return (entry, tuple(sorted(exits, key=repr))) if exits else None

    @classmethod
    def _matches(cls, o: dict, t: dict) -> bool:
        """The whole bracket Schwab reports must equal the order this ticket sent."""
        sent = t.get("request")
        if not sent:
            return False
        a, b = cls._shape(o), cls._shape(sent)
        return a is not None and a == b

    def reconcile(self, orders_today: list[dict]) -> None:
        """Attach a Schwab order id to tickets sent without one (UNKNOWN / untracked).

        Only a unique, unclaimed order whose full bracket matches, entered within 2 minutes
        after the ticket, counts. Anything ambiguous stays unresolved for the user to check.
        """
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        claimed = self.store.claimed_order_ids()
        for t in self.store.tickets_since(since):
            if t["status"] not in ("UNKNOWN", "SENDING", "ACCEPTED_UNTRACKED"):
                continue
            created = datetime.fromisoformat(t["created"])
            lo, hi = created - timedelta(seconds=5), created + timedelta(minutes=2)
            cands = [o for o in orders_today
                     if o.get("orderId") not in claimed and self._matches(o, t)
                     and lo <= datetime.strptime(o["enteredTime"], "%Y-%m-%dT%H:%M:%S%z") <= hi]
            if len(cands) == 1:
                oid = cands[0]["orderId"]
                self.store.update_ticket(t["ticket_id"], "ACCEPTED", order_id=oid,
                                         detail="matched to Schwab order by the poller")
                claimed.add(oid)

    def _outside_entries(self, orders_today: list[dict], tickets: list[dict], start: datetime) -> list[dict]:
        """Opening orders entered today that no companion ticket owns, as ticket-shaped rows: the
        companion's own Add shares orders ("ADD"), thinkorswim ("TOS") and anything else ("SCHWAB").
        Single-leg only (a spread entered elsewhere is not listed). A ticket's own tree, and an entry
        edited in thinkorswim that replaced a ticket's, stay the ticket's."""
        by_id = {o["orderId"]: o for o in orders_today if o.get("orderId") is not None}
        owned: set = set()

        def claim(o):
            if o.get("orderId") is not None:
                owned.add(o["orderId"])
            for c in o.get("childOrderStrategies") or []:
                claim(c)
        for t in tickets:
            tree = by_id.get(t["order_id"]) if t.get("order_id") else None
            for _ in range(10):
                if not tree:
                    break
                claim(tree)
                tree = _replacement(tree, orders_today) if tree.get("status") == "REPLACED" else None
        try:
            with self.store._lock:
                adds = {int(r[0]) for r in self.store._con.execute(
                    "select order_id from actions where kind = 'add' and order_id is not null and created >= ?",
                    (start.isoformat(),))}
        except Exception:
            adds = set()
        out, done = [], set()

        def walk(o):
            yield o
            for c in o.get("childOrderStrategies") or []:
                yield from walk(c)
        for top in orders_today:
            for o in walk(top):
                oid = o.get("orderId")
                legs = o.get("orderLegCollection") or []
                if oid is None or oid in owned or oid in done or len(legs) != 1:
                    continue
                leg = legs[0]
                ins = str(leg.get("instruction") or "")
                if ins not in OPENING:
                    continue
                entered = _when(o.get("enteredTime"))
                if entered < start or o.get("status") in ("REJECTED", "CANCELED", "EXPIRED", "REPLACED") \
                        and not float(o.get("filledQuantity") or 0) > 0:
                    continue
                inst = leg.get("instrument") or {}
                sym = inst.get("symbol")
                if not sym:
                    continue
                done.add(oid)
                tag = str(o.get("tag") or "")
                fills = [(float(e.get("quantity") or 0), float(e.get("price") or 0))
                         for a in o.get("orderActivityCollection") or [] if a.get("executionType") == "FILL"
                         for e in a.get("executionLegs") or []]
                q = sum(f[0] for f in fills)
                avg = round(sum(f[0] * f[1] for f in fills) / q, 4) if q else None
                price = o.get("price") if o.get("price") is not None else o.get("stopPrice")
                out.append({
                    "ticket_id": f"o{oid}", "created": o.get("enteredTime"), "symbol": sym,
                    "side": "SHORT" if ins in ("SELL_SHORT", "SELL_TO_OPEN") else "LONG",
                    "qty": float(leg.get("quantity") or 0),
                    "limit_price": f"{avg:g}" if avg is not None else (f"{float(price):g}" if price is not None else "MKT"),
                    "status": "ACCEPTED", "order_id": oid, "tree": o, "request": None,
                    "asset_type": asset_of(inst, "EQUITY"),
                    "source": "ADD" if oid in adds else "TOS" if tag.startswith("API_TOS") else "SCHWAB"})
        return out

    def brackets(self, orders_today: list[dict], pend: list[PendingOrder],
                 positions: dict[str, float], orders_fresh: bool, unread: set[str] = frozenset()) -> list[dict]:
        """Today's entries: every companion ticket, plus every other opening order of the day (the
        companion's Add shares, thinkorswim, Schwab's site or app), newest first. The latest filled
        entry per symbol shows live protection, measured on the whole position with every live stop
        and target (so ToS edits and replacements count)."""
        by_id = {o["orderId"]: o for o in orders_today}
        start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        out, seen = [], set()
        from .view import pretty_symbol
        tickets = self.store.tickets_since(start.isoformat())
        rows = [dict(t, source="EDGE") for t in tickets] + self._outside_entries(orders_today, tickets, start)
        rows.sort(key=lambda r: _when(r.get("created")), reverse=True)
        for t in rows:                                       # newest first
            row = dict(t)
            if not row.get("asset_type"):
                legs = (t.get("request") or {}).get("orderLegCollection") or [{}]
                row["asset_type"] = asset_of(legs[0].get("instrument"), "EQUITY")
            row["display"] = pretty_symbol(t["symbol"], row["asset_type"])
            tree = (t.get("tree") or by_id.get(t["order_id"])) if t["order_id"] else None
            row.pop("tree", None)
            # Only a filled ticket claims the symbol, so a newer rejected or unfilled ticket
            # never hides the protection status of a position an earlier ticket opened.
            filled_now = bool(tree) and float(tree.get("filledQuantity") or 0) > 0
            latest = t["symbol"] not in seen
            if filled_now:
                seen.add(t["symbol"])
            if t["status"] in ("UNKNOWN", "SENDING", "ACCEPTED_UNTRACKED"):
                row["protection"] = "UNKNOWN"
            elif t["status"] != "ACCEPTED":
                row["protection"] = t["status"]
            elif tree is None:
                row["protection"] = "CHECKING"
            else:
                filled = float(tree.get("filledQuantity") or 0)
                fill_times = [e.get("time") for a in tree.get("orderActivityCollection") or []
                              if a.get("executionType") == "FILL" for e in a.get("executionLegs") or []
                              if e.get("time")]
                row.update({"entry_status": tree.get("status"), "filled": filled,
                            "first_fill": min(fill_times) if fill_times else None})
                if tree.get("status") == "REJECTED" and tree.get("statusDescription"):
                    row["entry_reason"] = str(tree["statusDescription"])[:200]   # accepted, then refused
                direction = 1 if t["side"] == "LONG" else -1
                exposure = max(0.0, positions.get(t["symbol"], 0.0) * direction)
                if filled == 0:
                    row["protection"] = "WAITING_FILL" if tree.get("status") in LIVE else "NOT_FILLED"
                elif not latest:
                    row["protection"] = "EARLIER"
                elif not orders_fresh or t["symbol"] in unread:
                    row["protection"] = "UNKNOWN"   # stale or unread orders prove neither open nor closed
                elif exposure <= 0:
                    row["protection"] = "CLOSED"
                else:
                    covered, _ = stop_coverage(pend, t["symbol"], t["side"], exposure)
                    tgt = sum(o.qty for o in pend if o.symbol == t["symbol"] and o.role == "TARGET"
                              and o.live and o.legs == 1 and o.exits(t["side"]))
                    row.update({"exposure": exposure, "stop_qty": covered,
                                "target_qty": min(tgt, exposure)})
                    row["protection"] = ("NO_STOP" if covered < 1e-9 else
                                         "PARTIAL" if covered + 1e-9 < exposure else "PROTECTED")
            out.append(row)
        return out

    def r_basis(self, orders_today: list[dict]) -> dict[str, dict]:
        """Frozen R per symbol from the latest filled companion ticket today: the entry's average
        fill and the ORIGINAL stop. Later stop moves or adds never redefine R. An entry edited in
        thinkorswim before it filled is followed to the order that replaced it. Older filled
        tickets on the symbol ride along in "alts" (newest first) so the poller can pick the one
        that opened the current position."""
        by_id = {o["orderId"]: o for o in orders_today}
        nodes: dict[int, dict] = {}

        def walk(o):
            if o.get("orderId") is not None:
                nodes.setdefault(o["orderId"], o)
            for c in o.get("childOrderStrategies") or []:
                walk(c)
        for o in orders_today:
            walk(o)

        def stop_state(oid) -> str:
            # A recorded stop (a single stop or the OCO it went in) counts once its stop leg has
            # worked; REJECTED anywhere in it skips it; anything else means wait (no R yet).
            node, sub = nodes.get(oid), []
            stack = [node] if node else []
            while stack:
                n = stack.pop()
                sub.append(n)
                stack.extend(n.get("childOrderStrategies") or [])
            if any(n.get("status") == "REJECTED" for n in sub):
                return "rejected"
            legs = [n for n in sub if n.get("orderType") in ("STOP", "STOP_LIMIT")]
            return "ok" if legs and legs[0].get("status") in WORKED else "wait"
        start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        cands: dict[str, list[dict]] = {}
        for t in self.store.tickets_since(start.isoformat()):   # newest first
            if t["status"] != "ACCEPTED" or not t["order_id"]:
                continue
            tree = by_id.get(t["order_id"])
            for _ in range(10):
                if not tree or tree.get("status") != "REPLACED":
                    break
                tree = _replacement(tree, orders_today)
            legs = [e for a in (tree or {}).get("orderActivityCollection") or []
                    if a.get("executionType") == "FILL" for e in a.get("executionLegs") or []]
            qty = sum(float(e.get("quantity") or 0) for e in legs)
            if qty <= 0:
                continue
            entry = sum(float(e["price"]) * float(e["quantity"]) for e in legs) / qty
            first_fill = min((e.get("time") for e in legs if e.get("time")), default=None)
            stop_txt = t["stop"] if _dec(t["stop"]) else self.store.frozen_stop(t["ticket_id"])
            if stop_txt is None and first_fill:
                # A ticket sent without a stop takes its R from the first fixed stop the companion
                # set and saw working after the fill (Set stop), on the risk side of the entry.
                # Fill times have whole seconds: only stops from the next second on count, so a
                # stop of the trade before (same-second re-entry) is never borrowed.
                try:
                    since = (datetime.strptime(first_fill, "%Y-%m-%dT%H:%M:%S%z")
                             + timedelta(seconds=1)).astimezone(timezone.utc)
                except ValueError:
                    since = None
                first = None
                for st, oid in self.store.stops_since(t["symbol"], since.isoformat()) if since else []:
                    state = stop_state(oid)
                    if state != "rejected":
                        first = st if state == "ok" else None   # a later stop never jumps an unconfirmed one
                        break
                if first and _dec(first) and (float(first) < entry if t["side"] == "LONG" else float(first) > entry):
                    # Frozen on the ticket the first time it qualifies: later rejections of other
                    # legs, status changes or a missing listing never take it back or replace it.
                    stop_txt = self.store.freeze_stop(t["ticket_id"], first)
            if stop_txt is None:
                continue                  # no stop price yet: no R
            stop = float(stop_txt)
            rps = abs(entry - stop)
            if rps > 0:
                cands.setdefault(t["symbol"], []).append(
                    {"side": t["side"], "entry": entry, "stop": stop, "rps": rps,
                     "ticket_id": t["ticket_id"], "first_fill": first_fill})
        return {sym: {**c[0], "alts": c[1:]} for sym, c in cands.items()}

    def status(self) -> dict:
        unres = self.unresolved_symbols()
        limit, limit_err = limit_config()
        return {"armed": self.armed, "market_open": market_open(),
                "blocked": bool(self.store.open_tickets()), "risk_choices": RISK_CHOICES,
                "unresolved": unres, "max_trade_loss": limit,
                "max_trade_loss_error": limit_err, "max_loss_paused": None,
                "max_loss_checks": self.max_loss.alerts(set(unres)),
                "max_loss_done": self.max_loss.done_today(today_et())}

    def unresolved_symbols(self) -> list[str]:
        """Symbols whose latest close / partial / add (30 days) has no final outcome: what
        _unresolved_close blocks, for the page's attention bar. Read only, no Schwab call; a
        non-final Schwab status counts until an action re-checks it."""
        try:
            start = datetime.now(timezone.utc) - timedelta(days=30)
            last = {}
            for a in self.store.actions_since(start.isoformat()):
                if a["kind"] in OUTCOME_KINDS:
                    last[a["symbol"]] = a["status"]
            return sorted(s for s, st in last.items() if st not in TERMINAL and st not in self.SETTLED)
        except Exception:
            return []
