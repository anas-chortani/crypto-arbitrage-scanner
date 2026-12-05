from decimal import Decimal

import pytest

from arb_scanner.analysis import (
    AnalysisParams,
    analyse_symbol,
    evaluate_route,
    fill,
    profitable_quantity,
    quote_route,
    round_quantity,
)
from arb_scanner.models import PriceLevel
from conftest import book, market

D = Decimal
NO_CAP = AnalysisParams(max_notional_quote=None, max_skew_ms=None)


def levels(*pairs):
    return [PriceLevel(D(str(p)), D(str(q))) for p, q in pairs]


class TestQuoteRoute:
    def test_gross_and_net_bps(self):
        buy = book("a", bids=[(99, 1)], asks=[(100, 1)])
        sell = book("b", bids=[(101, 1)], asks=[(102, 1)])
        q = quote_route(buy, sell, D("0.001"), D("0.001"))
        assert q.gross_bps == D(100)  # (101 - 100) / 100
        # 101 * 0.999 = 100.899 ; 100 * 1.001 = 100.1 ; edge 0.799 / 100.1
        assert q.net_bps == (D("100.899") - D("100.1")) / D("100.1") * 10000
        assert q.buy_exchange == "a" and q.sell_exchange == "b"

    def test_negative_when_no_edge(self):
        q = quote_route(book("a"), book("b"), D(0), D(0))
        assert q.gross_bps < 0 and q.net_bps < 0


class TestProfitableQuantity:
    def test_no_edge_means_zero(self):
        assert profitable_quantity(levels((100, 1)), levels((100, 1)), D(0), D(0)) == 0

    def test_takes_min_of_both_top_levels(self):
        assert profitable_quantity(levels((100, 2)), levels((101, 0.5)), D(0), D(0)) == D("0.5")

    def test_walks_levels_until_marginal_unit_unprofitable(self):
        asks = levels((100, 1), (100.5, 1), (102, 5))
        bids = levels((102, 1.5), (101, 1), (99, 9))
        # 1 @100 vs 102, 0.5 @100.5 vs 102, 0.5 @100.5 vs 101, then 102 vs 101 stops
        assert profitable_quantity(asks, bids, D(0), D(0)) == D(2)

    def test_fees_remove_thin_edges(self):
        asks, bids = levels((100, 1)), levels((100.15, 1))
        assert profitable_quantity(asks, bids, D(0), D(0)) == 1
        assert profitable_quantity(asks, bids, D("0.001"), D("0.001")) == 0

    def test_notional_cap_includes_buy_fee(self):
        qty = profitable_quantity(levels((100, 10)), levels((110, 10)), D("0.01"), D(0), max_notional=D(505))
        assert qty == D(505) / D(101)

    def test_cap_reached_across_levels(self):
        qty = profitable_quantity(levels((100, 1), (100, 5)), levels((110, 10)), D(0), D(0), max_notional=D(250))
        assert qty == D("2.5")

    def test_empty_sides(self):
        assert profitable_quantity([], levels((1, 1)), D(0), D(0)) == 0
        assert profitable_quantity(levels((1, 1)), [], D(0), D(0)) == 0


class TestFillAndRounding:
    def test_fill_notional_and_levels(self):
        notional, used = fill(levels((100, 1), (101, 1), (102, 1)), D("1.5"))
        assert notional == D("150.5") and used == 2

    def test_fill_insufficient_depth(self):
        with pytest.raises(ValueError, match="insufficient depth"):
            fill(levels((100, 1)), D(2))

    def test_round_to_coarser_step(self):
        q = round_quantity(D("0.1234567"), market(step="0.0001"), market(step="0.001"))
        assert q == D("0.123")

    def test_round_default_eight_places(self):
        assert round_quantity(D("0.123456789"), None, market()) == D("0.12345678")

    def test_round_non_positive(self):
        assert round_quantity(D(0), None, None) == 0


