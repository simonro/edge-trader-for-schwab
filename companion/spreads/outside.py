"""Verticals opened outside the companion (in thinkorswim): recognized, and taken over on a click.

A vertical is recognized only on Schwab's own evidence, never guessed from two positions that happen to
fit: ONE finished VERTICAL order opened both legs, the account holds exactly what that order filled on
each leg, and (while the fill history reaches back that far) each position was built by that order's
fills alone. Anything else (scaled, partly closed, legged in) stays as separate positions.

Recognizing one changes nothing but how the dashboard draws it. "Manage as spread" (`SpreadDesk.adopt`)
puts it into the ledger, and from then on the spread's own rules apply to its contracts.
Everything here is pure.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from ..orders import TERMINAL
from ..trading import INDEX_ROOTS
from .spreads import OCC_DATE, expiration_of, leg_fills

MULT = 100
HISTORY = timedelta(days=58)      # younger than this, an order's fills are in the loaded history


def _strike(symbol: str) -> Decimal:
    return Decimal(int(symbol[-8:])) / 1000


def _standard(ins: dict, root: str) -> bool:
    """100 shares of the one underlying (or nothing reported), and no adjusted root (AAPL1)."""
    if not root or root[-1].isdigit():
        return False
    d = ins.get("optionDeliverables") or []
    if not d:
        return True
    if len(d) != 1 or float(d[0].get("deliverableUnits") or 0) != MULT:
        return False
    und = str(ins.get("underlyingSymbol") or root).upper().lstrip("$")
    got = str(d[0].get("symbol") or und).upper().lstrip("$")
    # Schwab lists an SPXW option with the underlying "SPXW" and the deliverable "$SPX".
    return got in (und, root) or (got in INDEX_ROOTS and root in (got + "W", got + "P"))


def _opened_at(order: dict) -> str | None:
    """The first execution's time, as UTC ISO."""
    times = [ex["time"] for a in order.get("orderActivityCollection") or [] if a.get("executionType") == "FILL"
             for ex in a.get("executionLegs") or [] if ex.get("time")]
    try:
        return min(datetime.fromisoformat(t) for t in times).astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def vertical_of(order: dict) -> dict | None:
    """The open vertical this finished order filled (legs near first, like the spread ticket), or None."""
    from .spread_desk import fill_net
    if order.get("complexOrderStrategyType") != "VERTICAL" or order.get("status") not in TERMINAL \
            or order.get("status") == "REPLACED":
        return None
    raw = order.get("orderLegCollection") or []
    if len(raw) != 2:
        return None
    legs = []
    for l in raw:
        ins = l.get("instrument") or {}
        sym = str(ins.get("symbol") or "").upper()
        side = {"BUY_TO_OPEN": "LONG", "SELL_TO_OPEN": "SHORT"}.get(l.get("instruction"))
        if ins.get("assetType") != "OPTION" or side is None or not OCC_DATE.match(sym) \
                or not _standard(ins, sym[:6].strip()):
            return None
        legs.append({"symbol": sym, "side": side, "ratio": 1, "root": sym[:6].strip(), "pc": sym[-9],
                     "qty": float(l.get("quantity") or 0), "und": str(ins.get("underlyingSymbol") or "").upper().lstrip("$")})
    a, b = legs
    if a["side"] == b["side"] or any(a[k] != b[k] for k in ("root", "pc", "qty", "und")) \
            or expiration_of(a["symbol"]) != expiration_of(b["symbol"]) or _strike(a["symbol"]) == _strike(b["symbol"]):
        return None
    got = leg_fills(order)
    units = got.get(a["symbol"], 0.0)
    if units < 1 or units != int(units) or got.get(b["symbol"]) != units or float(order.get("filledQuantity") or 0) != units:
        return None                 # nothing filled, or Schwab has not listed every execution yet
    # Near: the strike closer to the money (the lower call, the higher put). Bought: a debit spread.
    near, far = sorted(legs, key=lambda l: _strike(l["symbol"]), reverse=a["pc"] == "P")
    debit = near["side"] == "LONG"
    pc = "CALL" if a["pc"] == "C" else "PUT"
    sp = {"kind": f"{pc}_{'DEBIT' if debit else 'CREDIT'}",
          "legs": [{"leg": i, "symbol": l["symbol"], "side": l["side"], "ratio": 1} for i, l in enumerate((near, far))]}
    net, width = fill_net(order, sp), abs(_strike(a["symbol"]) - _strike(b["symbol"]))
    opened = _opened_at(order)
    if net is None or not (0 < net < width) or opened is None:
        return None
    loss1, gain1 = (net, width - net) if debit else (width - net, net)
    kn = _strike(near["symbol"])
    return {**sp, "order_id": int(order["orderId"]), "underlying": a["und"] or a["root"], "qty": int(units),
            "expiration": expiration_of(a["symbol"]).isoformat(), "created": opened,
            "ticket": {"put_call": pc, "width": float(width), "entry_limit": float(net),
                       "max_loss": float(loss1 * MULT * int(units)), "max_gain": float(gain1 * MULT * int(units)),
                       "breakeven": float(kn + net if pc == "CALL" else kn - net)}}


def holds(v: dict, qty: dict[str, float]) -> bool:
    """The account (symbol -> signed quantity) holds exactly this vertical on both legs."""
    return all(abs(qty.get(l["symbol"], 0.0) - (1 if l["side"] == "LONG" else -1) * v["qty"]) < 1e-9 for l in v["legs"])


def recognize(orders: list[dict], positions: list[dict], order_of_fill: dict[str, int], today: date) -> list[dict]:
    """The verticals held right now, newest first on a contract two orders could explain. `positions` are the
    dashboard's rows; `order_of_fill` maps a fill id to its Schwab order."""
    rows = {p["symbol"]: p for p in positions if p.get("asset_type") == "OPTION"}
    qty = {s: (1 if p["side"] == "LONG" else -1) * float(p["qty"]) for s, p in rows.items()}
    found = []
    for o in orders:
        v = vertical_of(o) if any((l.get("instrument") or {}).get("symbol") in rows
                                  for l in o.get("orderLegCollection") or []) else None
        if not v or not holds(v, qty) or date.fromisoformat(v["expiration"]) < today:
            continue
        # A position whose fills are all known must have been built by this order and nothing else (the
        # same contracts closed and bought again singly are two positions, whatever an older order says).
        legs = [rows[l["symbol"]] for l in v["legs"]]
        if any(order_of_fill.get(f) not in ((v["order_id"],) if p.get("ledger") == "MATCH" else (v["order_id"], None))
               for p in legs for f in p.get("fill_ids") or []):
            continue
        # `ready`: the fills prove it (or the order is older than the fill history). Until then it is
        # drawn as one row but cannot be taken over.
        proven = all(p.get("ledger") == "MATCH" and p.get("fill_ids") for p in legs)
        v["ready"] = proven or datetime.fromisoformat(v["created"]).date() < today - HISTORY
        found.append(v)
    out, used = [], set()
    for v in sorted(found, key=lambda v: v["created"], reverse=True):
        syms = {l["symbol"] for l in v["legs"]}
        if not syms & used:
            used |= syms
            out.append(v)
    return out
