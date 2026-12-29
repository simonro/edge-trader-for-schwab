"""The 2026-12-21 audit's findings, one test (or more) each. Fake Schwab only."""
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from companion import poller as poller_mod
from companion import trading
from companion.pnl import opening_inventory
from companion.poller import Poller
from companion.store import Store, _owner
from tests.test_pnl import D  # noqa: F401
from tests.test_spread_desk import (HI_P, LO_P, desk, filled_entry, open_spread, target_order,  # noqa: F401
                                    targeted_spread, closing_spread)
from tests.test_spread_stop import SHORT, T0, look, quotes, spread, w  # noqa: F401
from tests.test_trading import Broker, JsonResp, Resp, _leaf, _mu_oco, trader  # noqa: F401


def _quiet(tr, monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)
    monkeypatch.setattr(tr, "quote", lambda s, max_age=0: {"bid": 906.10, "ask": 906.30, "mark": 906.2})


# ---- 2: the data file never breaks an order ---------------------------------------------------------

class Locked:
    """A connection whose writes to `tables` fail like a locked file."""

    def __init__(self, con, tables):
        self._con, self.tables = con, tables

    def __getattr__(self, k):
        return getattr(self._con, k)

    def __enter__(self):
        return self._con.__enter__()

    def __exit__(self, *a):
        return self._con.__exit__(*a)

    def _check(self, sql):
        if any(f"into {t} " in sql for t in self.tables):
            raise sqlite3.OperationalError("database is locked")

    def execute(self, sql, *a):
        self._check(sql)
        return self._con.execute(sql, *a)

    def executemany(self, sql, *a):
        self._check(sql)
        return self._con.executemany(sql, *a)


def test_a_locked_file_after_the_send_still_rebuilds_the_stop(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_mu_oco()], fill_limits=True)
    trader.store._con = Locked(trader.store._con, ("requests", "actions", "companion_stops", "auto_be_orders"))
    r = trader.take_partial("MXR", 0.5, None, [], set(), mode="bid")
    assert r["ok"], r
    assert [o.get("orderType") or o["orderStrategyType"] for o in c.placed] == ["LIMIT", "OCO"]


def test_an_action_the_file_did_not_take_still_blocks_and_is_written_later(tmp_path):
    s = Store(tmp_path / "x.db")
    real = s._con
    s._con = Locked(real, ("actions",))
    s.log_action("close", "MXR", None, "UNKNOWN", "no answer")
    assert [a["status"] for a in s.actions_since("2000")] == ["UNKNOWN"]
    s._con = real
    s.log_action("partial", "ZZZ", 1, "FILLED")
    assert real.execute("select symbol from actions order by created").fetchall() == [("MXR",), ("ZZZ",)]
    assert len(s.actions_since("2000")) == 2


def test_an_open_outcome_the_file_never_took_survives_a_restart(tmp_path):
    p = tmp_path / "x.db"
    s = Store(p)
    s._con = Locked(s._con, ("actions",))
    s.log_action("close", "MXR", None, "UNKNOWN", "no answer")
    s._con._con.close()                                       # killed: nothing flushed
    n = Store(p)
    assert [(a["symbol"], a["status"]) for a in n.actions_since("2000")] == [("MXR", "UNKNOWN")]
    assert not (tmp_path / "x.db.late").exists()
    n.close()


def test_a_state_change_the_file_did_not_take_is_written_later_in_order(tmp_path):
    s = Store(tmp_path / "x.db")
    got, busy = [], [True]

    def put(v):
        if busy[0]:
            raise sqlite3.OperationalError("database is locked")
        got.append(v)
    s.keep_trying(put, 1)
    s.keep_trying(put, 2)
    s.flush_late()
    assert got == []
    busy[0] = False
    s.flush_late()
    assert got == [1, 2] and not s._late_states
    s.close()


def test_log_rows_do_not_hold_an_order_back_when_the_file_is_locked(tmp_path):
    s = Store(tmp_path / "x.db")
    other = sqlite3.connect(tmp_path / "x.db", isolation_level=None)
    other.execute("begin immediate")
    t = time.monotonic()
    for _ in range(3):
        s.log_request("orders", "a", True, 200, None)
        s.log_action("partial", "MXR", 1, "SENDING")
    assert time.monotonic() - t < 4
    other.execute("rollback")
    other.close()
    s.flush_late()
    assert s._con.execute("select count(*) from actions").fetchone()[0] == 3
    s.close()


