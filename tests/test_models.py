from decimal import Decimal

import pytest

from arb_scanner.models import (
    InvalidOrderbookError,
    Opportunity,
    Orderbook,
    OrderType,
    RouteQuote,
    Side,
    to_decimal,
)
from conftest import book


class TestToDecimal:
    def test_float_goes_through_str_to_avoid_binary_artefacts(self):
        assert to_decimal(0.1) == Decimal("0.1")
        assert to_decimal(0.1) + to_decimal(0.2) == Decimal("0.3")

    @pytest.mark.parametrize("value", [1, "42.5", Decimal("7")])
    def test_accepts_numbers_and_numeric_strings(self, value):
        assert to_decimal(value) == Decimal(str(value))

    @pytest.mark.parametrize("value", [None, True, "abc", float("nan"), float("inf"), [1], {}])
    def test_rejects_non_numbers(self, value):
        with pytest.raises(InvalidOrderbookError):
            to_decimal(value)


class TestOrderbook:
    def test_from_raw_converts_and_orders(self):
        ob = book(bids=[(100.5, 1), (100, 2)], asks=[(101, 0.5), (102, 3)])
        assert ob.best_bid.price == Decimal("100.5")
        assert ob.best_ask.quantity == Decimal("0.5")
        assert ob.mid == Decimal("100.75")
        assert ob.spread_bps == (Decimal("0.5") / Decimal("100.75")) * 10000

    def test_extra_level_fields_are_ignored(self):
        ob = Orderbook.from_raw("x", "BTC/USDT", [[100, 1, 1700000000]], [[101, 1, 5]], received_ms=5)
        assert ob.best_bid.quantity == 1

    def test_zero_quantity_levels_dropped(self):
        ob = book(bids=[(100, 0), (99, 1)])
        assert ob.best_bid.price == 99

    def test_timestamp_falls_back_to_receive_time(self):
        ob = Orderbook.from_raw("x", "S/T", [[1, 1]], [[2, 1]], received_ms=123, timestamp_ms=None)
        assert ob.timestamp_ms == 123

    @pytest.mark.parametrize(
        ("bids", "asks", "msg"),
        [
            ([], [(101, 1)], "empty"),
            ([(100, 1)], [], "empty"),
            ([(99, 1), (100, 1)], [(101, 1)], "bids not descending"),
            ([(100, 1)], [(102, 1), (101, 1)], "asks not ascending"),
            ([(102, 1)], [(101, 1)], "crossed"),
            ([(-1, 1)], [(101, 1)], "non-positive"),
            ([(100, -1)], [(101, 1)], "non-positive"),
            ([(100,)], [(101, 1)], "malformed"),
            (["junk"], [(101, 1)], "malformed"),
        ],
    )
    def test_invalid_books_rejected(self, bids, asks, msg):
        with pytest.raises(InvalidOrderbookError, match=msg):
            book(bids=bids, asks=asks)

    def test_locked_book_allowed(self):
        assert book(bids=[(100, 1)], asks=[(100, 1)]).spread_bps == 0


def _opp(**kw):
    base = dict(
        symbol="BTC/USDT",
        buy_exchange="a",
        sell_exchange="b",
        quantity=Decimal("0.5"),
        buy_vwap=Decimal(100),
        sell_vwap=Decimal(101),
        buy_cost=Decimal("50.05"),
        sell_proceeds=Decimal("50.4495"),
        net_profit=Decimal("0.3995"),
        net_bps=Decimal("79.82"),
        gross_bps=Decimal(100),
        levels_used=2,
        observed_ms=1,
    )
    base.update(kw)
    return Opportunity(**base)


def test_opportunity_legs_and_serialisation():
    opp = _opp()
    buy, sell = opp.legs()
    assert (buy.side, buy.exchange, buy.price, buy.type) == (Side.BUY, "a", Decimal(100), OrderType.IOC)
    assert (sell.side, sell.exchange, sell.quantity) == (Side.SELL, "b", Decimal("0.5"))
    d = opp.to_dict()
    assert d["route"] == "BTC/USDT a->b"
    assert d["net_bps"] == "79.82"
    assert all(isinstance(v, (str, int)) for v in d.values())  # JSON/CSV safe, no floats


def test_route_quote_dict():
    q = RouteQuote("ETH/USDT", "x", "y", Decimal(1), Decimal(2), Decimal("12.346"), Decimal("-3.21"))
    assert q.route == "ETH/USDT x->y"
    assert q.to_dict()["gross_bps"] == "12.35"
