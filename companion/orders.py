"""Flatten Schwab order trees (SINGLE / OCO / TRIGGER / FLATTEN) into pending-order rows.

An OCO parent has no legs of its own, only childOrderStrategies; a TRIGGER parent
is a real order whose children wait (AWAITING_PARENT_ORDER) until it fills.
Multi-leg orders produce one row per leg; the order-level price is the net
strategy price and is kept on the order, never presented as a leg price.
Futures orders never appear in this endpoint.
"""
from __future__ import annotations

from dataclasses import dataclass

from .bracket import asset_of

TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "REPLACED"}
# Resting at the broker and able to execute now: the only states that protect a position.
LIVE = {"WORKING", "PENDING_ACTIVATION", "ACCEPTED", "QUEUED", "AWAITING_STOP_CONDITION",
        "AWAITING_CONDITION", "AWAITING_RELEASE_TIME", "NEW"}
STOP_TYPES = {"STOP", "STOP_LIMIT", "TRAILING_STOP", "TRAILING_STOP_LIMIT"}
SELLS = {"SELL", "SELL_TO_CLOSE", "SELL_SHORT", "SELL_TO_OPEN"}
BUYS = {"BUY", "BUY_TO_COVER", "BUY_TO_CLOSE", "BUY_TO_OPEN"}


@dataclass
class PendingOrder:
    order_id: int
    leg_id: int
    legs: int                # legs in this order (>1: a strategy)
    group_id: int            # top-level order id: rows sharing it are one OCO / bracket
    group_type: str          # SINGLE | OCO | TRIGGER | ...
    parent_id: int | None    # direct parent order (TRIGGER / OCO)
    oco_id: int | None       # the OCO container this order is an alternative in, at any depth
    status: str
    symbol: str
    underlying: str
    asset_type: str
    instruction: str         # BUY | SELL | SELL_SHORT | BUY_TO_COVER | BUY_TO_OPEN ...
    effect: str | None       # OPENING | CLOSING | None
    order_type: str          # LIMIT | STOP | STOP_LIMIT | TRAILING_STOP | MARKET | NET_DEBIT ...
    qty: float               # remaining quantity for this leg
    filled: float
    price: float | None      # limit price (net strategy price when legs > 1)
    stop: float | None       # stop trigger; None for trailing stops Schwab has not priced
    duration: str
    entered: str
    tag: str | None
    role: str                # STOP | TARGET | ENTRY | EXIT
    # Schwab-held trailing stop: distance and what it follows (None for every other order)
    trail_offset: float | None = None
    trail_link: str | None = None      # VALUE ($) | PERCENT | TICK
    trail_basis: str | None = None     # MARK | LAST | BID | ASK ...

    @property
    def live(self) -> bool:
        return self.status in LIVE

    def exits(self, side: str) -> bool:
        """Could this leg reduce a LONG/SHORT position (by instruction, not just symbol)?"""
        if self.effect == "OPENING":
            return False
        return self.instruction in (SELLS if side == "LONG" else BUYS) and \
            self.instruction not in ("SELL_SHORT", "SELL_TO_OPEN", "BUY_TO_OPEN")


def _num(v) -> float | None:
    return None if v is None else float(v)


def _role(order_type: str, effect: str | None, instruction: str) -> str:
    if effect == "OPENING" or instruction in ("SELL_SHORT", "BUY_TO_OPEN", "SELL_TO_OPEN"):
        return "ENTRY"
    if order_type in STOP_TYPES:
        return "STOP"
    if order_type == "LIMIT":
        return "TARGET"
    return "EXIT"


