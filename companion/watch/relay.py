"""Client of a local Scanner's tick relay (optional). Reads only: two local HTTP calls, no Schwab.

EDGE_WATCH_RELAY names the Scanner (for example http://127.0.0.1:7787). The client leases the held
stock symbols there (60 s, renewed every 20 s) and reads their last-trade ticks about twice a
second. A symbol is used only while the Scanner reports it "live"; anything else (pending,
rejected, stale, the Scanner not running) falls back to the poller's own 3 s quotes. This is not a
Schwab streamer: the Scanner owns the one stream, and this app only asks it over localhost.
"""
from __future__ import annotations

import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("companion.watch.relay")

LEASE_SECONDS = 60
RENEW_SECONDS = 20
READ_SECONDS = 0.5
IDLE_SECONDS = 2.0
DOWN_SECONDS = 5.0          # between tries while the Scanner does not answer
IDLE_CHECK = 10.0           # between no-symbol reads while nothing is leased and the Scanner's state is unknown
TIMEOUT = 1.5
TICK_FRESH = 10.0           # a symbol with no tick for this long is covered by the Schwab quote read again
MAX_SYMBOLS = 24            # held stocks first, then what the charts show (an older Scanner takes 10)
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def local_base(url: str | None) -> str | None:
    """The relay address when it is a plain http address on this computer, else None."""
    if not url:
        return None
    try:
        u = urllib.parse.urlsplit(url.strip())
        port = u.port
    except ValueError:
        return None
    if u.scheme != "http" or (u.hostname or "").lower() not in LOCAL_HOSTS or u.username or u.password:
        return None
    if u.path not in ("", "/") or u.query or u.fragment:
        return None
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    return f"http://{host}:{port or 80}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The relay is on this computer. An answer that points anywhere else is refused, not followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get(base: str, path: str) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(urllib.request.Request(base + path), timeout=TIMEOUT) as r:
        out = json.loads(r.read(200_000))
    if not isinstance(out, dict):
        raise ValueError("unexpected answer")
    return out


def probe(base: str, get=None) -> tuple[bool, str | None, str | None]:
    """Is an Edge Scanner with a tick relay answering at `base`? One read of its tick endpoint with no
    symbols (it leases nothing) and, best effort, its version. Returns (ok, why not, version)."""
    get = get or _get
    try:
        out = get(base, "/api/v2/watch/ticks?symbols=&after=0")
    except urllib.error.HTTPError:
        return False, "Something answers at this address, but it has no tick relay (an older Edge Scanner? Update it).", None
    except (urllib.error.URLError, OSError):
        return False, "Edge Scanner does not answer at this address. Is it running?", None
    except (ValueError, http.client.HTTPException):
        return False, "Something answers at this address, but it is not Edge Scanner.", None
    if "symbols" not in out and "available" not in out:
        return False, "Something answers at this address, but it is not Edge Scanner's tick relay.", None
    if out.get("available") is False:
        return False, "Edge Scanner is running, but its live quote stream is off.", None
    try:
        v = get(base, "/api/v2/version")
        version = str(v.get("version") or v.get("current") or "")[:20] or None
    except Exception:
        version = None
    return True, None, version