def test_a_reader_never_blocks_a_write_and_the_owner_is_still_readable(tmp_path):
    p = tmp_path / "x.db"
    s = Store(p)
    s.set_setting("account_hash", "H1")
    r = sqlite3.connect(p)
    r.execute("begin")
    r.execute("select * from settings").fetchall()               # a long read by another program
    t = time.monotonic()
    s.log_request("place_order", "x", True, 201, None)
    s.log_action("close", "A", 1, "FILLED")
    assert time.monotonic() - t < 2 and not s._late_actions
    assert _owner(p)[0] == "H1"                                   # while running
    r.close()
    s.close()
    assert _owner(p)[0] == "H1"                                   # and after a clean stop


def test_snapshots_and_quotes_are_kept_only_when_they_say_something_new(tmp_path):
    s = Store(tmp_path / "x.db")

    def acct(qty, mv):
        return {"securitiesAccount": {"accountNumber": "1", "positions": [
            {"instrument": {"symbol": "A"}, "longQuantity": qty, "averagePrice": 5, "marketValue": mv}]}}
    for a in (acct(10, 1), acct(10, 2), acct(10, 3), acct(5, 3)):
        s.save_positions(a)
    assert s._con.execute("select count(*) from position_snapshots").fetchone()[0] == 2
    q = {"A": {"quote": {"bidPrice": 1, "askPrice": 2, "quoteTime": 7}}}
    s.save_quotes(q)
    s.save_quotes(q)
    s.save_quotes({"A": {"quote": {"bidPrice": 1.1, "askPrice": 2, "quoteTime": 8}}})
    assert s._con.execute("select count(*) from quotes").fetchone()[0] == 2


# ---- 5: a Keep working limit's final status never hides an unclear Close ----------------------------

def test_an_unclear_close_stays_blocked_after_a_keep_working_limit(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_mu_oco()], fill_limits=False)
    trader.take_partial("MXR", 0.5, None, [], set(), mode="bid", rest=True)
    real = c.place_order

    def lost(h, o):
        c.placed.append(o)
        c._kill_symbol_orders()
        raise TimeoutError("no answer")
    c.place_order = lost
    assert trader.close_position("MXR", [], set())["unresolved_close"]
    c.place_order = real
    n = len(c.placed)
    for r in (trader.move_stop("MXR", "913.00", [], set()), trader.close_position("MXR", [], set())):
        assert not r["ok"] and r["unresolved_close"], r
    assert len(c.placed) == n and trader.unresolved_symbols() == ["MXR"]


# ---- 6: a lone target is previewed and confirmed ----------------------------------------------------

def test_a_lone_target_schwab_would_refuse_is_not_sent(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_leaf(60, "LIMIT", 57, price=900.18)])
    c.preview_order = lambda h, o: JsonResp(200, {"orderValidationResult": {"rejects": [{"message": "oversold"}]}})
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "Nothing was sent" in r["error"] and "old target is still working" in r["error"], r
    assert c.placed == []


def test_a_lone_target_rejected_after_it_was_taken_in_is_not_called_set(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_leaf(60, "LIMIT", 57, price=900.18)])
    real = c.place_order

    def rejected(h, o):
        r = real(h, o)
        c._find(60)["status"] = "CANCELED"
        c.orders[int(r.headers["Location"].split("/")[-1])]["status"] = "REJECTED"
        return r
    c.place_order = rejected
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "REJECTED" in r["error"] and "NO target" in r["error"], r


@pytest.mark.parametrize("answer", [TimeoutError("x"), Resp(502, text="bad gateway")])
def test_a_lone_target_without_a_clear_answer_says_it_may_be_placed(trader, monkeypatch, answer):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([])

    def place(h, o):
        if isinstance(answer, Exception):
            raise answer
        return answer
    c.place_order = place
    r = trader.set_target("MXR", "898.00", None, [], set(), None)
    assert not r["ok"] and "MAY have been placed" in r["error"], r


# ---- 11: a moved stop never sells more than is held -------------------------------------------------

def test_a_moved_stop_is_cut_to_the_shares_held(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_mu_oco()], position=("MXR", -30.0, "EQUITY"))
    trader.move_stop("MXR", "912.00", [], set())
    assert c.replaced[0][1]["orderLegCollection"][0]["quantity"] == 30


def test_several_stops_over_the_shares_held_are_not_moved(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_leaf(61, "STOP", 30, stopPrice=913.23), _leaf(62, "STOP", 27, stopPrice=913.23)],
                                position=("MXR", -30.0, "EQUITY"))
    r = trader.move_stop("MXR", "912.00", [], set())
    assert not r["ok"] and "you hold 30" in r["error"] and not getattr(c, "replaced", [])


