"""Drawn levels: horizontal price lines the user placed on a symbol. Pure.

A drawn level belongs to the symbol, shows in every cell of that symbol and stays until deleted.
It is a mark on a chart and nothing else: it never sends, changes or cancels an order, and it is
not an alert.
"""
from __future__ import annotations

import uuid

from .symbols import clean_symbol

MAX_PER_SYMBOL = 50
MAX_SYMBOLS = 300
MAX_PRICE = 1_000_000.0


def clean_price(raw) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 < raw < MAX_PRICE:
        raise ValueError("a level needs a price above 0")
    return round(float(raw), 4)


def clean(raw) -> dict[str, list[dict]]:
    """Stored levels as this version reads them: anything unreadable is dropped, never guessed."""
    out: dict[str, list[dict]] = {}
    if not isinstance(raw, dict):
        return out
    for sym, rows in raw.items():
        s = clean_symbol(sym)
        if s is None or not isinstance(rows, list):
            continue
        keep = []
        for r in rows[:MAX_PER_SYMBOL]:
            try:
                if isinstance(r, dict) and isinstance(r.get("id"), str) and 0 < len(r["id"]) <= 40:
                    keep.append({"id": r["id"], "price": clean_price(r.get("price"))})
            except ValueError:
                continue
        if keep:
            out[s] = keep
    return out


def add(levels: dict, symbol, price) -> dict:
    """Returns the new level. Raises ValueError when it cannot be added."""
    sym = clean_symbol(symbol)
    if sym is None:
        raise ValueError("not a chart symbol")
    p = clean_price(price)
    rows = levels.get(sym) or []
    if len(rows) >= MAX_PER_SYMBOL:
        raise ValueError(f"{MAX_PER_SYMBOL} levels per symbol at most")
    if sym not in levels and len(levels) >= MAX_SYMBOLS:
        raise ValueError("too many symbols have levels: delete some first")
    level = {"id": uuid.uuid4().hex[:12], "price": p}
    levels[sym] = [*rows, level]
    return level


def move(levels: dict, symbol, level_id, price) -> dict:
    sym = clean_symbol(symbol)
    p = clean_price(price)
    for r in levels.get(sym) or []:
        if r["id"] == level_id:
            r["price"] = p
            return r
    raise ValueError("this level is gone")


def remove(levels: dict, symbol, level_id) -> None:
    sym = clean_symbol(symbol)
    rows = levels.get(sym) or []
    left = [r for r in rows if r["id"] != level_id]
    if len(left) == len(rows):
        raise ValueError("this level is gone")
    if left:
        levels[sym] = left
    else:
        levels.pop(sym, None)