class RelayClient:
    def __init__(self, base: str, wanted, on_tick, on_gap, fetch=None, mono=time.monotonic):
        """wanted() -> the stock symbols to lease; on_tick(symbol, price, obs_id, age_s, traded,
        day_volume) for every live tick that is a trade; on_gap(symbol) when ticks were lost or the stream restarted."""
        self.base = base
        self._wanted, self._on_tick, self._on_gap = wanted, on_tick, on_gap
        self._fetch = fetch or self._http
        self._mono = mono
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._after = 0
        self._epoch = None
        self._leased: tuple[str, ...] = ()
        self._leased_at = 0.0
        self._ok_at: float | None = None
        self._error: str | None = "not asked yet"
        self._available = False
        self._refused: dict = {}
        self._limit = MAX_SYMBOLS                 # what the Scanner takes, once it has said so
        self._syms: dict[str, dict] = {}          # symbol -> status, last, size, volume, at (mono)
        self._tick_at: dict[str, float] = {}      # symbol -> when its last tick was handed on (mono)
        self._last_trade: dict[str, tuple] = {}   # symbol -> (price, day volume) of the last tick handed on
        self._closed = False
        self._idle_at = float("-inf")             # last no-symbol read while nothing is leased

    # ---- transport -------------------------------------------------------------------------

    def _http(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())   # no proxy, no redirect
        with opener.open(req, timeout=TIMEOUT) as r:
            out = json.loads(r.read(2_000_000))
        if not isinstance(out, dict):
            raise ValueError("unexpected answer")
        return out

    # ---- loop ------------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="watch-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        """Disconnect for good (the user's Disconnect, or a new address): stop, tell the gaps, and from
        now on report not configured and never live, so readers that still hold this client fall back."""
        self._closed = True
        self._stop.set()
        self._fail("disconnected")

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                wait = self.step()
            except Exception as e:           # the thread must never die; the fallback is the 3 s quotes
                log.exception("relay step failed")
                self._fail(type(e).__name__)
                wait = DOWN_SECONDS
            self._stop.wait(wait)

    def _fail(self, why: str) -> None:
        with self._lock:
            lost = [s for s, v in self._syms.items() if v.get("status") == "live"]
            self._error, self._available = why, False
            self._syms = {}
            self._tick_at = {}
            self._last_trade = {}
            self._leased, self._leased_at = (), 0.0
        for s in lost:
            self._on_gap(s)

    def step(self) -> float:
        """One round: renew the lease when due, read the new ticks. Returns the seconds to wait."""
        # The caller's order is the priority. A Scanner that takes fewer symbols keeps the leases it
        # has and refuses new ones, so only as many as it takes are asked for: the least wanted run
        # out there and a newly held stock gets its place.
        want = tuple(dict.fromkeys(self._wanted()))[:min(MAX_SYMBOLS, self._limit)]
        now = self._mono()
        if not want:
            with self._lock:
                self._syms, self._leased = {}, ()
                self._error = None if self._available else self._error
                ask = now - self._idle_at >= IDLE_CHECK
            if ask:
                # Nothing to lease: every IDLE_CHECK one read with no symbols, so the page can say connected or
                # not answering (just connected, or the Scanner quit while nothing was wanted).
                self._idle_at = now
                try:
                    out = self._fetch("GET", "/api/v2/watch/ticks?symbols=&after=0")
                except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
                    self._fail("the Scanner does not answer")
                    return IDLE_SECONDS
                if out.get("available") is False:
                    self._fail("the Scanner's stream is not running")
                elif not self._closed:
                    with self._lock:
                        self._ok_at, self._error, self._available = now, None, True
            return IDLE_SECONDS
        try:
            if set(want) != set(self._leased) or now - self._leased_at >= RENEW_SECONDS:
                lease = self._fetch("POST", "/api/v2/watch", {"symbols": list(want), "ttl": LEASE_SECONDS})
                if lease.get("available") is False:
                    self._fail("the Scanner has no live quote stream to relay")
                    return DOWN_SECONDS
                with self._lock:
                    self._leased, self._leased_at = want, now
                    self._refused = lease.get("refused") if isinstance(lease.get("refused"), dict) else {}
                for why in self._refused.values():
                    m = re.match(r"at most (\d+) symbols", str(why))
                    if m and 1 <= int(m.group(1)) < self._limit:
                        self._limit = int(m.group(1))
            q = urllib.parse.urlencode({"symbols": ",".join(want), "after": self._after})
            out = self._fetch("GET", "/api/v2/watch/ticks?" + q)
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
            self._fail("the Scanner has no tick relay (an older Edge Scanner?)" if isinstance(e, urllib.error.HTTPError)
                       else "the Scanner does not answer" if isinstance(e, (urllib.error.URLError, OSError))
                       else "the Scanner's answer could not be read")
            return DOWN_SECONDS
        if out.get("available") is False:
            self._fail("the Scanner's stream is not running")
            return DOWN_SECONDS
        self._take(out, now)
        return READ_SECONDS

    def _take(self, out: dict, now: float) -> None:
        if self._closed:
            return
        epoch, seq, now_ms = out.get("epoch"), out.get("seq"), out.get("now_ms")
        restarted = self._epoch is not None and epoch != self._epoch
        if isinstance(seq, int) and seq < self._after:
            restarted = True                 # the Scanner itself restarted: its counter began again
        self._epoch = epoch
        syms = out.get("symbols") if isinstance(out.get("symbols"), dict) else {}
        view: dict[str, dict] = {}
        ticks: list[tuple] = []
        gaps: list[str] = []
        with self._lock:
            was_live = {s for s, v in self._syms.items() if v.get("status") == "live"}
        for sym, v in syms.items():
            if not isinstance(v, dict) or sym not in self._leased:
                continue
            status = v.get("status")
            live = status == "live"
            # A gap is told once, when it happens: ticks lost, a restart, or a live symbol that stopped
            # being live. A symbol that simply is not live is left to the Schwab quote read, untouched.
            if (live and (restarted or v.get("dropped"))) or (not live and sym in was_live):
                gaps.append(sym)
            view[sym] = {"status": status if isinstance(status, str) else "unknown",
                         "reason": v.get("reason") if isinstance(v.get("reason"), str) else None,
                         "last": v.get("last") if live else None, "size": v.get("size") if live else None,
                         "volume": v.get("volume") if live else None, "at": now}
            if not live:
                continue
            for t in v.get("ticks") or []:
                if not isinstance(t, dict) or not isinstance(t.get("seq"), int):
                    continue
                age = ((now_ms - t["t"]) / 1000.0 if isinstance(now_ms, (int, float))
                       and isinstance(t.get("t"), (int, float)) else None)
                ticks.append((t["seq"], sym, t.get("p"), age, t.get("v"), t.get("t")))
        if isinstance(seq, int):
            self._after = seq
        with self._lock:
            if self._closed:                       # closed while this read was on its way: hand nothing on
                return
            self._syms, self._ok_at, self._error, self._available = view, now, None, True
        gaps += sorted(was_live - set(view))
        for sym in gaps:
            self._last_trade.pop(sym, None)
            self._on_gap(sym)
        for seq_, sym, price, age, vol, t_ms in sorted(ticks, key=lambda x: x[0]):
            if age is None or self._closed:
                continue
            with self._lock:
                self._tick_at[sym] = now           # the feed is alive for this symbol
            # A tick is a trade only when the price or the day volume moved. Anything else (a size
            # update, a repeat) must not count as a second print.
            if self._last_trade.get(sym) == (price, vol):
                continue
            self._last_trade[sym] = (price, vol)
            self._on_tick(sym, price, ("relay", epoch, seq_), age, t_ms / 1000.0, vol)

    # ---- for the page ----------------------------------------------------------------------

    def live(self, symbol: str) -> dict | None:
        """The symbol's relayed Level 1 when it is live and was read under 3 s ago, else None."""
        with self._lock:
            v = self._syms.get(symbol)
            if self._closed or not v or v["status"] != "live" or self._mono() - v["at"] > 3.0:
                return None
            return dict(v, age_s=round(self._mono() - v["at"], 1))

    def fresh(self, symbol: str) -> bool:
        """The relay is this symbol's price source right now: live, and a tick came under TICK_FRESH ago.
        Otherwise (not live, a quiet symbol, a Scanner that says live but sends nothing) the Schwab
        quote read covers it."""
        with self._lock:
            v, t = self._syms.get(symbol), self._tick_at.get(symbol)
            return bool(not self._closed and v and v["status"] == "live" and t is not None and self._mono() - t <= TICK_FRESH)

    def status(self) -> dict:
        if self._closed:
            return {"configured": False}
        with self._lock:
            return {"configured": True, "address": self.base, "available": self._available, "error": self._error,
                    "age_s": None if self._ok_at is None else round(self._mono() - self._ok_at, 1),
                    "symbols": {s: {"status": v["status"], "reason": v["reason"]} for s, v in self._syms.items()},
                    "refused": dict(self._refused)}
