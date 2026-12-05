"""Cross-exchange arbitrage analysis (pure functions, no I/O).

For every ordered pair of exchanges (A, B) listing the same symbol, the route
"buy on A, sell on B" is evaluated in two steps:

1. **Top-of-book quote** - gross and fee-adjusted spread between A's best ask and
   B's best bid. Computed for every route, profitable or not, for monitoring.
2. **Depth-aware sizing** - walk A's asks and B's bids level by level while the
   marginal unit is still profitable after both taker fees
   (``bid * (1 - fee_sell) > ask * (1 + fee_buy)``), capped by a maximum notional.
   The quantity is rounded down to the coarser lot size of the two markets and
   checked against exchange minimums. The result is reported only if the net
   edge clears ``min_net_bps``.

The figures are *theoretical*: they assume both legs fill instantly at the
snapshot prices with inventory pre-positioned on both exchanges. Latency,
queue position, withdrawals and partial fills are out of scope.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from itertools import permutations

from arb_scanner.models import BPS, MarketInfo, Opportunity, Orderbook, PriceLevel, RouteQuote

QUOTE_PLACES = Decimal("0.00000001")
DEFAULT_QTY_PLACES = Decimal("0.00000001")
ONE = Decimal(1)


@dataclass(frozen=True)
class AnalysisParams:
    min_net_bps: Decimal = Decimal(0)
    max_notional_quote: Decimal | None = Decimal(10_000)
    min_notional_quote: Decimal = Decimal(0)
    fixed_cost_quote: Decimal = Decimal(0)  # per opportunity, e.g. amortised rebalancing cost
    max_skew_ms: int | None = 2_000  # max timestamp difference between the two books


@dataclass
class AnalysisResult:
    quotes: list[RouteQuote] = field(default_factory=list)
    opportunities: list[Opportunity] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (route, reason)


def quote_route(buy: Orderbook, sell: Orderbook, buy_fee: Decimal, sell_fee: Decimal) -> RouteQuote:
    ask, bid = buy.best_ask.price, sell.best_bid.price
    gross = (bid - ask) / ask * BPS
    net = (bid * (ONE - sell_fee) - ask * (ONE + buy_fee)) / (ask * (ONE + buy_fee)) * BPS
    return RouteQuote(buy.symbol, buy.exchange, sell.exchange, ask, bid, gross, net)


def profitable_quantity(
    asks: Sequence[PriceLevel],
    bids: Sequence[PriceLevel],
    buy_fee: Decimal,
    sell_fee: Decimal,
    max_notional: Decimal | None = None,
) -> Decimal:
    """Largest base quantity whose every marginal unit is profitable after fees.

    ``max_notional`` caps the buy cost including the buy fee.
    """
    i = j = 0
    rem_ask = asks[0].quantity if asks else Decimal(0)
    rem_bid = bids[0].quantity if bids else Decimal(0)
    qty = spent = Decimal(0)
    while i < len(asks) and j < len(bids):
        ask_all_in = asks[i].price * (ONE + buy_fee)
        if bids[j].price * (ONE - sell_fee) <= ask_all_in:
            break
        take = min(rem_ask, rem_bid)
        if max_notional is not None:
            room = (max_notional - spent) / ask_all_in
            if room <= take:
                return qty + max(room, Decimal(0))
        qty += take
        spent += take * ask_all_in
        rem_ask -= take
        rem_bid -= take
        if rem_ask == 0:
            i += 1
            rem_ask = asks[i].quantity if i < len(asks) else Decimal(0)
        if rem_bid == 0:
            j += 1
            rem_bid = bids[j].quantity if j < len(bids) else Decimal(0)
    return qty


def fill(levels: Sequence[PriceLevel], quantity: Decimal) -> tuple[Decimal, int]:
    """Notional (quote) and number of levels needed to fill ``quantity`` against ``levels``."""
    remaining, notional, used = quantity, Decimal(0), 0
    for level in levels:
        if remaining <= 0:
            break
        take = min(remaining, level.quantity)
        notional += take * level.price
        remaining -= take
        used += 1
    if remaining > 0:
        raise ValueError("insufficient depth to fill quantity")
    return notional, used


def round_quantity(quantity: Decimal, buy: MarketInfo | None, sell: MarketInfo | None) -> Decimal:
    """Round down to the coarser lot size of both markets (8 dp when unknown)."""
    steps = [m.amount_step for m in (buy, sell) if m is not None and m.amount_step]
    step = max(steps) if steps else DEFAULT_QTY_PLACES
    if quantity <= 0:
        return Decimal(0)
    return (quantity / step).to_integral_value(rounding=ROUND_DOWN) * step


def _min_amount(*markets: MarketInfo | None) -> Decimal:
    values = [m.min_amount for m in markets if m is not None and m.min_amount]
    return max(values) if values else Decimal(0)


def _min_notional(params: AnalysisParams, *markets: MarketInfo | None) -> Decimal:
    values = [m.min_notional for m in markets if m is not None and m.min_notional]
    return max([params.min_notional_quote, *values])


def evaluate_route(
    buy: Orderbook,
    sell: Orderbook,
    buy_market: MarketInfo,
    sell_market: MarketInfo,
    params: AnalysisParams,
    observed_ms: int,
) -> Opportunity | None:
    fb, fs = buy_market.taker_fee, sell_market.taker_fee
    raw_qty = profitable_quantity(buy.asks, sell.bids, fb, fs, params.max_notional_quote)
    qty = round_quantity(raw_qty, buy_market, sell_market)
    if qty <= 0 or qty < _min_amount(buy_market, sell_market):
        return None
    buy_notional, buy_levels = fill(buy.asks, qty)
    sell_notional, sell_levels = fill(sell.bids, qty)
    if buy_notional < _min_notional(params, buy_market, sell_market):
        return None
    buy_cost = buy_notional * (ONE + fb)
    proceeds = sell_notional * (ONE - fs)
    net = proceeds - buy_cost - params.fixed_cost_quote
    net_bps = net / buy_cost * BPS
    if net <= 0 or net_bps < params.min_net_bps:
        return None
    gross = (sell.best_bid.price - buy.best_ask.price) / buy.best_ask.price * BPS
    return Opportunity(
        symbol=buy.symbol,
        buy_exchange=buy.exchange,
        sell_exchange=sell.exchange,
        quantity=qty,
        buy_vwap=(buy_notional / qty).quantize(QUOTE_PLACES),
        sell_vwap=(sell_notional / qty).quantize(QUOTE_PLACES),
        buy_cost=buy_cost.quantize(QUOTE_PLACES),
        sell_proceeds=proceeds.quantize(QUOTE_PLACES),
        net_profit=net.quantize(QUOTE_PLACES),
        net_bps=net_bps,
        gross_bps=gross,
        levels_used=buy_levels + sell_levels,
        observed_ms=observed_ms,
    )


def _skew_ms(a: Orderbook, b: Orderbook) -> int:
    """Time gap between two snapshots, by exchange timestamps and by local receive times.

    Some venues (e.g. Kraken) send no book timestamp, and exchange clocks can
    drift, so both measures are checked and the larger one wins.
    """
    return max(abs(a.timestamp_ms - b.timestamp_ms), abs(a.received_ms - b.received_ms))


def analyse_symbol(
    books: Mapping[str, Orderbook],
    markets: Mapping[str, MarketInfo],
    params: AnalysisParams,
    observed_ms: int,
) -> AnalysisResult:
    """Evaluate every directed route between the exchanges in ``books`` (one symbol)."""
    result = AnalysisResult()
    for buy_ex, sell_ex in permutations(sorted(books), 2):
        buy, sell = books[buy_ex], books[sell_ex]
        route = f"{buy.symbol} {buy_ex}->{sell_ex}"
        if buy_ex not in markets or sell_ex not in markets:
            result.skipped.append((route, "missing market metadata"))
            continue
        if params.max_skew_ms is not None and _skew_ms(buy, sell) > params.max_skew_ms:
            result.skipped.append((route, "book timestamps too far apart"))
            continue
        bm, sm = markets[buy_ex], markets[sell_ex]
        result.quotes.append(quote_route(buy, sell, bm.taker_fee, sm.taker_fee))
        opportunity = evaluate_route(buy, sell, bm, sm, params, observed_ms)
        if opportunity is not None:
            result.opportunities.append(opportunity)
    result.opportunities.sort(key=lambda o: o.net_bps, reverse=True)
    return result
