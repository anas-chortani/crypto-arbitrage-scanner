"""Deterministic offline market simulator.

Used for demos, CI and development without network access. A shared
:class:`SimulatedMarket` produces one reference price path per symbol (a seeded
random walk); every :class:`SimulatedExchange` quotes around it with its own
noise and, occasionally, a temporary price dislocation that creates an
arbitrage window. Transient failures can be injected to exercise retries and
the circuit breaker.

Each random draw is seeded from ``(seed, exchange, symbol, step)``, so output is
reproducible regardless of thread scheduling.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal

from arb_scanner.exchanges.base import ExchangeAdapter, MarketNotFoundError, TransientExchangeError
from arb_scanner.models import BPS, MarketInfo, Orderbook

LEVELS = 25
TOP_LEVEL_NOTIONAL = 15_000  # quote value of the first level, before noise
MAX_DISLOCATION_STEPS = 6


def _tick(price: Decimal) -> Decimal:
    """Tick size giving 6 significant digits (0.01 for 65 000, 0.000001 for 3.2)."""
    return Decimal(1).scaleb(price.adjusted() - 6)


class SimulatedMarket:
    def __init__(self, seed: int, base_prices: dict[str, Decimal], volatility_bps: Decimal) -> None:
        self._seed = seed
        self._paths = {symbol: [Decimal(price)] for symbol, price in base_prices.items()}
        self._vol = float(volatility_bps)
        self._lock = threading.Lock()

    @property
    def symbols(self) -> list[str]:
        return list(self._paths)

    def mid(self, symbol: str, step: int) -> Decimal:
        with self._lock:
            path = self._paths[symbol]
            while len(path) <= step:
                k = len(path)
                shock = random.Random(f"{self._seed}:{symbol}:{k}").gauss(0, self._vol)  # noqa: S311
                path.append(path[-1] * (1 + Decimal(str(round(shock, 6))) / BPS))
            return path[step]


class SimulatedExchange(ExchangeAdapter):
    def __init__(
        self,
        name: str,
        market: SimulatedMarket,
        *,
        seed: int = 42,
        taker_fee: Decimal = Decimal("0.001"),
        spread_bps: Decimal = Decimal(1),
        dislocation_probability: float = 0.03,
        dislocation_bps: tuple[Decimal, Decimal] = (Decimal(15), Decimal(60)),
        failure_rate: float = 0.0,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self.name = name
        self._market = market
        self._seed = seed
        self._fee = taker_fee
        self._spread_bps = spread_bps
        self._dislocation_probability = dislocation_probability
        self._dislocation_bps = (float(dislocation_bps[0]), float(dislocation_bps[1]))
        self._failure_rate = failure_rate
        self._clock_ms = clock_ms
        self._steps: dict[str, int] = {}
        self._lock = threading.Lock()

    def load_markets(self, symbols: list[str]) -> dict[str, MarketInfo]:
        return {
            s: MarketInfo(
                symbol=s,
                taker_fee=self._fee,
                amount_step=Decimal("0.00001"),
                min_amount=Decimal("0.00001"),
                min_notional=Decimal(5),
            )
            for s in symbols
            if s in self._market.symbols
        }

    def _next_step(self, symbol: str) -> int:
        with self._lock:
            step = self._steps.get(symbol, 0)
            self._steps[symbol] = step + 1
            return step

    def _dislocation(self, symbol: str, step: int) -> float:
        """Price offset (bps) from dislocation events that started at or before ``step``.

        An event starts with ``dislocation_probability`` per step, lasts 2-6 steps and
        decays linearly, so arbitrage windows persist for a few cycles before closing.
        """
        total = 0.0
        for start in range(max(0, step - MAX_DISLOCATION_STEPS + 1), step + 1):
            event = random.Random(f"{self._seed}:{self.name}:{symbol}:event:{start}")  # noqa: S311
            if event.random() >= self._dislocation_probability:
                continue
            duration = event.randint(2, MAX_DISLOCATION_STEPS)
            magnitude = event.choice((-1, 1)) * event.uniform(*self._dislocation_bps)
            age = step - start
            if age < duration:
                total += magnitude * (1 - age / duration)
        return total

    def fetch_order_book(self, symbol: str, depth: int) -> Orderbook:
        if symbol not in self._market.symbols:
            raise MarketNotFoundError(f"{self.name}: unknown symbol {symbol}")
        step = self._next_step(symbol)
        rng = random.Random(f"{self._seed}:{self.name}:{symbol}:{step}")  # noqa: S311
        if rng.random() < self._failure_rate:
            raise TransientExchangeError(f"{self.name}: simulated request timeout")

        offset_bps = rng.gauss(0, 1.5) + self._dislocation(symbol, step)
        center = self._market.mid(symbol, step) * (1 + Decimal(str(round(offset_bps, 6))) / BPS)
        tick = _tick(center)
        half_spread = max(tick, center * self._spread_bps / BPS / 2)
        best_bid = (center - half_spread).quantize(tick, rounding=ROUND_HALF_UP)
        best_ask = max(best_bid + tick, (center + half_spread).quantize(tick, rounding=ROUND_HALF_UP))
        qty_unit = Decimal(TOP_LEVEL_NOTIONAL) / center
        qty_step = Decimal("0.00001")

        def size(level: int) -> Decimal:
            factor = Decimal(str(round((1 + 0.35 * level) * rng.uniform(0.6, 1.4), 4)))
            return (qty_unit * factor).quantize(qty_step)

        bids, asks = [], []
        for i in range(min(depth, LEVELS)):
            bids.append([best_bid - tick * i * 2, size(i)])
            asks.append([best_ask + tick * i * 2, size(i)])
        return Orderbook.from_raw(self.name, symbol, bids, asks, received_ms=self._clock_ms())
