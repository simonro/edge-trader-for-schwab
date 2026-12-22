"""The charts endpoints and page scripts, registered by the app only when this package exists.

Nothing here places, changes or cancels an order, and nothing here calls Schwab: the feed serves
candles the poller already read. Needs the watch package (its candle store and its Scanner relay).
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response

from .layouts import SOLO
from .service import LINK_SOURCES, Charts

STATIC = Path(__file__).resolve().parent / "static"
STOCK_TYPES = {"EQUITY", "COLLECTIVE_INVESTMENT"}
MAX_BODY = 60_000


def register(app, poller, guard, extra_quotes: list, demo: bool = False, windows: bool | None = None,
             warm=None) -> list[str]:
    """Add the charts endpoints; returns the page scripts the dashboard should load. extra_quotes: the
    app's list of () -> symbols for the poller's one batched quote read.

    windows: the floating Charts windows (a grid of charts, symbols that are not held, following cells).
    TABLED by Simon on 2026-11-23, the day they were built: off unless EDGE_CHART_WINDOWS=1 is set. Off
    means the only chart is the one of the selected stock position on the main page (with its
    timeframes, studies and drawn levels), no window can be opened, and no window's requests are served."""
    watch = getattr(app.state, "watch", None)
    if watch is None:
        return []                                   # no candle store: no charts
    if windows is None:
        windows = os.environ.get("EDGE_CHART_WINDOWS") == "1"
    app.state.chart_windows = windows

    def only_main(win) -> None:
        if not windows and win not in SOLO:
            raise HTTPException(400, "Charts windows are switched off in this version")
    charts = Charts(watch, poller.store, hours=lambda: getattr(poller, "hours", None))
    watch.chart_symbols = charts.symbols
    # warm(): symbols typed in a ticket or the Pad lately. Their candles are read ahead (kept in the
    # candle store, no quotes, no relay), so a new position's chart does not start empty.
    watch.chart_keep = (lambda: [*charts.kept(), *warm()]) if warm else charts.kept
    watch.chart_quotes = charts.on_quotes
    def held() -> set[str]:
        return {p.get("symbol") for p in (poller.snapshot().get("positions") or [])
                if p.get("asset_type") in STOCK_TYPES and p.get("symbol")}

    if demo:
        _demo_feed(charts, held, lambda: poller.snapshot().get("positions") or [])
    else:
        extra_quotes.append(charts.symbols)
        poller.watch_history = (charts.history_want, charts.history_done)
        poller.watch_history_first = charts.history_first
    app.state.charts = charts

    async def body_of(request: Request) -> dict:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(400, "the request is too large")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "unreadable request")
        if not isinstance(body, dict):
            raise HTTPException(400, "unreadable request")
        return body

    def js(name: str, cache: str = "no-store"):
        return FileResponse(STATIC / name, media_type="text/javascript", headers={"Cache-Control": cache})

    @app.get("/features/charts.js", include_in_schema=False)
    def charts_js():
        # The page script is told in its first line whether the Charts windows are on.
        text = (STATIC / "charts.js").read_text(encoding="utf-8")
        return Response(f"window.EDGE_CHART_WINDOWS = {'true' if windows else 'false'};\n{text}",
                        media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/charts/chartcell.js", include_in_schema=False)
    def chartcell_js():
        return js("chartcell.js")

    @app.get("/charts/lightweight-charts.js", include_in_schema=False)
    def charts_lib():
        """TradingView Lightweight Charts 5.2.1 (Apache 2.0), served from this computer: no CDN."""
        return js("lightweight-charts.js", "max-age=86400")

    @app.post("/api/charts/feed")
    async def charts_feed(request: Request):
        """What one window's cells show: candles, study lines, labels and drawn levels. Also tells
        the server which symbols are on screen (they expire 30 s after the last feed)."""
        guard(request)
        body = await body_of(request)
        only_main(body.get("win"))
        try:
            # Calculated on a worker thread: a whole chart is real work, and the server must keep
            # answering order clicks and the dashboard meanwhile.
            out = await run_in_threadpool(charts.feed, body, held())
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])
        out["demo"] = demo
        return JSONResponse(out, headers={"Cache-Control": "no-store"})

    @app.post("/api/charts/active")
    async def charts_active(request: Request):
        """{"symbol", "source"}: the symbol the user acted on last. Following cells show it."""
        guard(request)
        body = await body_of(request)
        # Without the Charts windows only the symbol link says it: a symbol typed in the Chart window or
        # in the Pad (Simon, 2026-11-26). A symbol on a chart and in a box: never an order.
        if body.get("source") not in LINK_SOURCES:
            only_main("")
        try:
            return charts.set_active(body.get("symbol"), body.get("source"))
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    @app.get("/api/charts/active")
    def charts_active_get():
        """The symbol link: what the Chart window and the Pad last said. Read by those two windows."""
        return JSONResponse(charts.link(), headers={"Cache-Control": "no-store"})

    @app.post("/api/charts/stop")
    async def charts_stop(request: Request):
        """{"symbol", "price" or null, "source": "chart" | "pad" | "ticket"}: the stop price of the symbol
        link. A chart says a double-clicked price (a proposal); the Pad and the main ticket say what their
        stop box holds. Nothing is sent."""
        guard(request)
        body = await body_of(request)
        try:
            return charts.set_stop(body.get("symbol"), body.get("price"), body.get("source"))
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    @app.post("/api/charts/levels")
    async def charts_levels(request: Request):
        """{"op": "add" | "move" | "delete", "symbol", "id", "price"}: one drawn level. A mark on a
        chart: never an order, never an alert."""
        guard(request)
        body = await body_of(request)
        try:
            return charts.level(body.get("op"), body.get("symbol"), body.get("id"), body.get("price"))
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    @app.get("/api/charts/layout")
    def charts_layout(win: str = "main"):
        only_main(win)
        try:
            return charts.layout(win)
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    @app.post("/api/charts/layout")
    async def charts_layout_set(request: Request):
        guard(request)
        body = await body_of(request)
        only_main(body.get("win"))
        try:
            return charts.save_layout(body.get("win"), body.get("layout"))
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    return ["charts"]


