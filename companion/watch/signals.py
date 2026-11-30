"""Alerts read from finished 1-minute candles: volume surge and rejection. Pure: candles in, alerts out.

    volume_surge   the minute's volume is at least `surge_x` times the median of the 20 regular-session
                   minutes before it, and at least `surge_min` shares
    rejection      the candle opened on one side of a level, traded THROUGH it (a touch is not enough) and closed back on the
                   side it came from, with a wick of at least `wick_pct` percent of its range.
                   Levels: the position's targets and entry, session VWAP, high and low of day,
                   the prior day's high and low.

A candle is judged once its minute is over. Schwab's own candle is the proof; a candle built here
from the prices seen can give the alert early, marked "early", and Schwab's candle then confirms it
or not. A rejection is given early only from the Scanner's ticks (the 3 s quote read does not see
every high and low); volume is exact enough either way (it comes from the day volume).
Volume here is market volume. Nothing in an alert says anything about the account.
"""
from __future__ import annotations

import statistics
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BAR_RULES = ("volume_surge", "rejection")
SURGE_BARS = 20             # the minutes the surge is compared with
SURGE_MIN_BARS = 10         # fewer regular minutes than this before the candle: no baseline, no alert
MIN_RANGE_PCT = 0.03        # a candle whose range is under this percent of the price has no wick worth reading
COOLDOWN = 300.0
JUDGE_AFTER = 2.0           # seconds after the minute ends before a built candle is judged
JUDGE_UNTIL = 150.0         # a candle older than this is history: it never alerts
CONFIRM_UNTIL = 900.0       # how long an early alert waits for Schwab's candle
CONFIRMED, NOT_CONFIRMED, NOT_CHECKED = "confirmed", "not confirmed", "not checked"


def et(t: float) -> datetime:
    return datetime.fromtimestamp(t, ET)


def is_regular(t: float) -> bool:
    d = et(t)
    return d.weekday() < 5 and 570 <= d.hour * 60 + d.minute < 960


def _px(v: float) -> str:
    return f"{v:.2f}" if v >= 1 else f"{v:.4f}"


def _hhmm(t: float) -> str:
    return et(t).strftime("%H:%M")


def split_sessions(candles: list[dict], t: float) -> tuple[list[dict], list[dict]]:
    """(today's regular candles before t, the prior trading day's regular candles), oldest first."""
    day = et(t).date()
    today, by_day = [], {}
    for c in candles:
        if not is_regular(c["t"]):
            continue
        d = et(c["t"]).date()
        if d == day:
            if c["t"] < t:
                today.append(c)
        elif d < day:
            by_day.setdefault(d, []).append(c)
    prev = by_day[max(by_day)] if by_day else []
    return today, prev


def levels(pos, today: list[dict], prev: list[dict]) -> list[tuple[str, float]]:
    """The levels a candle can reject, most telling first. today: the regular candles BEFORE the one judged."""
    out: list[tuple[str, float]] = []
    if pos.target is not None:
        out.append(("target", pos.target))
    if pos.entry is not None:
        out.append(("entry", pos.entry))
    vol = sum(c["v"] for c in today)
    # No VWAP level when a candle's volume cannot be trusted: a wrong VWAP would name a wrong level.
    if vol > 0 and not any(c.get("volbad") for c in today):
        out.append(("VWAP", sum((c["h"] + c["l"] + c["c"]) / 3 * c["v"] for c in today) / vol))
    if today:
        out.append(("high of day", max(c["h"] for c in today)))
        out.append(("low of day", min(c["l"] for c in today)))
    if prev:
        out.append(("prior day high", max(c["h"] for c in prev)))
        out.append(("prior day low", min(c["l"] for c in prev)))
    return out


def surge(bar: dict, today: list[dict], x: float, floor: float) -> tuple[float, float] | None:
    """(times the baseline, how many minutes the baseline has) when the candle is a volume surge."""
    # A built candle whose volume cannot be trusted (a gap, the day's first count) is no baseline.
    before = [c["v"] for c in today[-SURGE_BARS:] if not c.get("volbad")]
    if len(before) < SURGE_MIN_BARS:
        return None                          # too early in the session: no baseline yet
    base = statistics.median(before)
    if base <= 0 or bar["v"] < floor or bar["v"] < base * x:
        return None
    return bar["v"] / base, len(before)


