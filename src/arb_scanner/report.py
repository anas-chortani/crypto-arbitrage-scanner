"""Run statistics (scan listener) and the end-of-run report.

All profit figures are *theoretical*: they are what the order book snapshots
implied after taker fees, not realised trading results.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from arb_scanner.scanner import Scanner, ScanResult

NEG_INF = Decimal("-Infinity")


@dataclass
class RouteStats:
    route: str
    quotes: int = 0
    opportunity_cycles: int = 0
    max_gross_bps: Decimal = NEG_INF
    max_top_net_bps: Decimal = NEG_INF  # top-of-book, after fees
    max_opportunity_bps: Decimal = NEG_INF  # depth-aware, sized


@dataclass
class RunStats:
    cycles: int = 0
    first_ms: int | None = None
    last_ms: int | None = None
    durations_ms: list[float] = field(default_factory=list)
    books: int = 0
    errors: int = 0
    opportunity_snapshots: int = 0
    routes: dict[str, RouteStats] = field(default_factory=dict)

    def __call__(self, result: ScanResult) -> None:
        self.cycles += 1
        self.first_ms = self.first_ms or result.started_ms
        self.last_ms = result.started_ms
        self.durations_ms.append(result.duration_ms)
        self.books += len(result.books)
        self.errors += len(result.errors)
        self.opportunity_snapshots += len(result.opportunities)
        for q in result.quotes:
            rs = self.routes.setdefault(q.route, RouteStats(q.route))
            rs.quotes += 1
            rs.max_gross_bps = max(rs.max_gross_bps, q.gross_bps)
            rs.max_top_net_bps = max(rs.max_top_net_bps, q.net_bps)
        for o in result.opportunities:
            rs = self.routes.setdefault(o.route, RouteStats(o.route))
            rs.opportunity_cycles += 1
            rs.max_opportunity_bps = max(rs.max_opportunity_bps, o.net_bps)


def _bps(value: Decimal) -> str | None:
    return None if value == NEG_INF else f"{value:.2f}"


def build_report(scanner: Scanner, stats: RunStats) -> dict[str, Any]:
    cfg = scanner.config
    episodes = scanner.tracker.all_episodes()
    durations = sorted(stats.durations_ms)
    p95 = durations[min(len(durations) - 1, int(len(durations) * 0.95))] if durations else None
    with_opps = sorted(
        (r for r in stats.routes.values() if r.opportunity_cycles),
        key=lambda r: (r.opportunity_cycles, r.max_opportunity_bps),
        reverse=True,
    )
    closest = sorted(stats.routes.values(), key=lambda r: r.max_top_net_bps, reverse=True)
    return {
        "disclaimer": "Theoretical figures from order book snapshots after taker fees; not realised trading results.",
        "mode": cfg.mode,
        "symbols": cfg.symbols,
        "exchanges": cfg.exchange_names,
        "cycles": stats.cycles,
        "first_cycle_ms": stats.first_ms,
        "last_cycle_ms": stats.last_ms,
        "avg_cycle_ms": round(statistics.fmean(durations), 1) if durations else None,
        "median_cycle_ms": round(statistics.median(durations), 1) if durations else None,
        "p95_cycle_ms": round(p95, 1) if p95 is not None else None,
        "order_books_fetched": stats.books,
        "fetch_errors": stats.errors,
        "routes_monitored": len(stats.routes),
        "opportunity_snapshots": stats.opportunity_snapshots,
        "opportunity_episodes": len(episodes),
        "median_episode_cycles": statistics.median([e.cycles for e in episodes]) if episodes else None,
        "theoretical_peak_profit_sum": str(sum((e.peak_net_profit for e in episodes), Decimal(0))),
        "top_routes": [
            {
                "route": r.route,
                "opportunity_cycles": r.opportunity_cycles,
                "max_net_bps": _bps(r.max_opportunity_bps),
                "max_gross_bps": _bps(r.max_gross_bps),
            }
            for r in with_opps[:10]
        ],
        "closest_routes": [
            {"route": r.route, "max_top_net_bps": _bps(r.max_top_net_bps), "max_gross_bps": _bps(r.max_gross_bps)}
            for r in closest[:5]
        ],
        "exchange_health": scanner.health_snapshot(),
    }


def write_report(report: dict[str, Any], path: str | Path) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return out


def render_report(report: dict[str, Any]) -> str:
    lines = [
        "=" * 78,
        f" RUN REPORT  mode={report['mode']}  cycles={report['cycles']}  "
        f"median cycle={report['median_cycle_ms']} ms  p95={report['p95_cycle_ms']} ms",
        "=" * 78,
        f" Exchanges         : {', '.join(report['exchanges'])}",
        f" Symbols           : {', '.join(report['symbols'])}",
        f" Order books       : {report['order_books_fetched']} fetched, {report['fetch_errors']} errors",
        f" Routes monitored  : {report['routes_monitored']}",
        f" Opportunities     : {report['opportunity_snapshots']} snapshots in "
        f"{report['opportunity_episodes']} episodes (median {report['median_episode_cycles'] or 'n/a'} cycles)",
        f" Peak profit sum   : {report['theoretical_peak_profit_sum']} (theoretical)",
        "",
    ]
    if report["top_routes"]:
        lines.append(" Most frequent profitable routes:")
        for r in report["top_routes"][:5]:
            lines.append(f"   {r['route']:<34} {r['opportunity_cycles']:>4} cycles  max net {r['max_net_bps']:>7} bps")
    else:
        lines.append(" No route cleared the threshold. Closest routes (top of book, after fees):")
        for r in report["closest_routes"]:
            lines.append(
                f"   {r['route']:<34} max net {r['max_top_net_bps']:>8} bps  gross {r['max_gross_bps']:>8} bps"
            )
    lines += ["", " Exchange health:"]
    for h in report["exchange_health"]:
        avg = h["avg_latency_ms"]
        latency = "-" if avg is None else "<1 ms" if avg < 1 else f"{avg:.0f} ms"
        lines.append(
            f"   {h['exchange']:<10} {h['status']:<9} success {h['success_rate'] * 100:6.2f}%  "
            f"avg latency {latency:>8}  breaker trips {h['breaker_trips']}"
        )
    lines.append(f"\n {report['disclaimer']}")
    return "\n".join(lines)
