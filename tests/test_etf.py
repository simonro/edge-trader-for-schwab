"""ETFs (public issue 24): on some accounts Schwab reports SPY as COLLECTIVE_INVESTMENT, and refuses that
word in an order ("Valid value for assetType is [EQUITY, OPTION]"). They are stocks to the app everywhere."""
import copy
import json
from datetime import datetime, timezone

import pytest

from companion import trading, view
from companion.bracket import asset_of
from companion.orders import pending_orders
from companion.pnl import build_book, fills_from_transactions
from test_pnl import txn
from test_trading import Broker, JsonResp, Resp, _claimed, _mu_oco, _mu_quote, _ticket_tree, trader  # noqa: F401 (fixture)

ETF = "COLLECTIVE_INVESTMENT"
REFUSED = '{"message":"Invalid request data","errors":["Valid value for assetType is [EQUITY, OPTION]"]}'


def as_etf(x):
    return json.loads(json.dumps(x).replace('"EQUITY"', f'"{ETF}"'))


class EtfBroker(Broker):
    """Answers with Schwab's ETF word and refuses it in an order, like the real API."""

    def __init__(self, orders, **kw):
        super().__init__(as_etf(orders), position=("MXR", -57.0, ETF), **kw)

    def place_order(self, h, order):
        return Resp(400, text=REFUSED) if ETF in json.dumps(order) else super().place_order(h, order)

    def replace_order(self, h, oid, body):
        return Resp(400, text=REFUSED) if ETF in json.dumps(body) else super().replace_order(h, oid, body)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(trading.time, "sleep", lambda s: None)


def test_only_the_etf_word_changes():
    assert asset_of({"assetType": ETF}) == "EQUITY" and asset_of({"assetType": "OPTION"}) == "OPTION"
    assert asset_of({"assetType": "MUTUAL_FUND"}) == "MUTUAL_FUND"
    assert asset_of(None) is None and asset_of({}, "?") == "?"


def test_moving_an_etf_stop(trader):
    trader._client = EtfBroker([_mu_oco()])
    r = trader.move_stop("MXR", "910.00", [], set())
    assert r["ok"] and r["oco_kept"], r
    assert trader._client.replaced[0][1]["orderLegCollection"][0]["instrument"]["assetType"] == "EQUITY"


def test_auto_breakeven_on_an_etf(trader):
    trader._client = EtfBroker([_ticket_tree(_mu_oco())])
    r = trader.auto_breakeven(_claimed(trader), "MXR", "SHORT", 908.0, [], set())
    assert r["ok"] and r["state"] == "DONE", r


def test_closing_an_etf(trader):
    trader._client = EtfBroker([])
    trader.close_position("MXR", [], set())
    (order,) = trader._client.placed
    leg = order["orderLegCollection"][0]
    assert order["orderType"] == "MARKET" and leg["instruction"] == "BUY_TO_COVER"
    assert leg["instrument"]["assetType"] == "EQUITY"


def test_setting_a_missing_stop_on_an_etf(trader):
    trader._client = EtfBroker([])
    assert trader.move_stop("MXR", "912.00", [], set())["ok"]


def test_a_refused_move_says_the_old_stop_still_works(trader):
    b = trader._client = Broker([_mu_oco()])
    b.replace_order = lambda *a: Resp(400, text="no")
    r = trader.move_stop("MXR", "910.00", [], set())
    assert not r["ok"] and "Stop NOT moved to 910.00: the old stop at 913.23 is still working with its target." in r["message"]
    assert "OCO broken" not in r["message"]


@pytest.mark.parametrize("answer", ["500", "none"])
def test_an_unclear_move_never_says_the_old_stop_is_fine(trader, answer):
    b = trader._client = Broker([_mu_oco()])

    def replace(*a):
        if answer == "none":
            raise TimeoutError()
        return Resp(500, text="later")
    b.replace_order = replace
    r = trader.move_stop("MXR", "910.00", [], set())
    assert not r["ok"] and "still working with its target" not in r["message"]


def test_an_etf_reads_as_a_stock_on_the_dashboard():
    rows = pending_orders(as_etf([copy.deepcopy(_mu_oco())]), set())
    assert rows and {p.asset_type for p in rows} == {"EQUITY"}
    now = datetime(2026, 10, 20, 15, 0, tzinfo=timezone.utc)
    txns = [txn("2026-10-20T14:00:00+0000", "SPY", 10, 700.0, "OPENING", asset=ETF),
            txn("2026-10-20T14:05:00+0000", "SPY", -10, 701.0, "CLOSING", asset=ETF)]
    assert build_book(fills_from_transactions(txns)).trades[0].asset_type == "EQUITY"
    account = {"securitiesAccount": {"positions": [{"instrument": {"symbol": "QQQ", "assetType": ETF},
                                                    "longQuantity": 5, "shortQuantity": 0, "averagePrice": 600.0}]}}
    st = view.build_state(account=account, orders=[], txns=txns, quotes={}, prev_session={}, freshness={},
                          history_complete=True, orders_fresh=True, auth_hours_left=100, now=now)
    assert [p["asset_type"] for p in st["positions"]] == ["EQUITY"]
    assert "SPY" in [t["symbol"] for t in st["closed"]]


def test_a_new_target_and_a_partial_on_an_etf(trader, monkeypatch):
    _mu_quote(trader, monkeypatch)
    b = trader._client = EtfBroker([_mu_oco()])
    assert trader.set_target("MXR", "898.00", None, [], set(), None)["ok"] and b.replaced     # changed in place
    b = trader._client = EtfBroker([_mu_oco()])
    trader.take_partial("MXR", 0.5, None, [], set(), mode="market")
    assert b.placed and b.placed[0]["orderLegCollection"][0]["instrument"]["assetType"] == "EQUITY"


@pytest.mark.parametrize("status", ["FILLED", "CANCELED"])
def test_a_stop_that_ended_during_the_move_is_never_called_working(trader, status):
    b = trader._client = Broker([_mu_oco()])                  # the order list still shows it working
    b.order_details = lambda h, oid: JsonResp(200, {**copy.deepcopy(b._find(oid)), "status": status})
    r = trader.move_stop("MXR", "910.00", [], set())
    assert not r["ok"] and "is still working" not in r["message"] and f"stop is {status}" in r["message"]


def test_a_refused_move_that_lost_its_target_does_not_say_all_is_well(trader):
    b = trader._client = Broker([_mu_oco()])

    def replace(h, oid, body):
        b._find(52)["status"] = "CANCELED"
        return Resp(400, text="no")
    b.replace_order = replace
    r = trader.move_stop("MXR", "910.00", [], set())
    assert not r["ok"] and "is still working" not in r["message"] and "target" in r["message"]
