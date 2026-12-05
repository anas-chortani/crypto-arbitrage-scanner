"""Live web dashboard (FastAPI).

The scanner runs in a background thread and pushes every :class:`ScanResult`
into :class:`DashboardState`; the browser polls ``/api/state`` every couple of
seconds. The dashboard is read-only and binds to 127.0.0.1 by default.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from importlib import resources
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from arb_scanner import __version__
from arb_scanner.scanner import Scanner, ScanResult


class DashboardState:
    def __init__(self, history_points: int = 300, recent_opportunities: int = 50) -> None:
        self._lock = threading.Lock()
        self.scanner: Scanner | None = None
        self.latest: ScanResult | None = None
        self.history: deque[dict[str, Any]] = deque(maxlen=history_points)
        self.recent: deque[dict[str, Any]] = deque(maxlen=recent_opportunities)
        self.total_opportunities = 0
        self.started = time.time()

    def attach(self, scanner: Scanner) -> None:
        self.scanner = scanner

    def update(self, result: ScanResult) -> None:
        best = result.best_quote()
        new_routes = {o.route for o in result.new_opportunities}
        best_by_symbol: dict[str, Any] = {}
        for q in result.quotes:
            current = best_by_symbol.get(q.symbol)
            if current is None or q.net_bps > current.net_bps:
                best_by_symbol[q.symbol] = q
        with self._lock:
            self.latest = result
            self.total_opportunities += len(result.opportunities)
            self.history.append(
                {
                    "cycle": result.cycle,
                    "ts": result.started_ms,
                    "best_net_bps": float(best.net_bps) if best else None,
                    "best_route": best.route if best else None,
                    "best_by_symbol": {s: round(float(q.net_bps), 2) for s, q in best_by_symbol.items()},
                    "best_route_by_symbol": {s: q.route for s, q in best_by_symbol.items()},
                    "opportunities": len(result.opportunities),
                    "duration_ms": round(result.duration_ms, 1),
                }
            )
            for opp in result.opportunities:
                if opp.route in new_routes:
                    self.recent.appendleft({**opp.to_dict(), "cycle": result.cycle})

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            latest = self.latest
            history = list(self.history)
            recent = list(self.recent)
            total = self.total_opportunities
        scanner = self.scanner
        config = scanner.config if scanner else None
        matrix: dict[str, dict[str, Any]] = {}
        if latest:
            for q in latest.quotes:
                entry = matrix.setdefault(q.symbol, {"exchanges": set(), "cells": []})
                entry["exchanges"].update((q.buy_exchange, q.sell_exchange))
                entry["cells"].append(
                    {
                        "buy": q.buy_exchange,
                        "sell": q.sell_exchange,
                        "net_bps": round(float(q.net_bps), 2),
                        "gross_bps": round(float(q.gross_bps), 2),
                        "ask": str(q.best_ask),
                        "bid": str(q.best_bid),
                    }
                )
            for entry in matrix.values():
                order = config.exchange_names if config else sorted(entry["exchanges"])
                entry["exchanges"] = [e for e in order if e in entry["exchanges"]]
        durations = [h["duration_ms"] for h in history]
        return {
            "version": __version__,
            "mode": config.mode if config else None,
            "symbols": config.symbols if config else [],
            "exchanges": config.exchange_names if config else [],
            "min_net_bps": float(config.analysis.min_net_bps) if config else None,
            "max_notional_quote": (
                float(config.analysis.max_notional_quote) if config and config.analysis.max_notional_quote else None
            ),
            "uptime_s": round(time.time() - self.started, 1),
            "cycle": latest.cycle if latest else 0,
            "updated_ms": latest.started_ms if latest else None,
            "kpis": {
                "books": len(latest.books) if latest else 0,
                "routes": len(latest.quotes) if latest else 0,
                "open_opportunities": len(latest.opportunities) if latest else 0,
                "total_opportunity_snapshots": total,
                "episodes": len(scanner.tracker.all_episodes()) if scanner else 0,
                "avg_cycle_ms": round(sum(durations) / len(durations), 1) if durations else None,
            },
            "opportunities": [o.to_dict() for o in latest.opportunities] if latest else [],
            "recent": recent,
            "history": history,
            "matrix": matrix,
            "health": scanner.health_snapshot() if scanner else [],
            "errors": [f"{e.exchange} {e.symbol}: {e.error}" for e in latest.errors] if latest else [],
        }


def create_app(state: DashboardState) -> FastAPI:
    app = FastAPI(title="Crypto Arbitrage Scanner", version=__version__, docs_url=None, redoc_url=None)
    page = resources.files("arb_scanner.dashboard").joinpath("static/index.html").read_text(encoding="utf-8")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return page

    @app.get("/api/state")
    def api_state() -> JSONResponse:
        return JSONResponse(state.snapshot(), headers={"Cache-Control": "no-store"})

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        latest = state.latest
        return {"status": "ok" if latest else "starting", "cycle": latest.cycle if latest else 0}

    return app