class TestEvaluateRoute:
    def test_exact_fee_adjusted_result(self):
        buy = book("a", bids=[(99, 1)], asks=[(100, 1), (101, 1)])
        sell = book("b", bids=[(102, 1.5), (100, 1)], asks=[(103, 1)])
        fee = "0.001"
        opp = evaluate_route(buy, sell, market(fee=fee), market(fee=fee), NO_CAP, observed_ms=5)
        assert opp is not None
        assert opp.quantity == D("1.5")
        assert opp.buy_vwap == D("100.33333333")
        assert opp.sell_vwap == D("102")
        buy_cost = (D(100) + D("50.5")) * D("1.001")
        proceeds = D(153) * D("0.999")
        assert opp.buy_cost == buy_cost.quantize(D("0.00000001"))
        assert opp.net_profit == (proceeds - buy_cost).quantize(D("0.00000001"))
        assert opp.levels_used == 3
        assert opp.observed_ms == 5
        assert opp.gross_bps == D(200)

    def test_results_are_decimal_not_float(self):
        opp = evaluate_route(
            book("a", asks=[(100, 1)]), book("b", bids=[(110, 1)], asks=[(111, 1)]), market(), market(), NO_CAP, 0
        )
        for value in (opp.quantity, opp.buy_cost, opp.net_profit, opp.net_bps):
            assert isinstance(value, Decimal)

    def test_min_net_bps_filter(self):
        buy, sell = book("a", asks=[(100, 1)]), book("b", bids=[(100.5, 1)], asks=[(101, 1)])
        assert evaluate_route(buy, sell, market(), market(), NO_CAP, 0) is not None
        strict = AnalysisParams(min_net_bps=D(60), max_notional_quote=None)
        assert evaluate_route(buy, sell, market(), market(), strict, 0) is None

    def test_exchange_min_amount(self):
        buy, sell = book("a", asks=[(100, 0.001)]), book("b", bids=[(105, 1)], asks=[(106, 1)])
        assert evaluate_route(buy, sell, market(min_amount="0.01"), market(), NO_CAP, 0) is None

    def test_min_notional_from_params_and_market(self):
        buy, sell = book("a", asks=[(100, 0.05)]), book("b", bids=[(105, 1)], asks=[(106, 1)])
        assert evaluate_route(buy, sell, market(), market(), NO_CAP, 0) is not None  # 5 quote
        assert evaluate_route(buy, sell, market(), market(min_notional="10"), NO_CAP, 0) is None
        params = AnalysisParams(min_notional_quote=D(6), max_notional_quote=None)
        assert evaluate_route(buy, sell, market(), market(), params, 0) is None

    def test_fixed_cost_can_eliminate_opportunity(self):
        buy, sell = book("a", asks=[(100, 1)]), book("b", bids=[(101, 1)], asks=[(102, 1)])
        assert evaluate_route(buy, sell, market(), market(), NO_CAP, 0).net_profit == 1
        costly = AnalysisParams(fixed_cost_quote=D(1), max_notional_quote=None)
        assert evaluate_route(buy, sell, market(), market(), costly, 0) is None

    def test_rounding_to_lot_size_below_step_returns_none(self):
        buy, sell = book("a", asks=[(100, 0.0004)]), book("b", bids=[(105, 1)], asks=[(106, 1)])
        assert evaluate_route(buy, sell, market(step="0.001"), market(), NO_CAP, 0) is None

    def test_cap_respected(self):
        buy = book("a", asks=[(100, 100)])
        sell = book("b", bids=[(110, 100)], asks=[(111, 1)])
        opp = evaluate_route(buy, sell, market(), market(), AnalysisParams(max_notional_quote=D(1000)), 0)
        assert opp.buy_cost <= 1000 and opp.quantity == 10


class TestAnalyseSymbol:
    def test_all_directed_routes_quoted(self):
        books = {e: book(e) for e in "abcd"}
        res = analyse_symbol(books, {e: market() for e in "abcd"}, NO_CAP, 0)
        assert len(res.quotes) == 12  # n * (n - 1)
        assert res.opportunities == []

    def test_finds_and_sorts_opportunities(self):
        books = {
            "a": book("a", bids=[(99, 1)], asks=[(100, 1)]),
            "b": book("b", bids=[(101, 1)], asks=[(102, 1)]),
            "c": book("c", bids=[(103, 1)], asks=[(104, 1)]),
        }
        res = analyse_symbol(books, {e: market() for e in books}, NO_CAP, 0)
        # a->c 300 bps, a->b 100 bps, b->c 98 bps
        assert [o.route for o in res.opportunities] == ["BTC/USDT a->c", "BTC/USDT a->b", "BTC/USDT b->c"]

    def test_skew_skips_route(self):
        books = {"a": book("a", ts=0), "b": book("b", ts=5_000)}
        res = analyse_symbol(books, {"a": market(), "b": market()}, AnalysisParams(max_skew_ms=1_000), 0)
        assert res.quotes == [] and len(res.skipped) == 2
        assert all(reason == "book timestamps too far apart" for _, reason in res.skipped)

    def test_skew_also_uses_receive_time(self):
        books = {"a": book("a", ts=0, received=0), "b": book("b", ts=0, received=9_000)}
        res = analyse_symbol(books, {"a": market(), "b": market()}, AnalysisParams(max_skew_ms=1_000), 0)
        assert len(res.skipped) == 2

    def test_missing_market_metadata(self):
        res = analyse_symbol({"a": book("a"), "b": book("b")}, {"a": market()}, NO_CAP, 0)
        assert {reason for _, reason in res.skipped} == {"missing market metadata"}
