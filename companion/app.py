"""FastAPI server: serves the dashboard, the cached state, and the order ticket.

    python -m companion            (http://127.0.0.1:8770)

GET endpoints never call Schwab per request (cached state), except the ticket's plan quote.
POST endpoints (ticket) require the X-Companion header and a same-origin request, so another
web page open in the browser cannot place orders through this server.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import __version__, schwab
from .bracket import price_offset
from .poller import Poller
from .trading import OCC_RE, Trader, quote_fields
from .view import private_view

log = logging.getLogger("companion.app")
STATIC = Path(__file__).resolve().parent / "static"
PORT = int(os.environ.get("COMPANION_PORT", "8770"))
ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
DEMO = os.environ.get("EDGE_TRADER_DEMO") == "1"     # synthetic data, no Schwab, no orders
PRIVATE = os.environ.get("EDGE_TRADER_PRIVATE") == "1"   # hide carried positions and account value


class DemoPoller:
    """Stands in for the poller in demo mode: synthetic state, never touches Schwab."""

    def __init__(self):
        from .store import Store
        self.store = Store(Path(__file__).resolve().parent.parent / "data" / "demo.db")
        self.terminal, self.orders_today, self.trader = set(), {}, None

    def snapshot(self) -> dict:
        from .demo import demo_state
        from .max_loss import configured_limit, today_et
        st = demo_state()
        if self.trader is not None:
            lim = configured_limit()
            st["trading"] = {**self.trader.status(), "market_open": True, "max_loss_paused": "demo mode" if lim else None}
            if lim is not None:
                self.trader.max_loss.evaluate(st, lim, today_et(), global_pause="demo mode")
        return st

    def start(self): pass
    def stop(self): pass
    def _merged_orders(self): return []
    def order_snapshot(self): return []
    def note_external_request(self, retry_after=None): pass
    def cooldown_left(self): return 0.0


def _account_store():
    """The data file of the account in force (SCHWAB_ACCOUNT, else the header pick, else the first)."""
    from .store import DB, Store, db_for, seed_settings
    sel = schwab.configured_account()
    try:
        path = db_for(sel, "" if schwab.account_pinned() else schwab.saved_choice().get("last4", ""))
        if path != DB:
            seed_settings(path, DB)      # first use of this account's file: the user's own settings come along
        return Store(path), None
    except Exception as e:               # never guess a file: run with nothing stored and say why
        logging.getLogger("companion").exception("account data file")
        return Store(Path(":memory:")), f"account data file: {e}"


if DEMO:
    poller = DemoPoller()
else:
    _store, _store_err = _account_store()
    poller = Poller(_store)
    if _store_err:
        poller._fatal_account_error = True     # never connects: nothing is read, stored or sent
        poller.status = _store_err
trader = Trader(poller.store)
poller.trader = trader
trader.on_request = poller.note_external_request
trader.cooldown_left = poller.cooldown_left
if DEMO:      # the ticket plans on invented quotes and an invented option chain; nothing reaches Schwab
    from . import demo as _demo
    trader.quote, trader.expirations, trader.chain = _demo.demo_quote, _demo.demo_expirations, _demo.demo_chain


@asynccontextmanager
async def lifespan(_app: FastAPI):
    trader.arm(False, reason="startup")   # arming never survives a restart
    poller.start()
    if not DEMO:
        import threading
        from . import update_check
        threading.Thread(target=lambda: UPDATE.update({"info": update_check.check()}), daemon=True).start()
    yield
    poller.stop()
    for fn in getattr(app.state, "on_stop", []):      # optional features say goodbye (watch: "alerts are off")
        try:
            fn()
        except Exception:
            logging.getLogger("companion").exception("shutdown hook failed")


app = FastAPI(title="Edge Trader for Schwab", lifespan=lifespan, docs_url=None, redoc_url=None)
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


@app.middleware("http")
async def only_local_host(request: Request, call_next):
    """A page on another domain that resolves to 127.0.0.1 (DNS rebinding) sends its own Host
    header: refuse it, so no other site can read positions or balances."""
    if request.headers.get("host") not in HOSTS:
        return JSONResponse({"error": "unexpected host"}, status_code=403)
    if DEMO and request.method == "POST" and (request.url.path.startswith("/api/position/")
                                              or request.url.path in ("/api/ticket/submit", "/api/ticket/cancel",
                                                                      "/api/ticket/cancel_entries", "/api/ticket/arm", "/api/ticket/protect",
                                                                      "/api/ticket/preview", "/api/max_loss/dismiss")):
        return JSONResponse({"ok": False, "error": "Demo mode: no orders and no Schwab calls."})
    return await call_next(request)


def _account_token() -> str:
    """Names the account this process serves, without its number: a hash of the account's hashValue,
    or "none" before the account is known. Every window sends it back; a window still showing another
    account (it has not reloaded since a switch) is refused, so nothing it sends can reach this account."""
    import hashlib
    h = getattr(poller, "account_hash", None)
    return hashlib.sha256(h.encode()).hexdigest()[:16] if h else "none"


def _guard(request: Request) -> None:
    if request.headers.get("x-companion") != "1":
        raise HTTPException(403, "missing X-Companion header")
    tok = request.headers.get("x-edge-account")
    if (tok or os.environ.get("EDGE_ACCOUNT_TOKEN_OPTIONAL") != "1") and tok != _account_token():
        raise HTTPException(409, "This window shows another account or an older start of the app: reload it. Nothing was sent.")
    origin = request.headers.get("origin")
    if origin and origin not in ORIGINS:
        raise HTTPException(403, "cross-origin request refused")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


LOGIN_PROC = None


@app.post("/api/auth/login")
def auth_login(request: Request):
    """Open the Schwab sign-in (companion.login --reauth) in its own console window, on Simon's click.
    A fixed command, nothing from the request is passed on. The new tokens go to the shared tokens.db,
    which the running poller and the Scanner both read. Never opens a streamer."""
    global LOGIN_PROC
    _guard(request)
    if DEMO:
        return {"ok": False, "error": "Demo mode: no Schwab sign-in."}
    if LOGIN_PROC is not None and LOGIN_PROC.poll() is None:
        return {"ok": False, "error": "The sign-in window is already open."}
    import subprocess
    import sys
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        exe = exe.with_name("python.exe")          # the windowless server needs a console for the prompt
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    try:
        LOGIN_PROC = subprocess.Popen([str(exe), "-m", "companion.login", "--reauth", "--pause"],
                                      cwd=str(Path(__file__).resolve().parent.parent), creationflags=flags)
    except OSError as exc:
        return {"ok": False, "error": f"Could not open the sign-in window: {exc}"}
    return {"ok": True, "message": "Sign-in window opened. Approve in the browser, then paste the address there."}


@app.get("/cockpit.js", include_in_schema=False)
def cockpit_js():
    """The Cockpit layout (a switch in the header; Classic stays the default)."""
    return FileResponse(STATIC / "cockpit.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})


@app.get("/cockpit.css", include_in_schema=False)
def cockpit_css():
    return FileResponse(STATIC / "cockpit.css", media_type="text/css", headers={"Cache-Control": "no-store"})


ICON = Path(__file__).resolve().parent.parent / "assets" / "companion.ico"


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Same candlestick icon as the desktop shortcut, so the tab is easy to spot."""
    return FileResponse(ICON, media_type="image/x-icon", headers={"Cache-Control": "max-age=86400"})


