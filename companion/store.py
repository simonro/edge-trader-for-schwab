"""Local SQLite record of everything the companion sees (data/companion.db).

v1 only displays; v2 coaching needs history, so we keep evidence now:
- transactions and orders by their broker ids, with a new version row whenever
  the payload changes (corrections, status changes) instead of overwriting;
- position snapshots when a position changes (symbol, quantity, average price), else every 5 minutes;
- quotes for open / ordered symbols whenever they changed (price path for sampled MFE/MAE later);
- one row per API request of an action, and per FAILED request of the poller.
The file runs in WAL mode: a program reading it never makes a write here wait.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("companion.store")

DATA = Path(__file__).resolve().parent.parent / "data"
DB = DATA / "companion.db"
# Settings that belong to the user, not to an account: a new account's file starts with them (Pad layout,
# chart layouts, Watch, UI). Everything else (account binding, arming, tickets, journal picks) stays per account.
SHARED_SETTINGS_SKIP = ("account_hash", "account_last4", "journal", "trading_", "journal_overrides", "chart_closes")


def _owner(path: Path) -> tuple[str, str] | None:
    """(account hash, account number or last 4) a data file belongs to, read without changing it;
    None when it is not bound to an account yet. Raises sqlite3.Error when it cannot be read."""
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        row = con.execute("select value from settings where key='account_hash'").fetchone()
        l4 = con.execute("select value from settings where key='account_last4'").fetchone()
        try:
            snap = con.execute("select payload from position_snapshots order by rowid desc limit 1").fetchone()
        except sqlite3.Error:
            snap = None
    finally:
        con.close()
    num = ""
    if snap:
        try:
            num = str((json.loads(snap[0]).get("securitiesAccount") or {}).get("accountNumber") or "")
        except ValueError:
            num = ""
    num = num.replace("-", "").strip() or (l4[0] if l4 else "")
    return (row[0], num) if row else None


def _matches(selector: str, owner: tuple[str, str]) -> bool:
    h, num = owner
    digits = selector.replace("-", "")
    return selector == h or (digits.isdigit() and bool(num) and (
        num == digits or (len(digits) == 4 and num.endswith(digits))
        or (len(num) == 4 and digits.endswith(num))))       # only the last 4 known (no snapshot yet)


def db_for(selector: str, last4: str = "") -> Path:
    """The data file of one account. No selector (the first linked account): data/companion.db, as before.
    Otherwise the file already bound to that account, found by reading every data/companion*.db (so the same
    account always gets the same file however it was picked, and existing installs keep their history);
    none: a new data/companion-<last 4>.db, with -2, -3 ... when that name is taken by another account.
    A data file that cannot be read refuses (RuntimeError) instead of risking a second file for one account."""
    sel = (selector or "").strip()
    if not sel:
        return DB
    files = ([DB] if DB.exists() else []) + sorted(p for p in DATA.glob("companion-*.db") if p != DB)
    unreadable, hits = [], []
    for p in files:
        try:
            own = _owner(p)
        except sqlite3.Error:
            unreadable.append(p.name)
            continue
        if own and _matches(sel, own):
            hits.append(p)
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise RuntimeError(f"several data files match this account ({', '.join(p.name for p in hits)}): "
                           "keep one, move the others (with their -wal and -shm files) out of data/")
    if unreadable:
        raise RuntimeError(f"cannot read {', '.join(unreadable)}: close any program that has it open, then start again")
    digits = sel.replace("-", "")
    key = last4 if (last4 or "").isdigit() and len(last4) == 4 else (digits[-4:] if digits.isdigit() else "")
    key = key or "".join(ch for ch in sel if ch.isalnum())[:12]
    path, n = DATA / f"companion-{key}.db", 2
    try:
        if path.exists() and _owner(path) is None:    # not bound to any account yet: it was made for this one
            return path
    except sqlite3.Error:
        pass
    while path.exists():                      # taken by another account (it did not match above)
        path, n = DATA / f"companion-{key}-{n}.db", n + 1
    return path


def seed_settings(new: Path, source: Path = DB, account_hash: str = "", last4: str = "") -> None:
    """A new account file starts with the user's own settings from the file in use before (never the
    account's): copied once, only into a file that does not exist yet, built aside and then renamed so a
    failure never leaves a half-made file."""
    if new.exists() or not source.exists() or new == source:
        return
    src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
    try:
        rows = src.execute("select key, value from settings").fetchall()
    finally:
        src.close()
    keep = [(k, v) for k, v in rows if not any(k == p or (p.endswith("_") and k.startswith(p)) for p in SHARED_SETTINGS_SKIP)]
    tmp = new.with_name(new.name + ".new")
    tmp.unlink(missing_ok=True)
    st = Store(tmp)
    for k, v in keep:
        st.set_setting(k, v)
    if account_hash:            # made for this account: bound now, so the restart finds it (db_for)
        st.set_setting("account_hash", account_hash)
        if (last4 or "").isdigit() and len(last4) == 4:
            st.set_setting("account_last4", last4)
    st.close()
    os.replace(tmp, new)

SCHEMA = """
create table if not exists transactions (
    activity_id integer primary key, time text, order_id integer,
    hash text, payload text, first_seen text, last_seen text);
