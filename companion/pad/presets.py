"""Pad layouts: the schema, its validation, the starter layout and the ticket request of an entry
button. Pure, no I/O.

A layout is {"version": 1, "cols": 2-6, "buttons": [...], "rows": [...]}. Every button has id, label, color, kind.
  rows (optional): the Matrix view's row names, [{"title", "sub"}] for the first, second... row of five shown
    entry buttons. Text only; an empty one means "named from its buttons".
  kind "entry" (stocks): side, size_mode risk|qty, size, price mid|market|ask|bid|bidplus|askminus,
    offset (Ask / Bid only, dollars), stop_mode box|cents|none, stop_cents, stop_type fixed|autobe,
    target_r (0 = none), target1_r (0 = one target; else a first target for half the shares, below
    target_r, the extra share of an odd count on the second). stop_mode "none" is a button WITHOUT a stop: shares only, no target, and
    the page asks before every send.
  kind "position": action partial|be|target|trail|cancel|close|add, with pct + of (left|original) or shares + price +
    offset (partial), r (target, trail), or shares + price + offset + keep stop|risk (add: an entry,
    needs arming).
  hidden (optional, any button): kept in the layout but not drawn on the pad, and its key does nothing.
  key (optional, any button): the keyboard shortcut as KeyboardEvent.code, with "Shift+", "Ctrl+", "Alt+",
    "Ctrl+Shift+" or "Alt+Shift+" in front if wanted (never Ctrl with Alt: the AltGr key arrives as
    that), and never a Ctrl / Alt combination Windows or the window owns. One key per button, one button per key. Never Enter, Space, Escape or Tab.
A layout may come from another user (Import), so nothing is trusted: unknown fields are dropped,
every value is checked, and a bad one is an error, never a silent default.
"""
from __future__ import annotations

import re
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from ..bracket import ENTRY_OFFSET, EQUITY, INSIDE_MODES, _to_tick, fmt, price_offset, quote_limit

VERSION = 1
MAX_BUTTONS = 64
SPLIT = 0.5          # two-target entries: half the shares at the first target (floor), the rest at the second
MAX_LABEL = 24
MAX_ROWS = 13        # five entry buttons a row: enough rows for every button a layout can hold
MAX_ROW_TITLE, MAX_ROW_SUB = 16, 28
COLORS = ("green", "red", "blue", "amber", "gray")
PRICES = ("mid", "market", "ask", "bid") + INSIDE_MODES
# Letters, digits, numpad digits and F1-F10 except F5 (reload). Enter / Space press the focused button
# and answer dialogs, Escape cancels a preview, Tab moves the focus: none of them can be a shortcut.
KEY_RE = re.compile(r"(Ctrl\+|Alt\+)?(Shift\+)?(Key[A-Z]|Digit[0-9]|Numpad[0-9]|F[1-46-9]|F10)")
# Clipboard, undo, find, save, print, new / close window, reload, downloads; Ctrl+F4 and Alt+F4 close.
KEY_TAKEN = re.compile(r"Ctrl\+(Shift\+)?Key[ACFJNOPQRSTVWXYZ]|Ctrl\+Shift\+KeyI|(Ctrl|Alt)\+(Shift\+)?F4")
ACTIONS = ("partial", "be", "target", "trail", "cancel", "close", "add")
ID_RE = re.compile(r"[a-z0-9]{1,16}")
SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9./-]{0,9}")