@app.get("/icon.png", include_in_schema=False)
def icon_png():
    return FileResponse(ICON.with_name("companion-64.png"), media_type="image/png",
                        headers={"Cache-Control": "max-age=86400"})


@app.get("/brand.png", include_in_schema=False)
def brand_png():
    return FileResponse(ICON.with_name("tape-to-edge-mark.png"), media_type="image/png",
                        headers={"Cache-Control": "max-age=86400"})


# Shared by the main page and the floating windows (they run in different browsers, so
# localStorage is not shared): the selected position and the UI preferences (partial mode, offsets).
UI = {"sel": None, "sel_seq": 0, "prefs_rev": 0}
UPDATE: dict = {"info": None}        # a newer release on GitHub, if any (notify only)


@app.get("/api/state")
def state():
    snap = poller.snapshot()
    if PRIVATE:
        snap = private_view(snap)
    return JSONResponse({**snap, "ui": UI, "update": UPDATE["info"], "demo": DEMO, "acct_token": _account_token(),
                         "version": __version__, "features": FEATURES}, headers={"Cache-Control": "no-store"})


# ---- account menu (Simon, 2026-12-21): pick one of the login's accounts; the app restarts on it ----
SWITCH = {"busy": False}


def _row_id(account_hash: str) -> str:
    import hashlib
    return hashlib.sha256(("row:" + account_hash).encode()).hexdigest()[:12]


def _menu() -> dict:
    accts = [] if (DEMO or PRIVATE) else [a for a in (getattr(poller, "linked", None) or [])
                                           if isinstance(a, dict) and a.get("hashValue")]
    cur = getattr(poller, "account_hash", None)
    rows = [{"id": _row_id(a["hashValue"]), "label": schwab.mask_account(str(a.get("accountNumber") or "")),
             "current": a["hashValue"] == cur} for a in accts]
    picked = bool(schwab.saved_choice()) and not schwab.account_pinned() and not (DEMO or PRIVATE)
    fatal = bool(getattr(poller, "_fatal_account_error", False))
    return {"accounts": rows, "pinned": schwab.account_pinned(), "switching": SWITCH["busy"], "picked": picked,
            "fatal": fatal and not PRIVATE, "status": (getattr(poller, "status", "") or "") if fatal and not PRIVATE else "",
            "can_switch": len(rows) > 1 and not schwab.account_pinned() and not (DEMO or PRIVATE)}


@app.get("/api/account")
def account_menu():
    return _menu()


