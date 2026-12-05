"""Market-data and opportunity models.

All prices, quantities and money values are :class:`~decimal.Decimal`. Exchange
payloads arrive as floats or strings, so they are converted through ``str`` to
avoid binary floating-point artefacts (``Decimal(0.1)`` != ``Decimal("0.1")``).

Quantities are always expressed in the *base* asset (BTC in ``BTC/USDT``) and
notional values in the *quote* asset (USDT). The original skeleton had both an
``amount`` and a ``size`` field with no documented difference; they are replaced
by a single, explicit ``quantity``.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from itertools import pairwise
from typing import Any

BPS = Decimal(10_000)


class Side(Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(Enum):
    LIMIT = "limit"
    MARKET = "market"
    LIMIT_MAKER = "limit_maker"
    IOC = "ioc"
    FOK = "fok"


class InvalidOrderbookError(ValueError):
    """Raised when an order book payload is malformed or internally inconsistent."""


def to_decimal(value: Any) -> Decimal:
    """Convert an exchange-provided number to ``Decimal`` without float artefacts."""
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, bool) or value is None:
        raise InvalidOrderbookError(f"not a number: {value!r}")
    elif isinstance(value, (int, float, str)):
        try:
            result = Decimal(str(value))
        except ArithmeticError as exc:  # decimal.InvalidOperation
            raise InvalidOrderbookError(f"not a number: {value!r}") from exc
    else:
        raise InvalidOrderbookError(f"not a number: {value!r}")
    if not result.is_finite():
        raise InvalidOrderbookError(f"non-finite number: {value!r}")
    return result


@dataclass(frozen=True, slots=True)
class PriceLevel:
    price: Decimal
    quantity: Decimal  # base asset


def _parse_levels(raw: Iterable[Sequence[Any]], side: str) -> tuple[PriceLevel, ...]:
    levels: list[PriceLevel] = []
    for entry in raw:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            raise InvalidOrderbookError(f"malformed {side} level: {entry!r}")
        price, quantity = to_decimal(entry[0]), to_decimal(entry[1])
        if price <= 0 or quantity < 0:
            raise InvalidOrderbookError(f"non-positive {side} level: {entry!r}")
        if quantity == 0:  # some feeds send zero-size levels as deletions
            continue
        levels.append(PriceLevel(price, quantity))
    return tuple(levels)


@dataclass(frozen=True)
class Orderbook:
    """A validated order book snapshot. Bids best-first (descending), asks best-first (ascending)."""

    exchange: str
    symbol: str
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]
    timestamp_ms: int  # exchange timestamp, or receive time when the exchange gives none
    received_ms: int  # local time the snapshot was received

    def __post_init__(self) -> None:
        if not self.bids or not self.asks:
            raise InvalidOrderbookError(f"{self.exchange} {self.symbol}: empty book side")
        for a, b in pairwise(self.bids):
            if b.price > a.price:
                raise InvalidOrderbookError(f"{self.exchange} {self.symbol}: bids not descending")
        for a, b in pairwise(self.asks):
            if b.price < a.price:
                raise InvalidOrderbookError(f"{self.exchange} {self.symbol}: asks not ascending")
        if self.best_bid.price > self.best_ask.price:
            raise InvalidOrderbookError(
                f"{self.exchange} {self.symbol}: crossed book (bid {self.best_bid.price} > ask {self.best_ask.price})"
            )

    @classmethod
    def from_raw(
        cls,
        exchange: str,
        symbol: str,
        bids: Iterable[Sequence[Any]],
        asks: Iterable[Sequence[Any]],
        received_ms: int,
        timestamp_ms: int | None = None,
    ) -> Orderbook:
        """Build from ``[[price, quantity, ...], ...]`` lists as returned by ccxt."""
        return cls(
            exchange=exchange,
            symbol=symbol,
            bids=_parse_levels(bids, "bid"),
            asks=_parse_levels(asks, "ask"),
            timestamp_ms=int(timestamp_ms) if timestamp_ms else received_ms,
            received_ms=received_ms,
        )

    @property
    def best_bid(self) -> PriceLevel:
        return self.bids[0]

    @property
    def best_ask(self) -> PriceLevel:
        return self.asks[0]

    @property
    def mid(self) -> Decimal:
        return (self.best_bid.price + self.best_ask.price) / 2

    @property
    def spread_bps(self) -> Decimal:
        return (self.best_ask.price - self.best_bid.price) / self.mid * BPS


@dataclass(frozen=True, slots=True)
class OrderProposal:
    """One leg of an opportunity: what *would* be sent. The scanner never sends it."""

    exchange: str
    symbol: str
    side: Side
    price: Decimal  # volume-weighted average fill price across the walked levels
    quantity: Decimal  # base asset
    type: OrderType = OrderType.IOC


@dataclass(frozen=True)
class MarketInfo:
    """Per-exchange market metadata used for fees and order-size rounding."""

    symbol: str
    taker_fee: Decimal  # fraction, e.g. 0.001 = 0.1 %
    amount_step: Decimal | None = None  # smallest base-quantity increment
    min_amount: Decimal | None = None
    min_notional: Decimal | None = None


@dataclass(frozen=True)
class RouteQuote:
    """Top-of-book view of one directed route: buy on ``buy_exchange``, sell on ``sell_exchange``."""

    symbol: str
    buy_exchange: str
    sell_exchange: str
    best_ask: Decimal  # on buy_exchange
    best_bid: Decimal  # on sell_exchange
    gross_bps: Decimal  # (bid - ask) / ask, before fees
    net_bps: Decimal  # same, after both taker fees

    @property
    def route(self) -> str:
        return f"{self.symbol} {self.buy_exchange}->{self.sell_exchange}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "symbol": self.symbol,
            "buy_exchange": self.buy_exchange,
            "sell_exchange": self.sell_exchange,
            "best_ask": str(self.best_ask),
            "best_bid": str(self.best_bid),
            "gross_bps": f"{self.gross_bps:.2f}",
            "net_bps": f"{self.net_bps:.2f}",
        }


@dataclass(frozen=True)
class Opportunity:
    """A depth-aware, fee-adjusted, size-rounded arbitrage opportunity (theoretical)."""

    symbol: str
    buy_exchange: str
    sell_exchange: str
    quantity: Decimal  # base asset executable on both sides
    buy_vwap: Decimal
    sell_vwap: Decimal
    buy_cost: Decimal  # quote spent including taker fee
    sell_proceeds: Decimal  # quote received net of taker fee
    net_profit: Decimal  # sell_proceeds - buy_cost - fixed costs
    net_bps: Decimal  # net_profit / buy_cost
    gross_bps: Decimal  # top-of-book, before fees
    levels_used: int  # total book levels consumed across both sides
    observed_ms: int

    @property
    def route(self) -> str:
        return f"{self.symbol} {self.buy_exchange}->{self.sell_exchange}"

    def legs(self) -> tuple[OrderProposal, OrderProposal]:
        return (
            OrderProposal(self.buy_exchange, self.symbol, Side.BUY, self.buy_vwap, self.quantity),
            OrderProposal(self.sell_exchange, self.symbol, Side.SELL, self.sell_vwap, self.quantity),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "observed_ms": self.observed_ms,
            "route": self.route,
            "symbol": self.symbol,
            "buy_exchange": self.buy_exchange,
            "sell_exchange": self.sell_exchange,
            "quantity": str(self.quantity),
            "buy_vwap": str(self.buy_vwap),
            "sell_vwap": str(self.sell_vwap),
            "buy_cost": str(self.buy_cost),
            "sell_proceeds": str(self.sell_proceeds),
            "net_profit": str(self.net_profit),
            "net_bps": f"{self.net_bps:.2f}",
            "gross_bps": f"{self.gross_bps:.2f}",
            "levels_used": self.levels_used,
        }
