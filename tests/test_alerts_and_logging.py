import logging
from decimal import Decimal

import pytest
import requests

from arb_scanner.alerts import AlertManager, LogAlertSink, WebhookAlertSink, format_alert
from arb_scanner.app import build_alerts
from arb_scanner.logging_setup import MASK, ROOT_LOGGER, redact, register_secret, setup_logging, shutdown_logging
from arb_scanner.models import Opportunity
from arb_scanner.scanner import ScanResult


def opp(sell="b", bps="15"):
    return Opportunity(
        "BTC/USDT",
        "a",
        sell,
        Decimal("0.1"),
        Decimal(100),
        Decimal(101),
        Decimal("10.01"),
        Decimal("10.09"),
        Decimal("0.08"),
        Decimal(bps),
        Decimal(20),
        2,
        0,
    )


def result(*opps):
    return ScanResult(cycle=1, started_ms=0, duration_ms=1, opportunities=list(opps))


class Recorder:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, opportunity, message):
        if self.fail:
            raise RuntimeError("down")
        self.sent.append(message)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_alert_threshold_and_cooldown():
    sink, clock = Recorder(), Clock()
    mgr = AlertManager([sink], Decimal(10), cooldown_seconds=60, clock=clock)
    mgr(result(opp(bps="5"), opp(sell="c", bps="12")))
    assert len(sink.sent) == 1 and "sell c" in sink.sent[0]
    clock.t = 30
    mgr(result(opp(sell="c", bps="40")))
    assert len(sink.sent) == 1  # same route within cooldown
    clock.t = 61
    mgr(result(opp(sell="c", bps="40")))
    assert len(sink.sent) == 2 and mgr.sent == 2


def test_failing_sink_does_not_block_others():
    good = Recorder()
    mgr = AlertManager([Recorder(fail=True), good], Decimal(0), 0)
    mgr(result(opp()))
    assert mgr.failed == 1 and len(good.sent) == 1


def test_format_alert_mentions_theoretical():
    text = format_alert(opp())
    assert "buy a @ 100.00" in text and "sell b @ 101.00" in text and "theoretical" in text


def test_log_sink(caplog):
    with caplog.at_level(logging.WARNING, logger="arb_scanner.alerts"):
        LogAlertSink().send(opp(), "hello")
    assert "hello" in caplog.text


class FakeSession:
    def __init__(self, status=200):
        self.status, self.posts = status, []

    def post(self, url, json, timeout):
        self.posts.append((url, json, timeout))
        resp = requests.Response()
        resp.status_code = self.status
        return resp


@pytest.mark.parametrize(("fmt", "key"), [("slack", "text"), ("discord", "content"), ("generic", "opportunity")])
def test_webhook_payload_formats(fmt, key):
    session = FakeSession()
    sink = WebhookAlertSink("https://example.test/hook/abcdef", fmt, 3, session=session)
    sink.send(opp(), "msg")
    _url, payload, timeout = session.posts[0]
    assert key in payload and timeout == 3


def test_webhook_http_error_raises():
    sink = WebhookAlertSink("https://example.test/hook/abcdef", session=FakeSession(500))
    with pytest.raises(requests.HTTPError):
        sink.send(opp(), "msg")


def test_webhook_requires_https():
    with pytest.raises(ValueError, match="https"):
        WebhookAlertSink("http://insecure.test/hook")


def test_build_alerts_from_env(make_config, monkeypatch):
    monkeypatch.setenv("ARB_WEBHOOK_URL", "https://hooks.slack.com/services/T0/B0/secretvalue")
    mgr = build_alerts(make_config())
    assert [type(s).__name__ for s in mgr.sinks] == ["LogAlertSink", "WebhookAlertSink"]
    assert "secretvalue" not in redact("posting to https://hooks.slack.com/services/T0/B0/secretvalue")
    monkeypatch.delenv("ARB_WEBHOOK_URL")
    assert len(build_alerts(make_config()).sinks) == 1
    assert build_alerts(make_config(alerts={"enabled": False})) is None


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ("token 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ seen", "AAHdqTcv"),
        ("https://hooks.slack.com/services/T000/B000/XXXXSECRET", "XXXXSECRET"),
        ("https://discord.com/api/webhooks/123/abcSECRET", "abcSECRET"),
        ("url?apiKey=abc123&x=1", "abc123"),
        ("secret: hunter2", "hunter2"),
        ("password=p4ss", "p4ss"),
    ],
)
def test_redaction_patterns(text, leak):
    out = redact(text)
    assert leak not in out and MASK in out


def test_registered_secret_masked_and_short_values_ignored():
    register_secret("my-very-private-value")
    register_secret("abc")
    register_secret(None)
    assert redact("x my-very-private-value y abc") == f"x {MASK} y abc"


def test_setup_logging_creates_directory_and_is_idempotent(tmp_path):
    log_dir = tmp_path / "nested" / "logs"
    logger = setup_logging(log_dir, "INFO")
    first = list(logger.handlers)
    logger = setup_logging(log_dir, "INFO", console=True)
    assert log_dir.is_dir()
    assert len(logger.handlers) == 3  # info + error + console, no duplicates
    assert all(getattr(h, "stream", None) is None or h.stream.closed for h in first if hasattr(h, "baseFilename"))
    shutdown_logging()
    assert logging.getLogger(ROOT_LOGGER).handlers == []


def test_log_files_contain_redacted_messages_and_tracebacks(tmp_path):
    setup_logging(tmp_path, "INFO")
    log = logging.getLogger("arb_scanner.test")
    log.info("connecting with api_key=%s", "SUPERSECRET1")
    try:
        raise RuntimeError("token=SUPERSECRET2")
    except RuntimeError:
        log.exception("boom")
    shutdown_logging()
    info = (tmp_path / "info.log").read_text(encoding="utf-8")
    error = (tmp_path / "error.log").read_text(encoding="utf-8")
    assert "SUPERSECRET" not in info + error
    assert "api_key=***" in info and "boom" in error and "Traceback" in error
    assert "connecting" not in error  # INFO does not reach error.log