def _switch(body: dict, clear: bool = False) -> dict:
    """Runs in a worker thread (it waits on the order lock). On the user's click only."""
    if DEMO or PRIVATE:
        return {"ok": False, "error": "Not available in demo or private mode."}
    if schwab.account_pinned():
        return {"ok": False, "error": "SCHWAB_ACCOUNT in .env picks the account. Remove that line to use this menu."}
    if SWITCH["busy"]:
        return {"ok": False, "error": "A switch is already under way."}
    a, label = None, "the first account"
    if not clear:
        accts = [x for x in (getattr(poller, "linked", None) or []) if isinstance(x, dict) and x.get("hashValue")]
        a = next((x for x in accts if _row_id(x["hashValue"]) == body.get("id")), None)
        if a is None:
            return {"ok": False, "error": "That account is not in the list any more. Reload the page."}
        label = schwab.mask_account(str(a.get("accountNumber") or ""))
        if a["hashValue"] == getattr(poller, "account_hash", None):
            return {"ok": False, "error": f"Already on {label}."}
    elif not schwab.saved_choice():
        return {"ok": False, "error": "No account is picked here."}
    if not trader._send_lock.acquire(timeout=5):
        return {"ok": False, "error": "An order action is running. Try again in a few seconds."}
    handed = False
    try:
        busy, waiting = poller.store.pending_duties()
        unres = trader.unresolved_symbols()
        busy += [f"{s}: close / partial / add with no final answer yet" for s in unres]
        busy += [f"{c['symbol']}: max-loss close needs check" for c in trader.max_loss.alerts(set(unres))]
        if busy:
            return {"ok": False, "error": "Not now, the app is in the middle of this for the current account: "
                    + "; ".join(busy) + ". Nothing changed."}
        from .max_loss import configured_limit, fmt_dollars
        lim = configured_limit()
        if lim:
            for p in (poller.snapshot().get("positions") or []):
                if (p.get("max_loss") or {}).get("state") in ("ARMED", "PAUSED"):
                    waiting.append(f"{p['symbol']}: max-loss guard ({fmt_dollars(lim)})")
        if waiting and not body.get("confirm_pending"):
            return {"ok": False, "needs_confirm": True, "pending": waiting,
                    "error": "While the app runs on the other account, it stops doing this for the current one: "
                    + "; ".join(waiting) + "."}
        SWITCH["busy"] = True
        if a is not None:
            from .store import db_for, seed_settings
            num = str(a.get("accountNumber") or "").replace("-", "")
            last4 = num[-4:] if len(num) >= 4 and num[-4:].isdigit() else ""
            target = db_for(a["hashValue"], last4)
            if target != poller.store.path:
                seed_settings(target, poller.store.path, a["hashValue"], last4)
        if trader.armed:
            trader.arm(False, f"account switch to {label}")
        if a is not None:
            schwab.save_choice(a["hashValue"], last4)
        else:
            schwab.clear_choice()
        poller.stop()
        log.warning("account switch to %s: restarting", label)
        threading.Thread(target=_restart, name="account-restart", daemon=True).start()   # keeps the lock: no sends
        handed = True
        return {"ok": True, "label": label, "message": f"Switching to {label}: the app restarts, back in a few seconds."}
    except Exception as e:
        log.exception("account switch failed")
        return {"ok": False, "error": f"Could not switch ({type(e).__name__}: {e}). The pick was not changed."[:300]}
    finally:
        if not handed:
            SWITCH["busy"] = False
            trader._send_lock.release()


@app.post("/api/account/switch")
async def account_switch(request: Request):
    """Switch to another account of the same login. Holds the order lock to the end (nothing can be sent),
    refuses while the app is mid-way through something for this account, names what it stops doing for it,
    disarms, saves the pick, starts that account's own data file, then restarts the whole app so nothing of
    the old account stays in memory; every window still on the old account is refused until it reloads."""
    _guard(request)
    body = await request.json()
    return await run_in_threadpool(_switch, body if isinstance(body, dict) else {})


@app.post("/api/account/clear")
async def account_clear(request: Request):
    """Forget the header pick (back to the first linked account) and restart: the way out when the picked
    account is no longer in the login."""
    _guard(request)
    body = await request.json()
    return await run_in_threadpool(_switch, body if isinstance(body, dict) else {}, True)