def _walk(o: dict, group_id: int, group_type: str, parent_id: int | None,
          out: list[PendingOrder], oco_id: int | None = None) -> None:
    status = o.get("status", "?")
    legs = o.get("orderLegCollection") or []
    if legs and status not in TERMINAL:
        order_qty = _num(o.get("quantity")) or 0.0
        remaining = _num(o.get("remainingQuantity"))
        remaining = order_qty if remaining is None else remaining
        order_type = o.get("orderType", "?")
        for i, leg in enumerate(legs):
            ins = leg.get("instrument") or {}
            ratio = (_num(leg.get("quantity")) or order_qty) / order_qty if order_qty else 1.0
            effect = leg.get("positionEffect")
            instruction = leg.get("instruction", "?")
            out.append(PendingOrder(
                order_id=o["orderId"], leg_id=leg.get("legId", i + 1), legs=len(legs),
                group_id=group_id, group_type=group_type, parent_id=parent_id, oco_id=oco_id,
                status=status,
                symbol=ins.get("symbol", "?"),
                underlying=ins.get("underlyingSymbol") or ins.get("symbol", "?"),
                asset_type=asset_of(ins, "?"),
                instruction=instruction, effect=effect, order_type=order_type,
                qty=remaining * ratio,
                filled=_num(o.get("filledQuantity")) or 0.0,
                price=_num(o.get("price")),
                stop=_num(o.get("stopPrice")),
                duration=o.get("duration", "?"),
                entered=o.get("enteredTime", ""),
                tag=o.get("tag"),
                role=_role(order_type, effect, instruction),
                trail_offset=_num(o.get("stopPriceOffset")),
                trail_link=o.get("stopPriceLinkType"),
                trail_basis=o.get("stopPriceLinkBasis"),
            ))
    child_oco = o.get("orderId") if o.get("orderStrategyType") == "OCO" else oco_id
    for child in o.get("childOrderStrategies") or []:
        _walk(child, group_id, group_type, o.get("orderId"), out, child_oco)


def _statuses(o: dict, seen: dict[int, set[str]]) -> None:
    seen.setdefault(o.get("orderId"), set()).add(o.get("status", "?"))
    for child in o.get("childOrderStrategies") or []:
        _statuses(child, seen)


def terminal_ids(orders: list[dict]) -> set[int]:
    """Order ids that appear anywhere (top level or inside a tree) with a terminal status."""
    seen: dict[int, set[str]] = {}
    for o in orders:
        _statuses(o, seen)
    return {oid for oid, st in seen.items() if st & TERMINAL}


def pending_orders(orders: list[dict], known_terminal: set[int] | None = None) -> list[PendingOrder]:
    # When a bracket is attached in thinkorswim to an order that is already working, Schwab
    # keeps returning the original order on its own, frozen at WORKING, AND inside the new
    # OCO with its real status. Any terminal status for an order id wins, including one seen
    # on an earlier poll (known_terminal), since the 59-day WORKING sweep returns the frozen
    # copy without its finished OCO.
    done = terminal_ids(orders) | (known_terminal or set())
    out: list[PendingOrder] = []
    for o in orders:
        _walk(o, o["orderId"], o.get("orderStrategyType", "SINGLE"), None, out)
    out = [p for p in out if p.order_id not in done]
    keys: set[tuple[int, int]] = set()
    uniq = []
    for p in out:
        key = (p.order_id, p.leg_id)
        if key not in keys:
            keys.add(key)
            uniq.append(p)
    return sorted(uniq, key=lambda p: (p.underlying, p.group_id, p.role, p.order_id, p.leg_id))


def stop_coverage(pend: list[PendingOrder], symbol: str, side: str, qty: float):
    """Live stop protection for one position.

    OCO children are alternatives (one fills, the rest cancel), so each OCO group
    contributes at most its largest stop; independent groups add up; the total is
    capped at the position size. Returns (covered_qty, [(stop_price|None, qty)]).
    """
    # Alternatives inside one OCO container (top level or nested under a TRIGGER) count once;
    # every other live stop is independent.
    groups: dict[tuple, list[PendingOrder]] = {}
    for p in pend:
        if p.symbol == symbol and p.role == "STOP" and p.live and p.legs == 1 and p.exits(side):
            key = ("oco", p.oco_id) if p.oco_id is not None else ("single", p.order_id)
            groups.setdefault(key, []).append(p)
    alloc: list[tuple[float | None, float]] = []
    left = qty
    for group in groups.values():
        if left <= 1e-9:
            break
        best = max(group, key=lambda p: p.qty)
        take = min(best.qty, left)
        if take > 1e-9:
            alloc.append((best.stop, take))
            left -= take
    return qty - max(left, 0.0), alloc


OPENING = {"BUY": "LONG", "SELL_SHORT": "SHORT", "BUY_TO_OPEN": "LONG", "SELL_TO_OPEN": "SHORT"}


def _leaves(o: dict) -> list[dict]:
    """The order nodes with legs under `o` (its exits), at any depth."""
    out = []
    for ch in o.get("childOrderStrategies") or []:
        if ch.get("orderLegCollection"):
            out.append(ch)
        out.extend(_leaves(ch))
    return out