def _num(v, what: str, lo, hi, cents: bool = False) -> float:
    """A plain finite number in [lo, hi] (a bool or a string is not a number)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{what} must be a number")
    d = Decimal(str(v))
    if not d.is_finite() or d < Decimal(str(lo)) or d > Decimal(str(hi)):
        raise ValueError(f"{what} must be between {lo} and {hi}")
    if cents and d != d.quantize(Decimal("0.01")):
        raise ValueError(f"{what} must be in whole cents")
    return float(d)


def _pick(v, what: str, choices: tuple) -> str:
    if not isinstance(v, str) or v not in choices:
        raise ValueError(f"{what} must be one of {', '.join(choices)}")
    return v


def _offset(v, price: str, what: str) -> float:
    off, err = price_offset(0 if v is None else v)
    if isinstance(v, (bool, str)) or err:
        raise ValueError(f"{what}: {err or 'price offset is not a number'}")
    if off and price not in ("ask", "bid"):
        raise ValueError(f"{what}: an offset needs Ask or Bid")
    return float(off)


def clean_button(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("a button must be an object")
    bid = raw.get("id")
    if not isinstance(bid, str) or not ID_RE.fullmatch(bid):
        raise ValueError("a button id must be 1 to 16 lowercase letters or digits")
    label = raw.get("label")
    if not isinstance(label, str) or not label.strip() or len(label.strip()) > MAX_LABEL or not label.isprintable():
        raise ValueError(f"button {bid}: the label must be 1 to {MAX_LABEL} characters")
    what = f"button {bid}"
    out = {"id": bid, "label": label.strip(), "color": _pick(raw.get("color", "gray"), f"{what} color", COLORS),
           "kind": _pick(raw.get("kind"), f"{what} kind", ("entry", "position"))}
    key = raw.get("key", "")
    if key in ("", None):
        out["key"] = ""
    elif isinstance(key, str) and KEY_RE.fullmatch(key) and not KEY_TAKEN.fullmatch(key):
        out["key"] = key
    else:
        raise ValueError(f"{what}: the key must be a letter, a digit or F1-F10 (not F5), alone or with Shift, Ctrl or Alt, never Ctrl with Alt "
                         "(not a combination Windows uses, like Ctrl+C or Alt+F4)")
    hidden = raw.get("hidden", False)
    if not isinstance(hidden, bool):
        raise ValueError(f"{what}: hidden must be true or false")
    out["hidden"] = hidden
    if out["kind"] == "entry":
        out["side"] = _pick(raw.get("side"), f"{what} side", ("LONG", "SHORT"))
        out["size_mode"] = _pick(raw.get("size_mode", "risk"), f"{what} size", ("risk", "qty"))
        if out["size_mode"] == "risk":
            out["size"] = _num(raw.get("size"), f"{what} risk $", 1, 100000, cents=True)
        else:
            out["size"] = _num(raw.get("size"), f"{what} shares", 1, 10000)
            if out["size"] != int(out["size"]):
                raise ValueError(f"{what} shares must be a whole number")
            out["size"] = int(out["size"])
        out["price"] = _pick(raw.get("price", "mid"), f"{what} price", PRICES)
        out["offset"] = _offset(raw.get("offset"), out["price"], what)
        out["stop_mode"] = _pick(raw.get("stop_mode", "box"), f"{what} stop", ("box", "cents", "none"))
        out["stop_cents"] = (_num(raw.get("stop_cents"), f"{what} stop distance", 0.01, 50, cents=True)
                             if out["stop_mode"] == "cents" else 0)
        out["stop_type"] = _pick(raw.get("stop_type", "fixed"), f"{what} stop type", ("fixed", "autobe", "none"))
        tr = raw.get("target_r", 0)
        out["target_r"] = 0 if tr in (0, None) and not isinstance(tr, bool) else _num(tr, f"{what} target R", 0.25, 20)
        t1 = raw.get("target1_r", 0)
        out["target1_r"] = 0 if t1 in (0, None) and not isinstance(t1, bool) else _num(t1, f"{what} first target R", 0.25, 20)
        if out["target1_r"] and (not out["target_r"] or out["target1_r"] >= out["target_r"]):
            raise ValueError(f"{what}: the first target must be below the second target")
        if out["stop_mode"] == "none":
            # One meaning only: shares, no stop of any type, no R target (there is no R without a stop).
            if out["size_mode"] != "qty":
                raise ValueError(f"{what}: a button without a stop sizes by shares (risk $ needs a stop)")
            if out["target_r"] or out["target1_r"]:
                raise ValueError(f"{what}: a button without a stop cannot have an R target")
            out["stop_type"] = "none"
        elif out["stop_type"] == "none":
            raise ValueError(f"{what} stop type must be one of fixed, autobe")
    else:
        out["action"] = _pick(raw.get("action"), f"{what} action", ACTIONS)
        if out["action"] == "partial":
            # Size: a percent of the position, or a fixed share count (the server refuses a count that
            # is the whole position: a pad partial never turns into a Close).
            out["part"] = _pick(raw.get("part", "pct"), f"{what} size", ("pct", "shares"))
            if out["part"] == "shares":
                n = _num(raw.get("shares"), f"{what} shares", 1, 100000)
                if n != int(n):
                    raise ValueError(f"{what} shares must be a whole number")
                out["shares"] = int(n)
            else:
                pct = _num(raw.get("pct"), f"{what} percent", 1, 99)
                if pct != int(pct):
                    raise ValueError(f"{what} percent must be a whole number")
                out["pct"] = int(pct)
                # Of what is left, or of the trade's original size (layouts saved before this: what is left).
                out["of"] = _pick(raw.get("of", "left"), f"{what} percent of", ("left", "original"))
            out["price"] = _pick(raw.get("price", "mid"), f"{what} price", PRICES)
            out["offset"] = _offset(raw.get("offset"), out["price"], what)
        elif out["action"] == "add":
            # An entry on the picked trade: a fixed share count at its own price, keeping the stop where
            # it is ("stop") or keeping the $ at risk ("risk"). Needs arming like any entry.
            n = _num(raw.get("shares"), f"{what} shares", 1, 100000)
            if n != int(n):
                raise ValueError(f"{what} shares must be a whole number")
            out["shares"] = int(n)
            out["price"] = _pick(raw.get("price", "mid"), f"{what} price", PRICES)
            out["offset"] = _offset(raw.get("offset"), out["price"], what)
            out["keep"] = _pick(raw.get("keep", "stop"), f"{what} keep", ("stop", "risk"))
        elif out["action"] == "target":
            out["r"] = _num(raw.get("r"), f"{what} target R", 0.25, 20)
        elif out["action"] == "trail":
            out["r"] = _num(raw.get("r"), f"{what} trail R", 0.1, 10)
    return out


def clean_rows(raw) -> list:
    """The Matrix view's row names: text only, checked like a label. Empty rows at the end are dropped."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_ROWS:
        raise ValueError(f"a layout names at most {MAX_ROWS} rows")
    out = []
    for i, r in enumerate(raw, 1):
        if not isinstance(r, dict):
            raise ValueError(f"row {i} must be an object")
        row = {}
        for field, limit in (("title", MAX_ROW_TITLE), ("sub", MAX_ROW_SUB)):
            v = r.get(field, "")
            if not isinstance(v, str) or len(v.strip()) > limit or not v.isprintable():
                raise ValueError(f"row {i}: the {'title' if field == 'title' else 'subtitle'} must be text of at most {limit} characters")
            row[field] = v.strip()
        out.append(row)
    while out and not out[-1]["title"] and not out[-1]["sub"]:
        out.pop()
    return out