def test_two_stops_wait_for_the_one_a_filled_target_takes_with_it(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    a, b = _leaf(61, "STOP", 28, stopPrice=913.23), _leaf(62, "STOP", 29, stopPrice=913.23)
    c = trader._client = Broker([a, b], position=("MXR", -29.0, "EQUITY"))
    looks = []

    def nap(s):
        looks.append(s)
        a["status"] = "CANCELED"
    monkeypatch.setattr(trading.time, "sleep", nap)
    r = trader.move_stop("MXR", "912.00", [], set())
    assert looks and "you hold" not in str(r), r            # (the fake Schwab cannot replace a stop outside an OCO)
    assert [(o, x["orderLegCollection"][0]["quantity"]) for o, x in c.replaced] == [(62, 29)]


def test_auto_be_waits_instead_of_giving_up_when_the_stops_cover_too_much(trader, monkeypatch):
    _quiet(trader, monkeypatch)
    c = trader._client = Broker([_leaf(61, "STOP", 28, stopPrice=913.23), _leaf(62, "STOP", 29, stopPrice=913.23)],
                                position=("MXR", -29.0, "EQUITY"))
    with pytest.raises(trading.Unread):                  # auto_breakeven turns this into PENDING, a few times
        trader._move_stop_locked("MXR", trading.Decimal("912.00"), [], set(), only="SHORT", allowed={61, 62})
    assert not getattr(c, "replaced", [])


# ---- 3, 9, 10: spread closes ------------------------------------------------------------------------

def test_the_app_stop_price_is_capped_at_the_width_not_refused(desk, monkeypatch):
    sid = open_spread(desk)
    q = {HI_P: {"bid": 13.0, "ask": 17.6}, LO_P: {"bid": 12.1, "ask": 12.3}}          # natural 5.50 on a 5 wide
    base = desk.t.quote
    monkeypatch.setattr(desk.t, "quote", lambda s, max_age=1.0: {**base(s), **q[s]})
    assert str(desk._stop_price(sid, False)) == "5.00"
    assert not desk.close_plan(sid, "natural", fresh=True)["ok"]            # a click still gets the plain refusal


def test_closing_after_an_older_target_was_moved_goes_out(desk):
    sid = targeted_spread(desk)
    stale = dict(desk.t._client.orders[800])                                # the 30 s sweep still says WORKING
    desk.snapshot = lambda: [stale]
    c = desk.t._client
    c.account_orders = lambda *a, **k: JsonResp(200, [])
    assert desk.set_target({"spread_id": sid, "expected_limit": "0.50"})["ok"]
    c.orders[801] = target_order(oid=801, price=0.50)
    c.place_resp = Resp(201, {"Location": ".../orders/802"})
    r = desk.close({"spread_id": sid, "expected_limit": "1.20"})
    assert r["ok"] and r["order_id"] == 802, r


def test_a_foreign_working_order_is_said_before_the_target_is_cancelled(desk):
    sid = targeted_spread(desk)
    c = desk.t._client
    c.orders[900] = target_order(oid=900)
    r = desk.close({"spread_id": sid, "expected_limit": "1.20"})
    assert not r["ok"] and "900" in r["error"] and c.cancelled == [], r


def test_move_close_on_a_spread_whose_close_is_over_sends_nothing(desk):
    sid = open_spread(desk)
    n = len(desk.t._client.placed)
    r = desk.close({"spread_id": sid, "expected_limit": "1.20", "reprice": True, "qty": 1})
    assert not r["ok"] and "no longer working" in r["error"] and len(desk.t._client.placed) == n


# ---- 7, 8: the app stop's trigger -------------------------------------------------------------------

def _wide(sp=None):
    return {**(sp or spread()), "ticket": {"width": 2.5}}


def test_impossible_quotes_suspend_the_stop_wide_ones_do_not(w):
    st = look(w, quotes((9.0, 9.1), (4.2, 4.3), T0), T0, sp=_wide())        # mid 4.80 on a 2.5 wide spread
    assert st["status"] == "suspended" and "impossible" in st["detail"]
    st = look(w, quotes((5.0, 7.5), (3.9, 4.5), T0), T0, sp=_wide())        # gaps 3.10: a fast market, still watched
    assert st["status"] != "suspended"


def test_a_mid_a_little_over_the_width_still_fires(w):
    q = lambda t: quotes((6.70, 6.90), (4.10, 4.30), t)                     # mid 2.60, gaps 0.40: at max loss
    look(w, q(T0), T0, sp=_wide())
    assert look(w, q(T0 + 3), T0 + 3, sp=_wide())["status"] == "fired"


def test_quotes_that_move_every_12_seconds_still_confirm(w):
    for dt in range(0, 12, 3):                                             # looked at every 3 s, same quote
        w.watch(spread(), quotes((6.1, 6.2), (4.2, 4.3), T0).get, True, now=T0 + 1 + dt)
    st = w.watch(spread(), quotes((6.1, 6.2), (4.2, 4.3), T0 + 12).get, True, now=T0 + 13)
    assert st["status"] == "fired"


# ---- 14: a cancelled older stop is read again soon --------------------------------------------------

def test_an_action_on_a_symbol_with_older_orders_runs_the_sweep_early(tmp_path, monkeypatch):
    p = Poller(Store(tmp_path / "p.db"))

    class T:
        touched = {}
    p.trader = T()
    now = {"t": 1000.0}
    monkeypatch.setattr(poller_mod.time, "monotonic", lambda: now["t"])
    p.orders_sweep = {50: _mu_oco()}
    p._sweep_at = 995.0
    assert not p._sweep_due()
    T.touched = {"MXR": 1000.0}
    assert not p._sweep_due()                      # the action is still running
    now["t"] = 1003.5
    assert p._sweep_due()
    p._sweep_at = 1003.5
    assert not p._sweep_due()
    now["t"] = 1011.0
    assert p._sweep_due()
    p._sweep_at, T.touched = 995.0, {"ZZZ": 1000.0}     # a symbol with nothing older: no extra reads
    assert not p._sweep_due()


# ---- 15: old Auto B/E rows ---------------------------------------------------------------------------

def test_old_auto_be_rows_end_and_a_stuck_send_is_released(tmp_path, monkeypatch):
    s = Store(tmp_path / "p.db")
    for t in ("old", "new", "stuck"):
        s.add_auto_be(t, t.upper())
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with s._con:
        s._con.execute("update auto_be set created=? where ticket_id='old'", (old,))
    s.set_auto_be("stuck", "SENDING")
    p = Poller(s)
    p.trader = type("T", (), {"store": s})()
    monkeypatch.setattr(p, "_fresh", lambda n: False)
    p._auto_be({"positions": []})
    assert [s.auto_be(t)["state"] for t in ("old", "new", "stuck")] == ["SKIPPED", "PENDING", "FAILED"]
    busy, waiting = s.pending_duties()
    assert busy == [] and waiting == ["NEW: Auto B/E at +1R"]
    s.set_auto_be("new", "SENDING")                # a move of THIS run is never taken for a stuck one
    p._auto_be({"positions": []})
    assert s.auto_be("new")["state"] == "SENDING"


# ---- 16: a carried position closed before the app started --------------------------------------------

def _fill(day, qty, i, sym="AKMX"):
    from companion.pnl import Fill
    import dataclasses
    kw = {"symbol": sym, "underlying": sym, "asset_type": "EQUITY", "multiplier": 1.0, "qty": float(qty), "price": 10.0,
          "time": datetime(day.year, day.month, day.day, 15, i, tzinfo=timezone.utc), "day": day, "id": str(i)}
    names = {f.name for f in dataclasses.fields(Fill)}
    for f in dataclasses.fields(Fill):
        if f.name not in kw and f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            kw[f.name] = 0.0
    return Fill(**{k: v for k, v in kw.items() if k in names})


def test_a_carried_position_closed_before_the_start_needs_no_opening_lot():
    y, t = date(2026, 10, 19), date(2026, 10, 20)
    assert opening_inventory([_fill(y, 100, 1), _fill(t, -100, 2)], {}, t) == {}
    assert opening_inventory([_fill(y, 100, 1), _fill(t, -60, 2), _fill(t, -40, 3), _fill(t, 50, 4)], {}, t) == {}
    # Not that: the account's own "yesterday" wins, and a different size today proves nothing.
    assert opening_inventory([_fill(y, 100, 1), _fill(t, -100, 2)], {"AKMX": (200.0, None)}, t)["AKMX"].qty == 100
    assert opening_inventory([_fill(y, 100, 1), _fill(t, -30, 2)], {}, t)["AKMX"].qty == -100


# ---- the page: what a script can hold still ----------------------------------------------------------

def test_a_moved_close_never_closes_more_than_the_old_one_had_left(desk):
    sid = open_spread(desk, n=3)
    assert desk.close({"spread_id": sid, "expected_limit": "1.20", "qty": 2})["ok"]
    part = filled_entry(1, oid=800, status="WORKING", qty=2)         # 1 of the 2 filled: 2 still held, 1 left to close
    part["orderLegCollection"][0]["instruction"] = "BUY_TO_CLOSE"
    desk.t._client.orders[800] = part
    desk.t._client.positions = {HI_P: -2, LO_P: 2}
    desk.t._client.place_resp = Resp(201, {"Location": ".../orders/801"})
    r = desk.close({"spread_id": sid, "expected_limit": "1.25", "reprice": True, "qty": 2})
    assert r["ok"] and r["qty"] == 1 and desk.t._client.cancelled == [800]


def test_typed_share_counts_and_amounts():
    """"1,000" was read as 1 share. A box is read whole or refused, never cut at the comma or the point."""
    import json
    import re
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    html = (Path(__file__).resolve().parent.parent / "companion" / "static" / "index.html").read_text(encoding="utf-8")
    fns = "\n".join(re.search(rf"^const {n} = .*$", html, re.M).group(0) for n in ("intOf", "numOf"))
    js = fns + """
const I = ["100", " 1,000 ", "12,345,678", "1.5", "10,00", "1,0000", "-5", "", "1e3", null].map(intOf);
const N = ["250", "1,000.50", ".5", "1,5", ".", "", "-1", "abc"].map(numOf);
console.log(JSON.stringify([I, N]));"""
    got = json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout)
    assert got == [[100, 1000, 12345678] + [None] * 7, [250, 1000.5, 0.5] + [None] * 5]


