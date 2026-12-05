"""Scan orchestration: fetch books concurrently, analyse, track, notify listeners.

One *cycle* fetches a fresh order book for every (exchange, symbol) pair in
parallel, drops stale or failed snapshots, evaluates every route, and hands a
:class:`ScanResult` to the registered listeners (exporters, alerts, dashboard).

Reliability features:

* **Circuit breaker** - an exchange that fails ``circuit_breaker_failures`` requests
  in a row is paused for ``circuit_breaker_cooldown_cycles`` cycles, so one dead
  venue does not slow every cycle down with timeouts.
* **Lazy market loading** - market metadata that failed to load is retried on the
  next cycle instead of aborting the run.
* **Listener isolation** - an exception in an exporter or alert sink is logged and
  never stops the scan loop.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from arb_scanner.analysis import analyse_symbol
from arb_scanner.config import Config
from arb_scanner.exchanges.base import ExchangeAdapter, ExchangeError, PermanentExchangeError
from arb_scanner.models import MarketInfo, Opportunity, Orderbook, RouteQuote

log = logging.getLogger(__name__)

Listener = Callable[["ScanResult"], None]


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class ExchangeHealth:
    name: str
    requests: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    latency_total_ms: float = 0.0
    last_latency_ms: float | None = None
    last_error: str | None = None
    paused_until_cycle: int = 0
    breaker_trips: int = 0

    @property
    def success_rate(self) -> float:
        return 1.0 if not self.requests else (self.requests - self.failures) / self.requests

    @property
    def avg_latency_ms(self) -> float | None:
        ok = self.requests - self.failures
        return self.latency_total_ms / ok if ok else None

    def status(self, cycle: int) -> str:
        if cycle < self.paused_until_cycle:
            return "paused"
        return "degraded" if self.consecutive_failures else "ok"

    def to_dict(self, cycle: int) -> dict[str, Any]:
        return {
            "exchange": self.name,
            "status": self.status(cycle),
            "requests": self.requests,
            "failures": self.failures,
            "success_rate": round(self.success_rate, 4),
            "avg_latency_ms": None if self.avg_latency_ms is None else round(self.avg_latency_ms, 1),
            "last_latency_ms": None if self.last_latency_ms is None else round(self.last_latency_ms, 1),
            "breaker_trips": self.breaker_trips,
            "last_error": self.last_error,
        }


@dataclass
class Episode:
    """A route that stayed profitable over consecutive cycles."""

    route: str
    symbol: str
    buy_exchange: str
    sell_exchange: str
    first_seen_ms: int
    last_seen_ms: int
    cycles: int = 1
    peak_net_bps: Decimal = Decimal(0)
    peak_net_profit: Decimal = Decimal(0)

    @property
    def duration_ms(self) -> int:
        return self.last_seen_ms - self.first_seen_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "first_seen_ms": self.first_seen_ms,
            "last_seen_ms": self.last_seen_ms,
            "cycles": self.cycles,
            "peak_net_bps": f"{self.peak_net_bps:.2f}",
            "peak_net_profit": str(self.peak_net_profit),
        }


class OpportunityTracker:
    """Groups per-cycle opportunities into episodes to measure how long edges persist."""

    def __init__(self, max_closed: int = 10_000) -> None:
        self.open: dict[str, Episode] = {}
        self.closed: deque[Episode] = deque(maxlen=max_closed)

    def update(self, observed_ms: int, opportunities: Iterable[Opportunity]) -> list[Opportunity]:
        """Record this cycle; return opportunities whose route was not open last cycle."""
        seen: set[str] = set()
        new: list[Opportunity] = []
        for opp in opportunities:
            seen.add(opp.route)
            episode = self.open.get(opp.route)
            if episode is None:
                episode = Episode(
                    opp.route, opp.symbol, opp.buy_exchange, opp.sell_exchange, observed_ms, observed_ms, 0
                )
                self.open[opp.route] = episode
                new.append(opp)
            episode.cycles += 1
            episode.last_seen_ms = observed_ms
            episode.peak_net_bps = max(episode.peak_net_bps, opp.net_bps)
            episode.peak_net_profit = max(episode.peak_net_profit, opp.net_profit)
        for route in [r for r in self.open if r not in seen]:
            self.closed.append(self.open.pop(route))
        return new

    def all_episodes(self) -> list[Episode]:
        return [*self.closed, *self.open.values()]


@dataclass
class FetchError:
    exchange: str
    symbol: str
    error: str
    transient: bool


@dataclass
class ScanResult:
    cycle: int
    started_ms: int
    duration_ms: float
    books: dict[tuple[str, str], Orderbook] = field(default_factory=dict)
    quotes: list[RouteQuote] = field(default_factory=list)
    opportunities: list[Opportunity] = field(default_factory=list)
    new_opportunities: list[Opportunity] = field(default_factory=list)
    errors: list[FetchError] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    paused_exchanges: list[str] = field(default_factory=list)

    def best_quote(self) -> RouteQuote | None:
        return max(self.quotes, key=lambda q: q.net_bps, default=None)

    def summary(self) -> dict[str, Any]:
        best = self.best_quote()
        return {
            "cycle": self.cycle,
            "started_ms": self.started_ms,
            "duration_ms": round(self.duration_ms, 1),
            "books": len(self.books),
            "routes": len(self.quotes),
            "opportunities": len(self.opportunities),
            "new_opportunities": len(self.new_opportunities),
            "errors": [f"{e.exchange} {e.symbol}: {e.error}" for e in self.errors],
            "skipped": [f"{route}: {reason}" for route, reason in self.skipped],
            "paused_exchanges": self.paused_exchanges,
            "best_route": best.to_dict() if best else None,
            "top_opportunities": [o.to_dict() for o in self.opportunities[:5]],
        }


class Scanner:
    def __init__(
        self,
        config: Config,
        adapters: dict[str, ExchangeAdapter],
        *,
        listeners: Iterable[Listener] = (),
        clock_ms: Callable[[], int] = now_ms,
    ) -> None:
        self.config = config
        self.adapters = adapters
        self.listeners: list[Listener] = list(listeners)
        self.clock_ms = clock_ms
        self.health = {name: ExchangeHealth(name) for name in adapters}
        self.markets: dict[str, dict[str, MarketInfo]] = {}  # exchange -> symbol -> info
        self.tracker = OpportunityTracker()
        self.cycle = 0
        self._params = config.analysis.to_params()
        workers = min(config.scan.max_workers, max(1, len(adapters) * len(config.symbols)))
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fetch")
        self._lock = threading.Lock()

    # -- health -----------------------------------------------------------------
    def _record(self, exchange: str, ok: bool, latency_ms: float, error: str | None = None) -> None:
        h = self.health[exchange]
        h.requests += 1
        if ok:
            h.consecutive_failures = 0
            h.latency_total_ms += latency_ms
            h.last_latency_ms = latency_ms
            return
        h.failures += 1
        h.consecutive_failures += 1
        h.last_error = error
        net = self.config.network
        if h.consecutive_failures >= net.circuit_breaker_failures:
            h.paused_until_cycle = self.cycle + net.circuit_breaker_cooldown_cycles + 1
            h.breaker_trips += 1
            h.consecutive_failures = 0
            log.warning(
                "%s: circuit breaker open after %d failures; pausing for %d cycles",
                exchange,
                net.circuit_breaker_failures,
                net.circuit_breaker_cooldown_cycles,
            )

    def _active(self, exchange: str) -> bool:
        return self.cycle >= self.health[exchange].paused_until_cycle

    # -- markets ----------------------------------------------------------------
    def _load_markets(self, name: str) -> tuple[str, dict[str, MarketInfo] | ExchangeError, float]:
        start = time.perf_counter()
        try:
            markets: dict[str, MarketInfo] | ExchangeError = self.adapters[name].load_markets(self.config.symbols)
        except ExchangeError as exc:
            markets = exc
        return name, markets, (time.perf_counter() - start) * 1000

    def _ensure_markets(self, errors: list[FetchError]) -> None:
        pending = [n for n in self.adapters if n not in self.markets and self._active(n)]
        for name, markets, latency in self._pool.map(self._load_markets, pending):
            if isinstance(markets, ExchangeError):
                transient = not isinstance(markets, PermanentExchangeError)
                self._record(name, False, latency, str(markets))
                errors.append(FetchError(name, "*", str(markets), transient))
                log.error("%s: cannot load markets: %s", name, markets)
                continue
            self.markets[name] = markets
            self._record(name, True, latency)
            log.info("%s: markets loaded for %s", name, ", ".join(markets) or "no symbols")

    # -- scanning ---------------------------------------------------------------
    def _fetch(self, exchange: str, symbol: str) -> tuple[str, str, Orderbook | ExchangeError, float]:
        start = time.perf_counter()
        try:
            book: Orderbook | ExchangeError = self.adapters[exchange].fetch_order_book(symbol, self.config.scan.depth)
        except ExchangeError as exc:
            book = exc
        return exchange, symbol, book, (time.perf_counter() - start) * 1000

    def scan_once(self) -> ScanResult:
        with self._lock:
            self.cycle += 1
            started = self.clock_ms()
            t0 = time.perf_counter()
            result = ScanResult(cycle=self.cycle, started_ms=started, duration_ms=0)
            self._ensure_markets(result.errors)
            result.paused_exchanges = sorted(n for n in self.adapters if not self._active(n))

            jobs = [
                (ex, sym)
                for ex, symbols in self.markets.items()
                if self._active(ex)
                for sym in self.config.symbols
                if sym in symbols
            ]
            for exchange, symbol, book, latency in self._pool.map(lambda job: self._fetch(*job), jobs):
                if isinstance(book, ExchangeError):
                    transient = not isinstance(book, PermanentExchangeError)
                    result.errors.append(FetchError(exchange, symbol, str(book), transient))
                    if transient:
                        self._record(exchange, False, latency, str(book))
                    else:  # e.g. symbol delisted: stop asking for it
                        self.markets.get(exchange, {}).pop(symbol, None)
                    log.error("%s %s: %s", exchange, symbol, book)
                    continue
                self._record(exchange, True, latency)
                result.books[(exchange, symbol)] = book

            observed = self.clock_ms()
            max_age = self.config.scan.max_book_age_ms
            for symbol in self.config.symbols:
                books: dict[str, Orderbook] = {}
                for (ex, sym), book in result.books.items():
                    if sym != symbol:
                        continue
                    if observed - book.timestamp_ms > max_age:
                        result.skipped.append((f"{symbol} {ex}", "stale order book"))
                        continue
                    books[ex] = book
                markets = {ex: self.markets[ex][symbol] for ex in books}
                analysis = analyse_symbol(books, markets, self._params, observed)
                result.quotes.extend(analysis.quotes)
                result.opportunities.extend(analysis.opportunities)
                result.skipped.extend(analysis.skipped)

            result.opportunities.sort(key=lambda o: o.net_bps, reverse=True)
            result.new_opportunities = self.tracker.update(observed, result.opportunities)
            result.duration_ms = (time.perf_counter() - t0) * 1000

        for listener in self.listeners:
            try:
                listener(result)
            except Exception:
                log.exception("listener %r failed", listener)
        return result

    def run(
        self,
        cycles: int | None = None,
        interval: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[ScanResult]:
        """Scan ``cycles`` times (forever if None) until ``stop_event`` is set.

        Returns the results of every cycle only when ``cycles`` is bounded.
        """
        interval = self.config.scan.interval_seconds if interval is None else interval
        stop = stop_event or threading.Event()
        results: list[ScanResult] = []
        done = 0
        while not stop.is_set() and (cycles is None or done < cycles):
            started = time.perf_counter()
            result = self.scan_once()
            if cycles is not None:
                results.append(result)
            done += 1
            if cycles is not None and done >= cycles:
                break
            stop.wait(max(0.0, interval - (time.perf_counter() - started)))
        return results

    def health_snapshot(self) -> list[dict[str, Any]]:
        return [h.to_dict(self.cycle) for h in self.health.values()]

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)
        for adapter in self.adapters.values():
            try:
                adapter.close()
            except Exception:
                log.exception("closing %s failed", adapter.name)
