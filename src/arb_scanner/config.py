"""YAML configuration loading and validation.

Unknown keys are rejected everywhere (``extra="forbid"``): a typo fails loudly
instead of silently falling back to a default, and credentials cannot be pasted
into the YAML file because no field accepts them. The scanner only needs public
market data; the single secret it can use (an alert webhook URL) is read from an
environment variable whose *name* is configured here.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from arb_scanner.analysis import AnalysisParams
from arb_scanner.exchanges.registry import SUPPORTED_EXCHANGES

DEFAULT_CONFIG_PATH = Path("conf/config.yml")
CONFIG_ENV_VAR = "ARB_CONFIG"


class ConfigError(Exception):
    """Configuration file missing, unreadable or invalid."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ExchangeSettings(_Model):
    name: str
    taker_fee: Decimal | None = Field(default=None, ge=0, le=Decimal("0.01"))

    @field_validator("name")
    @classmethod
    def _known_exchange(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in SUPPORTED_EXCHANGES:
            raise ValueError(f"unsupported exchange {value!r}; supported: {', '.join(sorted(SUPPORTED_EXCHANGES))}")
        return value


class ScanSettings(_Model):
    interval_seconds: float = Field(default=5.0, ge=0.0, le=3600)
    depth: int = Field(default=20, ge=1, le=500)
    max_book_age_ms: int = Field(default=5_000, ge=100)
    max_workers: int = Field(default=8, ge=1, le=64)


class AnalysisSettings(_Model):
    min_net_bps: Decimal = Field(default=Decimal(5), ge=-10_000, le=10_000)
    max_notional_quote: Decimal | None = Field(default=Decimal(10_000), gt=0)
    min_notional_quote: Decimal = Field(default=Decimal(10), ge=0)
    fixed_cost_quote: Decimal = Field(default=Decimal(0), ge=0)
    max_skew_ms: int | None = Field(default=2_000, ge=0)

    def to_params(self) -> AnalysisParams:
        return AnalysisParams(
            min_net_bps=self.min_net_bps,
            max_notional_quote=self.max_notional_quote,
            min_notional_quote=self.min_notional_quote,
            fixed_cost_quote=self.fixed_cost_quote,
            max_skew_ms=self.max_skew_ms,
        )


class NetworkSettings(_Model):
    timeout_ms: int = Field(default=10_000, ge=500, le=120_000)
    max_retries: int = Field(default=3, ge=0, le=10)
    backoff_base_seconds: float = Field(default=0.5, ge=0, le=30)
    backoff_max_seconds: float = Field(default=8.0, ge=0, le=300)
    circuit_breaker_failures: int = Field(default=3, ge=1, le=100)
    circuit_breaker_cooldown_cycles: int = Field(default=5, ge=1, le=1_000)


class AlertSettings(_Model):
    enabled: bool = True
    min_net_bps: Decimal = Field(default=Decimal(10))
    cooldown_seconds: float = Field(default=60, ge=0)
    webhook_url_env: str = "ARB_WEBHOOK_URL"
    webhook_format: Literal["generic", "slack", "discord"] = "generic"
    webhook_timeout_seconds: float = Field(default=5, gt=0, le=60)


class OutputSettings(_Model):
    directory: Path = Path("data")
    opportunities_csv: bool = True
    scan_log_jsonl: bool = True


class LoggingSettings(_Model):
    directory: Path = Path("logs")
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    console: bool = False


class SimulationSettings(_Model):
    seed: int = 42
    base_prices: dict[str, Decimal] = Field(default_factory=lambda: {"BTC/USDT": Decimal(65_000)})
    volatility_bps: Decimal = Field(default=Decimal(8), ge=0, le=1_000)
    spread_bps: Decimal = Field(default=Decimal(1), gt=0, le=1_000)
    dislocation_probability: float = Field(default=0.03, ge=0, le=1)
    dislocation_bps: tuple[Decimal, Decimal] = (Decimal(15), Decimal(60))
    failure_rate: float = Field(default=0.0, ge=0, le=1)
    taker_fee: Decimal = Field(default=Decimal("0.001"), ge=0, le=Decimal("0.01"))

    @model_validator(mode="after")
    def _ordered_range(self) -> SimulationSettings:
        low, high = self.dislocation_bps
        if low < 0 or high < low:
            raise ValueError("dislocation_bps must be [low, high] with 0 <= low <= high")
        return self


class DashboardSettings(_Model):
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65_535)
    history_points: int = Field(default=300, ge=10, le=10_000)


class Config(_Model):
    mode: Literal["simulated", "public"] = "simulated"
    symbols: list[str] = Field(min_length=1)
    exchanges: list[ExchangeSettings] = Field(min_length=2)
    scan: ScanSettings = ScanSettings()
    analysis: AnalysisSettings = AnalysisSettings()
    network: NetworkSettings = NetworkSettings()
    alerts: AlertSettings = AlertSettings()
    output: OutputSettings = OutputSettings()
    logging: LoggingSettings = LoggingSettings()
    simulation: SimulationSettings = SimulationSettings()
    dashboard: DashboardSettings = DashboardSettings()

    @field_validator("symbols")
    @classmethod
    def _valid_symbols(cls, symbols: list[str]) -> list[str]:
        cleaned = []
        for symbol in symbols:
            symbol = symbol.strip().upper()
            base, sep, quote = symbol.partition("/")
            if not sep or not base.isalnum() or not quote.isalnum():
                raise ValueError(f"symbol {symbol!r} must look like BASE/QUOTE, e.g. BTC/USDT")
            cleaned.append(symbol)
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("duplicate symbols")
        return cleaned

    @model_validator(mode="after")
    def _cross_checks(self) -> Config:
        names = [e.name for e in self.exchanges]
        if len(set(names)) != len(names):
            raise ValueError("duplicate exchanges")
        if self.mode == "simulated":
            missing = [s for s in self.symbols if s not in self.simulation.base_prices]
            if missing:
                raise ValueError(f"simulation.base_prices missing for: {', '.join(missing)}")
        return self

    @property
    def exchange_names(self) -> list[str]:
        return [e.name for e in self.exchanges]


def resolve_config_path(path: str | Path | None = None) -> Path:
    return Path(path or os.environ.get(CONFIG_ENV_VAR) or DEFAULT_CONFIG_PATH)


def load_config(path: str | Path | None = None) -> Config:
    """Load and validate a YAML config (path argument > ``ARB_CONFIG`` env var > default)."""
    config_path = resolve_config_path(path)
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {config_path}") from exc
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read config {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config {config_path} is empty or not a mapping")
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"invalid config {config_path}: {problems}") from exc
