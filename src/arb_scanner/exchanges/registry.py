"""Exchange adapter factory.

Replaces the original ``connect_exchange`` helper, which imported
``exchange.<name>`` dynamically (wrong package name, no modules behind it, and
an arbitrary-import risk for user-supplied names). Names are now checked against
an explicit allow-list and mapped to a public ccxt adapter or the simulator.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arb_scanner.config import Config
    from arb_scanner.exchanges.base import ExchangeAdapter

# Exchanges verified to serve public spot order books through ccxt.
SUPPORTED_EXCHANGES = frozenset(
    {"binance", "bybit", "okx", "kraken", "kucoin", "gate", "coinbase", "bitget", "mexc", "htx"}
)


def connect_exchange(name: str, config: Config, market=None) -> ExchangeAdapter:
    """Create the adapter for ``name`` according to ``config.mode``."""
    from arb_scanner.exchanges.ccxt_public import CcxtPublicAdapter
    from arb_scanner.exchanges.simulated import SimulatedExchange, SimulatedMarket

    name = name.strip().lower()
    if name not in SUPPORTED_EXCHANGES:
        raise ValueError(f"unsupported exchange {name!r}")
    settings = next((e for e in config.exchanges if e.name == name), None)
    fee_override = settings.taker_fee if settings else None

    if config.mode == "simulated":
        sim = config.simulation
        if market is None:
            market = SimulatedMarket(sim.seed, dict(sim.base_prices), sim.volatility_bps)
        return SimulatedExchange(
            name,
            market,
            seed=sim.seed,
            taker_fee=fee_override if fee_override is not None else sim.taker_fee,
            spread_bps=sim.spread_bps,
            dislocation_probability=sim.dislocation_probability,
            dislocation_bps=sim.dislocation_bps,
            failure_rate=sim.failure_rate,
        )

    net = config.network
    return CcxtPublicAdapter(
        name,
        timeout_ms=net.timeout_ms,
        max_retries=net.max_retries,
        backoff_base=net.backoff_base_seconds,
        backoff_max=net.backoff_max_seconds,
        taker_fee_override=fee_override,
    )


def build_adapters(config: Config) -> dict[str, ExchangeAdapter]:
    """One adapter per configured exchange; simulated exchanges share one market."""
    market = None
    if config.mode == "simulated":
        from arb_scanner.exchanges.simulated import SimulatedMarket

        sim = config.simulation
        market = SimulatedMarket(sim.seed, dict(sim.base_prices), sim.volatility_bps)
    return {name: connect_exchange(name, config, market) for name in config.exchange_names}
