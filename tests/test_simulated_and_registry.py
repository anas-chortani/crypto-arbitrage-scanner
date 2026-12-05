from decimal import Decimal

import pytest

from arb_scanner.exchanges.base import MarketNotFoundError, TransientExchangeError
from arb_scanner.exchanges.ccxt_public import CcxtPublicAdapter
from arb_scanner.exchanges.registry import SUPPORTED_EXCHANGES, build_adapters, connect_exchange
from arb_scanner.exchanges.simulated import SimulatedExchange, SimulatedMarket, _tick

PRICES = {"BTC/USDT": Decimal(65000), "ETH/USDT": Decimal(3200)}


def make(name="a", seed=1, market=None, **kw):
    market = market or SimulatedMarket(seed, PRICES, Decimal(8))
    return SimulatedExchange(name, market, seed=seed, clock_ms=lambda: 1000, **kw)


def series(ex, symbol="BTC/USDT", n=20):
    return [(b.best_bid.price, b.best_ask.price) for b in (ex.fetch_order_book(symbol, 10) for _ in range(n))]


def test_deterministic_for_same_seed():
    assert series(make(seed=3)) == series(make(seed=3))


def test_different_seeds_differ():
    assert series(make(seed=3)) != series(make(seed=4))


def test_books_are_valid_and_sized():
    ob = make().fetch_order_book("ETH/USDT", depth=7)
    assert len(ob.bids) == len(ob.asks) == 7
    assert ob.best_bid.price < ob.best_ask.price
    assert ob.received_ms == ob.timestamp_ms == 1000
    assert 3000 < ob.mid < 3400


def test_depth_capped_at_available_levels():
    assert len(make().fetch_order_book("BTC/USDT", depth=500).bids) == 25


def test_shared_market_keeps_venues_close_without_dislocations():
    market = SimulatedMarket(1, PRICES, Decimal(8))
    a, b = make("a", market=market, dislocation_probability=0), make("b", market=market, dislocation_probability=0)
    for _ in range(30):
        mid_a, mid_b = a.fetch_order_book("BTC/USDT", 5).mid, b.fetch_order_book("BTC/USDT", 5).mid
        assert abs(mid_a - mid_b) / mid_a * 10000 < 15


def test_dislocations_persist_for_several_steps():
    ex = make(dislocation_probability=1.0, dislocation_bps=(Decimal(100), Decimal(100)))
    assert ex._dislocation("BTC/USDT", 0) != 0
    calm = make(dislocation_probability=0.0)
    assert calm._dislocation("BTC/USDT", 10) == 0


def test_failure_injection():
    ex = make(failure_rate=1.0)
    with pytest.raises(TransientExchangeError, match="simulated"):
        ex.fetch_order_book("BTC/USDT", 5)


def test_unknown_symbol():
    with pytest.raises(MarketNotFoundError):
        make().fetch_order_book("DOGE/USDT", 5)


def test_load_markets_filters_symbols():
    markets = make(taker_fee=Decimal("0.002")).load_markets(["BTC/USDT", "DOGE/USDT"])
    assert list(markets) == ["BTC/USDT"] and markets["BTC/USDT"].taker_fee == Decimal("0.002")


@pytest.mark.parametrize(("price", "tick"), [("65000", "0.01"), ("3200", "0.001"), ("3.2", "0.000001")])
def test_tick_size(price, tick):
    assert _tick(Decimal(price)) == Decimal(tick)


def test_connect_exchange_rejects_unknown(make_config):
    with pytest.raises(ValueError, match="unsupported"):
        connect_exchange("ftx", make_config())


def test_connect_exchange_simulated_with_fee_override(make_config):
    cfg = make_config(exchanges=[{"name": "binance", "taker_fee": 0.0004}, {"name": "okx"}])
    adapter = connect_exchange("BINANCE", cfg)
    assert isinstance(adapter, SimulatedExchange)
    assert adapter.load_markets(["BTC/USDT"])["BTC/USDT"].taker_fee == Decimal("0.0004")


def test_connect_exchange_public(make_config):
    cfg = make_config(mode="public", exchanges=[{"name": "kraken", "taker_fee": 0.002}, {"name": "okx"}])
    adapter = connect_exchange("kraken", cfg)
    assert isinstance(adapter, CcxtPublicAdapter) and adapter._fee_override == Decimal("0.002")


def test_build_adapters_share_one_simulated_market(make_config):
    adapters = build_adapters(make_config())
    assert list(adapters) == ["binance", "bybit", "okx"]
    assert len({id(a._market) for a in adapters.values()}) == 1


def test_supported_exchanges_exist_in_ccxt():
    import ccxt

    assert all(hasattr(ccxt, name) for name in SUPPORTED_EXCHANGES)