def _restart() -> None:
    """Start the app again in a fresh process (same command), then end this one. Windows: a detached copy
    that waits for the port, then this process exits. Elsewhere: exec in place (same process id, same
    terminal, Ctrl+C still works)."""
    time.sleep(0.8)                      # let the answer reach the page
    for fn in getattr(app.state, "on_stop", []):     # what a clean shutdown says (Watch: "alerts are off")
        try:
            fn()
        except Exception:
            log.exception("shutdown hook failed")
    args = [sys.executable, *[f"-X{k}" if v is True else f"-X{k}={v}" for k, v in sys._xoptions.items()],
            "-m", "companion", *sys.argv[1:]]
    os.environ["EDGE_RESTART_WAIT"] = "1"
    root = str(Path(__file__).resolve().parent.parent)
    try:
        if os.name == "nt":
            base = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            for flags in (base | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), base):
                try:          # out of a job that kills its children when the parent ends, where allowed
                    subprocess.Popen(args, cwd=root, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    break
                except OSError:
                    if flags == base:
                        raise
            logging.shutdown()
            os._exit(0)
        os.chdir(root)
        logging.shutdown()
        os.execv(sys.executable, args)
    except Exception:
        log.exception("restart failed: start the app again by hand")
        os._exit(1)


@app.post("/api/ui/select")
async def ui_select(request: Request):
    _guard(request)
    sym = (await request.json()).get("symbol")
    UI["sel"] = str(sym)[:40] if sym else None
    UI["sel_seq"] += 1
    return UI


@app.get("/api/ui/prefs")
def ui_prefs_get():
    try:
        return json.loads(trader.store.get_setting("ui_prefs") or "{}")
    except ValueError:
        return {}


@app.post("/api/ui/prefs")
async def ui_prefs_set(request: Request):
    _guard(request)
    body = await request.json()
    prefs = {}
    if "partMode" in body:
        if body["partMode"] not in ("mid", "market", "ask", "bid", "bidplus", "askminus"):
            raise HTTPException(400, "partMode must be mid, market, ask, bid, bidplus or askminus")
        prefs["partMode"] = body["partMode"]
    if "partOf" in body:
        if body["partOf"] not in ("left", "original"):
            raise HTTPException(400, "partOf must be left or original")
        prefs["partOf"] = body["partOf"]
    if "offsets" in body:
        # Ask / Bid price offsets in dollars per row type: stocks, whole cents, within a dollar.
        v = body["offsets"]
        ok = isinstance(v, dict) and set(v) == {"ticket", "partial", "add"} and all(
            isinstance(r, dict) and set(r) == {"ask", "bid"} and all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and price_offset(x)[1] is None
                for x in r.values()) for r in v.values())
        if not ok:
            raise HTTPException(400, "offsets must be ticket / partial / add with ask and bid in whole cents within 1.00")
        prefs["offsets"] = {row: {m: round(float(x), 2) for m, x in r.items()} for row, r in v.items()}
    if "riskChoices" in body:
        try:
            vals = [round(float(v), 2) for v in body["riskChoices"]][:4]
        except (TypeError, ValueError):
            raise HTTPException(400, "risk amounts must be numbers")
        if len(vals) != 4 or any(not (0 < v <= 100000) for v in vals):
            raise HTTPException(400, "four risk amounts above $0")
        prefs["riskChoices"] = vals
    if "hiddenSyms" in body:
        # Carried positions left out of the lists (display only).
        v = body["hiddenSyms"]
        if not isinstance(v, list) or len(v) > 200 or not all(isinstance(s, str) and 0 < len(s) <= 40 for s in v):
            raise HTTPException(400, "hiddenSyms must be a short list of symbols")
        prefs["hiddenSyms"] = sorted(set(v))
    if "nostopOk" in body:
        # Cockpit: positions Simon holds without a stop on purpose ("SYM|SIDE|QTY" -> when). A new
        # size or side is a new key, so the alarm comes back by itself.
        v = body["nostopOk"]
        if not isinstance(v, dict) or len(v) > 200 or not all(
                isinstance(k, str) and len(k) <= 80 and isinstance(t, str) and len(t) <= 40 for k, t in v.items()):
            raise HTTPException(400, "nostopOk must be a small map of strings")
        prefs["nostopOk"] = v
    cur = ui_prefs_get()
    for old in ("hotkeys", "hotkeysOn"):          # main-page shortcuts were removed: keys live in the pad layout
        cur.pop(old, None)
    cur.update(prefs)
    trader.store.set_setting("ui_prefs", json.dumps(cur))
    UI["prefs_rev"] += 1
    return cur


@app.post("/api/floating/open")
async def floating_open(request: Request):
    """Open a floating Entry or Manage window (a separate windowless process)."""
    _guard(request)
    body = await request.json()
    kind = body.get("kind")
    if kind not in ("entry", "manage", "pad", "charts", "chart") or (kind == "pad" and "pad" not in FEATURES) or (
            kind in ("charts", "chart") and "charts" not in FEATURES):
        raise HTTPException(400, "kind must be entry, manage, pad or chart")
    if kind == "charts" and not getattr(app.state, "chart_windows", False):
        raise HTTPException(400, "Charts windows are switched off in this version")
    args = [kind]
    if kind == "charts":
        # Up to four Charts windows, each with its own layout and its own place on screen.
        win = body.get("win", 1)
        if isinstance(win, bool) or win not in (1, 2, 3, 4):
            raise HTTPException(400, "a Charts window is numbered 1 to 4")
        args.append(str(win))
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    subprocess.Popen([str(pyw if pyw.exists() else exe), "-m", "companion.floating", *args],
                     cwd=str(Path(__file__).resolve().parent.parent))
    return {"ok": True}


@app.post("/api/ticket/plan")
async def ticket_plan(request: Request):
    _guard(request)
    try:
        req = await request.json()
        out = (await run_in_threadpool(trader.make_plan, req)).as_dict()
        q = trader.quote(req["symbol"], max_age=5.0)   # cache hit from make_plan: no extra call
        out.update({"name": q.get("name"), "last": q.get("last"), "change_pct": q.get("change_pct")})
        return out
    except Exception as e:
        return JSONResponse({"ok": False, "errors": [f"{e}"[:300]]}, status_code=200)


