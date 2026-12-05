"""Command-line interface.

    arb-scanner scan       [--config PATH] [--cycles N] [--interval S]
    arb-scanner check      [--config PATH]
    arb-scanner report     [--input data/opportunities.csv]
    arb-scanner dashboard  [--config PATH] [--host H] [--port P]

The scanner is read-only: it never places orders, whatever the configuration.
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import TextIO

from dotenv import load_dotenv

from arb_scanner import __version__
from arb_scanner.app import build_application
from arb_scanner.config import Config, ConfigError, load_config
from arb_scanner.exchanges.base import ExchangeError
from arb_scanner.exchanges.registry import build_adapters
from arb_scanner.export import read_opportunities
from arb_scanner.logging_setup import setup_logging, shutdown_logging
from arb_scanner.report import build_report, render_report, write_report
from arb_scanner.scanner import ScanResult

log = logging.getLogger("arb_scanner.cli")


class ConsolePrinter:
    """Scan listener printing one compact block per cycle."""

    def __init__(self, stream: TextIO, max_rows: int = 5) -> None:
        self.stream = stream
        self.max_rows = max_rows

    def __call__(self, result: ScanResult) -> None:
        clock = datetime.fromtimestamp(result.started_ms / 1000).strftime("%H:%M:%S")
        out = [
            f"[cycle {result.cycle:>3}] {clock}  books {len(result.books):>2}  routes {len(result.quotes):>3}  "
            f"opportunities {len(result.opportunities):>2}  {result.duration_ms:7.0f} ms  errors {len(result.errors)}"
        ]
        new_routes = {o.route for o in result.new_opportunities}
        for o in result.opportunities[: self.max_rows]:
            quote = o.symbol.split("/")[1]
            out.append(
                f"    {o.route:<30} qty {o.quantity:<10} buy {o.buy_vwap:>12.2f}  sell {o.sell_vwap:>12.2f}  "
                f"net {o.net_bps:6.1f} bps  {o.net_profit:+9.2f} {quote}{'  NEW' if o.route in new_routes else ''}"
            )
        if not result.opportunities and (best := result.best_quote()) is not None:
            out.append(
                f"    no opportunity; best route {best.route}: net {best.net_bps:.1f} bps "
                f"(gross {best.gross_bps:.1f} bps before fees)"
            )
        for err in result.errors:
            out.append(f"    ! {err.exchange} {err.symbol}: {err.error[:110]}")
        if result.paused_exchanges:
            out.append(f"    ! circuit breaker open: {', '.join(result.paused_exchanges)}")
        print("\n".join(out), file=self.stream, flush=True)


def _load(args: argparse.Namespace) -> Config:
    config = load_config(args.config)
    setup_logging(config.logging.directory, config.logging.level, config.logging.console)
    return config


def cmd_scan(args: argparse.Namespace) -> int:
    config = _load(args)
    printer = [] if args.quiet else [ConsolePrinter(sys.stdout)]
    app = build_application(config, export=not args.no_export, extra_listeners=printer)
    print(
        f"arb-scanner {__version__} | mode={config.mode} | exchanges={', '.join(config.exchange_names)} | "
        f"symbols={', '.join(config.symbols)} | read-only, no orders are ever sent",
        flush=True,
    )
    interrupted = False
    try:
        app.scanner.run(cycles=args.cycles, interval=args.interval)
    except KeyboardInterrupt:
        interrupted = True
        print("\ninterrupted, writing report...", flush=True)
    finally:
        app.close()
    report = build_report(app.scanner, app.stats)
    print(render_report(report))
    if not args.no_export:
        path = write_report(report, args.report or config.output.directory / "run_report.json")
        print(f"\nreport: {path}")
        if "csv" in app.outputs:
            print(f"opportunities: {app.outputs['csv'].path} ({app.outputs['csv'].rows_written} rows this run)")
    return 130 if interrupted else 0


def cmd_check(args: argparse.Namespace) -> int:
    config = _load(args)
    adapters = build_adapters(config)
    failures = 0
    print(f"{'exchange':<10} {'symbol':<10} {'status':<6} {'latency':>9} {'taker fee':>10} {'bid':>14} {'ask':>14}")
    try:
        for name, adapter in adapters.items():
            try:
                markets = adapter.load_markets(config.symbols)
            except ExchangeError as exc:
                failures += 1
                print(f"{name:<10} {'*':<10} {'FAIL':<6} {exc}")
                continue
            for symbol in config.symbols:
                if symbol not in markets:
                    print(f"{name:<10} {symbol:<10} {'n/a':<6} not listed")
                    continue
                start = time.perf_counter()
                try:
                    book = adapter.fetch_order_book(symbol, config.scan.depth)
                except ExchangeError as exc:
                    failures += 1
                    print(f"{name:<10} {symbol:<10} {'FAIL':<6} {str(exc)[:80]}")
                    continue
                ms = (time.perf_counter() - start) * 1000
                fee = markets[symbol].taker_fee * 100
                print(
                    f"{name:<10} {symbol:<10} {'OK':<6} {ms:7.0f} ms {fee:9.3f}% "
                    f"{book.best_bid.price:>14} {book.best_ask.price:>14}"
                )
    finally:
        for adapter in adapters.values():
            adapter.close()
    print(f"\n{'all checks passed' if not failures else f'{failures} check(s) failed'}")
    return 0 if not failures else 1


def cmd_report(args: argparse.Namespace) -> int:
    path = Path(args.input)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 2
    rows = read_opportunities(path)
    if not rows:
        print("no opportunities recorded")
        return 0
    by_route = Counter(r["route"] for r in rows)
    best: dict[str, Decimal] = {}
    for r in rows:
        best[r["route"]] = max(best.get(r["route"], Decimal("-Infinity")), Decimal(r["net_bps"]))
    print(f"{len(rows)} opportunity snapshots across {len(by_route)} routes ({path})\n")
    print(f"{'route':<34} {'snapshots':>9} {'max net bps':>12}")
    for route, count in by_route.most_common():
        print(f"{route:<34} {count:>9} {best[route]:>12.2f}")
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    import uvicorn

    from arb_scanner.dashboard.app import DashboardState, create_app

    config = _load(args)
    state = DashboardState(history_points=config.dashboard.history_points)
    app = build_application(config, export=not args.no_export, extra_listeners=[state.update])
    state.attach(app.scanner)
    stop = threading.Event()
    worker = threading.Thread(target=app.scanner.run, kwargs={"stop_event": stop}, name="scanner", daemon=True)
    worker.start()
    host = args.host or config.dashboard.host
    port = args.port or config.dashboard.port
    print(f"dashboard: http://{host}:{port}  (mode={config.mode}, Ctrl+C to stop)", flush=True)
    try:
        uvicorn.run(create_app(state), host=host, port=port, log_level="warning")
    finally:
        stop.set()
        worker.join(timeout=30)
        app.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arb-scanner", description="Read-only cross-exchange arbitrage scanner.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def with_config(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--config", help="YAML config (default: $ARB_CONFIG or conf/config.yml)")
        return p

    scan = with_config(sub.add_parser("scan", help="run scan cycles and write CSV/JSON output"))
    scan.add_argument("--cycles", type=int, default=None, help="number of cycles (default: run until Ctrl+C)")
    scan.add_argument("--interval", type=float, default=None, help="seconds between cycles (overrides config)")
    scan.add_argument("--report", help="run report path (default: <output>/run_report.json)")
    scan.add_argument("--no-export", action="store_true", help="do not write CSV/JSONL/report files")
    scan.add_argument("--quiet", action="store_true", help="only print the final report")
    scan.set_defaults(func=cmd_scan)

    check = with_config(sub.add_parser("check", help="verify connectivity, fees and one order book per market"))
    check.set_defaults(func=cmd_check)

    report = sub.add_parser("report", help="summarise a recorded opportunities CSV")
    report.add_argument("--input", default="data/opportunities.csv")
    report.set_defaults(func=cmd_report)

    dash = with_config(sub.add_parser("dashboard", help="run the scanner with a live web dashboard"))
    dash.add_argument("--host")
    dash.add_argument("--port", type=int)
    dash.add_argument("--no-export", action="store_true")
    dash.set_defaults(func=cmd_dashboard)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    if getattr(args, "cycles", None) is not None and args.cycles < 1:
        print("--cycles must be >= 1", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except Exception:
        log.exception("unhandled error")
        print("unexpected error; see logs/error.log for the traceback", file=sys.stderr)
        return 1
    finally:
        shutdown_logging()
