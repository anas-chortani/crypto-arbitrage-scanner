"""Application assembly: config -> adapters -> scanner with its listeners."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from arb_scanner.alerts import AlertManager, LogAlertSink, WebhookAlertSink
from arb_scanner.config import Config
from arb_scanner.exchanges.base import ExchangeAdapter
from arb_scanner.exchanges.registry import build_adapters
from arb_scanner.export import OpportunityCsvWriter, ScanLogWriter
from arb_scanner.report import RunStats
from arb_scanner.scanner import Listener, Scanner

log = logging.getLogger(__name__)


@dataclass
class Application:
    config: Config
    scanner: Scanner
    stats: RunStats
    alerts: AlertManager | None = None
    outputs: dict[str, Any] = field(default_factory=dict)

    def close(self) -> None:
        self.scanner.close()


def build_alerts(config: Config) -> AlertManager | None:
    settings = config.alerts
    if not settings.enabled:
        return None
    sinks: list[Any] = [LogAlertSink()]
    url = os.environ.get(settings.webhook_url_env, "").strip()
    if url:
        sinks.append(WebhookAlertSink(url, settings.webhook_format, settings.webhook_timeout_seconds))
        log.info("webhook alerts enabled (%s format)", settings.webhook_format)
    return AlertManager(sinks, settings.min_net_bps, settings.cooldown_seconds)


def build_application(
    config: Config,
    *,
    adapters: dict[str, ExchangeAdapter] | None = None,
    export: bool = True,
    extra_listeners: list[Listener] | None = None,
) -> Application:
    adapters = adapters if adapters is not None else build_adapters(config)
    stats = RunStats()
    listeners: list[Listener] = [stats]
    outputs: dict[str, Any] = {}
    if export:
        out = config.output
        if out.opportunities_csv:
            outputs["csv"] = OpportunityCsvWriter(out.directory / "opportunities.csv")
            listeners.append(outputs["csv"])
        if out.scan_log_jsonl:
            outputs["jsonl"] = ScanLogWriter(out.directory / "scan_log.jsonl")
            listeners.append(outputs["jsonl"])
    alerts = build_alerts(config)
    if alerts:
        listeners.append(alerts)
    listeners.extend(extra_listeners or [])
    scanner = Scanner(config, adapters, listeners=listeners)
    return Application(config, scanner, stats, alerts, outputs)