LOOKUPS: dict[str, float] = {}       # symbol -> when a ticket or the Pad last looked it up (monotonic)
LOOKUP_KEEP = 30.0                   # seconds a looked-up symbol stays in the batched quote read
# Only a plain stock, ETF or index symbol joins the read that every position's quote depends on.
LOOKUP_RE = re.compile(r"^(?:[A-Z]{1,5}(?:[./][A-Z]{1,2})?|\$[A-Z]{1,6}(?:\.[A-Z]{1,2})?)$")
BATCH_FRESH = 4.0                    # seconds: an older batched quote is not used for a lookup
EXTRA_QUOTES: list = []              # optional packages add () -> symbols for the batched quote read
# Symbols typed in a ticket or the Pad lately: the charts read their candles ahead, so the chart of a
# position is already full when the position opens (otherwise its first history read waits behind the
# entry's own order traffic). A few symbols, a few minutes.
WARM: dict[str, float] = {}
WARM_KEEP = 600.0
WARM_MAX = 4


def _warm_symbols() -> list[str]:
    now = time.monotonic()
    for s in [s for s, t in list(WARM.items()) if now - t > WARM_KEEP]:
        WARM.pop(s, None)
    return [s for s, _ in sorted(list(WARM.items()), key=lambda x: -x[1])[:WARM_MAX]]


def _extra_quote_symbols() -> list[str]:
    """Symbols added to the poller's one batched quote read: what the charts show, then recent lookups."""
    now = time.monotonic()
    for s in [s for s, t in list(LOOKUPS.items()) if now - t > LOOKUP_KEEP]:     # a request may add one meanwhile
        LOOKUPS.pop(s, None)
    out: list[str] = []
    for fn in EXTRA_QUOTES:
        out += list(fn())
    return list(dict.fromkeys([*out, *list(LOOKUPS)]))


def _batched_quote(sym: str):
    """(the symbol's entry of the poller's last quote read, its age in seconds), or (None, None).
    Only a read that was really sent, asked for this symbol and is under BATCH_FRESH old counts: with
    nothing to quote the poller sends no request and still holds its last, old answer."""
    read = getattr(poller, "quotes_read", None)
    entry = (getattr(poller, "quotes", None) or {}).get(sym)
    if not read or sym not in read[1] or not isinstance(entry, dict) or not entry.get("quote"):
        return None, None
    age = time.monotonic() - read[0]
    return (entry, round(age, 1)) if 0 <= age <= BATCH_FRESH else (None, None)


if not DEMO:
    poller.extra_quotes = _extra_quote_symbols


@app.post("/api/ticket/lookup")
async def ticket_lookup(request: Request):
    """Company name and last price, so you can confirm the symbol before anything else."""
    _guard(request)
    sym = str((await request.json()).get("symbol") or "").strip().upper()
    if not sym or (len(sym) > 10 and not OCC_RE.match(sym)):      # a stock, or an OCC option symbol
        return {"found": False, "symbol": sym}
    if LOOKUP_RE.match(sym):
        # A symbol looked up again and again (a ticket or the Pad with the focus asks every 5 s) joins
        # the poller's one batched quote read, and this answer then comes from that read: no request
        # of its own. Only this display lookup: a plan, a submit and every order action read fresh.
        LOOKUPS[sym] = time.monotonic()
        WARM[sym] = time.monotonic()
        entry, age = _batched_quote(sym)
        if entry is not None:
            return {**quote_fields(sym, entry), "quote_age_s": age}
    try:
        return await run_in_threadpool(trader.quote, sym, 2.0)
    except Exception as e:
        return {"found": False, "symbol": sym, "error": f"{e}"[:200]}


@app.post("/api/ticket/expirations")
async def ticket_expirations(request: Request):
    """Option mode: the expiry dates of an underlying (cached 5 minutes)."""
    _guard(request)
    und = str((await request.json()).get("underlying") or "")
    try:
        return {"ok": True, "underlying": und.strip().upper(),
                "expirations": await run_in_threadpool(trader.expirations, und)}
    except Exception as e:
        return {"ok": False, "error": f"{e}"[:200]}


@app.post("/api/ticket/chain")
async def ticket_chain(request: Request):
    """Option mode: the strikes of one expiry around the money, calls or puts."""
    _guard(request)
    body = await request.json()
    try:
        out = await run_in_threadpool(trader.chain, str(body.get("underlying") or ""),
                                      str(body.get("expiration") or ""), str(body.get("put_call") or ""),
                                      body.get("strikes") or 16)
        return {"ok": True, **out}
    except Exception as e:
        return {"ok": False, "error": f"{e}"[:200]}


@app.post("/api/ticket/preview")
async def ticket_preview(request: Request):
    _guard(request)
    return await run_in_threadpool(trader.preview, await request.json())


# Order actions call Schwab and wait on it; they run in worker threads so the dashboard
# (/api/state) keeps updating while a close or cancel is in flight.

