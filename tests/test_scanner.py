import threading
from decimal import Decimal

from arb_scanner.exchanges.base import MarketNotFoundError
from arb_scanner.scanner import OpportunityTracker, Scanner
from conftest import FakeAdapter, book, timeout

NOW = 1_000_000


def flat(ex, symbol="BTC/USDT"):
    return book(ex, bids=[(99.9, 5)], asks=[(100, 5)], symbol=symbol, ts=NOW)


def rich(ex, symbol="BTC/USDT"):  # bid far above everyone's ask
    return book(ex, bids=[(101, 5)], asks=[(101.1, 5)], symbol=symbol, ts=NOW)


def scanner(make_config, adapters, **cfg):
    config = make_config(
        symbols=["BTC/USDT"],
        exchanges=[{"name": n} for n in ("binance", "bybit", "okx")[: len(adapters)]],
        **cfg,
    )
    named = dict(zip(config.exchange_names, adapters, strict=True))
    for name, adapter in named.items():
        adapter.name = name
    return Scanner(config, named, clock_ms=lambda: NOW)


def test_scan_once_quotes_and_finds_opportunity(make_config):
    s = scanner(
        make_config,
        [FakeAdapter("x", {"BTC/USDT": [flat("binance")]}), FakeAdapter("y", {"BTC/USDT": [rich("bybit")]})],
    )
    r = s.scan_once()
    assert r.cycle == 1 and len(r.books) == 2 and len(r.quotes) == 2
    assert [o.route for o in r.opportunities] == ["BTC/USDT binance->bybit"]
    assert r.new_opportunities == r.opportunities
    opp = r.opportunities[0]
    assert opp.quantity == 5 and opp.net_profit > 0
    assert s.health["binance"].requests == 2  # load_markets + book


def test_second_cycle_is_not_new(make_config):
    s = scanner(
        make_config,
        [FakeAdapter("x", {"BTC/USDT": [flat("binance")]}), FakeAdapter("y", {"BTC/USDT": [rich("bybit")]})],
    )
    s.scan_once()
    r2 = s.scan_once()
    assert r2.opportunities and not r2.new_opportunities
    assert s.tracker.open["BTC/USDT binance->bybit"].cycles == 2


def test_fetch_error_recorded_and_other_exchanges_continue(make_config):
    s = scanner(
        make_config,
        [
            FakeAdapter("x", {"BTC/USDT": [timeout()]}),
            FakeAdapter("y", {"BTC/USDT": [flat("bybit")]}),
            FakeAdapter("z", {"BTC/USDT": [flat("okx")]}),
        ],
    )
    r = s.scan_once()
    assert len(r.errors) == 1 and r.errors[0].exchange == "binance" and r.errors[0].transient
    assert len(r.books) == 2 and len(r.quotes) == 2
    assert s.health["binance"].failures == 1 and s.health["binance"].status(s.cycle) == "degraded"


def test_circuit_breaker_pauses_then_recovers(make_config):
    failing = FakeAdapter("x", {"BTC/USDT": [timeout(), timeout(), flat("binance")]})
    s = scanner(
        make_config,
        [failing, FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})],
        network={"circuit_breaker_failures": 2, "circuit_breaker_cooldown_cycles": 3},
    )
    s.scan_once()
    s.scan_once()  # second consecutive failure trips the breaker
    assert s.health["binance"].breaker_trips == 1
    calls_before = failing.calls["BTC/USDT"]
    for _ in range(3):
        r = s.scan_once()
        assert r.paused_exchanges == ["binance"]
        assert s.health["binance"].status(s.cycle) == "paused"
    assert failing.calls["BTC/USDT"] == calls_before  # not called while paused
    r = s.scan_once()
    assert r.paused_exchanges == [] and ("binance", "BTC/USDT") in r.books
    assert s.health["binance"].status(s.cycle) == "ok"