# ---- scripts/cleanup_db.py ----------------------------------------------------------------------------

def _cleanup():
    import importlib.util
    from pathlib import Path
    p = Path(__file__).resolve().parent.parent / "scripts" / "cleanup_db.py"
    spec = importlib.util.spec_from_file_location("cleanup_db", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_cleanup_keeps_the_old_file_and_everything_that_matters(tmp_path, capsys, monkeypatch):
    import json
    m, p = _cleanup(), tmp_path / "companion.db"
    monkeypatch.setenv("COMPANION_PORT", "1")                  # nothing answers there
    s = Store(p)
    s.set_setting("account_hash", "H1")
    s.log_action("close", "A", 1, "FILLED")
    con = s._con
    t0 = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    acct = lambda q, mv: json.dumps({"securitiesAccount": {"accountNumber": "12345678", "positions": [
        {"instrument": {"symbol": "A"}, "longQuantity": q, "averagePrice": 5, "marketValue": mv}]}})
    with con:
        for i in range(200):                                   # one every 3 s, the size changes at 100
            con.execute("insert into position_snapshots values (?,?,?)",
                        ((t0 + timedelta(seconds=3 * i)).isoformat(), str(i), acct(10 if i < 100 else 4, i)))
        for i in range(50):
            con.execute("insert into quotes values (?,?,?,?,?,?,?,?)", (str(i), "A", 1 + i // 25, 2, 1, 1, 5, "7"))
        for ep, ok in (("quotes", 1), ("quotes", 0), ("place_order", 1), ("cancel_order", 1), ("orders_today", 1)):
            con.execute("insert into requests values (?,?,?,?,?,?)", (ep, "a", "b", ok, 200, None))
    assert m.main(["--db", str(p), "--apply"]) == 1 and "in use" in capsys.readouterr().out
    s.close()
    before = p.read_bytes()
    assert m.main(["--db", str(p)]) == 0 and p.read_bytes() == before          # a dry run changes nothing
    assert m.main(["--db", str(p), "--apply"]) == 0
    old = list(tmp_path.glob("companion.db.before-cleanup-*"))
    assert len(old) == 1 and sorted(x.name for x in tmp_path.glob("companion*.db")) == ["companion.db"]
    assert sqlite3.connect(old[0]).execute("select count(*) from position_snapshots").fetchone()[0] == 200
    n = Store(p)
    count = lambda t: n._con.execute(f"select count(*) from {t}").fetchone()[0]
    assert (count("position_snapshots"), count("quotes"), count("requests"), count("actions")) == (3, 2, 3, 1)
    assert n.get_setting("account_hash") == "H1" and _owner(p) == ("H1", "12345678")
    n.close()
