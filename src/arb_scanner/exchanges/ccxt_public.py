"""Public (unauthenticated) market-data adapter built on ccxt.

* No API keys are ever passed to ccxt: only public endpoints are used.
* Built-in ccxt rate limiting is enabled and every request has a timeout.
* Network errors, timeouts, rate limits and malformed responses are retried with
  exponential backoff and jitter; rejected requests (e.g. unknown symbol) are not.
* Exchange-specific quirks are normalised here, e.g. KuCoin only accepts order
  book depths of 20 or 100.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, TypeVar

import ccxt

from arb_scanner.exchanges.base import (
    ExchangeAdapter,
    MarketNotFoundError,
    PermanentExchangeError,
    TransientExchangeError,
)
from arb_scanner.models import InvalidOrderbookError, MarketInfo, Orderbook, to_decimal

log = logging.getLogger(__name__)
T = TypeVar("T")

# Depth values accepted by the exchange's order book endpoint, when restricted.
ALLOWED_DEPTHS: dict[str, tuple[int, ...]] = {
    "kucoin": (20, 100),
    "binance": (5, 10, 20, 50, 100, 500, 1000, 5000),
}
DEFAULT_TAKER_FEE = Decimal("0.001")

RETRYABLE: tuple[type[BaseException], ...] = (ccxt.NetworkError, ccxt.BadResponse, InvalidOrderbookError)


def request_depth(exchange: str, depth: int) -> int:
    """Smallest depth the exchange accepts that is >= ``depth`` (or its maximum)."""
    allowed = ALLOWED_DEPTHS.get(exchange)
    if not allowed:
        return depth
    return next((d for d in allowed if d >= depth), allowed[-1])


def _amount_step(precision: Any, mode: int) -> Decimal | None:
    if precision is None:
        return None
    if mode == ccxt.TICK_SIZE:
        return to_decimal(precision)
    if mode == ccxt.DECIMAL_PLACES:
        return Decimal(1).scaleb(-int(precision))
    return None  # SIGNIFICANT_DIGITS: no fixed step


def _optional_decimal(value: Any) -> Decimal | None:
    return None if value in (None, 0) else to_decimal(value)


class CcxtPublicAdapter(ExchangeAdapter):
    def __init__(
        self,
        name: str,
        *,
        timeout_ms: int = 10_000,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        taker_fee_override: Decimal | None = None,
        client: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.name = name
        if client is None:
            exchange_class = getattr(ccxt, name)
            client = exchange_class({"timeout": timeout_ms, "enableRateLimit": True})
        self._client = client
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._fee_override = taker_fee_override
        self._sleep = sleep
        self._clock_ms = clock_ms

    def _backoff(self, attempt: int) -> float:
        delay = min(self._backoff_max, self._backoff_base * (2**attempt))
        return delay * random.uniform(0.5, 1.0)  # noqa: S311 - jitter, not crypto

    def _call(self, what: str, fn: Callable[[], T]) -> T:
        for attempt in range(self._max_retries + 1):
            try:
                return fn()
            except ccxt.BadSymbol as exc:
                raise MarketNotFoundError(f"{self.name}: {what}: {exc}") from exc
            except RETRYABLE as exc:
                if attempt >= self._max_retries:
                    raise TransientExchangeError(
                        f"{self.name}: {what} failed after {attempt + 1} attempts: {type(exc).__name__}: {exc}"
                    ) from exc
                delay = self._backoff(attempt)
                log.warning(
                    "%s: %s failed (%s), retry %d/%d in %.2fs",
                    self.name,
                    what,
                    type(exc).__name__,
                    attempt + 1,
                    self._max_retries,
                    delay,
                )
                self._sleep(delay)
            except ccxt.BaseError as exc:
                raise PermanentExchangeError(f"{self.name}: {what}: {type(exc).__name__}: {exc}") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def load_markets(self, symbols: list[str]) -> dict[str, MarketInfo]:
        markets = self._call("load_markets", self._client.load_markets)
        mode = getattr(self._client, "precisionMode", ccxt.TICK_SIZE)
        result: dict[str, MarketInfo] = {}
        for symbol in symbols:
            market = markets.get(symbol)
            if not market or market.get("active") is False:
                log.info("%s does not list an active %s market; skipping it", self.name, symbol)
                continue
            limits = market.get("limits") or {}
            taker = self._fee_override
            if taker is None:
                taker = _optional_decimal(market.get("taker")) or DEFAULT_TAKER_FEE
            result[symbol] = MarketInfo(
                symbol=symbol,
                taker_fee=taker,
                amount_step=_amount_step((market.get("precision") or {}).get("amount"), mode),
                min_amount=_optional_decimal((limits.get("amount") or {}).get("min")),
                min_notional=_optional_decimal((limits.get("cost") or {}).get("min")),
            )
        return result

    def fetch_order_book(self, symbol: str, depth: int) -> Orderbook:
        limit = request_depth(self.name, depth)

        def fetch() -> Orderbook:
            raw = self._client.fetch_order_book(symbol, limit)
            if not isinstance(raw, dict):
                raise InvalidOrderbookError(f"unexpected order book payload type {type(raw).__name__}")
            return Orderbook.from_raw(
                self.name,
                symbol,
                (raw.get("bids") or [])[:depth],
                (raw.get("asks") or [])[:depth],
                received_ms=self._clock_ms(),
                timestamp_ms=raw.get("timestamp"),
            )

        return self._call(f"fetch_order_book({symbol})", fetch)

    def close(self) -> None:
        session = getattr(self._client, "session", None)
        if session is not None:
            session.close()
