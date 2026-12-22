"""Make a smaller copy of a data file (data/companion.db) and swap it in. Nothing is deleted: the old file stays
beside it, renamed to <name>.before-cleanup-<date>, until you remove it yourself.

    python scripts/cleanup_db.py                 what it would leave out (changes nothing)
    python scripts/cleanup_db.py --apply         write the smaller file and swap it in (stop Edge Trader first)
    python scripts/cleanup_db.py --db data/companion-1234.db

Left out: request-log rows of plain successful reads, repeated position snapshots (one is kept for every change in
what was held and one every 5 minutes), and quotes identical to the one before. Orders, fills, tickets, actions,
settings, spreads and the journal's data are copied whole and counted on both sides before the swap.
"""
import argparse
import json
import os
import shutil
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVERY = 300.0
# Requests that acted on an order are always kept, and so is every failure.
KEEP_REQ = "ok is not 1 or endpoint like '%place%' or endpoint like '%replace%' or endpoint like '%cancel%' or endpoint like '%preview%'"
THIN = ("requests", "position_snapshots", "quotes")


def held_key(payload: str):
    sa = (json.loads(payload).get("securitiesAccount") or {})
    return (sa.get("accountNumber"), tuple(sorted(
        (str((p.get("instrument") or {}).get("symbol")), str(p.get("longQuantity")), str(p.get("shortQuantity")),
         str(p.get("averagePrice"))) for p in sa.get("positions") or [])))


def snapshots(con):
    """The position snapshots to keep, in order. The last one always stays (it names the account)."""
    key, at, last, last_kept = None, None, None, True
    for row in con.execute("select seen_at, hash, payload from position_snapshots order by rowid"):
        try:
            k, t = held_key(row[2]), datetime.fromisoformat(row[0])
        except (ValueError, TypeError, AttributeError):
            k, t = object(), None                    # unreadable: kept as it is
        last_kept = k != key or t is None or at is None or (t - at).total_seconds() >= EVERY
        if last_kept:
            yield row
            key, at = k, t
        last = row
    if last is not None and not last_kept:
        yield last


def quotes(con):
    seen = {}
    for row in con.execute("select seen_at, symbol, bid, ask, last, mark, volume, quote_time from quotes order by rowid"):
        if seen.get(row[1]) != row[2:]:
            seen[row[1]] = row[2:]
            yield row


def running(db: Path) -> bool:
    """True when some program has the file open for writing (or it cannot be told), or Edge Trader answers."""
    try:
        with socket.create_connection(("127.0.0.1", int(os.environ.get("COMPANION_PORT") or 8770)), timeout=0.5):
            return True
    except (OSError, ValueError):
        pass
    try:
        con = sqlite3.connect(db, timeout=1.0, isolation_level=None)
        try:
            con.execute("pragma journal_mode=delete").fetchone()      # refused while another connection is open in WAL
            con.execute("begin exclusive")
            con.execute("rollback")
        finally:
            con.close()
        return any(Path(str(db) + x).exists() for x in ("-wal", "-journal"))
    except sqlite3.Error:
        return True


def report(con) -> dict:
    out = {}
    for t in THIN:
        out[t] = con.execute(f"select count(*) from {t}").fetchone()[0]
    return out


def build(db: Path, new: Path) -> dict:
    src = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(new)
    try:
        dst.execute("pragma synchronous=off")
        objs = src.execute("select type, name, sql from sqlite_master where sql is not null and name not like 'sqlite_%'").fetchall()
        for typ, _, sql in objs:
            if typ == "table":
                dst.execute(sql)
        kept = {}
        for typ, name, _ in objs:
            if typ != "table":
                continue
            cols = [r[1] for r in src.execute(f'pragma table_info("{name}")')]
            marks = ",".join("?" * len(cols))
            if name == "position_snapshots":
                rows = snapshots(src)
            elif name == "quotes":
                rows = quotes(src)
            else:
                rows = src.execute(f'select * from "{name}"' + (f" where {KEEP_REQ}" if name == "requests" else "") + " order by rowid")
            dst.executemany(f'insert into "{name}" values ({marks})', rows)
            kept[name] = dst.execute(f'select count(*) from "{name}"').fetchone()[0]
            if name not in THIN:
                n = src.execute(f'select count(*) from "{name}"').fetchone()[0]
                if n != kept[name]:
                    raise RuntimeError(f"{name}: {n} rows became {kept[name]}")
        for typ, _, sql in objs:
            if typ != "table":
                dst.execute(sql)
        for name, seq in (src.execute("select name, seq from sqlite_sequence").fetchall()
                          if src.execute("select 1 from sqlite_master where name='sqlite_sequence'").fetchone() else []):
            dst.execute("delete from sqlite_sequence where name=?", (name,))
            dst.execute("insert into sqlite_sequence values (?,?)", (name, seq))
        dst.commit()
        if dst.execute("pragma integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("the new file did not pass SQLite's own check")
        return kept
    finally:
        src.close()
        dst.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(ROOT / "data" / "companion.db"))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    db = Path(a.db)
    if not db.is_file():
        print(f"No such file: {db}")
        return 1
    if not a.apply:
        size = db.stat().st_size
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            print(f"{db.name}: {size / 1e9:.2f} GB")
            for t, n in report(con).items():
                print(f"  {t}: {n:,} rows, would be thinned")
        finally:
            con.close()
        print("Nothing was changed. Stop Edge Trader, then run again with --apply.")
        return 0
    if running(db):
        print("The file is in use: stop Edge Trader first (stop_companion.bat). Nothing was changed.")
        return 1
    size = db.stat().st_size                         # after running(): that merged a leftover -wal file
    if shutil.disk_usage(db.parent).free < size:
        print(f"Not enough free disk space (up to {size / 1e9:.1f} GB needed). Nothing was changed.")
        return 1
    new, old = Path(str(db) + ".cleaning"), Path(f"{db}.before-cleanup-{datetime.now():%Y%m%d-%H%M%S}")
    if new.exists():
        new.unlink()                                 # left by an interrupted run of this script
    try:
        kept = build(db, new)
    except Exception as e:
        new.unlink(missing_ok=True)
        print(f"Stopped, the data file was not changed: {e}")
        return 1
    if running(db) or db.stat().st_size != size:
        new.unlink(missing_ok=True)
        print("The data file changed while it was being copied: nothing was swapped. Stop Edge Trader and try again.")
        return 1
    try:
        os.replace(db, old)
    except OSError as e:
        new.unlink(missing_ok=True)
        print(f"The data file is open in another program, nothing was changed: {e}")
        return 1
    try:
        os.replace(new, db)
    except OSError as e:
        os.replace(old, db)
        print(f"Stopped, the data file is back as it was: {e}")
        return 1
    print(f"{db.name}: {size / 1e9:.2f} GB is now {db.stat().st_size / 1e9:.2f} GB "
          f"({', '.join(f'{t} {kept.get(t, 0):,}' for t in THIN)} rows).\nThe old file is {old.name}: delete it when all looks right.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
