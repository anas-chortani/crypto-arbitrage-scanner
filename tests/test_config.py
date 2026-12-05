from decimal import Decimal

import pytest
import yaml

from arb_scanner.config import Config, ConfigError, load_config
from conftest import ROOT, base_config_dict


@pytest.mark.parametrize("name", ["config.yml", "public.yml"])
def test_shipped_configs_are_valid(name):
    cfg = load_config(ROOT / "conf" / name)
    assert len(cfg.exchanges) >= 2 and cfg.symbols


def test_defaults_and_normalisation(tmp_path):
    data = base_config_dict(tmp_path)
    data["symbols"] = [" btc/usdt ", "eth/usdt"]
    data["exchanges"] = [{"name": " Binance "}, {"name": "OKX", "taker_fee": 0.0008}]
    cfg = Config.model_validate(data)
    assert cfg.symbols == ["BTC/USDT", "ETH/USDT"]
    assert cfg.exchange_names == ["binance", "okx"]
    assert cfg.exchanges[1].taker_fee == Decimal("0.0008")
    params = cfg.analysis.to_params()
    assert params.max_notional_quote == Decimal(10000)


def test_load_from_env_var(write_config, monkeypatch):
    path = write_config()
    monkeypatch.setenv("ARB_CONFIG", str(path))
    assert load_config().mode == "simulated"


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yml")


@pytest.mark.parametrize("content", ["", "- just\n- a list\n", "scalar"])
def test_empty_or_non_mapping(tmp_path, content):
    path = tmp_path / "c.yml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match="empty or not a mapping"):
        load_config(path)


def test_invalid_yaml(tmp_path):
    path = tmp_path / "c.yml"
    path.write_text("mode: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(path)


def _invalid(tmp_path, match, **overrides):
    path = tmp_path / "c.yml"
    path.write_text(yaml.safe_dump(base_config_dict(tmp_path, **overrides)), encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(path)


def test_unknown_keys_rejected_so_credentials_cannot_be_added(tmp_path):
    _invalid(tmp_path, "api_key", exchanges=[{"name": "binance", "api_key": "x"}, {"name": "okx"}])
    _invalid(tmp_path, "secret", secret="x")


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"exchanges": [{"name": "binance"}]}, "at least 2"),
        ({"exchanges": [{"name": "binance"}, {"name": "binance"}]}, "duplicate exchanges"),
        ({"exchanges": [{"name": "binance"}, {"name": "ftx"}]}, "unsupported exchange 'ftx'"),
        ({"exchanges": [{"name": "binance", "taker_fee": 0.5}, {"name": "okx"}]}, "taker_fee"),
        ({"symbols": ["BTCUSDT"]}, "BASE/QUOTE"),
        ({"symbols": ["BTC/USDT", "btc/usdt"]}, "duplicate symbols"),
        ({"symbols": []}, "at least 1"),
        ({"mode": "live"}, "mode"),
        ({"scan": {"depth": 0}}, "scan.depth"),
        ({"network": {"max_retries": -1}}, "network.max_retries"),
        ({"analysis": {"max_notional_quote": 0}}, "max_notional_quote"),
        ({"alerts": {"webhook_format": "telegram"}}, "webhook_format"),
        ({"symbols": ["SOL/USDT"]}, "base_prices missing for: SOL/USDT"),
        ({"simulation": {"dislocation_bps": [50, 10]}}, "dislocation_bps"),
        ({"logging": {"level": "VERBOSE"}}, "logging.level"),
    ],
)
def test_validation_errors(tmp_path, overrides, match):
    _invalid(tmp_path, match, **overrides)


def test_public_mode_does_not_need_base_prices(tmp_path):
    data = base_config_dict(tmp_path, mode="public", symbols=["SOL/USDT"])
    assert Config.model_validate(data).mode == "public"