@app.post("/api/ticket/submit")
async def ticket_submit(request: Request):
    _guard(request)
    body = await request.json()
    # A pad button's order: the pad package checks it against the SAVED button before it is sent. A ticket
    # id the store already knows is a question about an order that went out ("Ask again"): it skips the
    # check and gets the recorded answer from trader.submit, which never sends a known ticket twice.
    from_pad = isinstance(body, dict) and "pad" in body
    known = from_pad and bool(trader.store.get_ticket(str(body.get("ticket_id") or "")))
    if from_pad and not known:
        check = getattr(app.state, "pad_check", None)
        err = check(body) if check else "The pad is not part of this build. Nothing was sent."
        if err:
            return {"ok": False, "error": err}
    try:
        r = await run_in_threadpool(trader.submit, body, poller.order_snapshot(), set(poller.terminal))
    except BaseException:
        if from_pad and not known:
            app.state.pad_done(body, True)        # unclear: keep the button + symbol held
        raise
    if from_pad and not known:
        app.state.pad_done(body, isinstance(r, dict) and bool(r.get("ok") or r.get("status") in ("UNKNOWN", "SENDING")))
    return r


@app.post("/api/ticket/cancel")
async def ticket_cancel(request: Request):
    """Cancel one unfilled entry. No arming needed: cancelling an entry only removes risk."""
    _guard(request)
    return await run_in_threadpool(trader.cancel_entry, int((await request.json()).get("order_id")))


@app.post("/api/ticket/cancel_entries")
async def ticket_cancel_entries(request: Request):
    _guard(request)
    tops = [o for o in poller._merged_orders() if o.get("orderId") not in poller.terminal]
    return await run_in_threadpool(trader.cancel_all_entries, tops)


@app.post("/api/position/cancel_orders")
async def position_cancel_orders(request: Request):
    """Cancel every working order for one symbol (entries, stops, targets); the position stays."""
    _guard(request)
    sym = str((await request.json()).get("symbol") or "")
    return await run_in_threadpool(trader.cancel_symbol_orders, sym, poller.order_snapshot(),
                                   set(poller.terminal))


@app.post("/api/ticket/protect")
async def ticket_protect(request: Request):
    """Protect fill: cancel the unfilled rest of a partly filled bracket entry, then one exit OCO on the
    filled shares (Schwab keeps a bracket's exits waiting until the entry fills completely). No arming:
    it only cancels an entry and sets exits."""
    _guard(request)
    body = await request.json()
    # What the confirm showed (filled, stop, target): the server refuses if the entry changed since.
    return await run_in_threadpool(trader.protect_fill, int(body.get("order_id")), poller.order_snapshot(),
                                   set(poller.terminal), body.get("expect") or "missing")


@app.post("/api/position/close")
async def position_close(request: Request):
    """One market order for the whole position; Schwab cancels its stop/target as it enters."""
    _guard(request)
    body = await request.json()
    sym = str(body.get("symbol") or "")
    return await run_in_threadpool(trader.close_position, sym, poller.order_snapshot(),
                                   set(poller.terminal), body.get("confirm_leg") is True)


def expect_mismatch(pos: dict | None, expect, kind: str) -> str | None:
    """A stop or target move sent from a chart carries what the line was dragged on: the position
    (side, open time, size) and the price the line had. None when the dashboard's position still is
    exactly that, else the sentence the page shows; nothing is sent then. This only ever refuses."""
    if not isinstance(expect, dict) or expect.get("kind") != kind:
        return "Nothing sent: the chart's request could not be read."
    if pos is None:
        return "Nothing sent: this position is not open any more."
    if not pos.get("opened") or pos.get("opened") != expect.get("opened") or pos.get("side") != expect.get("side"):
        return "Nothing sent: this is not the position the line was dragged on."
    try:
        qty, was = float(expect.get("qty")), float(expect.get("from"))
    except (TypeError, ValueError):
        return "Nothing sent: the chart's request could not be read."
    if not (math.isfinite(qty) and math.isfinite(was)):
        return "Nothing sent: the chart's request could not be read."
    if abs(abs(float(pos.get("qty") or 0)) - qty) > 1e-9:
        return "Nothing sent: the position's size changed since the line was dragged."
    if pos.get("trail"):
        return "Nothing sent: this position has a trailing stop. Change it in the workbench."
    targets = pos.get("targets_all") or []
    if expect["kind"] == "stop":
        now = pos.get("stop_price")
    else:
        if len(targets) != 1:
            return "Nothing sent: the chart only moves a single target. Use the workbench."
        now = targets[0].get("price")
    if now is None or abs(float(now) - was) > 1e-9:
        return f"Nothing sent: the {expect['kind']} is not at {was:g} any more."
    return None


def _position(sym: str) -> dict | None:
    return next((p for p in (poller.snapshot().get("positions") or []) if p["symbol"] == sym), None)


