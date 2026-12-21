"""Account menu (2026-12-21): one data file per account, the header pick, the switch endpoint and the
account token every window sends. Fake Schwab and temp folders only: nothing here talks to Schwab or
touches data/."""
import json
import time

import pytest

from companion import schwab, store as store_mod
from companion.store import Store, db_for, seed_settings

ACCTS = [{"accountNumber": "11110001", "hashValue": "HASH_A"},
         {"accountNumber": "22227027", "hashValue": "HASH_B"}]


@pytest.fixture
def data(tmp_path, monkeypatch):
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(store_mod, "DATA", d)
    monkeypatch.setattr(store_mod, "DB", d / "companion.db")
    monkeypatch.delenv("SCHWAB_ACCOUNT", raising=False)
    return d


def _bind(path, h, num):
    s = Store(path)
    assert s.check_or_bind_account(h, num) is None
    s.close()


# ---- which file ----

def test_no_pick_keeps_companion_db(data):
    assert db_for("") == data / "companion.db"


def test_a_picked_account_gets_its_own_file(data):
    assert db_for("HASH_B", "7027") == data / "companion-7027.db"


def test_the_old_file_stays_with_the_account_it_belongs_to(data):
    _bind(data / "companion.db", "HASH_A", "11110001")
    assert db_for("HASH_A", "0001") == data / "companion.db"          # existing history kept
    assert db_for("0001") == data / "companion.db"                    # .env last 4 works the same
    assert db_for("11110001") == data / "companion.db"                # and the full number
    assert db_for("HASH_B", "7027") == data / "companion-7027.db"


def test_one_account_one_file_however_it_was_picked(data):
    _bind(data / "companion-HASHB.db", "HASH_B", "22227027")          # first made by a hash in .env
    assert db_for("HASH_B", "7027") == data / "companion-HASHB.db"    # the menu finds the same file
    assert db_for("7027") == data / "companion-HASHB.db"


def test_a_name_taken_by_another_account_gets_a_new_one(data):
    _bind(data / "companion-7027.db", "HASH_X", "99997027")           # another account, same last 4
    assert db_for("HASH_B", "7027") == data / "companion-7027-2.db"


def test_an_unreadable_file_refuses_instead_of_making_a_second_one(data):
    (data / "companion.db").write_bytes(b"not a database at all" * 100)
    with pytest.raises(RuntimeError, match="cannot read"):
        db_for("HASH_B", "7027")


def test_two_files_for_one_account_refuse(data):
    _bind(data / "companion.db", "HASH_B", "22227027")
    _bind(data / "companion-7027.db", "HASH_B", "22227027")
    with pytest.raises(RuntimeError, match="several data files"):
        db_for("HASH_B", "7027")


# ---- what a new file starts with ----

def test_a_new_account_file_gets_the_users_settings_not_the_accounts(data):
    old = Store(data / "companion.db")
    for k, v in {"pad_layout": "{}", "ui_prefs": "{\"x\":1}", "account_hash": "HASH_A", "account_last4": "0001",
                 "trading_armed": "1", "journal_overrides": "{}", "journal": "{\"routes\":1}",
                 "chart_closes": "{}", "watch_settings": "{}"}.items():
        old.set_setting(k, v)
    old.close()
    new = data / "companion-7027.db"
    seed_settings(new, data / "companion.db")
    s = Store(new)
    assert s.get_setting("pad_layout") == "{}" and s.get_setting("ui_prefs") == "{\"x\":1}"
    assert s.get_setting("watch_settings") == "{}"
    for k in ("account_hash", "account_last4", "trading_armed", "journal_overrides", "journal", "chart_closes"):
        assert s.get_setting(k) is None, k
    assert not (data / "companion-7027.db.new").exists()


def test_a_switched_to_file_is_found_again_after_the_restart(data):
    old = Store(data / "companion.db")
    old.set_setting("pad_layout", "L")
    old.close()
    target = db_for("HASH_B", "7027")
    seed_settings(target, data / "companion.db", "HASH_B", "7027")
    assert db_for("HASH_B", "7027") == target == data / "companion-7027.db"   # never a -2 file
    assert db_for("7027") == target


