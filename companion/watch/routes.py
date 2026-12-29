"""The watch endpoints and page script, registered by the app only when this package exists.

Nothing here places, changes or cancels an order, and nothing here calls Schwab: /api/watch
serves what the poller already read. The only outside calls of the package are Telegram's
sendMessage (when a token is set and the switch is on) and the local Scanner relay (when
EDGE_WATCH_RELAY is set).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse

from .notify import Telegram
from .relay import RelayClient, local_base, probe
from .service import Watch

STATIC = Path(__file__).resolve().parent / "static"
TEST_EVERY = 10.0           # seconds between Test messages
SCANNER_DEFAULT = "http://127.0.0.1:7787"     # Edge Scanner's local API port (start_scanner_schwab.bat)
# Where the look-out searches: 7787 first, then 7777 (start_scanner.bat with DATA_PROVIDER=schwab).
SCANNER_LOOK = (SCANNER_DEFAULT, "http://127.0.0.1:7777")
RELAY_SETTING = "scanner_relay"               # the address Connect saved
DETECT_EVERY = 60.0                           # seconds between looks for a Scanner while none is connected
DETECT = True                                 # tests switch the look-out thread off
log = logging.getLogger("companion.watch.routes")


def look_for_scanner(probe_fn, addresses=SCANNER_LOOK) -> tuple[str, bool, str | None, str | None]:
    """(address, ok, why, version): the first address with a working tick relay. With none, the first
    address where something answered (its reason says more than "not running"), else the first one."""
    tried = []
    for a in addresses:
        ok, why, version = probe_fn(a)
        if ok:
            return a, ok, why, version
        tried.append((a, ok, why, version))
    answered = [t for t in tried if t[2] and "does not answer" not in t[2]]
    return (answered or tried)[0]


def register(app, poller, guard, private: bool = False, demo: bool = False) -> list[str]:
    """Add the watch endpoints; returns the page scripts the dashboard should load.
    private: hide positions held from before today, as the page itself does in private mode."""

    def hidden():
        return watch.carried() if private else None

    # Demo: invented positions, so nothing may leave this computer.
    tg = Telegram(None, None) if demo else Telegram(os.environ.get("EDGE_TELEGRAM_TOKEN"),
                                                    os.environ.get("EDGE_TELEGRAM_CHAT"))
    watch = Watch(poller.store, tg)
    app.state.watch = watch                     # the charts package reads its candle store and relay
    # The Scanner relay's address: EDGE_WATCH_RELAY in .env wins and is fixed; otherwise the address saved
    # by Connect on the page (setting `scanner_relay`). Demo mode never connects.
    env_raw = None if demo else os.environ.get("EDGE_WATCH_RELAY")
    saved = None if env_raw else local_base(poller.store.get_setting(RELAY_SETTING) or None)
    base = None if demo else (local_base(env_raw) if env_raw else saved)
    if base:
        watch.relay = RelayClient(base, watch.wanted, watch.on_tick, watch.on_gap)
    relay_bad = bool(env_raw) and not local_base(env_raw) and not demo
    found = {"at": None, "address": None, "ok": False, "why": None, "version": None}
    relay_lock = threading.Lock()
    # gen: bumped by every Connect / Disconnect under the lock, so a slow Connect (its probe runs outside the
    # lock) never undoes a Disconnect clicked meanwhile. manual_off: the user disconnected; no more looking
    # (and no Connect offer) until the next start or a Connect.
    ctl = {"gen": 0, "manual_off": False}

    def connected() -> bool:
        r = watch.relay
        return bool(r is not None and r.status().get("configured"))

    def detect_loop(stop: threading.Event) -> None:
        """Looks for an Edge Scanner on this computer's default port while no relay is connected, so the
        page can offer Connect. Reads only (no symbols leased); once a minute, never while connected."""
        if stop.wait(3.0):                      # let the app finish starting first
            return
        while not stop.is_set():
            try:
                if not connected() and not ctl["manual_off"]:
                    address, ok, why, version = look_for_scanner(probe)
                    found.update(at=time.time(), address=address, ok=ok, why=why, version=version)
            except Exception:                   # this thread must never die: it is the only one looking
                log.exception("Scanner detection failed")
            stop.wait(DETECT_EVERY)

    if DETECT and not demo and not env_raw:     # demo never offers a connection; .env fixes the address
        detect_stop = threading.Event()
        threading.Thread(target=detect_loop, args=(detect_stop,), name="watch-detect", daemon=True).start()
        app.state.on_stop = [*getattr(app.state, "on_stop", []), detect_stop.set]
    if demo:
        _demo_feed(poller, watch)
    else:
        poller.watch = watch.on_poll
        poller.watch_history = (watch.history_want, watch.history_done)
        poller.watch_history_first = watch.bars.first_read_waiting
        watch.start()
        app.state.on_stop = [*getattr(app.state, "on_stop", []), watch.stop]
    last_test = {"at": 0.0}

    @app.get("/features/watch.js", include_in_schema=False)
    def watch_js():
        return FileResponse(STATIC / "watch.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/api/watch/bars")
    def watch_bars(symbol: str = "", after: int = 0):
        """1-minute candles of a held stock from `after` (epoch seconds) on. Asking marks the symbol
        as the one on screen, which the history schedule favors."""
        sym = symbol.strip().upper()[:12]
        if not sym or sym in (hidden() or set()):
            return JSONResponse({"held": False, "candles": []}, headers={"Cache-Control": "no-store"})
        watch.bars.viewed(sym)
        return JSONResponse(watch.bars.view(sym, max(0, int(after))), headers={"Cache-Control": "no-store"})

    @app.get("/api/watch")
    def watch_view():
        out = watch.view(hidden())
        if relay_bad:
            out["relay"] = {"configured": False, "error": "EDGE_WATCH_RELAY must be http://127.0.0.1:<port> or localhost"}
        out["demo"] = demo
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.get("/api/watch/live")
    def watch_live():
        """Where the live prices come from, for the page's Quotes chip and its setup window."""
        r = watch.relay
        st = r.status() if r is not None else {"configured": False}
        up = bool(st.get("configured") and st.get("available"))
        # Live only counts per symbol: a symbol the Scanner refused, has pending or stale, or sent no tick for a
        # while is on the 3 s quote read. The chip says "live" only when every wanted symbol is covered.
        skip = hidden() or set()
        wanted = [s for s in dict.fromkeys(watch.wanted()) if s not in skip] if up else []
        slow = [s for s in wanted if not r.fresh(s)]
        return JSONResponse({
            "source": "scanner" if up and not slow else "mixed" if up and len(slow) < len(wanted) else "schwab",
            "connected": bool(st.get("configured")), "available": bool(st.get("available")),
            "wanted": len(wanted), "slow_n": len(slow), "slow": slow[:24],
            "error": st.get("error"), "address": st.get("address"),
            "env": bool(env_raw), "env_bad": relay_bad, "demo": demo, "manual_off": ctl["manual_off"],
            "found": dict(found) if found["at"] and not ctl["manual_off"] else None}, headers={"Cache-Control": "no-store"})

    @app.post("/api/watch/relay")
    async def watch_relay(request: Request):
        """{"action": "connect", "address"?: "http://127.0.0.1:<port>"} or {"action": "disconnect"}, on a
        click. Connect checks the address answers as Edge Scanner's tick relay before saving it."""
        guard(request)
        body = await request.json()
        action = body.get("action") if isinstance(body, dict) else None
        if demo:
            return {"ok": False, "error": "Demo mode: Edge Trader does not connect to anything."}
        if env_raw:
            return {"ok": False, "error": "The Scanner address is set by EDGE_WATCH_RELAY in .env. Change it there."}
        if action == "disconnect":
            with relay_lock:
                ctl["gen"] += 1
                ctl["manual_off"] = True
                if watch.relay is not None:
                    watch.relay.close()
                poller.store.set_setting(RELAY_SETTING, "")
            found.update(at=None)
            return {"ok": True}
        if action != "connect":
            raise HTTPException(400, "action must be connect or disconnect")
        raw = body.get("address") or SCANNER_DEFAULT
        addr = local_base(raw) if isinstance(raw, str) else None
        if not addr:
            return {"ok": False, "error": "The address must be http://127.0.0.1:<port> (Edge Scanner on this computer)."}
        with relay_lock:
            ctl["gen"] += 1
            gen = ctl["gen"]
        ok, why, version = await run_in_threadpool(probe, addr)
        if not ok:
            return {"ok": False, "error": why}
        with relay_lock:
            if ctl["gen"] != gen:               # a Disconnect or another Connect came while this one was checking
                return {"ok": False, "error": "Another Connect or Disconnect was clicked meanwhile. Nothing changed here."}
            ctl["manual_off"] = False
            old = watch.relay
            if old is not None:
                old.close()
            watch.relay = RelayClient(addr, watch.wanted, watch.on_tick, watch.on_gap)
            watch.relay.start()
            poller.store.set_setting(RELAY_SETTING, addr)
        return {"ok": True, "address": addr, "version": version}

    @app.post("/api/watch/settings")
    async def watch_settings(request: Request):
        guard(request)
        try:
            watch.save_settings(await request.json())
            return {"ok": True, "settings": watch.shown_settings(watch.shown_keys(hidden()))}
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    @app.post("/api/watch/mute")
    async def watch_mute(request: Request):
        """{"key": position key, "on": bool}: only a position the rules know can be muted."""
        guard(request)
        body = await request.json()
        key, on = body.get("key"), body.get("on")
        if not isinstance(key, str) or not isinstance(on, bool):
            raise HTTPException(400, "key and on are needed")
        keys = watch.engine.health()["keys"]
        if on and key not in [k for s, k in keys.items() if s not in (hidden() or set())]:
            raise HTTPException(400, "this position is not open any more")
        watch.mute(key, on)
        return {"ok": True, "settings": watch.shown_settings(watch.shown_keys(hidden()))}

    @app.post("/api/watch/test")
    async def watch_test(request: Request):
        """One test message to Telegram, on a click. Says what went wrong in plain words."""
        guard(request)
        if demo:
            return {"ok": False, "error": "Demo mode: nothing is sent."}
        if time.monotonic() - last_test["at"] < TEST_EVERY:
            return {"ok": False, "error": "A test was just sent. Wait a few seconds."}
        last_test["at"] = time.monotonic()
        ok, err = await run_in_threadpool(tg.send_now, "Edge Trader test message. Alerts will arrive here.")
        return {"ok": ok, "error": err}

    @app.get("/features/live.js", include_in_schema=False)
    def live_js():
        return FileResponse(STATIC / "live.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    return ["watch", "live"]


def _demo_feed(poller, watch) -> None:
    """Demo mode has no poller loop: feed the invented positions once a second so the strip shows."""
    import threading

    import random
    seeded: set[str] = set()

    def seed(sym: str, last: float) -> None:
        """Invented candles for the last three hours, ending near the invented last price."""
        rnd = random.Random(sym)
        t0 = int(time.time() // 60) * 60 - 180 * 60
        px, candles = last * (1 + rnd.uniform(-0.012, 0.012)), []
        for i in range(180):
            px += (last - px) * 0.02
            o = px
            c = o * (1 + rnd.uniform(-0.0012, 0.0012))
            candles.append({"datetime": (t0 + i * 60) * 1000, "open": o, "close": c, "high": max(o, c) * 1.0004,
                            "low": min(o, c) * 0.9996, "volume": rnd.randint(2000, 30000)})
            px = c
        watch.bars.history_done(sym, {"candles": candles})

    def loop():
        while True:
            try:
                st = poller.snapshot()
                now = time.time() * 1000
                quotes = {}
                for p in st.get("positions") or []:
                    q = p.get("quote") or {}
                    quotes[p["symbol"]] = {"realtime": True, "quote": {
                        "bidPrice": q.get("bid"), "askPrice": q.get("ask"), "lastPrice": q.get("last") or p.get("last"),
                        "bidSize": 300, "askSize": 500, "lastSize": 100, "totalVolume": 1_250_000,
                        "tradeTime": now, "quoteTime": now}}
                watch.on_poll(st, quotes, {"account": True, "orders": True, "quotes": True, "regular": True})
                for sym, q in quotes.items():
                    if sym not in seeded and watch.bars.view(sym)["held"] and q["quote"]["lastPrice"]:
                        seeded.add(sym)
                        seed(sym, float(q["quote"]["lastPrice"]))
            except Exception:
                pass
            time.sleep(1.0)

    threading.Thread(target=loop, name="watch-demo", daemon=True).start()
