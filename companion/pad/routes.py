"""The pad's endpoints and page script, registered by the app only when this package exists.

Nothing here places, changes or cancels an order. /api/pad/plan only builds the ticket request of
an entry button and runs the ticket's own planner on it; the page then sends it through the
ticket's own submit (armed, regular hours, price lock, one ticket id per intent).
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .presets import clean_layout, entry_request, starter, submit_mismatch

STATIC = Path(__file__).resolve().parent / "static"
SETTING = "pad_layout"
MAX_BYTES = 40_000
REPEAT_S = 2.5          # the same button + symbol is not sent twice within this time, from any window


def register(app, trader, guard, bump, demo: bool = False) -> list[str]:
    """Add the pad endpoints; returns the page scripts the dashboard should load. bump() tells
    every open window that a saved preference changed."""

    def load() -> dict:
        try:
            raw = trader.store.get_setting(SETTING)
            return clean_layout(json.loads(raw)) if raw else starter()
        except (ValueError, TypeError):
            return starter()                      # a stored layout this version cannot read

    def with_rev(layout: dict) -> dict:
        # The page sends this back with a press: a button pressed on an older layout is refused.
        return {**layout, "rev": hashlib.sha1(json.dumps(layout, sort_keys=True).encode()).hexdigest()[:12]}

    @app.get("/features/pad.js", include_in_schema=False)
    def pad_js():
        return FileResponse(STATIC / "pad.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/api/pad/layout")
    def pad_layout():
        return with_rev(load())

    @app.post("/api/pad/check")
    async def pad_check(request: Request):
        """Validate a layout without saving it (Import): the page only ever shows a checked layout."""
        guard(request)
        try:
            return clean_layout(await request.json())
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])

    @app.get("/api/pad/starter")
    def pad_starter():
        return starter()

    @app.post("/api/pad/layout")
    async def pad_layout_set(request: Request):
        guard(request)
        try:
            layout = clean_layout(await request.json())
        except ValueError as e:
            raise HTTPException(400, str(e)[:300])
        text = json.dumps(layout)
        if len(text) > MAX_BYTES:
            raise HTTPException(400, "the layout is too large")
        trader.store.set_setting(SETTING, text)
        bump()
        return with_rev(layout)

    @app.post("/api/pad/plan")
    async def pad_plan(request: Request):
        """{"button_id", "symbol", "stop"}: the button comes from the SAVED layout, never from the
        request. Returns the ticket request and its plan (what the page shows, then submits)."""
        guard(request)
        try:
            body = await request.json()
            layout = with_rev(load())
            if body.get("rev") != layout["rev"]:
                raise ValueError("the pad layout changed in another window: it was reloaded, press again")
            button = next((b for b in layout["buttons"] if b["id"] == body.get("button_id")), None)
            if not button:
                raise ValueError("this button is no longer in the saved layout: reload the pad")
            if button.get("hidden"):
                raise ValueError("this button is hidden in the saved layout: show it in the editor first")
            sym = str(body.get("symbol") or "").strip().upper()
            if not sym or len(sym) > 10:
                raise ValueError("type a stock symbol in the pad")
            q = await run_in_threadpool(trader.quote, sym, 1.0)
            req = entry_request(button, sym, body.get("stop"), q)
            plan = (await run_in_threadpool(trader.make_plan, req, False, q)).as_dict()
            return {"ok": plan["ok"], "errors": plan["errors"], "req": req, "plan": plan, "button": button,
                    "rev": layout["rev"], "name": q.get("name")}
        except ValueError as e:
            return {"ok": False, "errors": [str(e)[:300]]}
        except Exception as e:
            return {"ok": False, "errors": [f"{e}"[:300]]}

    # ---- the server's own check of a pad submission (called by /api/ticket/submit) ----------------
    # A body with "pad": {"rev", "button_id", "stop_box"} came from a pad button. It is sent only if the
    # saved layout is still that version, the button is still there, the order is what the button says,
    # and the same button did not just send for the same symbol (two windows, a double press).
    # held[(button, symbol)] = {"tok", "busy", "at"}. check() takes the pair under a lock before the order
    # goes to a worker thread, so two windows cannot both pass. While that submit is in flight ("busy")
    # nothing else gets the pair, however long it takes (it ends only in done(), which the submit route always calls); done() then starts the cooldown (an order went
    # out, or may have) or frees the pair (nothing went out). Only the request that took it can end it.
    held: dict[tuple, dict] = {}
    lock = threading.Lock()

    def check(body: dict) -> str | None:
        pad = body.get("pad")
        if not isinstance(pad, dict):
            return "Bad pad data. Nothing was sent."
        layout = with_rev(load())
        if pad.get("rev") != layout["rev"]:
            return "The pad layout changed since this order was shown. Nothing was sent: press the button again."
        button = next((b for b in layout["buttons"] if b["id"] == pad.get("button_id")), None)
        if not button:
            return "This button is no longer in the saved pad layout. Nothing was sent."
        if button.get("hidden"):
            return "This button is hidden in the saved pad layout. Nothing was sent."
        err = submit_mismatch(button, body, pad.get("stop_box"))
        if err:
            return f"{err[0].upper()}{err[1:]}. Nothing was sent."
        key, now = (button["id"], str(body.get("symbol") or "").upper()), time.monotonic()
        with lock:
            for k in [k for k, v in held.items() if not v["busy"] and now - v["at"] > 60]:   # a busy hold never expires
                held.pop(k, None)
            h = held.get(key)
            if h and h["busy"]:
                return "This pad button is already sending for this symbol. Nothing more was sent."
            if h and now - h["at"] < REPEAT_S:
                return f"The same pad button sent for this symbol less than {REPEAT_S:g} s ago. Nothing was sent."
            tok = uuid.uuid4().hex
            held[key] = {"tok": tok, "busy": True, "at": now}
            pad["_tok"] = tok                         # this request owns the pair until done()
        return None

    def done(body: dict, went_out: bool) -> None:
        """After the submit: start the cooldown when an order went out (or may have), free the pair otherwise."""
        pad = body.get("pad") if isinstance(body.get("pad"), dict) else {}
        key = (pad.get("button_id"), str(body.get("symbol") or "").upper())
        with lock:
            h = held.get(key)
            if h and h["tok"] == pad.get("_tok"):
                if went_out:
                    held[key] = {"tok": h["tok"], "busy": False, "at": time.monotonic()}
                else:
                    held.pop(key, None)

    app.state.pad_check, app.state.pad_done = check, done
    return ["pad"]