def clean_layout(raw) -> dict:
    """The layout with only known, checked fields. Raises ValueError with a message for the user."""
    if not isinstance(raw, dict):
        raise ValueError("a layout must be an object")
    if raw.get("version", VERSION) != VERSION:
        raise ValueError(f"this layout is version {raw.get('version')!r}; this app reads version {VERSION}")
    cols = _num(raw.get("cols", 3), "columns", 2, 6)
    if cols != int(cols):
        raise ValueError("columns must be a whole number")
    buttons = raw.get("buttons")
    if not isinstance(buttons, list) or len(buttons) > MAX_BUTTONS:
        raise ValueError(f"a layout holds at most {MAX_BUTTONS} buttons")
    out = [clean_button(b) for b in buttons]
    ids = [b["id"] for b in out]
    if len(ids) != len(set(ids)):
        raise ValueError("two buttons share an id")
    keys = [b["key"] for b in out if b["key"]]
    if len(keys) != len(set(keys)):
        raise ValueError("two buttons share a key")
    return {"version": VERSION, "cols": int(cols), "buttons": out, "rows": clean_rows(raw.get("rows"))}


def starter() -> dict:
    """The layout a new install starts with (every value is the user's to change)."""
    e = lambda i, label, side, color, **kw: {"id": i, "label": label, "color": color, "kind": "entry", "side": side,
                                             "size_mode": "risk", "size": 100, "price": "ask" if side == "LONG" else "bid",
                                             "offset": 0.05 if side == "LONG" else -0.05, "stop_mode": "box",
                                             "stop_type": "fixed", "target_r": 2, **kw}
    p = lambda i, label, color, **kw: {"id": i, "label": label, "color": color, "kind": "position", **kw}
    return clean_layout({"version": VERSION, "cols": 3, "buttons": [
        e("b1", "Buy $100 risk", "LONG", "green"),
        e("b2", "Buy $100 20c stop", "LONG", "green", stop_mode="cents", stop_cents=0.20),
        e("b3", "Short $100 risk", "SHORT", "red"),
        p("p1", "Sell 25%", "blue", action="partial", pct=25, price="mid"),
        p("p2", "Sell 50%", "blue", action="partial", pct=50, price="mid"),
        p("p3", "Stop to B/E", "amber", action="be"),
        p("p4", "Target 2R", "gray", action="target", r=2),
        p("p5", "Cancel orders", "gray", action="cancel"),
        p("p6", "Close", "red", action="close"),
    ]})


