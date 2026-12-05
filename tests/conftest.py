"""Shared fixtures.

Every test runs with outbound network access blocked (``_block_network``), so the
suite proves it needs no exchange connectivity and no credentials. Tests marked
``network`` opt out and hit real public endpoints; they are deselected by default.
"""

from __future__ import annotations

import socket
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from arb_scanner.config import Config
from arb_scanner.exchanges.base import ExchangeAdapter, TransientExchangeError
from arb_scanner.models import MarketInfo, Orderbook

ROOT = Path(__file__).resolve().parents[1]


class NetworkBlockedError(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _block_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("network"):
        return
    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else address
        if host in ("127.0.0.1", "::1", "localhost") or self.family == getattr(socket, "AF_UNIX", None):
            return real_connect(self, address)
        raise NetworkBlockedError(f"outbound network blocked in tests: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(NetworkBlockedError(a)))


def book(
    exchange: str = "a",
    bids: list[tuple[Any, Any]] | None = None,
    asks: list[tuple[Any, Any]] | None = None,
    symbol: str = "BTC/USDT",
    ts: int = 1_000_000,
    received: int | None = None,
) -> Orderbook:
    return Orderbook.from_raw(
        exchange,
        symbol,
        bids if bids is not None else [(99, 1)],
        asks if asks is not None else [(101, 1)],
        received_ms=received if received is not None else ts,
        timestamp_ms=ts,
    )


def market(
    symbol: str = "BTC/USDT",
    fee: str = "0",
    step: str | None = None,
    min_amount: str | None = None,
    min_notional: str | None = None,
) -> MarketInfo:
    return MarketInfo(
        symbol,
        Decimal(fee),
        Decimal(step) if step else None,
        Decimal(min_amount) if min_amount else None,
        Decimal(min_notional) if min_notional else None,
    )


def base_config_dict(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "mode": "simulated",
        "symbols": ["BTC/USDT", "ETH/USDT"],
        "exchanges": [{"name": "binance"}, {"name": "bybit"}, {"name": "okx"}],
        "scan": {"interval_seconds": 0, "depth": 10},
        "analysis": {"min_net_bps": 0, "max_notional_quote": 10000, "min_notional_quote": 10},
        "alerts": {"enabled": True, "min_net_bps": 10, "cooldown_seconds": 60},
        "output": {"directory": str(tmp_path / "data")},
        "logging": {"directory": str(tmp_path / "logs")},
        "simulation": {
            "seed": 7,
            "base_prices": {"BTC/USDT": 65000, "ETH/USDT": 3200},
            "dislocation_probability": 0.1,
            "failure_rate": 0.0,
        },
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    return data


@pytest.fixture
def make_config(tmp_path: Path):
    def factory(**overrides: Any) -> Config:
        return Config.model_validate(base_config_dict(tmp_path, **overrides))

    return factory


@pytest.fixture
def write_config(tmp_path: Path):
    def factory(**overrides: Any) -> Path:
        path = tmp_path / "config.yml"
        path.write_text(yaml.safe_dump(base_config_dict(tmp_path, **overrides)), encoding="utf-8")
        return path

    return factory


class FakeAdapter(ExchangeAdapter):
    """Scriptable adapter: ``books[symbol]`` is a list of Orderbook or Exception, consumed in order
    (the last entry repeats)."""

    def __init__(
        self,
        name: str,
        books: dict[str, list[Orderbook | Exception]],
        fee: str = "0.001",
        market_errors: list[Exception] | None = None,
    ) -> None:
        self.name = name
        self.books = books
        self.fee = Decimal(fee)
        self.market_errors = list(market_errors or [])
        self.calls: dict[str, int] = {}
        self.closed = False

    def load_markets(self, symbols: list[str]) -> dict[str, MarketInfo]:
        if self.market_errors:
            raise self.market_errors.pop(0)
        return {s: MarketInfo(s, self.fee, Decimal("0.0001")) for s in symbols if s in self.books}

    def fetch_order_book(self, symbol: str, depth: int) -> Orderbook:
        n = self.calls.get(symbol, 0)
        self.calls[symbol] = n + 1
        script = self.books[symbol]
        item = script[min(n, len(script) - 1)]
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def timeout() -> TransientExchangeError:
    return TransientExchangeError("simulated timeout")