create table if not exists transaction_versions (
    activity_id integer, seen_at text, hash text, payload text);
create table if not exists orders (
    order_id integer primary key, entered text, status text,
    hash text, payload text, first_seen text, last_seen text);
create table if not exists order_versions (
    order_id integer, seen_at text, status text, hash text, payload text);
create table if not exists position_snapshots (
    seen_at text, hash text, payload text);
create table if not exists quotes (
    seen_at text, symbol text, bid real, ask real, last real, mark real,
    volume real, quote_time text);
create table if not exists requests (
    endpoint text, started text, ended text, ok integer, http integer, error text);
create table if not exists prev_session (
    day text, symbol text, qty real, basis real, seen_at text, primary key (day, symbol));
create table if not exists tickets (
    ticket_id text primary key, created text, symbol text, side text, qty integer,
    limit_price text, stop text, target text, risk real, status text, order_id integer,
    detail text, request text, updated text);
create table if not exists settings (key text primary key, value text);
create table if not exists actions (
    created text, kind text, symbol text, order_id integer, status text, detail text);
create table if not exists auto_be (
    ticket_id text primary key, symbol text, state text, created text, updated text, detail text);
create table if not exists auto_be_orders (
    ticket_id text, order_id integer, created text, primary key (ticket_id, order_id));
create table if not exists rest_rebuild (
    order_id integer primary key, symbol text, side text, n real, size_before real, stop text, target text,
    tif text, state text, created text, updated text, detail text);
create table if not exists companion_stops (symbol text, stop text, order_id integer, created text);
create table if not exists ticket_r_stop (ticket_id text primary key, stop text, created text);
create table if not exists r_resets (symbol text, side text, opened text, entry real, stop real, created text);
create table if not exists watch_alerts (
    id integer primary key autoincrement, at real, key text, rule text, symbol text, text text,
    price real, level real, source text, delivery text);
