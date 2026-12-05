import json
import subprocess
import sys

import pytest

from arb_scanner import cli
from arb_scanner.app import build_application
from arb_scanner.config import load_config
from conftest import ROOT


def test_scan_writes_outputs_and_report(write_config, tmp_path, capsys):
    path = write_config()
    assert cli.main(["scan", "--config", str(path), "--cycles", "40", "--interval", "0"]) == 0
    out = capsys.readouterr().out
    assert "read-only, no orders are ever sent" in out and "[cycle  40]" in out and "RUN REPORT" in out
    report = json.loads((tmp_path / "data" / "run_report.json").read_text(encoding="utf-8"))
    assert report["cycles"] == 40 and report["mode"] == "simulated"
    assert (tmp_path / "data" / "scan_log.jsonl").exists()
    assert (tmp_path / "logs" / "info.log").exists()


def test_scan_quiet_and_no_export(write_config, tmp_path, capsys):
    path = write_config()
    assert cli.main(["scan", "--config", str(path), "--cycles", "2", "--interval", "0", "--quiet", "--no-export"]) == 0
    out = capsys.readouterr().out
    assert "[cycle" not in out and "RUN REPORT" in out
    assert not (tmp_path / "data").exists()


def test_console_printer_shows_errors_and_paused(write_config, capsys):
    path = write_config(simulation={"failure_rate": 1.0}, network={"circuit_breaker_failures": 1})
    cli.main(["scan", "--config", str(path), "--cycles", "2", "--interval", "0", "--no-export"])
    out = capsys.readouterr().out
    assert "simulated request timeout" in out and "circuit breaker open" in out


def test_config_error_exit_code(tmp_path, capsys):
    assert cli.main(["scan", "--config", str(tmp_path / "missing.yml")]) == 2
    assert "configuration error" in capsys.readouterr().err


def test_cycles_must_be_positive(write_config, capsys):
    assert cli.main(["scan", "--config", str(write_config()), "--cycles", "0"]) == 2


def test_unexpected_error_is_logged(write_config, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "build_application", boom)
    assert cli.main(["scan", "--config", str(write_config())]) == 1
    assert "unexpected error" in capsys.readouterr().err


def test_keyboard_interrupt_writes_report(write_config, monkeypatch, capsys):
    from arb_scanner.scanner import Scanner

    def interrupted(self, *a, **k):
        self.scan_once()
        raise KeyboardInterrupt

    monkeypatch.setattr(Scanner, "run", interrupted)
    assert cli.main(["scan", "--config", str(write_config())]) == 130
    assert "interrupted" in capsys.readouterr().out


def test_check_command_simulated(write_config, capsys):
    assert cli.main(["check", "--config", str(write_config())]) == 0
    out = capsys.readouterr().out
    assert out.count(" OK ") == 6 and "all checks passed" in out


def test_check_command_reports_failures(write_config, capsys):
    assert cli.main(["check", "--config", str(write_config(simulation={"failure_rate": 1.0}))]) == 1
    assert "check(s) failed" in capsys.readouterr().out


def test_report_command(write_config, tmp_path, capsys):
    cli.main(["scan", "--config", str(write_config()), "--cycles", "60", "--interval", "0", "--quiet"])
    capsys.readouterr()
    assert cli.main(["report", "--input", str(tmp_path / "data" / "opportunities.csv")]) == 0
    assert "opportunity snapshots across" in capsys.readouterr().out
    assert cli.main(["report", "--input", str(tmp_path / "nope.csv")]) == 2


def test_report_command_empty_file(tmp_path, capsys):
    empty = tmp_path / "empty.csv"
    empty.write_text("observed_ms,route\n", encoding="utf-8")
    assert cli.main(["report", "--input", str(empty)]) == 0
    assert "no opportunities" in capsys.readouterr().out


def test_dashboard_command_starts_and_stops_scanner(write_config, monkeypatch, capsys):
    import uvicorn

    captured = {}

    def fake_run(app, host, port, log_level):
        captured.update(host=host, port=port)
        client_app = app
        from fastapi.testclient import TestClient

        captured["health"] = TestClient(client_app).get("/healthz").status_code

    monkeypatch.setattr(uvicorn, "run", fake_run)
    assert cli.main(["dashboard", "--config", str(write_config()), "--port", "9999", "--no-export"]) == 0
    assert captured == {"host": "127.0.0.1", "port": 9999, "health": 200}


def test_version(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert "arb-scanner 1.0.0" in capsys.readouterr().out


def test_simulation_is_reproducible(write_config):
    """Regression: same seed + config => identical opportunities, independent of thread timing."""
    config = load_config(write_config())

    def run():
        app = build_application(config, export=False)
        results = app.scanner.run(cycles=80, interval=0)
        app.close()
        return [(r.cycle, o.route, o.quantity, o.net_profit) for r in results for o in r.opportunities]

    first = run()
    assert first and first == run()


def test_main_py_entry_point_smoke(write_config):
    path = write_config()
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(ROOT / "main.py"), "scan", "--config", str(path), "--cycles", "3", "--interval", "0"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    assert "RUN REPORT" in proc.stdout


@pytest.mark.network
def test_live_public_order_books():
    """Opt-in (pytest -m network): fetch real public books from two exchanges, no credentials."""
    from arb_scanner.exchanges.ccxt_public import CcxtPublicAdapter

    for name in ("binance", "okx"):
        adapter = CcxtPublicAdapter(name, timeout_ms=15_000)
        try:
            assert "BTC/USDT" in adapter.load_markets(["BTC/USDT"])
            ob = adapter.fetch_order_book("BTC/USDT", 20)
            assert ob.best_bid.price < ob.best_ask.price and len(ob.bids) >= 5
        finally:
            adapter.close()


def test_module_entry_point_smoke():
    proc = subprocess.run(
        [sys.executable, "-m", "arb_scanner", "--version"], capture_output=True, text=True, timeout=60, cwd=ROOT
    )
    assert proc.returncode == 0 and "arb-scanner 1.0.0" in proc.stdout