@app.post("/api/position/move_stop")
async def position_move_stop(request: Request):
    """Move the position's stop(s) to a price, or to break-even with {"be": true}. "expect" (a move
    dragged on a chart): refused unless the position and its stop still are what the chart showed."""
    _guard(request)
    body = await request.json()
    sym = str(body.get("symbol") or "").upper().strip()
    price = body.get("stop")
    expect = body.get("expect") if "expect" in body else None
    if "expect" in body:
        why = expect_mismatch(_position(sym), expect, "stop")
        if why or body.get("be"):
            return {"ok": False, "symbol": sym, "error": why or "Nothing sent: the chart's request could not be read."}
    if body.get("be"):
        pos = next((p for p in (poller.snapshot().get("positions") or []) if p["symbol"] == sym), None)
        price = ((pos.get("r") or {}).get("entry") or pos.get("avg_price")) if pos else None
        if not price:
            return {"ok": False, "symbol": sym, "error": "No entry price known for break-even."}
    try:
        float(price)
    except (TypeError, ValueError):
        return {"ok": False, "symbol": sym, "error": "Enter a stop price."}
    # expect goes on to the trader, which checks it again on its own fresh read of the position and orders.
    return await run_in_threadpool(trader.move_stop, sym, price, poller.order_snapshot(), set(poller.terminal), expect,
                                   body.get("exit_tif"))


@app.post("/api/position/exit_tif")
async def position_exit_tif(request: Request):
    """Re-send the position's stop and target at the same prices as one Day or GTC exit (stocks).
    "expect" is what the page showed ({"qty", "stop", "targets"}): a difference sends nothing."""
    _guard(request)
    body = await request.json()
    return await run_in_threadpool(trader.set_exit_tif, str(body.get("symbol") or ""), body.get("tif"),
                                   poller.order_snapshot(), set(poller.terminal), body.get("expect") or "missing")


@app.post("/api/position/partial")
async def position_partial(request: Request):
    """Take part of the position (pct 0-1 or a share count), mid or market, then rebuild the
    stop and target on the rest."""
    _guard(request)
    body = await request.json()
    sym = str(body.get("symbol") or "").upper().strip()
    pos = next((p for p in (poller.snapshot().get("positions") or []) if p["symbol"] == sym), None)
    prior = ((pos or {}).get("trail") or {}).get("level")
    of = body.get("of", "left")
    if of not in ("left", "original"):
        return {"ok": False, "symbol": sym, "error": "A percent is of what is left or of the original. Nothing sent."}
    # The original size is the server's own; the page only says what its button showed.
    original = ({"size": (pos or {}).get("original_qty"), "side": (pos or {}).get("side"), "n": body.get("n"), "closes": body.get("closes") is True}
                if of == "original" else None)
    return await run_in_threadpool(trader.take_partial, sym, body.get("pct"), body.get("shares"),
                                   poller.order_snapshot(), set(poller.terminal), body.get("mode") or "mid", prior,
                                   body.get("confirm_leg") is True, _trail_choice(body), (pos or {}).get("trail"),
                                   body.get("offset"), body.get("only_part") is True, body.get("rest") is True, original)


@app.post("/api/position/add")
async def position_add(request: Request):
    """Add shares to an open stock position ({"shares": n, "mode": mid|market|ask|bid,
    "stop_mode": price|risk}), then one exit OCO for the whole new size. An entry: needs arming."""
    _guard(request)
    body = await request.json()
    sym = str(body.get("symbol") or "").upper().strip()
    pos = next((p for p in (poller.snapshot().get("positions") or []) if p["symbol"] == sym), None)
    return await run_in_threadpool(trader.add_shares, sym, body.get("shares"), body.get("mode") or "mid",
                                   body.get("stop_mode") or "price", poller.order_snapshot(), set(poller.terminal),
                                   (pos or {}).get("opened"), body.get("offset"))


@app.post("/api/position/set_target")
async def position_set_target(request: Request):
    """One target for the whole position at {"price": x} or {"r": n} (frozen R), paired with
    the current stop in one OCO."""
    _guard(request)
    body = await request.json()
    sym = str(body.get("symbol") or "").upper().strip()
    r = body.get("r")
    # R only from the ticket that opened THIS position (the row's Live R basis), never an older one.
    pos = next((p for p in (poller.snapshot().get("positions") or []) if p["symbol"] == sym), None)
    if "expect" in body:
        # A target dragged on a chart: refused unless the position and its target still are what the
        # chart showed, and never by R (a dragged line is a price).
        why = expect_mismatch(pos, body.get("expect"), "target")
        if why or r:
            return {"ok": False, "symbol": sym, "error": why or "Nothing sent: the chart's request could not be read."}
    return await run_in_threadpool(trader.set_target, sym, body.get("price"), float(r) if r else None,
                                   poller.order_snapshot(), set(poller.terminal), pos and pos.get("r"),
                                   ((pos or {}).get("trail") or {}).get("level"), _trail_choice(body),
                                   (pos or {}).get("trail"), body.get("expect") if "expect" in body else None,
                                   body.get("exit_tif"))


