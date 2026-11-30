"""The alert rules. Pure: positions and prices in, alerts out. No Schwab, no network, no orders.

Rules (stocks only, regular session only):
    near_stop     the last price is within a distance of the position's stop
    near_target   the last price is within a distance of the nearest target
    one_r         the last price reached +1R of the frozen R (once per position)
The distance is a fraction of 1R when the position has a frozen R, else a percent of the price.

A rule fires only when two different trades whose own times are at least CONFIRM_SECONDS apart
both show it against the same level (one bad print never alerts), only from a price under
PRICE_MAX_AGE old, and only while the position list itself is fresh. The two trades must come from
the same price source (both sources can show the same trade). A change of the position's levels or
of the settings, a mute or a pause starts the count over. After firing, a near rule waits
COOLDOWN_SECONDS and must first be seen clearly away from its level again (also after a restart).
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime

STOCK_TYPES = {"EQUITY", "COLLECTIVE_INVESTMENT"}      # shares and ETFs
STOCK_RE = re.compile(r"^[A-Z]{1,5}(?:[./-][A-Z]{1,2})?$")
RULES = ("near_stop", "near_target", "one_r")           # judged here, from prices
BAR_RULES = ("volume_surge", "rejection")                # judged in signals.py, from finished candles
ALL_RULES = RULES + BAR_RULES
RULE_LABEL = {"near_stop": "near stop", "near_target": "near target", "one_r": "+1R reached",
              "volume_surge": "volume surge", "rejection": "rejection"}

CONFIRM_SECONDS = 1.0       # two trades this far apart, by their own times
CONFIRM_GAP = 20.0          # seconds without any observation of the rule: the count starts over
PRICE_MAX_AGE = 15.0        # seconds: an older price never fires anything
STATE_MAX_AGE = 15.0        # seconds without a fresh position list: paused
COOLDOWN_SECONDS = 300.0
REARM_FACTOR = 2.0          # a near rule re-arms once the price is this many distances away

DEFAULTS = {"telegram": False, "voice": False,
            "rules": {"near_stop": True, "near_target": True, "one_r": True, "volume_surge": True, "rejection": True},
            "near_r": 0.25,         # distance as a fraction of 1R
            "near_pct": 0.25,       # distance as a percent of the price, for a position with no R
            "surge_x": 3.0,         # a minute's volume against the median of the 20 minutes before it
            "surge_min": 5000,      # ... and at least this many shares in the minute
            "wick_pct": 50,         # rejection: the wick as a percent of the candle's range
            "muted": []}            # position keys


def clean_settings(raw) -> dict:
    """Known fields only, bad values refused (ValueError). Missing fields take the default."""
    if not isinstance(raw, dict):
        raise ValueError("settings must be an object")
    out = {"telegram": DEFAULTS["telegram"], "voice": DEFAULTS["voice"], "rules": dict(DEFAULTS["rules"]),
           "near_r": DEFAULTS["near_r"], "near_pct": DEFAULTS["near_pct"], "surge_x": DEFAULTS["surge_x"],
           "surge_min": DEFAULTS["surge_min"], "wick_pct": DEFAULTS["wick_pct"], "muted": []}
    for k in ("telegram", "voice"):
        if k in raw:
            if not isinstance(raw[k], bool):
                raise ValueError(f"{k} must be true or false")
            out[k] = raw[k]
    if "rules" in raw:
        if not isinstance(raw["rules"], dict) or any(k not in ALL_RULES or not isinstance(v, bool)
                                                     for k, v in raw["rules"].items()):
            raise ValueError("rules must switch near_stop, near_target, one_r, volume_surge and rejection on or off")
        out["rules"].update(raw["rules"])
    for k, lo, hi in (("near_r", 0.05, 1.0), ("near_pct", 0.05, 5.0), ("surge_x", 1.5, 50.0),
                      ("surge_min", 0, 10_000_000), ("wick_pct", 30, 90)):
        if k in raw:
            v = raw[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= v <= hi):
                raise ValueError(f"{k} must be a number from {lo:g} to {hi:g}")
            out[k] = round(float(v), 4)
    if "muted" in raw:
        m = raw["muted"]
        if not isinstance(m, list) or len(m) > 200 or any(not isinstance(x, str) or len(x) > 120 for x in m):
            raise ValueError("muted must be a short list of position keys")
        out["muted"] = sorted(set(m))
    return out


@dataclass(frozen=True)
class Pos:
    """One open stock position as the rules see it. Built from the dashboard state, never changed."""
    symbol: str
    side: str                   # LONG | SHORT
    key: str                    # symbol|side|opened: a reopened position is a new key
    entry: float | None         # the frozen R entry, else the average price
    rps: float | None           # 1R per share (frozen), None when the position has no R
    stop: float | None
    target: float | None        # the nearest live target
    trailing: bool = False
    opened: float | None = None  # when the position started (epoch seconds), when the fill history knows


def position_key(p: dict) -> str:
    opened = p.get("opened") or f"avg{p.get('avg_price')}"
    return f"{p.get('symbol')}|{p.get('side')}|{opened}"


def is_stock(p: dict) -> bool:
    return p.get("asset_type") in STOCK_TYPES and bool(STOCK_RE.match(str(p.get("symbol") or "")))


def positions_from_state(st: dict) -> tuple[Pos, ...]:
    """The open stock positions of a dashboard state. Options, futures and spreads are left out."""
    out = []
    for p in st.get("positions") or []:
        if not is_stock(p) or p.get("side") not in ("LONG", "SHORT"):
            continue
        r = p.get("r") or {}
        rps = r.get("rps") if isinstance(r.get("rps"), (int, float)) and r.get("rps") > 0 else None
        entry = r.get("entry") if rps else p.get("avg_price")
        tg = p.get("targets_all") or []
        target = tg[0].get("price") if tg else p.get("target_price")
        trail = p.get("trail") or None
        # An estimated trailing level can lag the real stop: it is still the best level known.
        try:
            opened = datetime.fromisoformat(p["opened"]).timestamp() if p.get("opened") else None
        except (TypeError, ValueError):
            opened = None
        out.append(Pos(symbol=p["symbol"], side=p["side"], key=position_key(p), opened=opened,
                       entry=float(entry) if entry else None, rps=float(rps) if rps else None,
                       stop=float(p["stop_price"]) if p.get("stop_price") is not None else None,
                       target=float(target) if target is not None else None, trailing=bool(trail)))
    return tuple(out)


def _px(v: float) -> str:
    return f"{v:.2f}" if v >= 1 else f"{v:.4f}"


class Engine:
    def __init__(self, settings: dict | None = None, fired: dict[str, float] | None = None,
                 clock=time.time, mono=time.monotonic):
        self._clock, self._mono = clock, mono
        self._lock = threading.Lock()
        self.settings = clean_settings(settings or {})
        self._pos: dict[str, Pos] = {}
        self._state_at: float | None = None      # mono time of the last fresh position list
        self._state_ok = False
        self._reason = "starting"
        self._regular = False
        # (position key, rule) -> wall time it last fired. Loaded from the alert log, so a restart
        # neither repeats +1R nor forgets a cooldown.
        self._fired: dict[tuple[str, str], float] = {}
        for k, t in (fired or {}).items():
            key, _, rule = k.rpartition("|")
            if rule in RULES:
                self._fired[(key, rule)] = t
        # A near rule that fired before a restart stays disarmed until the price is seen away again.
        self._armed: dict[tuple[str, str], bool] = {k: False for k in self._fired if k[1] != "one_r"}
        # (key, rule, source) -> first obs id, that trade's own time, last time seen (mono), the level it
        # was against. Counted per source: the quote read and the relay may both show the same trade.
        self._pending: dict[tuple[str, str, str], tuple[object, float, float, float]] = {}
        self._last_price: dict[str, tuple[float, float, str]] = {}               # symbol -> price, mono, source

    # ---- inputs ----------------------------------------------------------------------------

    def set_settings(self, settings: dict) -> None:
        with self._lock:
            self.settings = clean_settings(settings)
            self._pending.clear()            # a new distance or switch: nothing half-counted carries over

    def on_state(self, positions: tuple[Pos, ...], ok: bool, reason: str | None, regular: bool) -> None:
        """The poller's latest view. ok false (stale account, orders or quotes) pauses every rule:
        a stop or target read from stale orders must not alert."""
        with self._lock:
            self._state_ok, self._reason, self._regular = bool(ok), reason or "", bool(regular)
            if not ok or not regular:
                self._pending.clear()          # paused or closed: nothing half-counted survives it
            if ok:
                now = self._mono()
                if self._state_at is not None and now - self._state_at > STATE_MAX_AGE:
                    self._pending.clear()      # the list had gone stale (a stalled poller): same as a pause
                self._state_at = now
                new = {p.symbol: p for p in positions}
                # A level that changed, went away or came back restarts the rules that use it, and only
                # those: a trailing stop that moves every poll must not hold back the target or +1R.
                drop: set[tuple[str, str]] = set()
                for s, p in new.items():
                    old = self._pos.get(s)
                    if old is None or old == p:
                        continue
                    if old.key != p.key or old.entry != p.entry or old.rps != p.rps or old.side != p.side:
                        drop |= {(p.key, r) for r in RULES}
                    if old.stop != p.stop:
                        drop.add((p.key, "near_stop"))
                    if old.target != p.target:
                        drop.add((p.key, "near_target"))
                self._pos = new
                live = {p.key for p in positions}
                for d in (self._armed, self._pending):
                    for k in [k for k in d if k[0] not in live]:
                        del d[k]
                for k in [k for k in self._pending if k[:2] in drop]:
                    del self._pending[k]

    def on_price(self, symbol: str, price, obs_id, age_s: float, source: str, traded: float | None = None) -> list[dict]:
        """One price observation (a quote read or a relayed tick). obs_id tells observations apart:
        the same quote read twice is one observation. traded is the trade's own time (epoch seconds)
        when the source knows it, else it is taken from age_s. Returns the alerts that fire now."""
        try:
            price = float(price)
        except (TypeError, ValueError):
            return []
        if not price > 0:
            return []
        with self._lock:
            now = self._mono()
            if age_s is None or not (-5.0 <= age_s <= PRICE_MAX_AGE):
                return []
            self._last_price[symbol] = (price, now, source)
            pos = self._pos.get(symbol)
            if pos is None:
                return []
            if not self._watching(now) or pos.key in self.settings["muted"]:
                for k in [k for k in self._pending if k[0] == pos.key]:      # paused or muted: start over
                    del self._pending[k]
                return []
            if not isinstance(traded, (int, float)):
                traded = self._clock() - age_s       # the trade's own time
            out = []
            for rule in RULES:
                if not self.settings["rules"].get(rule):
                    continue
                a = self._rule(pos, rule, price, obs_id, now, source, traded)
                if a:
                    out.append(a)
            return out

    def reset_symbol(self, symbol: str) -> None:
        """A gap in the price feed (the relay reconnected or dropped ticks): half-confirmed rules
        of this symbol start over."""
        with self._lock:
            pos = self._pos.get(symbol)
            if pos:
                for k in [k for k in self._pending if k[0] == pos.key]:
                    del self._pending[k]

    # ---- rules -----------------------------------------------------------------------------

    def _watching(self, now: float) -> bool:
        return (self._state_ok and self._regular and self._state_at is not None
                and now - self._state_at <= STATE_MAX_AGE)

    def _distance(self, pos: Pos, price: float) -> float:
        return pos.rps * self.settings["near_r"] if pos.rps else price * self.settings["near_pct"] / 100.0

    def _rule(self, pos: Pos, rule: str, price: float, obs_id, now: float, source: str,
              traded: float) -> dict | None:
        d = 1.0 if pos.side == "LONG" else -1.0
        k = (pos.key, rule)
        if rule == "one_r":
            if not (pos.rps and pos.entry) or k in self._fired:
                return None
            level = pos.entry + d * pos.rps
            hit, away = (price - level) * d >= -1e-9, False
        else:
            level = pos.stop if rule == "near_stop" else pos.target
            if level is None:
                self._pending.pop((pos.key, rule, source), None)
                return None
            dist = self._distance(pos, price)
            gap = (price - level) * d if rule == "near_stop" else (level - price) * d   # shrinks toward the level
            hit, away = gap <= dist + 1e-9, gap >= dist * REARM_FACTOR
            if away:
                self._armed[k] = True
        pk = (pos.key, rule, source)
        if not hit:
            self._pending.pop(pk, None)
            return None
        if rule != "one_r":
            if not self._armed.get(k, True):
                return None
            last = self._fired.get(k)
            if last is not None and self._clock() - last < COOLDOWN_SECONDS:
                return None
        pend = self._pending.get(pk)
        if pend is None or now - pend[2] > CONFIRM_GAP or pend[3] != level:
            self._pending[pk] = (obs_id, traded, now, level)
            return None
        if obs_id == pend[0] or traded - pend[1] < CONFIRM_SECONDS:
            self._pending[pk] = (pend[0], pend[1], now, level)
            return None
        for x in [x for x in self._pending if x[:2] == k]:
            del self._pending[x]
        self._fired[k] = self._clock()
        self._armed[k] = False
        if rule == "one_r":
            text = f"{pos.symbol} +1R reached: last {_px(price)}, +1R at {_px(level)}"
        else:
            what = "stop" if rule == "near_stop" else "target"
            through = (price - level) * d <= 0 if rule == "near_stop" else (level - price) * d <= 0
            away_r = f" ({abs(price - level) / pos.rps:.2f}R away)" if pos.rps and not through else ""
            text = (f"{pos.symbol} at its {what}: last {_px(price)}, {what} {_px(level)}" if through else
                    f"{pos.symbol} near {what}: last {_px(price)}, {what} {_px(level)}{away_r}")
        return {"key": pos.key, "rule": rule, "symbol": pos.symbol, "text": text, "price": price,
                "level": level, "source": source, "at": self._clock()}

    # ---- health ----------------------------------------------------------------------------

    def health(self) -> dict:
        """What the rules are doing right now. Silence must never look like "nothing happened":
        the page and Telegram say when the rules are paused and why."""
        with self._lock:
            now = self._mono()
            syms = sorted(self._pos)
            age = None if self._state_at is None else now - self._state_at
            if self._state_at is None and not self._state_ok:
                state, reason = "paused", self._reason or "no position data yet"
            elif not self._state_ok or age is None or age > STATE_MAX_AGE:
                state, reason = "paused", self._reason or "position data is stale"
            elif not syms:
                state, reason = "idle", "no open stock position"
            elif not self._regular:
                state, reason = "closed", "outside the regular session"
            else:
                state, reason = "watching", ""
            prices = {s: {"age_s": round(now - self._last_price[s][1], 1), "source": self._last_price[s][2]}
                      for s in syms if s in self._last_price}
            return {"state": state, "reason": reason, "symbols": syms, "prices": prices,
                    "muted": [p.key for p in self._pos.values() if p.key in self.settings["muted"]],
                    "keys": {p.symbol: p.key for p in self._pos.values()}}