def stuck_entries(orders: list[dict], known_terminal: set[int] | None = None) -> list[dict]:
    """Bracket entries that are partly filled while their exits still wait at Schwab.

    Schwab keeps a TRIGGER's children in AWAITING_PARENT_ORDER until the entry is FULLY filled,
    so the filled part of a partly filled bracket has no working stop or target (SNDK 2026-12-01).
    Each row says what Protect fill would do, or `why` it cannot (then `protectable` is False).
    """
    done = terminal_ids(orders) | (known_terminal or set())
    out: list[dict] = []
    seen: set = set()
    for o in orders:
        oid = o.get("orderId")
        if oid in seen or oid in done or o.get("orderStrategyType") != "TRIGGER" or o.get("status") not in LIVE:
            continue
        legs = o.get("orderLegCollection") or []
        if len(legs) != 1:
            continue
        leg = legs[0]
        ins = leg.get("instrument") or {}
        side = OPENING.get(leg.get("instruction"))
        asset = asset_of(ins)
        if side is None or asset not in ("EQUITY", "OPTION") or leg.get("positionEffect") == "CLOSING":
            continue
        filled = _num(o.get("filledQuantity")) or 0.0
        total = _num(o.get("quantity")) or _num(leg.get("quantity")) or 0.0
        remaining = _num(o.get("remainingQuantity"))
        remaining = total - filled if remaining is None else remaining
        if filled <= 1e-9 or remaining <= 1e-9:
            continue
        kids = _leaves(o)
        if not kids:
            continue                     # a plain entry without exits: nothing waits
        if any(k.get("status") in LIVE for k in kids):
            continue                     # its exits are live: not stuck
        if any(k.get("orderId") in done or k.get("status") in TERMINAL for k in kids):
            continue                     # an exit already finished: not the shape this handles
        seen.add(oid)
        sym = ins.get("symbol", "?")
        why = None
        stops, trails, targets, other = [], [], [], []
        for k in kids:
            kl = k.get("orderLegCollection") or []
            ks = {(x.get("instrument") or {}).get("symbol") for x in kl}
            exits = SELLS if side == "LONG" else BUYS
            if len(kl) != 1 or ks != {sym} or kl[0].get("instruction") not in exits \
                    or kl[0].get("instruction") in ("SELL_SHORT", "SELL_TO_OPEN", "BUY_TO_OPEN"):
                other.append(k)
                continue
            t = k.get("orderType")
            if t == "STOP" and k.get("stopPrice") is not None:
                stops.append(float(k["stopPrice"]))
            elif t == "TRAILING_STOP" and k.get("stopPriceOffset") is not None:
                trails.append({"offset": float(k["stopPriceOffset"]),
                               "link": k.get("stopPriceLinkType") or "VALUE",
                               "basis": k.get("stopPriceLinkBasis") or "MARK"})
            elif t == "LIMIT" and k.get("price") is not None:
                targets.append(float(k["price"]))
            else:
                other.append(k)
        if other:
            why = "its exits include an order type the app cannot rebuild"
        elif stops and trails:
            why = "it mixes a fixed and a trailing stop"
        elif len({(t["offset"], t["link"], t["basis"]) for t in trails}) > 1:
            why = "it has different trailing stops"
        long_ = side == "LONG"
        stop = (max(stops) if long_ else min(stops)) if stops else None        # the most protective
        target = (max(targets) if long_ else min(targets)) if targets else None  # the farthest
        dropped = sorted({t for t in targets if t != target}, reverse=not long_)
        out.append({
            "order_id": oid, "symbol": sym, "asset": asset, "side": side,
            "qty": total, "filled": filled, "remaining": remaining,
            "stop": stop, "trail": trails[0] if trails else None,
            "target": target, "dropped": dropped,
            "duration": kids[0].get("duration") or "DAY",
            "entered": o.get("enteredTime", ""),
            # When the first shares filled (None if Schwab lists no execution time): the page waits a
            # few seconds before alerting, so an order filling in pieces is not called stuck.
            "first_fill": min((e.get("time") for a in o.get("orderActivityCollection") or []
                               if a.get("executionType") == "FILL"
                               for e in a.get("executionLegs") or [] if e.get("time")), default=None),
            "protectable": why is None, "why": why,
        })
    return out
