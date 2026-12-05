"""Exchange adapter interface.

Adapters are deliberately **read-only**: the interface has no order, balance or
withdrawal methods, so the scanner cannot place trades whatever its config says.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from arb_scanner.models import MarketInfo, Orderbook


class ExchangeError(Exception):
    """Base class for adapter errors."""


class TransientExchangeError(ExchangeError):
    """Network problem, timeout or rate limit: worth retrying later."""


class PermanentExchangeError(ExchangeError):
    """Request rejected (unknown symbol, bad parameters): retrying will not help."""


class MarketNotFoundError(PermanentExchangeError):
    """The exchange does not list the requested symbol."""


class ExchangeAdapter(ABC):
    name: str

    @abstractmethod
    def load_markets(self, symbols: list[str]) -> dict[str, MarketInfo]:
        """Fetch metadata for the requested symbols; symbols not listed are omitted."""

    @abstractmethod
    def fetch_order_book(self, symbol: str, depth: int) -> Orderbook:
        """Fetch and validate a depth-limited order book snapshot."""

    def close(self) -> None:  # noqa: B027 - optional hook
        """Release network resources."""
