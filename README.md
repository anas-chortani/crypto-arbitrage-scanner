# Crypto Arbitrage Scanner

**Read-only, cross-exchange crypto arbitrage scanner.** It watches the same trading pair on several exchanges at once,
walks each order book level by level, subtracts both taker fees, and reports only spreads that would still be
profitable at a real, executable size. It also exports CSV/JSON, sends webhook alerts and serves a live web dashboard.

[![CI](https://github.com/anas-chortani/crypto-arbitrage-scanner/actions/workflows/ci.yml/badge.svg)](https://github.com/anas-chortani/crypto-arbitrage-scanner/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue)
![Tests](https://img.shields.io/badge/tests-178%20passing-brightgreen)
![Coverage](https://img.shields.io/badge/coverage-99%25-brightgreen)
![License](https://img.shields.io/badge/license-MIT-lightgrey)

![Live dashboard](docs/images/dashboard.png)

> **No trading.** The scanner uses public market data only. It has no code path that places orders, holds no API keys
> and cannot move funds. All profit figures are *theoretical*, computed from order book snapshots.

---

## Contents

[Overview](#overview) · [Features](#key-features) · [Architecture](#architecture) · [Install](#installation) ·
[Configure](#configuration) · [Use](#usage) · [Demo](#demo-scenarios) · [Tests](#automated-testing) ·
[Verified results](#verified-results) · [Security](#security) · [Limitations](#limitations) · [Authorship](#authorship-and-ai-assistance)

## Overview

### The business problem

The same coin rarely trades at exactly the same price on every exchange. Traders, market makers and small funds want to
know **when** those gaps appear, **on which route** (buy here, sell there), **how big a trade** they could support, and
**whether anything is left after fees**. Comparing ticker prices is misleading:

- the best price is often only available for a tiny quantity, and the rest of the order book is worse;
- taker fees (0.1–0.26 % per side on major venues) usually erase visible gaps;
- one slow or failing exchange API should not stall monitoring of all the others.

### The technical solution

Every cycle the scanner fetches a depth-limited order book for each *(exchange, symbol)* pair in parallel, validates it,
and evaluates every directed route. A route counts as an opportunity only after:

1. **Fee-aware walking of both books.** The scanner keeps buying asks on exchange A and selling bids on exchange B while
   the *marginal* unit is still profitable: `bid × (1 − fee_sell) > ask × (1 + fee_buy)`.
2. **Sizing.** The quantity is capped by a maximum notional, rounded down to both exchanges' lot sizes and checked
   against their minimum amount and notional.
3. **Thresholds.** Net edge after fees must clear `min_net_bps`. Snapshots that are stale, or captured too far apart
   in time, are discarded.

Every price and quantity is a `Decimal`, so no floating-point rounding creeps into money values.

## Key features

| Area | What it does |
|---|---|
| Market data | Public order books from **10 supported exchanges** through [ccxt](https://github.com/ccxt/ccxt): Binance, Bybit, OKX, Kraken, KuCoin, Gate, Coinbase, Bitget, MEXC, HTX. No API keys needed. |
| Analysis | Depth walk, both taker fees, notional cap, lot-size rounding, exchange minimums, fixed per-trade costs, staleness and timestamp-skew filters |
| Monitoring | Top-of-book net edge for **every** route (including unprofitable ones), opportunity *episodes* (how long an edge lasts) |
| Reliability | Timeouts, retries with exponential backoff and jitter, per-exchange **circuit breaker**, lazy market reloading, isolated output sinks |
| Output | Console table, `opportunities.csv`, per-cycle `scan_log.jsonl`, end-of-run `run_report.json` |
| Alerts | Log alerts plus optional HTTPS webhook (Slack, Discord or generic JSON) with per-route cooldown |
| Dashboard | FastAPI + vanilla JS: KPIs, edge-over-time chart, buy/sell route heatmap, opportunity table, exchange health |
| Offline mode | Deterministic market simulator with persistent price dislocations and failure injection, for demos and CI |

## Architecture

```mermaid
flowchart LR
    subgraph Sources["Market data adapters (read-only)"]
        CCXT["CcxtPublicAdapter<br/>timeouts · retries · backoff<br/>depth normalisation"]
        SIM["SimulatedExchange<br/>seeded · dislocations<br/>failure injection"]
    end
    CFG["config.py<br/>YAML → validated model"] --> REG["registry.py<br/>allow-listed factory"]
    REG --> CCXT & SIM
    CCXT & SIM -->|"Orderbook (Decimal)"| SCAN["scanner.py<br/>parallel fetch · staleness<br/>circuit breaker · episodes"]
    SCAN -->|books per symbol| ANA["analysis.py<br/>pure functions<br/>fee + depth sizing"]
    ANA -->|"RouteQuote / Opportunity"| SCAN
    SCAN -->|ScanResult| L{{listeners}}
    L --> CSV["export.py<br/>CSV · JSONL"]
    L --> ALR["alerts.py<br/>log · webhook"]
    L --> RPT["report.py<br/>run statistics"]
    L --> DASH["dashboard/<br/>FastAPI + JS"]
    CLI["cli.py<br/>scan · check · report · dashboard"] --> SCAN
```

| Module | Responsibility |
|---|---|
| `models.py` | `Orderbook`, `PriceLevel`, `MarketInfo`, `RouteQuote`, `Opportunity`, `OrderProposal`. Validation and `Decimal` conversion |
| `analysis.py` | Pure, I/O-free arbitrage maths: easy to test and reuse |
| `exchanges/` | `ExchangeAdapter` interface (no order methods by design), ccxt public adapter, simulator, allow-listed registry |
| `scanner.py` | Cycle orchestration, thread pool, health tracking, circuit breaker, episode tracker |
| `config.py` | Pydantic models with `extra="forbid"`: typos fail loudly and credentials have no field to go into |
| `logging_setup.py` | Rotating log files, idempotent setup, secret redaction filter |
| `alerts.py`, `export.py`, `report.py` | Listeners that receive each `ScanResult` |
| `dashboard/` | Live web UI served on `127.0.0.1` |

### One scan cycle

```mermaid
sequenceDiagram
    participant S as Scanner
    participant X as Exchanges (parallel)
    participant A as Analysis
    participant L as Listeners
    S->>X: load_markets (first cycle / after failure)
    S->>X: fetch_order_book × (exchanges × symbols)
    X-->>S: validated Orderbooks or errors
    Note over S: record latency/failures → circuit breaker<br/>drop stale snapshots
    S->>A: analyse_symbol(books, fees, lot sizes)
    A-->>S: quotes for every route + sized opportunities
    S->>S: update opportunity episodes
    S->>L: ScanResult → CSV, JSONL, alerts, dashboard, stats
```

## Technology stack

Python 3.11–3.14 · ccxt · Pydantic v2 · PyYAML · FastAPI + Uvicorn · Requests · pytest + pytest-cov · Ruff ·
GitHub Actions

## Installation

```bash
git clone https://github.com/anas-chortani/crypto-arbitrage-scanner.git
cd crypto-arbitrage-scanner
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # optional: only for webhook alerts
```

## Configuration

Two ready-made configs are included:

| File | Mode | Use |
|---|---|---|
| `conf/config.yml` (default) | `simulated` | Offline and deterministic: 5 venues, BTC/USDT and ETH/USDT |
| `conf/public.yml` | `public` | Real public order books from Binance, Bybit, OKX, Kraken, KuCoin; BTC, ETH, SOL |
| `conf/demo-failures.yml` | `simulated` | 25 % injected request failures to demonstrate recovery |

Key settings (every key is validated, and unknown keys are rejected):

```yaml
mode: public                 # simulated | public
symbols: [BTC/USDT, ETH/USDT]
exchanges:
  - name: binance
  - name: kraken
    taker_fee: 0.0026        # optional: override the exchange's published base-tier fee
scan:      {interval_seconds: 5, depth: 20, max_book_age_ms: 10000}
analysis:  {min_net_bps: 0, max_notional_quote: 10000, min_notional_quote: 10, fixed_cost_quote: 0, max_skew_ms: 3000}
network:   {timeout_ms: 10000, max_retries: 2, circuit_breaker_failures: 3, circuit_breaker_cooldown_cycles: 6}
alerts:    {min_net_bps: 5, cooldown_seconds: 300, webhook_url_env: ARB_WEBHOOK_URL, webhook_format: slack}
```

Environment variables (`.env`, git-ignored): `ARB_CONFIG` (config path) and `ARB_WEBHOOK_URL` (optional, HTTPS
only, masked in logs).

## Usage

```bash
arb-scanner check  --config conf/public.yml                 # connectivity, fees and one book per market
arb-scanner scan   --config conf/public.yml --cycles 60     # scan, print, write CSV/JSONL/report
arb-scanner scan                                            # offline simulation until Ctrl+C
arb-scanner dashboard --config conf/public.yml              # http://127.0.0.1:8000
arb-scanner report --input data/public/opportunities.csv    # summarise a recorded run
```

`python main.py <command>` and `python -m arb_scanner <command>` work the same way.

Example console output (offline simulation):

```text
[cycle   5] 11:50:26  books  9  routes  32  opportunities  4        4 ms  errors 1
    BTC/USDT binance->kucoin       qty 0.15361    buy     65034.31  sell     65371.80  net   31.8 bps     +31.81 USDT  NEW
    BTC/USDT okx->kucoin           qty 0.15359    buy     65039.90  sell     65371.80  net   30.9 bps     +30.95 USDT  NEW
    ! kraken ETH/USDT: kraken: simulated request timeout
```

## Demo scenarios

| Scenario | Command | Shows |
|---|---|---|
| Offline simulation | `arb-scanner scan --cycles 300 --interval 0` | Opportunities, episodes and the run report; reproducible (seeded) |
| Error recovery | `arb-scanner scan --config conf/demo-failures.yml --cycles 60 --interval 0` | Failures recorded, circuit breaker pausing and re-enabling venues |
| Real market data | `arb-scanner scan --config conf/public.yml --cycles 120` | Live spreads across 5 exchanges × 3 symbols |
| Dashboard | `arb-scanner dashboard` (or `--config conf/public.yml`) | Live UI at `http://127.0.0.1:8000` |

## Automated testing

```bash
pytest --cov                 # 178 tests, offline, no credentials
pytest -m network            # opt-in: 1 test against real public Binance/OKX endpoints
ruff check . && ruff format --check .
```

- **Network-isolated:** an autouse fixture blocks every outbound socket connection, so the default suite proves it needs
  no internet access and no API keys. Exchange behaviour is tested with fake ccxt clients that raise real ccxt
  exception types.
- **Coverage:** maths with hand-computed expected values, order book validation, retries and backoff, depth
  normalisation, precision modes, circuit breaker pause and recovery, stale-data filtering, alert cooldown, webhook
  formats, log redaction (including tracebacks), config validation, CLI exit codes, the dashboard API, and a seeded
  end-to-end regression test.
- **CI:** GitHub Actions runs lint, format and tests on Python 3.11, 3.12, 3.13 and 3.14 (Ubuntu) and Windows, with a
  95 % coverage gate and an offline smoke run.

## Verified results

Measured on 2026-12-05 on a Windows 11 laptop (Python 3.14):

| Check | Result |
|---|---|
| Automated tests | **178 passed** (offline, network blocked) + 1 opt-in live-network test passed |
| Coverage | **99 %** line + branch (`src/arb_scanner`) |
| Lint / format | Ruff: all checks passed; 31 files formatted |
| Real public data | 120 cycles · Binance, Bybit, OKX, Kraken, KuCoin × BTC/ETH/SOL-USDT · **1,693 order books**, 60 routes per cycle · median cycle **1.3 s** (p95 1.5 s) for 15 books fetched in parallel · avg latency 335–391 ms (Kraken 910 ms) |
| Real-world outage | The laptop slept mid-run and woke without network: all 15 requests failed after retries, every exchange's circuit breaker opened, and scanning **resumed automatically 7 cycles later** with all 15 books |
| Market finding | **0 opportunities after fees** in that run. Best route: BTC KuCoin→Bybit, +12.3 bps gross but −7.7 bps net of taker fees |
| Offline simulation | 300 cycles, 2,942 books, 437 opportunity snapshots in 215 episodes, 3.4 ms average cycle |
| Error recovery demo | 60 cycles at 25 % injected failure rate: 20 circuit-breaker trips, scan never interrupted |

These are **technical** results: the software fetched, validated and analysed the data as designed. They are not a
claim of trading profitability. On liquid markets, visible price gaps are usually smaller than the fees, and the
scanner is built to show exactly that rather than to report misleading gross spreads.

Console output from that run during the outage (real capture): failures, breakers opening, then automatic recovery.

![Outage and automatic recovery](docs/images/outage-recovery.png)

## Security

- **Read-only by construction:** the adapter interface has no order, balance or withdrawal methods, and ccxt clients
  are created without API keys.
- **No secrets in config:** Pydantic models forbid unknown keys, so a pasted `api_key` fails validation. The only
  secret (an optional webhook URL) comes from an environment variable and must use HTTPS.
- **Log redaction:** webhook URLs, Telegram/Slack/Discord tokens and `key=value` secrets are masked in all log output,
  including exception tracebacks.
- **Allow-listed exchanges:** the original dynamic `importlib` call on user input was replaced by an explicit
  allow-list.
- **Dashboard** binds to `127.0.0.1` by default and exposes read-only endpoints only.
- `.env`, `logs/` and `data/` are git-ignored.

## Limitations

- **Theoretical edges.** Snapshots from different venues are captured a few hundred milliseconds apart. In fast
  markets an apparent opportunity can reflect one venue lagging another rather than an executable edge. The
  `max_skew_ms` and `max_book_age_ms` filters reduce but cannot remove this.
- Assumes inventory is **already positioned** on both exchanges. Transfer time, withdrawal fees and rebalancing are
  not modelled except through `fixed_cost_quote`.
- Uses each exchange's published base-tier taker fee unless overridden; VIP tiers and maker rebates are not fetched.
- REST polling, not WebSocket streaming: suitable for monitoring and research, not latency-sensitive execution.
- Cross-exchange (spatial) arbitrage only, same symbol on each venue; no triangular or funding-rate strategies.

## Project history

This repository grew out of an early, incomplete bot skeleton (the first commit, kept unchanged). That skeleton
referenced a missing strategy module and config loader, imported exchange modules from a non-existent package,
crashed when `logs/` was absent, attached duplicate log handlers, and had an ambiguous `amount`/`size` pair on its
order model. Those issues were fixed during the rebuild, and the skeleton's data model and connector idea were kept as
the base of `models.py` and `exchanges/registry.py`.

## Authorship and AI assistance

Designed, directed, reviewed and verified by **Anas Chortani**. Implementation, tests and documentation were written
with substantial assistance from Anthropic's Claude (Claude Code); commits produced with that assistance carry a
`Co-Authored-By: Claude` trailer. All results above come from runs executed on the author's machine.

## License

[MIT](LICENSE) © 2026 Anas Chortani
