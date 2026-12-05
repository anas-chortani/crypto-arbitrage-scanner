import json

from fastapi.testclient import TestClient

from arb_scanner.dashboard.app import DashboardState, create_app
from arb_scanner.export import OPPORTUNITY_FIELDS, OpportunityCsvWriter, ScanLogWriter, read_opportunities
from arb_scanner.report import RunStats, build_report, render_report, write_report
from arb_scanner.scanner import Scanner
from conftest import FakeAdapter, book

NOW = 1_000_000


def two_venue_scanner(make_config, listeners=(), profitable=True):
    config = make_config(symbols=["BTC/USDT"], exchanges=[{"name": "binance"}, {"name": "bybit"}])
    high = (101, 5) if profitable else (99.8, 5)
    adapters = {
        "binance": FakeAdapter("binance", {"BTC/USDT": [book("binance", [(99.9, 5)], [(100, 5)], ts=NOW)]}),
        "bybit": FakeAdapter("bybit", {"BTC/USDT": [book("bybit", [high], [(101.2, 5)], ts=NOW)]}),
    }
    return Scanner(config, adapters, listeners=list(listeners), clock_ms=lambda: NOW)


def test_csv_writer_header_once_and_appends(tmp_path, make_config):
    writer = OpportunityCsvWriter(tmp_path / "out" / "opps.csv")
    s = two_venue_scanner(make_config, [writer])
    s.run(cycles=3, interval=0)
    rows = read_opportunities(writer.path)
    assert len(rows) == 3 == writer.rows_written
    assert list(rows[0]) == OPPORTUNITY_FIELDS
    assert writer.path.read_text(encoding="utf-8").count("observed_ms") == 1


def test_csv_writer_skips_empty_cycles(tmp_path, make_config):
    writer = OpportunityCsvWriter(tmp_path / "opps.csv")
    two_venue_scanner(make_config, [writer], profitable=False).scan_once()
    assert not writer.path.exists()


def test_scan_log_jsonl(tmp_path, make_config):
    writer = ScanLogWriter(tmp_path / "scan.jsonl")
    two_venue_scanner(make_config, [writer]).run(cycles=2, interval=0)
    lines = [json.loads(line) for line in writer.path.read_text(encoding="utf-8").splitlines()]
    assert [line["cycle"] for line in lines] == [1, 2] and lines[0]["opportunities"] == 1


def test_report_with_opportunities(tmp_path, make_config):
    stats = RunStats()
    s = two_venue_scanner(make_config, [stats])
    s.run(cycles=4, interval=0)
    report = build_report(s, stats)
    assert report["cycles"] == 4 and report["order_books_fetched"] == 8
    assert report["median_cycle_ms"] is not None
    assert report["opportunity_snapshots"] == 4 and report["opportunity_episodes"] == 1
    assert report["median_episode_cycles"] == 4
    assert report["top_routes"][0]["route"] == "BTC/USDT binance->bybit"
    text = render_report(report)
    assert "Most frequent profitable routes" in text and "not realised trading results" in text
    path = write_report(report, tmp_path / "r" / "report.json")
    assert json.loads(path.read_text(encoding="utf-8"))["cycles"] == 4


def test_report_without_opportunities_lists_closest_routes(make_config):
    stats = RunStats()
    s = two_venue_scanner(make_config, [stats], profitable=False)
    s.run(cycles=2, interval=0)
    report = build_report(s, stats)
    assert report["top_routes"] == [] and report["closest_routes"]
    assert "No route cleared" in render_report(report)


def test_dashboard_endpoints(make_config):
    state = DashboardState(history_points=10)
    client = TestClient(create_app(state))
    assert client.get("/healthz").json() == {"status": "starting", "cycle": 0}
    empty = client.get("/api/state").json()
    assert empty["cycle"] == 0 and empty["matrix"] == {}

    s = two_venue_scanner(make_config, [state.update])
    state.attach(s)
    s.run(cycles=3, interval=0)

    page = client.get("/")
    assert page.status_code == 200 and "Crypto Arbitrage Scanner" in page.text
    data = client.get("/api/state").json()
    assert client.get("/api/state").headers["cache-control"] == "no-store"
    assert data["cycle"] == 3 and data["mode"] == "simulated"
    assert data["kpis"]["open_opportunities"] == 1 and data["kpis"]["routes"] == 2
    assert data["matrix"]["BTC/USDT"]["exchanges"] == ["binance", "bybit"]
    assert len(data["history"]) == 3 and data["history"][-1]["best_by_symbol"]["BTC/USDT"] > 0
    assert len(data["recent"]) == 1  # only the first cycle's opportunity is new
    assert data["health"][0]["exchange"] == "binance"
    assert client.get("/healthz").json()["status"] == "ok"


def test_dashboard_history_bounded(make_config):
    state = DashboardState(history_points=10)
    s = two_venue_scanner(make_config, [state.update])
    state.attach(s)
    s.run(cycles=15, interval=0)
    assert len(state.snapshot()["history"]) == 10