def entry_estimate(button: dict, bid: Decimal, ask: Decimal) -> Decimal:
    """Where bracket.plan will put the entry limit for this button, from the same quote."""
    # bracket.quote_limit is the one place a price mode becomes a price (ticket and pad, same answer).
    lim = quote_limit(button["price"], button["side"] == "LONG", bid, ask, EQUITY, Decimal(str(button.get("offset") or 0)))
    if lim is None or lim <= 0:
        raise ValueError("no usable quote for this button's price")
    return lim


def entry_request(button: dict, symbol, stop_box, quote: dict) -> dict:
    """The New trade ticket request of an entry button (the same keys the ticket page sends).
    Raises ValueError with a message for the user; nothing here sends anything."""
    if button.get("kind") != "entry":
        raise ValueError("this button is not an entry button")
    sym = str(symbol or "").strip().upper()
    if not SYMBOL_RE.fullmatch(sym):
        raise ValueError("type a stock symbol in the pad")
    if not quote.get("found", True):
        raise ValueError(f"{sym} was not found")
    if (quote.get("asset_type") or "EQUITY") != "EQUITY":
        raise ValueError("pad entry buttons are for stocks")
    try:
        bid, ask = Decimal(str(quote.get("bid") or 0)), Decimal(str(quote.get("ask") or 0))
    except Exception:
        bid = ask = Decimal(0)
    if not (bid.is_finite() and ask.is_finite()) or bid <= 0 or ask < bid:
        raise ValueError(f"no valid bid/ask quote for {sym}")
    long = button["side"] == "LONG"
    if button["stop_mode"] == "none":
        stop = ""
    elif button["stop_mode"] == "box":
        stop = str(stop_box or "").strip()
        if not stop:
            raise ValueError("type the stop price in the pad first (this button uses the stop box)")
    else:
        # Measured from where the entry should fill: the limit, or for a market entry the ask (bid for
        # a short). The planner sizes a market entry from a price 0.05% past that, so its risk stays an
        # estimate on the safe side. Off the grid (a sub-$1 price crossing $1) it rounds tighter, never wider.
        est = (ask if long else bid) if button["price"] == "market" else entry_estimate(button, bid, ask)
        cents = Decimal(str(button["stop_cents"]))
        raw = est - cents if long else est + cents
        stop_d = _to_tick(raw, ROUND_CEILING if long else ROUND_FLOOR, EQUITY)
        if stop_d <= 0:
            raise ValueError(f"a stop {cents} from {fmt(est)} is at or below $0")
        stop = fmt(stop_d)
    by_risk = button["size_mode"] == "risk"
    return {"symbol": sym, "side": button["side"], "stop": stop,
            "risk": button["size"] if by_risk else 0, "size_mode": button["size_mode"],
            "qty": None if by_risk else button["size"],
            "r": button["target_r"] or 0, "targets": 1 if button["target_r"] else 0,
            "target_price": None, "t1_price": None,
            "split": SPLIT if button.get("target1_r") else 0, "t1_r": button.get("target1_r") or 0,
            "entry": button["price"], "entry_offset": button["offset"] if button["price"] in ("ask", "bid") else 0,
            "limit_price": None, "stop_type": button["stop_type"],
            "trail_unit": "R", "trail_value": 1, "trail_basis": "MARK"}