def test_an_unbound_file_with_the_accounts_own_name_is_used(data):
    Store(data / "companion-7027.db").close()
    assert db_for("HASH_B", "7027") == data / "companion-7027.db"


def test_seeding_never_touches_an_existing_file(data):
    old = Store(data / "companion.db")
    old.set_setting("pad_layout", "NEW")
    old.close()
    existing = Store(data / "companion-7027.db")
    existing.set_setting("pad_layout", "MINE")
    existing.close()
    seed_settings(data / "companion-7027.db", data / "companion.db")
    assert Store(data / "companion-7027.db").get_setting("pad_layout") == "MINE"


# ---- the pick ----

def test_env_wins_over_the_header_pick(data, monkeypatch):
    schwab.save_choice("HASH_B", "7027")
    assert schwab.configured_account() == "HASH_B" and not schwab.account_pinned()
    assert schwab.select_account(ACCTS)["hashValue"] == "HASH_B"
    monkeypatch.setenv("SCHWAB_ACCOUNT", "0001")
    assert schwab.account_pinned() and schwab.select_account(ACCTS)["hashValue"] == "HASH_A"


def test_a_login_with_one_account_says_to_sign_in_again(data):
    schwab.save_choice("HASH_B", "7027")
    with pytest.raises(ValueError) as e:
        schwab.select_account(ACCTS[:1])
    msg = str(e.value)
    assert "picked in the header" in msg and "sign in again" in msg and "22227027" not in msg


def test_a_broken_choice_file_means_no_pick(data):
    schwab._choice_file().write_text("not json", encoding="utf-8")
    assert schwab.saved_choice() == {} and schwab.configured_account() == ""
    schwab.save_choice("HASH_B", "7027")
    schwab.clear_choice()
    assert schwab.saved_choice() == {}


# ---- the endpoints ----

def _app(monkeypatch, data, private=False):
    from fastapi.testclient import TestClient
    from companion import app as appmod
    monkeypatch.setattr(appmod.poller, "linked", ACCTS, raising=False)
    monkeypatch.setattr(appmod.poller, "account_hash", "HASH_A", raising=False)
    monkeypatch.setattr(appmod.poller, "store", Store(data / "companion.db"))
    monkeypatch.setattr(appmod.poller, "stop", lambda: None)
    monkeypatch.setattr(appmod.trader, "arm", lambda on, reason="": None)
    monkeypatch.setattr(appmod.trader, "unresolved_symbols", lambda: [])
    monkeypatch.setattr(appmod, "PRIVATE", private)
    restarts = []
    monkeypatch.setattr(appmod, "_restart", lambda: restarts.append(1))
    monkeypatch.setitem(appmod.SWITCH, "busy", False)
    c = TestClient(appmod.app, base_url="http://127.0.0.1:8770")
    h = {"X-Companion": "1", "Origin": "http://127.0.0.1:8770", "X-Edge-Account": appmod._account_token()}
    return appmod, c, h, restarts


def _id(appmod, h):
    return appmod._row_id(h)


def _done(appmod, restarts):
    for _ in range(50):
        if restarts:
            break
        time.sleep(0.02)
    appmod.trader._send_lock.release()        # the switch keeps it until the process ends


def test_menu_lists_last4_only(data, monkeypatch):
    appmod, c, h, _ = _app(monkeypatch, data)
    m = c.get("/api/account").json()
    assert [a["label"] for a in m["accounts"]] == ["...0001", "...7027"] and m["can_switch"]
    assert "HASH" not in json.dumps(m) and "1111" not in json.dumps(m) and "2222" not in json.dumps(m)


def test_private_mode_hides_the_accounts(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data, private=True)
    assert c.get("/api/account").json()["accounts"] == []
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B")}, headers=h).json()
    assert not r["ok"] and restarts == []