@app.post("/api/position/exits")
async def position_exits(request: Request):
    """One stop + one target for the whole position as one OCO ({"stop", "target"}; a blank one keeps the
    working price). With one exit already working the answer is needs_swap and nothing is sent; the page asks,
    then sends that back as "swap": the old exit is cancelled and confirmed gone before the pair goes in."""
    _guard(request)
    body = await request.json()
    return await run_in_threadpool(trader.set_exits, str(body.get("symbol") or ""), body.get("stop"), body.get("target"),
                                   poller.order_snapshot(), set(poller.terminal), body.get("exit_tif"),
                                   (body.get("swap") or "unreadable") if "swap" in body else None)


def _trail_choice(body: dict) -> dict | None:
    """A rebuild of a trailing stop asks first: "restart" or "fixed", for the trailing order and the
    level the user was shown (sent back as trail_order / trail_reached)."""
    c = body.get("trail_choice")
    if c not in ("restart", "fixed"):
        return None
    return {"choice": c, "order": body.get("trail_order"), "reached": body.get("trail_reached")}


@app.post("/api/position/trail")
async def position_trail(request: Request):
    """Replace the exits with the kept target + a Schwab trailing stop: {"unit": "R"|"$"|"%",
    "value": n, "basis": "MARK"}. R uses the frozen basis of the ticket that opened this position."""
    _guard(request)
    body = await request.json()
    sym = str(body.get("symbol") or "").upper().strip()
    pos = next((p for p in (poller.snapshot().get("positions") or []) if p["symbol"] == sym), None)
    return await run_in_threadpool(trader.set_trail, sym, body.get("unit") or "R", body.get("value"),
                                   body.get("basis") or "MARK", poller.order_snapshot(), set(poller.terminal),
                                   pos and pos.get("r"), ((pos or {}).get("trail") or {}).get("level"),
                                   body.get("exit_tif"))


# Optional features (companion/journal, companion/spreads; a build may leave a feature out) add their own
# endpoints and name the page scripts the dashboard loads for them. The spreads go last: every other
# /features/<name>.js route must come before the spreads' /features/{name}.js.
try:
    from .journal import routes as _journal_routes
except ImportError:
    _journal_routes = None
try:
    from .spreads import routes as _feature_routes
except ImportError:
    _feature_routes = None
try:
    from .pad import routes as _pad_routes
except ImportError:
    _pad_routes = None
try:
    from .watch import routes as _watch_routes
except ImportError:
    _watch_routes = None
try:
    from .charts import routes as _charts_routes
except ImportError:
    _charts_routes = None



def _bump_prefs() -> None:
    UI["prefs_rev"] += 1


FEATURES = (_journal_routes.register(app, poller.store, _guard, demo=DEMO) if _journal_routes else []) + (
    _pad_routes.register(app, trader, _guard, _bump_prefs, demo=DEMO) if _pad_routes else []) + (
    _watch_routes.register(app, poller, _guard, private=PRIVATE, demo=DEMO) if _watch_routes else []) + (
    _charts_routes.register(app, poller, _guard, EXTRA_QUOTES, demo=DEMO, warm=_warm_symbols) if _charts_routes else []) + (
    _feature_routes.register(app, trader, poller, _guard, demo=DEMO) if _feature_routes else [])


@app.post("/api/position/resolve_close")
async def position_resolve_close(request: Request):
    _guard(request)
    trader.resolve_close(str((await request.json()).get("symbol") or ""))
    return {"ok": True}


@app.post("/api/max_loss/dismiss")
async def max_loss_dismiss(request: Request):
    _guard(request)
    key = str((await request.json()).get("key") or "")
    ok = await run_in_threadpool(trader.max_loss.dismiss, key)
    return {"ok": ok}


@app.post("/api/ticket/arm")
async def ticket_arm(request: Request):
    _guard(request)
    trader.arm(bool((await request.json()).get("armed")), reason="dashboard click")
    return trader.status()


@app.post("/api/ticket/resolve")
async def ticket_resolve(request: Request):
    _guard(request)
    trader.resolve(str((await request.json()).get("ticket_id")))
    return trader.status()


LOG = Path(__file__).resolve().parent.parent / "data" / "companion.log"


def main() -> None:
    import sys
    import uvicorn
    # The launcher runs us windowless (pythonw: no console to close by accident), so all output,
    # including any crash traceback, goes to data/companion.log.
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(LOG, "a", encoding="utf-8", buffering=1)
        handlers = [logging.StreamHandler(sys.stderr)]               # already the log file
    else:
        handlers = [logging.FileHandler(LOG, encoding="utf-8"), logging.StreamHandler(sys.stderr)]
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("companion").info("Edge Trader %s starting (pid %s)%s", __version__, os.getpid(),
                                        " in DEMO mode" if DEMO else "")
    if os.environ.pop("EDGE_RESTART_WAIT", None):
        import socket
        for _ in range(60):              # after an account switch: the old process may still hold the port
            with socket.socket() as sk:
                if os.name != "nt":      # TIME_WAIT from the old process must not count as "in use"
                    sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sk.bind(("127.0.0.1", PORT))
                    break
                except OSError:
                    time.sleep(0.5)
    # One process, no reload: exactly one poller.
    uvicorn.run(app, host="127.0.0.1", port=PORT, workers=1, log_level="warning")
