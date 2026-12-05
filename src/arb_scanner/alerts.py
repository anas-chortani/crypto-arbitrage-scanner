"""Opportunity alerts with per-route cooldown.

Sinks receive an :class:`~arb_scanner.models.Opportunity` and deliver it
somewhere (log, webhook). A sink failure is logged and never interrupts the
scanner. The webhook URL is a secret: it comes from an environment variable and
is registered with the log redaction filter.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any, Protocol

import requests

from arb_scanner.logging_setup import register_secret
from arb_scanner.models import Opportunity
from arb_scanner.scanner import ScanResult

log = logging.getLogger(__name__)


class AlertSink(Protocol):
    def send(self, opportunity: Opportunity, message: str) -> None: ...


def format_alert(opp: Opportunity) -> str:
    quote = opp.symbol.split("/")[1]
    return (
        f"[ARB] {opp.symbol}: buy {opp.buy_exchange} @ {opp.buy_vwap:.2f}, "
        f"sell {opp.sell_exchange} @ {opp.sell_vwap:.2f} | qty {opp.quantity} | "
        f"net {opp.net_bps:.1f} bps = {opp.net_profit:.2f} {quote} (theoretical, after taker fees)"
    )


class LogAlertSink:
    def send(self, opportunity: Opportunity, message: str) -> None:
        log.warning(message)


class WebhookAlertSink:
    """POST JSON to a webhook. Formats: generic (full payload), slack (text), discord (content)."""

    def __init__(
        self,
        url: str,
        fmt: str = "generic",
        timeout: float = 5.0,
        session: requests.Session | None = None,
    ) -> None:
        if not url.startswith("https://"):
            raise ValueError("webhook URL must use https://")
        register_secret(url)
        self._url = url
        self._fmt = fmt
        self._timeout = timeout
        self._session = session or requests.Session()

    def payload(self, opportunity: Opportunity, message: str) -> dict[str, Any]:
        if self._fmt == "slack":
            return {"text": message}
        if self._fmt == "discord":
            return {"content": message}
        return {"text": message, "opportunity": opportunity.to_dict()}

    def send(self, opportunity: Opportunity, message: str) -> None:
        response = self._session.post(self._url, json=self.payload(opportunity, message), timeout=self._timeout)
        response.raise_for_status()


class AlertManager:
    """Scan listener: alerts on opportunities above a threshold, once per route per cooldown."""

    def __init__(
        self,
        sinks: Iterable[AlertSink],
        min_net_bps: Decimal,
        cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.sinks = list(sinks)
        self.min_net_bps = min_net_bps
        self.cooldown = cooldown_seconds
        self._clock = clock
        self._last_sent: dict[str, float] = {}
        self.sent = 0
        self.failed = 0

    def __call__(self, result: ScanResult) -> None:
        now = self._clock()
        for opp in result.opportunities:
            if opp.net_bps < self.min_net_bps:
                continue
            last = self._last_sent.get(opp.route)
            if last is not None and now - last < self.cooldown:
                continue
            self._last_sent[opp.route] = now
            message = format_alert(opp)
            for sink in self.sinks:
                try:
                    sink.send(opp, message)
                    self.sent += 1
                except Exception as exc:  # noqa: BLE001
                    self.failed += 1
                    log.error("alert sink %s failed: %s", type(sink).__name__, exc)