def test_switch_saves_the_pick_and_restarts(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B")}, headers=h).json()
    assert r["ok"], r
    _done(appmod, restarts)
    assert restarts == [1] and schwab.saved_choice() == {"hash": "HASH_B", "last4": "7027"}
    assert (data / "companion-7027.db").exists()
    from companion.store import db_for as again
    assert again("HASH_B", "7027") == data / "companion-7027.db"


def test_switch_refusals_change_nothing(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    for body in ({"id": _id(appmod, "HASH_A")},       # already on it
                 {"id": "nope"}, {}):                  # not in the list
        assert not c.post("/api/account/switch", json=body, headers=h).json()["ok"]
    monkeypatch.setenv("SCHWAB_ACCOUNT", "0001")
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B")}, headers=h).json()
    assert not r["ok"] and "SCHWAB_ACCOUNT" in r["error"]
    assert schwab.saved_choice() == {} and restarts == []
    assert appmod.trader._send_lock.acquire(blocking=False)
    appmod.trader._send_lock.release()


def test_switch_waits_for_an_order_action(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    assert appmod.trader._send_lock.acquire(blocking=False)        # an order action is running
    try:
        r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B")}, headers=h).json()
    finally:
        appmod.trader._send_lock.release()
    assert not r["ok"] and "order action" in r["error"] and restarts == [] and schwab.saved_choice() == {}


def test_switch_names_what_stops_and_asks(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    appmod.poller.store.add_rest_rebuild(77, "V", "LONG", 25, 300, "431.44", None, "DAY")
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B")}, headers=h).json()
    assert not r["ok"] and r["needs_confirm"] and "V: stop put back" in r["error"] and restarts == []
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B"), "confirm_pending": True}, headers=h).json()
    assert r["ok"], r
    _done(appmod, restarts)


def test_switch_refuses_while_the_app_is_sending(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    appmod.poller.store.add_rest_rebuild(77, "V", "LONG", 25, 300, "431.44", None, "DAY")
    appmod.poller.store.set_rest_rebuild(77, "SENDING")
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B"), "confirm_pending": True}, headers=h).json()
    assert not r["ok"] and "middle of" in r["error"] and restarts == []
    monkeypatch.setattr(appmod.trader, "unresolved_symbols", lambda: ["TSLA"])
    appmod.poller.store.set_rest_rebuild(77, "DONE")
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B"), "confirm_pending": True}, headers=h).json()
    assert not r["ok"] and "TSLA" in r["error"] and restarts == []


def test_clear_forgets_the_pick_and_restarts(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    assert not c.post("/api/account/clear", json={}, headers=h).json()["ok"]      # nothing picked
    schwab.save_choice("HASH_B", "7027")
    assert c.get("/api/account").json()["picked"]
    r = c.post("/api/account/clear", json={}, headers=h).json()
    assert r["ok"], r
    _done(appmod, restarts)
    assert schwab.saved_choice() == {}


def test_switch_needs_the_page_header(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_B")})
    assert r.status_code in (400, 403) and restarts == []


# ---- the account token ----

def test_a_window_on_another_account_is_refused(data, monkeypatch):
    appmod, c, h, restarts = _app(monkeypatch, data)
    monkeypatch.delenv("EDGE_ACCOUNT_TOKEN_OPTIONAL")
    assert c.get("/api/state").json()["acct_token"] == h["X-Edge-Account"] != "none"
    stale = {**h, "X-Edge-Account": "0123456789abcdef"}
    r = c.post("/api/position/close", json={"symbol": "AAPL"}, headers=stale)
    assert r.status_code == 409 and "Nothing was sent" in r.json()["detail"]
    r = c.post("/api/position/close", json={"symbol": "AAPL"}, headers={k: v for k, v in h.items() if k != "X-Edge-Account"})
    assert r.status_code == 409                       # a window from before this build sends none
    monkeypatch.setattr(appmod.poller, "account_hash", "HASH_B", raising=False)
    r = c.post("/api/account/switch", json={"id": _id(appmod, "HASH_A")}, headers=h)
    assert r.status_code == 409 and restarts == []    # the token of A after the app moved to B