def preset_fields(button: dict) -> dict:
    """What an entry button fixes in a ticket request, whatever the symbol and the quote."""
    by_risk = button["size_mode"] == "risk"
    return {"side": button["side"], "size_mode": button["size_mode"],
            "risk": float(button["size"]) if by_risk else 0.0, "qty": None if by_risk else int(button["size"]),
            "entry": button["price"],
            "entry_offset": float(button["offset"]) if button["price"] in ("ask", "bid") else 0.0,
            "stop_type": button["stop_type"], "targets": 1 if button["target_r"] else 0,
            "r": float(button["target_r"] or 0),
            "split": SPLIT if button.get("target1_r") else 0.0, "t1_r": float(button.get("target1_r") or 0)}


def _cents_stop_ok(button: dict, body: dict) -> bool:
    """A cents-stop button: the stop sent must be the button's distance from the entry the page showed
    (expected_limit). A limit entry: exactly, on the grid, rounded tighter. A market entry is measured
    from the ask / bid while its shown price is ENTRY_OFFSET (0.05%) past it: the distance must be the
    button's cents plus that offset, within 2 cents of rounding."""
    try:
        lim, stop = Decimal(str(body.get("expected_limit"))), Decimal(str(body.get("stop")))
    except Exception:
        return False
    if not (lim.is_finite() and stop.is_finite()) or lim <= 0 or stop <= 0:
        return False
    long, cents = button["side"] == "LONG", Decimal(str(button["stop_cents"]))
    dist = lim - stop if long else stop - lim
    if button["price"] == "market":
        past = lim * ENTRY_OFFSET / (1 + ENTRY_OFFSET) if long else lim * ENTRY_OFFSET / (1 - ENTRY_OFFSET)
        return abs(dist - (cents + past)) <= Decimal("0.02")
    return stop == _to_tick(lim - cents if long else lim + cents, ROUND_CEILING if long else ROUND_FLOOR, EQUITY)


def submit_mismatch(button: dict, body: dict, stop_box) -> str | None:
    """Why a pad submission is NOT what its saved button says (None when it is). The page sends the
    plan it showed; this is the server's own check that the plan still belongs to the button."""
    if button.get("kind") != "entry":
        return "this pad button is not an entry button"
    want = preset_fields(button)

    def num(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return None
    same = (body.get("side") == want["side"] and (body.get("size_mode") or "risk") == want["size_mode"]
            and (body.get("entry") or "") == want["entry"] and num(body.get("entry_offset")) == want["entry_offset"]
            and (body.get("stop_type") or "fixed") == want["stop_type"]
            and (1 if body.get("targets", 1) not in (0, "0") else 0) == want["targets"]
            and body.get("target_price") in (None, "") and body.get("limit_price") in (None, "")
            and num(body.get("split")) == want["split"]
            and body.get("t1_price") in (None, "")
            and body.get("exit_tif") in (None, "", "DAY")          # a pad button's exits are Day
            and (not want["split"] or num(body.get("t1_r")) == want["t1_r"]))
    if same and want["size_mode"] == "risk":
        same = num(body.get("risk")) == want["risk"]
    elif same:
        same = num(body.get("qty")) == want["qty"] and num(body.get("expected_qty")) == want["qty"]
    if same and want["targets"]:
        same = num(body.get("r")) == want["r"]
    if same and button["stop_mode"] == "box":
        a, b = num(body.get("stop")), num(str(stop_box or "").strip() or None)
        same = a is not None and a > 0 and a == b
    if same and button["stop_mode"] == "none":
        same = body.get("stop") in (None, "", 0, "0")
    if same and button["stop_mode"] == "cents":
        same = _cents_stop_ok(button, body)
    return None if same else "this order is not what the saved pad button says: press the button again"
