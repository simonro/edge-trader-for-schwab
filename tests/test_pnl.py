from datetime import date

from companion.pnl import Opening, build_book, fills_from_transactions, opening_inventory

_id = iter(range(1, 10_000))


def txn(time, symbol, qty, price, effect, asset="EQUITY", mult=1.0, fee=0.0):
    return {
        "activityId": next(_id), "orderId": 1, "type": "TRADE", "status": "VALID",
        "time": time,
        "transferItems": [
            {"instrument": {"assetType": "CURRENCY", "symbol": "CURRENCY_USD"},
             "amount": -fee, "cost": -fee, "feeType": "COMMISSION"},
            {"instrument": {"assetType": asset, "symbol": symbol},
             "amount": qty, "price": price, "cost": -qty * price * mult,
             "positionEffect": effect},
        ],
    }


D = date(2026, 10, 20)


def book(*txns):
    fills = fills_from_transactions(list(txns))
    return build_book(fills), fills


def test_long_round_trip_with_partials():
    b, fills = book(
        txn("2026-10-20T14:00:00+0000", "TSX", 100, 10.0, "OPENING"),
        txn("2026-10-20T14:01:00+0000", "TSX", 100, 11.0, "OPENING"),
        txn("2026-10-20T14:05:00+0000", "TSX", -150, 12.0, "CLOSING", fee=1.0),
        txn("2026-10-20T14:06:00+0000", "TSX", -50, 9.0, "CLOSING", fee=1.0),
    )
    (t,) = b.trades
    # FIFO: 100@10 +200, 50@11 +50, 50@11 -100
    assert t.realized == 150.0
    assert t.closed is not None and t.max_qty == 200
    r = b.realized_on(D, fills)
    assert (r["gross"], r["fees"], r["net"], r["lots_complete"]) == (150.0, -2.0, 148.0, True)


def test_short_and_futures_multiplier():
    b, _ = book(
        txn("2026-10-20T13:35:00+0000", "/ESZ26:XCME", -2, 7722.75, "OPENING", "FUTURE", 50),
        txn("2026-10-20T13:40:00+0000", "/ESZ26:XCME", 1, 7721.75, "CLOSING", "FUTURE", 50),
        txn("2026-10-20T13:41:00+0000", "/ESZ26:XCME", 1, 7722.75, "CLOSING", "FUTURE", 50),
    )
    (t,) = b.trades
    assert t.symbol == "/ESZ26" and t.side == "SHORT" and t.multiplier == 50
    assert t.realized == 50.0


def test_option_multiplier_100():
    b, _ = book(
        txn("2026-10-20T14:00:00+0000", "SPY   261020C00600000", 2, 1.50, "OPENING", "OPTION", 100),
        txn("2026-10-20T14:10:00+0000", "SPY   261020C00600000", -2, 2.00, "CLOSING", "OPTION", 100),
    )
    assert b.trades[0].realized == 100.0


def test_open_position_stays_open():
    b, _ = book(
        txn("2026-10-20T14:00:00+0000", "MXR", 100, 10.0, "OPENING"),
        txn("2026-10-20T14:05:00+0000", "MXR", -40, 11.0, "CLOSING"),
    )
    (t,) = b.open_trades()
    assert t.open_qty == 60 and t.realized == 40.0
    assert b.open_lots["MXR"] == [[60.0, 10.0, True]]


def test_flip_through_zero_starts_new_trade():
    b, _ = book(
        txn("2026-10-20T14:00:00+0000", "TSLX", 100, 10.0, None),
        txn("2026-10-20T14:05:00+0000", "TSLX", -150, 12.0, None),
    )
    long_, short = b.trades
    assert long_.side == "LONG" and long_.realized == 200.0 and long_.closed
    assert short.side == "SHORT" and short.open_qty == 50


def test_close_with_no_inventory_is_unresolved_not_zero():
    b, fills = book(txn("2026-10-20T14:00:00+0000", "AKMX", -200, 124.0, "CLOSING"))
    (t,) = b.trades
    assert t.status == "UNRESOLVED" and t.unresolved_qty == 200 and t.net is None
    r = b.realized_on(D, fills)
    assert r["gross"] == 0.0 and r["unresolved_closes"] == 1 and not r["lots_complete"]


def test_opening_inventory_with_basis_is_estimated():
    fills = fills_from_transactions([txn("2026-10-20T14:00:00+0000", "AKMX", -200, 124.0, "CLOSING")])
    op = opening_inventory(fills, {"AKMX": (200.0, 121.0)}, D)
    b = build_book(fills, op)
    (t,) = b.trades
    assert t.status == "ESTIMATED" and t.realized == 600.0 and t.closed and t.opened is None
    r = b.realized_on(D, fills)
    assert r["matched"] == 0 and r["estimated"] == 600.0 and r["estimated_closes"] == 1