def test_permanent_error_drops_symbol(make_config):
    adapter = FakeAdapter("x", {"BTC/USDT": [MarketNotFoundError("delisted")]})
    s = scanner(make_config, [adapter, FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})])
    r = s.scan_once()
    assert r.errors[0].transient is False
    assert s.health["binance"].failures == 0  # does not count toward the breaker
    s.scan_once()
    assert adapter.calls["BTC/USDT"] == 1


def test_market_load_failure_retried_next_cycle(make_config):
    adapter = FakeAdapter("x", {"BTC/USDT": [flat("binance")]}, market_errors=[timeout()])
    s = scanner(make_config, [adapter, FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})])
    r1 = s.scan_once()
    assert r1.errors[0].symbol == "*" and "binance" not in s.markets
    r2 = s.scan_once()
    assert ("binance", "BTC/USDT") in r2.books and not r2.errors


def test_stale_books_skipped(make_config):
    old = book("binance", ts=NOW - 60_000)
    s = scanner(make_config, [FakeAdapter("x", {"BTC/USDT": [old]}), FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})])
    r = s.scan_once()
    assert ("BTC/USDT binance", "stale order book") in r.skipped
    assert r.quotes == []


def test_listener_errors_are_isolated(make_config):
    seen = []

    def broken(_):
        raise RuntimeError("sink down")

    s = scanner(
        make_config,
        [FakeAdapter("x", {"BTC/USDT": [flat("binance")]}), FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})],
    )
    s.listeners = [broken, seen.append]
    s.scan_once()
    assert len(seen) == 1


def test_run_bounded_cycles_and_stop_event(make_config):
    s = scanner(
        make_config,
        [FakeAdapter("x", {"BTC/USDT": [flat("binance")]}), FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})],
    )
    assert [r.cycle for r in s.run(cycles=3, interval=0)] == [1, 2, 3]
    stop = threading.Event()
    s.listeners = [lambda r: stop.set() if r.cycle >= 5 else None]
    assert s.run(stop_event=stop, interval=0) == []  # unbounded run returns nothing
    assert s.cycle == 5


def test_health_snapshot_and_close(make_config):
    a, b = FakeAdapter("x", {"BTC/USDT": [flat("binance")]}), FakeAdapter("y", {"BTC/USDT": [flat("bybit")]})
    s = scanner(make_config, [a, b])
    s.scan_once()
    snap = s.health_snapshot()
    assert snap[0]["exchange"] == "binance" and snap[0]["success_rate"] == 1.0 and snap[0]["status"] == "ok"
    s.close()
    assert a.closed and b.closed


def test_summary_is_json_ready(make_config):
    import json

    s = scanner(
        make_config,
        [FakeAdapter("x", {"BTC/USDT": [flat("binance")]}), FakeAdapter("y", {"BTC/USDT": [rich("bybit")]})],
    )
    summary = s.scan_once().summary()
    json.dumps(summary)
    assert summary["opportunities"] == 1 and summary["best_route"]["route"] == "BTC/USDT binance->bybit"


def test_tracker_episodes(make_config):
    from arb_scanner.models import Opportunity

    def opp(route_sell, bps):
        return Opportunity(
            "BTC/USDT",
            "a",
            route_sell,
            Decimal(1),
            Decimal(1),
            Decimal(1),
            Decimal(1),
            Decimal(1),
            Decimal(bps),
            Decimal(bps),
            Decimal(0),
            2,
            0,
        )

    t = OpportunityTracker()
    assert len(t.update(1, [opp("b", 5)])) == 1
    assert t.update(2, [opp("b", 9), opp("c", 1)])[0].sell_exchange == "c"
    t.update(3, [])
    episodes = {e.route: e for e in t.all_episodes()}
    assert episodes["BTC/USDT a->b"].cycles == 2 and episodes["BTC/USDT a->b"].peak_net_bps == 9
    assert episodes["BTC/USDT a->b"].duration_ms == 1
    assert not t.open and len(t.closed) == 2
    assert episodes["BTC/USDT a->c"].to_dict()["cycles"] == 1