create index if not exists ix_tx_time on transactions(time);
create index if not exists ix_quotes on quotes(symbol, seen_at);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _hash(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()


class Store:
    def __init__(self, path: Path = DB):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(path, check_same_thread=False, timeout=10)
        try:
            self._con.execute("pragma journal_mode=wal")
        except sqlite3.Error as e:       # another program has the file open right now: next start tries again
            log.warning("data file not switched to WAL: %s", e)
        self._con.executescript(SCHEMA)
        self._lock = threading.Lock()
        self._last_positions_hash: str | None = None
        self._last_positions_at = 0.0
        self._last_quote: dict[str, tuple] = {}
        self._late_actions: list[tuple] = []     # action rows the file did not take yet (see log_action)
        self._late_states: list = []             # state changes the file did not take yet (see keep_trying)
        self._late_file = Path(str(path) + ".late")
        try:                                     # rows an earlier run could not write before it ended
            if self._late_file.exists():
                for line in self._late_file.read_text(encoding="utf-8").splitlines():
                    try:
                        row = json.loads(line)
                    except ValueError:           # a line cut short by a crash
                        continue
                    if isinstance(row, list) and len(row) == 6:
                        self._late_actions.append(tuple(row))
                self.flush_late()
        except OSError as e:
            log.error("late action file not read: %s", e)

    def pending_duties(self) -> tuple[list[str], list[str]]:
        """What this app is doing for this account by itself right now: (in flight, waiting). An account
        switch refuses while anything is in flight and names what is waiting (it stops while the app runs
        on the other account)."""
        busy, waiting = [], []
        q = [("select symbol, state from rest_rebuild where state in ('PENDING','SENDING')",
              "stop put back when its Keep working limit fills"),
             ("select symbol, state from auto_be where state in ('PENDING','SENDING')", "Auto B/E at +1R"),
             ("select symbol, state from max_loss where state = 'SENDING'", "max-loss close sending"),
             ("select s.underlying, case when t.fired_at is not null then 'SENDING' else 'PENDING' end from spread_stops t "
              "join spreads s on s.spread_id = t.spread_id where t.send = 1 and t.sent_at is null and s.state = 'OPEN'",
              "spread stop that sends when hit")]
        with self._lock:
            for sql, what in q:
                try:
                    rows = self._con.execute(sql).fetchall()
                except sqlite3.Error:            # a build without that feature
                    continue
                for sym, state in rows:
                    (busy if state == "SENDING" else waiting).append(f"{sym}: {what}")
        return busy, waiting

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def _upsert(self, table: str, vtable: str, key: str, key_val, extra: dict, payload) -> None:
        h = _hash(payload)
        ts = now_iso()
        row = self._con.execute(f"select hash from {table} where {key}=?", (key_val,)).fetchone()
        body = json.dumps(payload)
        if row is None:
            cols = [key, *extra, "hash", "payload", "first_seen", "last_seen"]
            vals = [key_val, *extra.values(), h, body, ts, ts]
            self._con.execute(f"insert into {table} ({','.join(cols)}) values ({','.join('?' * len(cols))})", vals)
        elif row[0] != h:
            sets = ", ".join(f"{k}=?" for k in extra)
            self._con.execute(
                f"update {table} set {sets}{',' if sets else ''} hash=?, payload=?, last_seen=? where {key}=?",
                [*extra.values(), h, body, ts, key_val])
        else:
            self._con.execute(f"update {table} set last_seen=? where {key}=?", (ts, key_val))
            return
        vextra = {"status": extra["status"]} if "status" in extra else {}
        vcols = [key, "seen_at", *vextra, "hash", "payload"]
        self._con.execute(
            f"insert into {vtable} ({','.join(vcols)}) values ({','.join('?' * len(vcols))})",
            [key_val, ts, *vextra.values(), h, body])

    def save_transactions(self, txns: list[dict]) -> None:
        with self._lock, self._con:
            for t in txns:
                if t.get("activityId") is None:
                    continue
                self._upsert("transactions", "transaction_versions", "activity_id", t["activityId"],
                             {"time": t.get("time"), "order_id": t.get("orderId")}, t)

    def save_orders(self, orders: list[dict]) -> None:
        with self._lock, self._con:
            for o in orders:
                self._upsert("orders", "order_versions", "order_id", o["orderId"],
                             {"entered": o.get("enteredTime"), "status": o.get("status")}, o)

    def gtc_orders(self, since: str) -> list[dict]:
        """The last saved copy of every order entered since `since` that has a GTC part."""
        with self._lock:
            rows = self._con.execute("select payload from orders where entered>=? and payload like '%GOOD_TILL_CANCEL%'",
                                     (since,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    POSITIONS_EVERY = 300.0

    def save_positions(self, account: dict) -> None:
        # Market values change with every read; what is held does not. A new row for each change in what is
        # held, and one every POSITIONS_EVERY seconds for the values.
        sa = account.get("securitiesAccount") or {}
        h = _hash([sa.get("accountNumber")] + sorted(
            [str((p.get("instrument") or {}).get("symbol")), p.get("longQuantity"), p.get("shortQuantity"),
             p.get("averagePrice")] for p in sa.get("positions") or []))
        if h == self._last_positions_hash and time.monotonic() - self._last_positions_at < self.POSITIONS_EVERY:
            return
        with self._lock, self._con:
            self._con.execute("insert into position_snapshots values (?,?,?)",
                              (now_iso(), h, json.dumps(account)))
        self._last_positions_hash, self._last_positions_at = h, time.monotonic()

    def save_quotes(self, quotes: dict[str, dict]) -> None:
        ts = now_iso()
        rows = []
        for sym, q in quotes.items():
            qq = q.get("quote") or {}
            vals = (qq.get("bidPrice"), qq.get("askPrice"), qq.get("lastPrice"),
                    qq.get("mark"), qq.get("totalVolume"), str(qq.get("quoteTime") or ""))
            if self._last_quote.get(sym) == vals:
                continue                         # the very same quote again: nothing new to keep
            rows.append((sym, vals))
        if not rows:
            return
        with self._lock, self._con:
            self._con.executemany("insert into quotes values (?,?,?,?,?,?,?,?)", [(ts, s, *v) for s, v in rows])
        self._last_quote.update(rows)

    def log_request(self, endpoint: str, started: str, ok: bool, http: int | None, error: str | None) -> None:
        """Never raises: it runs right after a request, and an order Schwab has already taken must not be
        read as "no answer" because this file was busy."""
        try:
            with self._lock, self._short_wait(), self._con:
                self._con.execute("insert into requests values (?,?,?,?,?,?)",
                                  (endpoint, started, now_iso(), int(ok), http, error))
        except sqlite3.Error as e:
            log.error("request log not written (%s, HTTP %s): %s", endpoint, http, e)

    # ---- order tickets (the only records of what the companion sent) ----

    @contextmanager
    def _short_wait(self):
        """A log row waits 0.2 s for a busy file, not 10: many are written between a partial's fill and its
        new stop, and that stop must not wait for them. Call with the lock held."""
        self._con.execute("pragma busy_timeout=200")
        try:
            yield
        finally:
            self._con.execute("pragma busy_timeout=10000")

    def keep_trying(self, fn, *args, **kw) -> None:
        """A state change made around an order: never raises. What the file does not take now is written by
        the poller's flush_late, in order."""
        try:
            if not self._late_states:
                fn(*args, **kw)
                return
        except sqlite3.Error as e:
            log.error("state not written yet (%s %s): %s", fn.__name__, args, e)
        self._late_states.append((fn, args, kw))

    def flush_late(self) -> None:
        """Write what the file did not take earlier (the poller calls it every turn; never raises)."""
        if self._late_actions:
            with self._lock:
                self._write_late()
        while self._late_states:
            fn, args, kw = self._late_states[0]
            try:
                fn(*args, **kw)
            except sqlite3.Error:
                return
            self._late_states.pop(0)

    def _write_late(self) -> bool:
        try:
            with self._short_wait(), self._con:
                self._con.executemany("insert into actions values (?,?,?,?,?,?)", self._late_actions)
        except sqlite3.Error as e:
            log.error("action log not written yet (%d rows): %s", len(self._late_actions), e)
            return False
        self._late_actions.clear()
        try:
            self._late_file.unlink(missing_ok=True)
        except OSError as e:
            log.error("late action file not removed: %s", e)
        return True

    def log_action(self, kind: str, symbol: str | None, order_id: int | None, status: str,
                   detail: str | None = None) -> None:
        """Never raises (it is called in the middle of an order action). A row the file does not take now is
        kept in memory and in a small file beside the data file (a restart must not forget an open outcome),
        counted by actions_since (it still blocks), and written as soon as the data file takes it."""
        with self._lock:
            row = (now_iso(), kind, symbol, order_id, status, (detail or "")[:1000])
            self._late_actions.append(row)
            if not self._write_late():
                try:
                    with open(self._late_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(row) + "\n")
                except OSError as e:
                    log.error("late action file not written (%s %s %s): %s", kind, symbol, status, e)

    def actions_since(self, iso_utc: str) -> list[dict]:
        with self._lock:
            cur = self._con.execute("select created, kind, symbol, order_id, status, detail from actions "
                                    "where created >= ? order by created, rowid", (iso_utc,))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall() + [a for a in self._late_actions if a[0] >= iso_utc]]

    # ---- watch alerts (companion/watch): a log of what fired; nothing here is an order ----

    def log_watch_alert(self, a: dict) -> int:
        with self._lock, self._con:
            cur = self._con.execute(
                "insert into watch_alerts (at, key, rule, symbol, text, price, level, source, delivery) "
                "values (?,?,?,?,?,?,?,?,?)",
                (a["at"], a["key"], a["rule"], a["symbol"], a["text"], a["price"], a["level"], a["source"], None))
            return cur.lastrowid

    def set_watch_delivery(self, alert_id: int, status: str) -> None:
        with self._lock, self._con:
            self._con.execute("update watch_alerts set delivery=? where id=?", (status[:200], alert_id))

    def watch_fired(self, since: float) -> dict[str, float]:
        """"position key|rule" -> when it last fired (epoch seconds)."""
        with self._lock:
            rows = self._con.execute("select key, rule, max(at) from watch_alerts where at>=? group by key, rule",
                                     (since,)).fetchall()
        return {f"{k}|{r}": t for k, r, t in rows}

    def watch_alerts_recent(self, n: int, since: float) -> list[dict]:
        """Newest first."""
        with self._lock:
            cur = self._con.execute("select id, at, key, rule, symbol, text, price, level, source, delivery "
                                    "from watch_alerts where at>=? order by id desc limit ?", (since, n))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._con.execute("select value from settings where key=?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._con:
            self._con.execute("insert or replace into settings values (?,?)", (key, value))

    def check_or_bind_account(self, account_hash: str, account_number: str = "") -> str | None:
        """Bind this DB to one Schwab account; return an error string if it already belongs to another."""
        mismatch = (
            f"account mismatch: data/{self.path.name} belongs to a different Schwab account "
            f"(pick the account in the header menu, or back up and remove data/{self.path.name} with its -wal and -shm files)"
        )
        last4 = (account_number or "").replace("-", "").strip()[-4:]
        with self._lock, self._con:
            row = self._con.execute("select value from settings where key='account_hash'").fetchone()
            if row:
                if row[0] != account_hash:
                    return mismatch
                if last4.isdigit():      # lets db_for find this file by last 4 digits later
                    self._con.execute("insert or replace into settings values ('account_last4', ?)", (last4,))
                return None
            # Upgrade safety: inspect prior snapshots or history before binding an existing DB.
            snap = self._con.execute("select payload from position_snapshots order by rowid desc limit 1").fetchone()
            if snap:
                try:
                    acct = json.loads(snap[0]).get("securitiesAccount") or {}
                    prev_num = str(acct.get("accountNumber") or "").replace("-", "").strip()
                except ValueError:
                    prev_num = ""
                cur_num = (account_number or "").replace("-", "").strip()
                if prev_num and (not cur_num or prev_num != cur_num):
                    return mismatch
            else:
                for tbl in ("transactions", "orders", "tickets"):
                    if self._con.execute(f"select 1 from {tbl} limit 1").fetchone():
                        return mismatch
            self._con.execute("insert or replace into settings values ('account_hash', ?)", (account_hash,))
            if last4.isdigit():
                self._con.execute("insert or replace into settings values ('account_last4', ?)", (last4,))
            return None

    def insert_ticket(self, t: dict) -> bool:
        """Persist intent BEFORE sending. False if this ticket id was already used."""
        ts = now_iso()
        try:
            with self._lock, self._con:
                self._con.execute(
                    "insert into tickets values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (t["ticket_id"], ts, t["symbol"], t["side"], t["qty"], t["limit"], t["stop"],
                     t["target"], t["risk"], "SENDING", None, None, json.dumps(t["request"]), ts))
        except sqlite3.IntegrityError:
            return False
        return True

    def update_ticket(self, ticket_id: str, status: str, order_id: int | None = None,
                      detail: str | None = None) -> None:
        with self._lock, self._con:
            self._con.execute(
                "update tickets set status=?, order_id=coalesce(?, order_id), detail=?, updated=? "
                "where ticket_id=?", (status, order_id, detail, now_iso(), ticket_id))

    def tickets_since(self, iso_utc: str) -> list[dict]:
        with self._lock:
            cur = self._con.execute(
                "select ticket_id, created, symbol, side, qty, limit_price, stop, target, risk, "
                "status, order_id, detail, request from tickets where created >= ? "
                "order by created desc", (iso_utc,))
            cols = [c[0] for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        for r in rows:
            try:
                r["request"] = json.loads(r["request"]) if r["request"] else None
            except ValueError:
                r["request"] = None
        return rows

    def open_tickets(self) -> list[dict]:
        """Tickets whose outcome or Schwab order id is not known: they block new submissions."""
        with self._lock:
            cur = self._con.execute(
                "select ticket_id, created, symbol, side, qty, status from tickets "
                "where status in ('SENDING', 'UNKNOWN', 'ACCEPTED_UNTRACKED')")
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def get_ticket(self, ticket_id: str) -> dict | None:
        with self._lock:
            cur = self._con.execute(
                "select ticket_id, created, symbol, side, qty, limit_price, stop, target, risk, "
                "status, order_id, detail from tickets where ticket_id=?", (ticket_id,))
            cols = [c[0] for c in cur.description]
            row = cur.fetchone()
        return dict(zip(cols, row)) if row else None

    # ---- Keep working partial: put the exits back once when its limit fills (Simon, 2026-12-21) ----
    # PENDING -> SENDING -> DONE | SKIPPED | CHECK. Ticking Keep working is the consent for this one send.

    def add_rest_rebuild(self, order_id: int, symbol: str, side: str, n: float, size_before: float,
                         stop: str, target: str | None, tif: str) -> None:
        ts = now_iso()
        with self._lock, self._con:
            self._con.execute("insert or ignore into rest_rebuild values (?,?,?,?,?,?,?,?,?,?,?,?)",
                              (order_id, symbol, side, n, size_before, stop, target, tif, "PENDING", ts, ts, None))

    def rest_rebuild(self, order_id: int) -> dict | None:
        with self._lock:
            cur = self._con.execute("select * from rest_rebuild where order_id=?", (order_id,))
            cols = [c[0] for c in cur.description]
            row = cur.fetchone()
        return dict(zip(cols, row)) if row else None

    def rest_rebuilds(self, state: str | None = None, since: str | None = None) -> list[dict]:
        q, args = "select * from rest_rebuild where 1=1", []
        if state:
            q, args = q + " and state=?", args + [state]
        if since:
            q, args = q + " and created>=?", args + [since]
        with self._lock:
            cur = self._con.execute(q + " order by created", args)
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def set_rest_rebuild(self, order_id: int, state: str, detail: str | None = None,
                         only_from: str | None = None) -> bool:
        """Change the state; with only_from, only if it still is that state (an atomic claim)."""
        with self._lock, self._con:
            cur = self._con.execute(
                "update rest_rebuild set state=?, detail=?, updated=? where order_id=?"
                + (" and state=?" if only_from else ""),
                (state, (detail or "")[:1000] or None, now_iso(), order_id) + ((only_from,) if only_from else ()))
        return cur.rowcount == 1

    # ---- auto B/E: one stop move per ticket, PENDING -> SENDING -> DONE | FAILED | SKIPPED ----

    def add_auto_be(self, ticket_id: str, symbol: str) -> None:
        ts = now_iso()
        with self._lock, self._con:
            self._con.execute("insert or ignore into auto_be values (?,?,?,?,?,?)",
                              (ticket_id, symbol, "PENDING", ts, ts, None))

    def auto_be(self, ticket_id: str) -> dict | None:
        with self._lock:
            cur = self._con.execute("select ticket_id, symbol, state, created, updated, detail "
                                    "from auto_be where ticket_id=?", (ticket_id,))
            cols = [c[0] for c in cur.description]
            row = cur.fetchone()
        return dict(zip(cols, row)) if row else None

    def set_auto_be(self, ticket_id: str, state: str, detail: str | None = None,
                    only_from: str | None = None) -> bool:
        """Change the state; with only_from, only if it still is that state (an atomic claim)."""
        with self._lock, self._con:
            cur = self._con.execute(
                "update auto_be set state=?, detail=?, updated=? where ticket_id=?"
                + (" and state=?" if only_from else ""),
                (state, (detail or "")[:1000] or None, now_iso(), ticket_id) + ((only_from,) if only_from else ()))
        return cur.rowcount == 1

    def expire_auto_be(self, before: str) -> list[str]:
        """Tickets of an earlier day that never moved their stop: they cannot any more (the ticket's 1R is
        read from today's orders only), so they end as SKIPPED."""
        with self._lock, self._con:
            rows = self._con.execute("select ticket_id from auto_be where state='PENDING' and created<?",
                                     (before,)).fetchall()
            self._con.execute("update auto_be set state='SKIPPED', detail='the day of the ticket ended', updated=? "
                              "where state='PENDING' and created<?", (now_iso(), before))
        return [r[0] for r in rows]

    def auto_be_sending(self) -> list[tuple[str, str]]:
        with self._lock:
            return self._con.execute("select ticket_id, symbol from auto_be where state='SENDING'").fetchall()

    def link_auto_be(self, symbol: str, order_id: int, since: str) -> list[str]:
        """An exit order the companion itself rebuilt (new target, partial, set stop) carries on
        the stop of every Auto B/E ticket on the symbol since `since` that has not moved yet
        (PENDING, or SENDING: claimed and waiting for the rebuild to release the order lock).
        auto_breakeven refuses a ticket whose position was added to or re-entered by another
        order, so an older ticket never acts on a later position."""
        with self._lock, self._con:
            ids = [r[0] for r in self._con.execute(
                "select ticket_id from auto_be where symbol=? and state in ('PENDING', 'SENDING') and created>=?",
                (symbol, since))]
            ts = now_iso()
            self._con.executemany("insert or ignore into auto_be_orders values (?,?,?)",
                                  [(t, order_id, ts) for t in ids])
        return ids

    def record_stop(self, symbol: str, stop, order_id: int) -> None:
        """A fixed stop Schwab accepted from the companion (order_id: the stop, or the OCO it went
        in). The first one after a stopless ticket's fill that worked gives that ticket its frozen
        R (Trader.r_basis)."""
        with self._lock, self._con:
            self._con.execute("insert into companion_stops values (?,?,?,?)",
                              (symbol, str(stop), order_id, now_iso()))

    def stops_since(self, symbol: str, since: str) -> list[tuple[str, int]]:
        """(stop, order_id) of the companion's stops on `symbol` recorded after `since`, oldest first."""
        with self._lock:
            rows = self._con.execute("select stop, order_id from companion_stops where symbol=? and created>? "
                                     "order by created", (symbol, since)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def frozen_stop(self, ticket_id: str) -> str | None:
        with self._lock:
            row = self._con.execute("select stop from ticket_r_stop where ticket_id=?", (ticket_id,)).fetchone()
        return row[0] if row else None

    def freeze_stop(self, ticket_id: str, stop: str) -> str:
        """The stop that defines a stopless ticket's R, kept once. Returns the frozen value."""
        with self._lock, self._con:
            self._con.execute("insert or ignore into ticket_r_stop values (?,?,?)", (ticket_id, str(stop), now_iso()))
            return self._con.execute("select stop from ticket_r_stop where ticket_id=?", (ticket_id,)).fetchone()[0]

    def save_r_reset(self, symbol: str, side: str, opened: str, entry: float, stop: float | None) -> None:
        """1R recalculated after Add Shares: the position (symbol, side, opened) gets a new average
        entry and stop (stop None: no fixed stop, so no R). The newest reset for the position wins."""
        with self._lock, self._con:
            self._con.execute("insert into r_resets values (?,?,?,?,?,?)",
                              (symbol, side, opened, float(entry), None if stop is None else float(stop), now_iso()))

    def r_resets(self) -> dict[tuple[str, str, str], dict]:
        """Newest reset per (symbol, side, opened)."""
        with self._lock:
            rows = self._con.execute("select symbol, side, opened, entry, stop from r_resets order by created").fetchall()
        return {(r[0], r[1], r[2]): {"entry": r[3], "stop": r[4]} for r in rows}

    def end_auto_be(self, symbol: str, detail: str) -> list[str]:
        """Auto B/E tickets on the symbol that have not moved yet (PENDING, or SENDING: claimed and
        waiting for the order lock) end as SKIPPED."""
        with self._lock, self._con:
            ids = [r[0] for r in self._con.execute(
                "select ticket_id from auto_be where symbol=? and state in ('PENDING', 'SENDING')", (symbol,))]
            self._con.executemany("update auto_be set state='SKIPPED', detail=?, updated=? where ticket_id=? "
                                  "and state in ('PENDING', 'SENDING')", [(detail, now_iso(), t) for t in ids])
        return ids

    def auto_be_orders(self, ticket_id: str) -> list[int]:
        with self._lock:
            rows = self._con.execute("select order_id from auto_be_orders where ticket_id=?", (ticket_id,)).fetchall()
        return [r[0] for r in rows]

    def claimed_order_ids(self) -> set[int]:
        with self._lock:
            rows = self._con.execute("select order_id from tickets where order_id is not null").fetchall()
        return {r[0] for r in rows}

    def get_order(self, order_id: int) -> dict | None:
        """The latest saved version of one top-level order, or None."""
        with self._lock:
            row = self._con.execute("select payload from orders where order_id = ?", (order_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def all_orders(self) -> list[dict]:
        with self._lock:
            rows = self._con.execute("select payload from orders").fetchall()
        return [json.loads(r[0]) for r in rows]

    def save_prev_session(self, day: str, rows: dict[str, tuple[float, float | None]]) -> None:
        """Yesterday's closing quantity per symbol, as first seen today. First sighting wins,
        so a later re-entry can never rewrite the basis of an earlier position."""
        ts = now_iso()
        with self._lock, self._con:
            self._con.executemany(
                "insert or ignore into prev_session values (?,?,?,?,?)",
                [(day, s, q, b, ts) for s, (q, b) in rows.items()])

    def load_prev_session(self, day: str) -> dict[str, tuple[float, float | None]]:
        with self._lock:
            rows = self._con.execute(
                "select symbol, qty, basis from prev_session where day=?", (day,)).fetchall()
        return {s: (q, b) for s, q, b in rows}

    def transactions_since(self, iso_utc: str) -> list[dict]:
        with self._lock:
            rows = self._con.execute(
                "select payload from transactions where time >= ? order by time", (iso_utc,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def latest_transaction_time(self) -> str | None:
        with self._lock:
            row = self._con.execute("select max(time) from transactions").fetchone()
        return row[0] if row else None