def test_fifo_consumes_older_inventory_before_new_lots():
    # 200 held from before the history, buy 50 today, sell 100: FIFO sells old shares.
    fills = fills_from_transactions([
        txn("2026-10-20T14:00:00+0000", "GGLX", 50, 100.0, "OPENING"),
        txn("2026-10-20T14:05:00+0000", "GGLX", -100, 101.0, "CLOSING"),
    ])
    b = build_book(fills, opening_inventory(fills, {"GGLX": (200.0, None)}, D))
    (t,) = b.trades
    assert t.closed is None and t.open_qty == 150 and t.status == "UNRESOLVED"
    assert t.unresolved_qty == 100 and t.realized == 0.0
    assert [lot[0] for lot in b.open_lots["GGLX"]] == [100.0, 50.0]


def test_split_closing_transactions_do_not_create_extra_trades():
    fills = fills_from_transactions([
        txn("2026-10-20T14:05:00+0000", "MXR", -60, 11.0, "CLOSING"),
        txn("2026-10-20T14:05:00+0000", "MXR", -40, 11.0, "CLOSING"),
    ])
    b = build_book(fills, opening_inventory(fills, {"MXR": (100.0, 10.0)}, D))
    assert len(b.trades) == 1 and b.trades[0].realized == 100.0 and b.trades[0].closed


def test_same_second_close_then_reverse():
    # Long 1 @100 from yesterday; in one second sell 1 @101 (close) and 1 @102 (open short).
    fills = fills_from_transactions([
        txn("2026-10-19T15:00:00+0000", "X", 1, 100.0, "OPENING"),
        txn("2026-10-20T14:00:00+0000", "X", -1, 102.0, "OPENING"),
        txn("2026-10-20T14:00:00+0000", "X", -1, 101.0, "CLOSING"),
    ])
    b = build_book(fills)
    long_, short = b.trades
    assert long_.realized == 1.0 and long_.closed
    assert short.side == "SHORT" and short.open_qty == 1 and short.avg_entry == 102.0


def test_same_second_open_then_close_when_flat():
    b, _ = book(
        txn("2026-10-20T14:00:00+0000", "Y", -1, 101.0, "CLOSING"),
        txn("2026-10-20T14:00:00+0000", "Y", 1, 100.0, "OPENING"),
    )
    (t,) = b.trades
    assert t.realized == 1.0 and t.closed and t.status == "MATCHED"


def test_replay_is_deterministic():
    raw = [txn("2026-10-20T14:00:00+0000", "Z", 10, 5.0, "OPENING"),
           txn("2026-10-20T14:01:00+0000", "Z", -10, 6.0, "CLOSING")]
    a = build_book(fills_from_transactions(raw + raw))   # duplicates dedupe by id
    assert len(a.trades) == 1 and a.trades[0].realized == 10.0


def test_futures_evening_fill_belongs_to_next_session():
    b, fills = book(
        txn("2026-10-19T22:30:00+0000", "/MNQZ26:XCME", 1, 100.0, "OPENING", "FUTURE", 2),
        txn("2026-10-19T23:00:00+0000", "/MNQZ26:XCME", -1, 110.0, "CLOSING", "FUTURE", 2),
    )
    assert b.trades[0].close_day == D
    assert b.realized_on(D, fills)["gross"] == 20.0


def test_closed_trade_lists_its_executions():
    from datetime import datetime, timezone
    from companion.view import build_state
    txns = [txn("2026-10-20T14:00:00+0000", "TSX", 100, 10.0, "OPENING"),
            txn("2026-10-20T14:05:00+0000", "TSX", -60, 12.0, "CLOSING", fee=1.0),
            txn("2026-10-20T14:06:00+0000", "TSX", -40, 9.0, "CLOSING")]
    st = build_state(account=None, orders=[], txns=txns, quotes={}, prev_session={}, freshness={},
                     history_complete=True, orders_fresh=True, auth_hours_left=100,
                     now=datetime(2026, 10, 20, 15, 0, tzinfo=timezone.utc))
    (t,) = st["closed"]
    ex = t["executions"]
    assert [(e["qty"], e["price"], e["effect"]) for e in ex] == [(100, 10.0, "OPENING"), (-60, 12.0, "CLOSING"),
                                                                 (-40, 9.0, "CLOSING")]
    assert ex[1]["fees"] == -1.0 and t["underlying"] == "TSX"


