from decimal import Decimal

import ccxt
import pytest

from arb_scanner.exchanges.base import MarketNotFoundError, PermanentExchangeError, TransientExchangeError
from arb_scanner.exchanges.ccxt_public import CcxtPublicAdapter, request_depth

BOOK = {"bids": [[100.5, 1.0, 3], [100.0, 2.0, 1]], "asks": [[101.0, 0.5, 2]], "timestamp": 1_700_000_000_000}
MARKETS = {
    "BTC/USDT": {
        "active": True,
        "taker": 0.001,
        "precision": {"amount": 1e-05, "price": 0.01},
        "limits": {"amount": {"min": 1e-05}, "cost": {"min": 5.0}},
    },
    "OLD/USDT": {"active": False, "taker": 0.001, "precision": {}, "limits": {}},
    "NOFEE/USDT": {"active": True, "precision": {"amount": None}, "limits": {"amount": {}, "cost": {}}},
}


class FakeClient:
    def __init__(self, book_script=None, market_script=None, precision_mode=ccxt.TICK_SIZE):
        self.book_script = list(book_script or [BOOK])
        self.market_script = list(market_script or [MARKETS])
        self.precisionMode = precision_mode
        self.book_calls = []
        self.session = None

    @staticmethod
    def _next(script):
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def fetch_order_book(self, symbol, limit):
        self.book_calls.append((symbol, limit))
        return self._next(self.book_script)

    def load_markets(self):
        return self._next(self.market_script)


def adapter(client, name="binance", **kw):
    sleeps = []
    a = CcxtPublicAdapter(name, client=client, sleep=sleeps.append, clock_ms=lambda: 42, max_retries=3, **kw)
    return a, sleeps


def test_fetch_order_book_parses_and_trims():
    client = FakeClient()
    a, _ = adapter(client)
    ob = a.fetch_order_book("BTC/USDT", depth=1)
    assert ob.exchange == "binance" and ob.symbol == "BTC/USDT"
    assert ob.best_bid.price == Decimal("100.5") and len(ob.bids) == 1
    assert ob.timestamp_ms == 1_700_000_000_000 and ob.received_ms == 42
    assert client.book_calls == [("BTC/USDT", 5)]  # binance minimum allowed depth


@pytest.mark.parametrize(
    ("exchange", "depth", "expected"),
    [("kucoin", 5, 20), ("kucoin", 20, 20), ("kucoin", 21, 100), ("kucoin", 500, 100), ("okx", 37, 37)],
)
def test_request_depth_normalisation(exchange, depth, expected):
    assert request_depth(exchange, depth) == expected


@pytest.mark.parametrize(
    "error",
    [ccxt.RequestTimeout("t"), ccxt.RateLimitExceeded("r"), ccxt.ExchangeNotAvailable("x"), ccxt.BadResponse("b")],
)
def test_retries_transient_errors_then_succeeds(error):
    client = FakeClient(book_script=[error, error, BOOK])
    a, sleeps = adapter(client, backoff_base=1.0, backoff_max=100)
    assert a.fetch_order_book("BTC/USDT", 5).best_ask.price == 101
    assert len(client.book_calls) == 3
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 1.0 and 1.0 <= sleeps[1] <= 2.0  # exponential backoff with jitter


def test_backoff_capped():
    client = FakeClient(book_script=[ccxt.NetworkError("n")] * 3 + [BOOK])
    a, sleeps = adapter(client, backoff_base=10, backoff_max=3)
    a.fetch_order_book("BTC/USDT", 5)
    assert max(sleeps) <= 3


def test_gives_up_after_max_retries():
    client = FakeClient(book_script=[ccxt.RequestTimeout("slow")])
    a, sleeps = adapter(client)
    with pytest.raises(TransientExchangeError, match="after 4 attempts"):
        a.fetch_order_book("BTC/USDT", 5)
    assert len(client.book_calls) == 4 and len(sleeps) == 3


@pytest.mark.parametrize("payload", [None, "html error page", {"bids": [[1, 1]], "asks": [[0.5, 1]]}, {"bids": []}])
def test_invalid_payloads_are_retried_then_transient(payload):
    a, _ = adapter(FakeClient(book_script=[payload]))
    with pytest.raises(TransientExchangeError):
        a.fetch_order_book("BTC/USDT", 5)


def test_bad_symbol_is_market_not_found_without_retry():
    client = FakeClient(book_script=[ccxt.BadSymbol("unknown")])
    a, sleeps = adapter(client)
    with pytest.raises(MarketNotFoundError):
        a.fetch_order_book("XXX/USDT", 5)
    assert len(client.book_calls) == 1 and not sleeps


@pytest.mark.parametrize("error", [ccxt.ExchangeError("e"), ccxt.AuthenticationError("auth"), ccxt.BadRequest("b")])
def test_other_exchange_errors_are_permanent(error):
    a, sleeps = adapter(FakeClient(book_script=[error]))
    with pytest.raises(PermanentExchangeError):
        a.fetch_order_book("BTC/USDT", 5)
    assert not sleeps


def test_load_markets_metadata():
    a, _ = adapter(FakeClient())
    markets = a.load_markets(["BTC/USDT", "OLD/USDT", "MISSING/USDT", "NOFEE/USDT"])
    assert set(markets) == {"BTC/USDT", "NOFEE/USDT"}  # inactive and unlisted skipped
    btc = markets["BTC/USDT"]
    assert (btc.taker_fee, btc.amount_step, btc.min_amount, btc.min_notional) == (
        Decimal("0.001"),
        Decimal("0.00001"),
        Decimal("0.00001"),
        Decimal(5),
    )
    nofee = markets["NOFEE/USDT"]
    assert nofee.taker_fee == Decimal("0.001") and nofee.amount_step is None and nofee.min_notional is None


def test_fee_override_wins():
    a, _ = adapter(FakeClient(), taker_fee_override=Decimal("0.0002"))
    assert a.load_markets(["BTC/USDT"])["BTC/USDT"].taker_fee == Decimal("0.0002")


def test_decimal_places_precision_mode():
    markets = {"BTC/USDT": {"taker": 0.002, "precision": {"amount": 4}, "limits": {}}}
    a, _ = adapter(FakeClient(market_script=[markets], precision_mode=ccxt.DECIMAL_PLACES))
    assert a.load_markets(["BTC/USDT"])["BTC/USDT"].amount_step == Decimal("0.0001")


def test_significant_digits_mode_has_no_step():
    markets = {"BTC/USDT": {"taker": 0.002, "precision": {"amount": 4}, "limits": {}}}
    a, _ = adapter(FakeClient(market_script=[markets], precision_mode=ccxt.SIGNIFICANT_DIGITS))
    assert a.load_markets(["BTC/USDT"])["BTC/USDT"].amount_step is None


def test_load_markets_retries():
    client = FakeClient(market_script=[ccxt.NetworkError("down"), MARKETS])
    a, sleeps = adapter(client)
    assert "BTC/USDT" in a.load_markets(["BTC/USDT"])
    assert len(sleeps) == 1


def test_real_ccxt_client_is_public_only_with_timeout_and_rate_limit():
    a = CcxtPublicAdapter("kraken", timeout_ms=4321)
    client = a._client
    assert isinstance(client, ccxt.kraken)
    assert client.timeout == 4321 and client.enableRateLimit is True
    assert not client.apiKey and not client.secret
    a.close()


def test_close_closes_session():
    class Session:
        closed = False

        def close(self):
            self.closed = True

    client = FakeClient()
    client.session = Session()
    a, _ = adapter(client)
    a.close()
    assert client.session.closed