def _demo_feed(charts: Charts, held, rows=lambda: []) -> None:
    """Demo mode has no poller: invent candles and quotes for every chart symbol, so the charts can
    be tried without a Schwab login. Nothing leaves this computer. held(): the demo positions, which
    the watch demo already gives a price (one invented price per symbol, never two)."""
    import random
    import threading
    from datetime import date, timedelta

    from .agg import day_time, et_minute

    state: dict[str, dict] = {}

    def base_price(sym: str) -> float:
        return 20.0 + (sum(ord(ch) * (i + 3) for i, ch in enumerate(sym)) % 4800) / 10.0

    def seed_days(sym: str, last: float) -> None:
        """Invented daily candles that end near the symbol's price."""
        rnd = random.Random(sym + "D")
        steps = []
        d0 = date.fromtimestamp(time.time()) - timedelta(days=430)
        for i in range(430):
            d = d0 + timedelta(days=i)
            if d.weekday() < 5:
                steps.append((d, 1 + rnd.uniform(-0.022, 0.0235)))
        px = last
        for _, k in steps:
            px /= k                                 # walk backwards so the last close lands on the price
        days = []
        for d, k in steps:
            o, c = px, px * k
            days.append({"datetime": (day_time(d) + 6 * 3600) * 1000, "open": o, "close": c, "high": max(o, c) * 1.006,
                         "low": min(o, c) * 0.994, "volume": rnd.randint(8_000_000, 60_000_000)})
            px = c
        charts.daily.done(sym, {"candles": days})

    def seed_minutes(sym: str) -> dict:
        rnd = random.Random(sym)
        now = time.time()
        px = base_price(sym)
        candles, t = [], int(now // 60) * 60 - 6 * 86400
        while t < int(now // 60) * 60:
            day, m = et_minute(t)
            if (day + 3) % 7 < 5 and 240 <= m < 1200:           # day 0 was a Thursday
                regular = 570 <= m < 960
                o = px
                c = o * (1 + rnd.uniform(-0.0011, 0.00112) * (1.0 if regular else 0.5))
                vol = rnd.randint(20_000, 160_000) if regular else rnd.randint(0, 6_000)
                if vol:
                    candles.append({"datetime": t * 1000, "open": o, "close": c, "high": max(o, c) * 1.0004,
                                    "low": min(o, c) * 0.9996, "volume": vol})
                px = c
            t += 60
        charts.bars.history_done(sym, {"candles": candles})
        return {"px": px, "vol": 1_500_000.0, "open": px, "high": px, "low": px, "rnd": rnd}

    def last_price(sym: str) -> float:
        snap = charts.bars.snapshot(sym)
        if sym in state:
            return state[sym]["px"]
        return snap["real"][-1]["c"] if snap and snap["real"] else base_price(sym)

    def loop():
        while True:
            try:
                quotes = {}
                now_ms = time.time() * 1000
                positions = held()
                for sym in charts.symbols():
                    snap = charts.bars.snapshot(sym)
                    if snap is None:
                        continue                    # the candle store takes it at the watch demo's next round
                    # Stand in for Schwab's history: the built candles of finished minutes become candles.
                    done = [c for c in snap["built"] if c["t"] + 60 <= time.time()]
                    if done:
                        charts.bars.history_done(sym, {"candles": [
                            {"datetime": c["t"] * 1000, "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"],
                             "volume": c["v"]} for c in done]})
                    if sym in positions:
                        state.pop(sym, None)
                        # A demo position: the watch demo feeds its candles; the chart's quote line gets
                        # the same invented quote (same price and day volume, so no candle changes).
                        p = next((p for p in rows() if p.get("symbol") == sym), {})
                        q = p.get("quote") or {}
                        last = q.get("last") or p.get("last")
                        if last:
                            quotes[sym] = {"realtime": True, "quote": {
                                "bidPrice": q.get("bid"), "askPrice": q.get("ask"), "lastPrice": last,
                                "totalVolume": 1_250_000, "tradeTime": now_ms, "quoteTime": now_ms}}
                        continue
                    if sym not in state:
                        state[sym] = seed_minutes(sym)
                    s = state[sym]
                    s["px"] *= 1 + s["rnd"].uniform(-0.0006, 0.00061)
                    s["vol"] += s["rnd"].randint(100, 4000)
                    s["high"], s["low"] = max(s["high"], s["px"]), min(s["low"], s["px"])
                    px = round(s["px"], 2)
                    quotes[sym] = {"realtime": True, "quote": {
                        "bidPrice": round(px - 0.01, 2), "askPrice": round(px + 0.01, 2), "lastPrice": px,
                        "totalVolume": s["vol"], "tradeTime": now_ms, "quoteTime": now_ms,
                        "openPrice": round(s["open"], 2), "highPrice": round(s["high"], 2), "lowPrice": round(s["low"], 2)}}
                for sym in charts.daily.pending():
                    seed_days(sym, last_price(sym))
                if quotes:
                    charts.on_quotes(quotes, {"quotes": True})
                for gone in [k for k in state if k not in quotes]:
                    del state[gone]
            except Exception:
                import logging
                logging.getLogger("companion.charts").exception("demo feed failed")
            time.sleep(1.0)

    threading.Thread(target=loop, name="charts-demo", daemon=True).start()