def test_ticket_pnl_follows_the_round_trip_it_opened():
    from companion.view import ticket_pnl
    tk = lambda sym, fill, filled=100: {"symbol": sym, "first_fill": fill, "filled": filled}
    positions = [{"symbol": "AAA", "opened": "2026-10-20T15:00:01+00:00", "open_pnl": 40.0, "realized_qty": 0, "realized": None},
                 {"symbol": "BBB", "opened": "2026-10-20T14:00:00+00:00", "open_pnl": -10.0, "realized_qty": 50, "realized": 75.5}]
    closed = [{"symbol": "AAA", "opened": "2026-10-20T14:00:00+00:00", "closed": "2026-10-20T14:30:00+00:00", "net": -20.0},
              {"symbol": "CCC", "opened": "2026-10-20T13:00:00+00:00", "closed": "2026-10-20T13:10:00+00:00", "net": None}]
    rows = [tk("AAA", "2026-10-20T15:00:00+0000"),     # the new AAA round trip, still open
            tk("AAA", "2026-10-20T14:00:00+0000"),     # the earlier AAA ticket, closed at a loss
            tk("BBB", "2026-10-20T14:00:00+0000"),     # partial out, rest open
            tk("CCC", "2026-10-20T13:00:00+0000"),     # closed, basis unknown
            tk("DDD", None, 0),                        # never filled
            tk("EEE", "2026-10-20T14:00:00+0000")]     # filled, fills not in the ledger yet
    ticket_pnl(rows, positions, closed)
    assert rows[0]["pnl"] == {"state": "OPEN", "open": 40.0, "realized": None}
    assert rows[1]["pnl"] == {"state": "CLOSED", "open": None, "realized": -20.0}
    assert rows[2]["pnl"] == {"state": "PARTIAL", "open": -10.0, "realized": 75.5}
    assert rows[3]["pnl"]["state"] == "CLOSED" and rows[3]["pnl"]["realized"] is None
    assert "pnl" not in rows[4] and "pnl" not in rows[5]


# ---- P&L in percent (money in the trade = average entry x size x multiplier) ----------------------
def _state(txns, account=None):
    from datetime import datetime, timezone
    from companion.view import build_state
    return build_state(account=account, orders=[], txns=txns, quotes={}, prev_session={}, freshness={},
                       history_complete=True, orders_fresh=True, auth_hours_left=100,
                       now=datetime(2026, 10, 20, 15, 0, tzinfo=timezone.utc))


def test_pct_of():
    from companion.view import pct_of
    assert pct_of(50.0, 10.0, 100, 1) == 5.0
    assert pct_of(-30.0, 2.0, 1, 100) == -15.0          # one option contract bought at 2.00
    assert pct_of(None, 10.0, 100, 1) is None
    assert pct_of(10.0, None, 100, 1) is None and pct_of(10.0, 0, 100, 1) is None


def test_closed_trade_pct_is_net_over_the_money_in_it():
    st = _state([txn("2026-10-20T14:00:00+0000", "TSX", 100, 10.0, "OPENING"),
                 txn("2026-10-20T14:05:00+0000", "TSX", -60, 12.0, "CLOSING", fee=1.0),
                 txn("2026-10-20T14:06:00+0000", "TSX", -40, 9.0, "CLOSING")])
    (t,) = st["closed"]
    assert t["net"] == 79.0 and t["pct"] == 7.9           # 79 on 100 x 10.00


def test_closed_short_and_option_pct():
    st = _state([txn("2026-10-20T14:00:00+0000", "SHX", -50, 20.0, "OPENING"),
                 txn("2026-10-20T14:05:00+0000", "SHX", 50, 19.0, "CLOSING"),
                 txn("2026-10-20T14:10:00+0000", "OPT", 2, 1.5, "OPENING", asset="OPTION", mult=100.0),
                 txn("2026-10-20T14:20:00+0000", "OPT", -2, 3.0, "CLOSING", asset="OPTION", mult=100.0)])
    by = {t["symbol"]: t for t in st["closed"]}
    assert by["SHX"]["pct"] == 5.0                        # short 50 @ 20, covered at 19: +50 on 1000
    assert by["OPT"]["pct"] == 100.0                      # premium 1.50 doubled to 3.00


def test_unresolved_close_has_no_pct():
    st = _state([txn("2026-10-20T14:05:00+0000", "UNR", -10, 12.0, "CLOSING")])
    (t,) = st["closed"]
    assert t["status"] == "UNRESOLVED" and t["pct"] is None


def test_open_position_partial_and_round_trip_pct():
    account = {"securitiesAccount": {"positions": [{"instrument": {"symbol": "TSX", "assetType": "EQUITY"}, "longQuantity": 60,
                              "shortQuantity": 0, "averagePrice": 10.0, "longOpenProfitLoss": 30.0,
                              "marketValue": 630.0}]}}
    st = _state([txn("2026-10-20T14:00:00+0000", "TSX", 100, 10.0, "OPENING"),
                 txn("2026-10-20T14:05:00+0000", "TSX", -40, 12.0, "CLOSING", fee=1.0)], account)
    (p,) = st["positions"]
    assert p["open_pnl_pct"] == 5.0                       # 30 on 60 x 10.00
    assert p["realized"] == 79.0 and p["realized_pct"] == 19.75   # 79 on the 40 sold (400)
    assert p["round_cost"] == 1000.0                      # the largest size held, 100 x 10.00