def rejection(bar: dict, lvls: list[tuple[str, float]], wick_pct: float) -> tuple[str, float, str] | None:
    """(level name, level, "below" | "above"): the side the candle came from and went back to."""
    o, h, l, c = bar["o"], bar["h"], bar["l"], bar["c"]
    rng = h - l
    if rng <= 0 or rng < c * MIN_RANGE_PCT / 100.0:
        return None
    need = rng * wick_pct / 100.0
    for name, lv in lvls:
        if o < lv and c < lv and h > lv and h - max(o, c) >= need:
            return name, lv, "below"         # pushed up through it, sold back under
        if o > lv and c > lv and l < lv and min(o, c) - l >= need:
            return name, lv, "above"         # pushed down through it, bought back over
    return None


class BarSignals:
    """Remembers what each candle already said, so a candle alerts once and an early alert is
    confirmed (or not) exactly once."""

    def __init__(self, fired: dict[str, float] | None = None, clock=None):
        import time
        self._clock = clock or time.time
        self._last: dict[tuple, float] = {}          # (position key, rule[, level name]) -> when it last fired
        for k, t in (fired or {}).items():
            key, _, rule = k.rpartition("|")
            if rule in BAR_RULES:
                self._last[(key, rule)] = t          # from the log: rule-wide (the log has no level name)
        # (position key, candle time) -> {"real": bool, "symbol": str, "alerts": {rule: alert}}
        self._seen: dict[tuple[str, int], dict] = {}

    def waiting(self, key: str) -> list[int]:
        """Candle times of this position whose early judgment still waits for Schwab's candle."""
        return [t for (k, t), rec in self._seen.items() if k == key and not rec["real"]]

    def wants(self, key: str, t: int, real: bool) -> bool:
        """Whether judging this candle could say anything new (cheap: asked on every rebuild)."""
        rec = self._seen.get((key, t))
        return rec is None or (not rec["real"] and real)

    def _cool(self, k: tuple) -> bool:
        t = self._last.get(k)
        return t is not None and self._clock() - t < COOLDOWN

    def _find(self, pos, bar: dict, candles: list[dict], settings: dict, ticks: bool, real: bool,
              vol_ok: bool) -> dict[str, dict]:
        """What this candle says, by rule."""
        today, prev = split_sessions(candles, bar["t"])
        out: dict[str, dict] = {}
        rules = settings["rules"]
        if rules.get("volume_surge") and (real or vol_ok):
            s = surge(bar, today, settings["surge_x"], settings["surge_min"])
            if s:
                way = "up" if bar["c"] > bar["o"] else "down" if bar["c"] < bar["o"] else "flat"
                out["volume_surge"] = {"name": "", "side": "", "price": bar["c"], "level": bar["v"],
                                       "text": f"{pos.symbol} volume surge: {bar['v']:,.0f} shares in the {_hhmm(bar['t'])} "
                                               f"minute, {s[0]:.1f}x the median of the {s[1]} minutes before "
                                               f"({way} candle, close {_px(bar['c'])})"}
        if rules.get("rejection") and (real or ticks):
            r = rejection(bar, levels(pos, today, prev), settings["wick_pct"])
            if r:
                name, lv, side = r
                what = (f"rejected at {name} {_px(lv)}: high {_px(bar['h'])}, closed {_px(bar['c'])}" if side == "below" else
                        f"held {name} {_px(lv)}: low {_px(bar['l'])}, closed {_px(bar['c'])}")
                out["rejection"] = {"name": name, "side": side, "price": bar["c"], "level": lv,
                                    "text": f"{pos.symbol} {what} ({_hhmm(bar['t'])} candle)"}
        return out

    @staticmethod
    def _holds(a: dict, bar: dict, candles: list[dict]) -> bool:
        """Does Schwab's candle show what the early alert said? The SAME claim: the same level price
        and direction for a rejection, the same thresholds it was made with."""
        if a["rule"] == "rejection":
            r = rejection(bar, [(a["name"], a["level"])], a["made_with"]["wick_pct"])
            return r is not None and r[2] == a["side"]
        today, _ = split_sessions(candles, bar["t"])
        return surge(bar, today, a["made_with"]["surge_x"], a["made_with"]["surge_min"]) is not None

    def judge(self, pos, bar: dict, real: bool, ticks: bool, candles: list[dict], settings: dict,
              vol_ok: bool = True) -> tuple[list[dict], list[dict]]:
        """Judge one finished candle of one position. Returns (new alerts, notes).
        A note is {"alert": the earlier alert, "result": confirmed | not confirmed}: Schwab's candle
        arrived for an early alert. candles: every candle known for the symbol."""
        now = self._clock()
        age = now - (bar["t"] + 60)
        k = (pos.key, bar["t"])
        rec = self._seen.get(k)
        if rec is not None and (rec["real"] or not real):
            return [], []                                # nothing new to learn from this candle
        if not is_regular(bar["t"]):
            return [], []
        alerts, notes = [], []
        if rec is None:
            if not (JUDGE_AFTER <= age <= JUDGE_UNTIL):
                if age > JUDGE_UNTIL:
                    self._seen[k] = {"real": True, "symbol": pos.symbol, "alerts": {}}   # history: never look again
                return [], []
            rec = self._seen[k] = {"real": real, "symbol": pos.symbol, "alerts": {}}
            new = self._find(pos, bar, candles, settings, ticks, real, vol_ok)
        else:                                            # Schwab's candle for one that was judged early
            rec["real"] = True
            for a in rec["alerts"].values():
                notes.append({"alert": a, "result": CONFIRMED if self._holds(a, bar, candles) else NOT_CONFIRMED})
            new = self._find(pos, bar, candles, settings, ticks, True, True) if age <= JUDGE_UNTIL else {}
        for rule, f in new.items():
            if rule in rec["alerts"]:
                continue
            a = self._fire(pos, rule, f, bar, rec["real"], ticks, settings)
            if a:
                rec["alerts"][rule] = a
                alerts.append(a)
        return alerts, notes

    def reconcile(self, lookup, candles_of) -> list[dict]:
        """Early alerts still waiting, whatever happened to their position since (closed, muted, a rule
        switched off): Schwab's candle confirms them or not, and one that never comes is said so.
        lookup(symbol, t) -> Schwab's candle or None; candles_of(symbol) -> every candle known."""
        now = self._clock()
        notes = []
        for (key, t), rec in list(self._seen.items()):
            old = now - (t + 60) > CONFIRM_UNTIL
            if not rec["real"]:
                bar = lookup(rec["symbol"], t)
                if bar is not None:
                    rec["real"] = True
                    cs = candles_of(rec["symbol"])
                    notes += [{"alert": a, "result": CONFIRMED if self._holds(a, bar, cs) else NOT_CONFIRMED}
                              for a in rec["alerts"].values()]
                elif old:
                    notes += [{"alert": a, "result": NOT_CHECKED} for a in rec["alerts"].values()]
            if old:
                del self._seen[(key, t)]
        return notes

    def _fire(self, pos, rule: str, f: dict, bar: dict, real: bool, ticks: bool, settings: dict) -> dict | None:
        ck = (pos.key, rule, f["name"]) if rule == "rejection" else (pos.key, rule)
        if self._cool(ck) or self._cool((pos.key, rule)):       # the second: what the log knew before a restart
            return None
        now = self._clock()
        self._last[ck] = now
        early = not real
        return {"key": pos.key, "rule": rule, "symbol": pos.symbol, "price": f["price"], "level": f["level"],
                "name": f["name"], "side": f["side"], "bar": bar["t"], "early": early, "at": now,
                "made_with": {k: settings[k] for k in ("surge_x", "surge_min", "wick_pct")},
                "source": "schwab candle" if real else ("scanner" if ticks else "schwab"),
                "text": f["text"] + (" [early, Schwab's candle not in yet]" if early else "")}
