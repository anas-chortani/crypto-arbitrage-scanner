"""CSV / JSON Lines exporters (scan listeners)."""

from __future__ import annotations

import csv
import json
import threading
from pathlib import Path

from arb_scanner.scanner import ScanResult

OPPORTUNITY_FIELDS = [
    "observed_ms",
    "route",
    "symbol",
    "buy_exchange",
    "sell_exchange",
    "quantity",
    "buy_vwap",
    "sell_vwap",
    "buy_cost",
    "sell_proceeds",
    "net_profit",
    "net_bps",
    "gross_bps",
    "levels_used",
]


class OpportunityCsvWriter:
    """Appends every opportunity of every cycle to a CSV file (header written once)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.rows_written = 0

    def __call__(self, result: ScanResult) -> None:
        if not result.opportunities:
            return
        with self._lock:
            new_file = not self.path.exists() or self.path.stat().st_size == 0
            with self.path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=OPPORTUNITY_FIELDS)
                if new_file:
                    writer.writeheader()
                for opp in result.opportunities:
                    writer.writerow(opp.to_dict())
                    self.rows_written += 1


class ScanLogWriter:
    """One JSON object per cycle: timing, errors, best route and top opportunities."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def __call__(self, result: ScanResult) -> None:
        line = json.dumps(result.summary(), separators=(",", ":"))
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def read_opportunities(path: str | Path) -> list[dict[str, str]]:
    with Path(path).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))
