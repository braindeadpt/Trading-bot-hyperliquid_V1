<div align="center">

# Hyperliquid Research Bot

**A paper-trading research platform for Hyperliquid perpetuals.**
Every idea is written down before the data arrives, tested live with realistic costs, and closed if it fails.

[![CI](https://github.com/braindeadpt/Trading-bot-hyperliquid_V1/actions/workflows/ci.yml/badge.svg?branch=feat/post-cutover)](https://github.com/braindeadpt/Trading-bot-hyperliquid_V1/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Mode](https://img.shields.io/badge/mode-paper%20only-2f81f7)
![Docker](https://img.shields.io/badge/deploy-Docker%20Compose-2496ED?logo=docker&logoColor=white)

[Experiment](#the-current-experiment) · [How it works](#how-it-works) · [Method](#method) · [Results so far](#what-has-been-tested-and-closed) · [Quick start](#quick-start) · [Docs](docs/README.md)

</div>

![Six paper models running side by side, with their equity curves](docs/assets/dashboard-models.png)

<p align="center"><sub>Live dashboard, 24 December 2026, day 4 of 49. Simulated money. The badge reads "experiment, no evidence", and that is the honest status. M6 started trading a few hours after this screenshot.</sub></p>

> [!IMPORTANT]
> This project trades **simulated money only**. No strategy here has proven an edge, and mainnet execution is blocked. It is a personal research project, not a product or financial advice.

## What it does

- **Streams live market data** from Hyperliquid and other venues into one asynchronous event bus.
- **Runs several strategies side by side** in paper mode, each with its own ledger, fees, slippage and funding.
- **Compares fixed rules with AI agents** on the same market, at the same time, under the same costs.
- **Shows everything on one dashboard**: open positions, trades, equity curves, costs and service health.
- **Runs unattended** as 17 Docker services on a small Linux server, with daily backups and health alerts.

## The current experiment

Six models trade BTC, ETH and SOL on paper. Each has a simulated 10,000 USD and a fixed 1,000 USD per trade.

| Model | Type | Idea |
|---|---|---|
| **M1** | Fixed rule | Follows clusters of resting stop and take-profit orders near the price |
| **M2** | Fixed rule | Follows the move after large liquidations across venues |
| **M3** | Fixed rule | Uses funding-rate differences between venues |
| **M4** | AI agent | Decides every 15 minutes from a fixed data package |
| **M5** | AI agent | Writes, tests and revises its own strategy within hard limits |
| **M6** | AI agent | Watches the market every minute and reacts to events (started 24 December 2026) |

The window closes on **7 February 2027** (provisional). A model becomes a *candidate* only if it meets all four conditions:

1. At least 30 independent trades.
2. Net profit factor above 1, after all costs.
3. Better than 99% of 1,000 simulations with random direction.
4. Better than 95% of 1,000 simulations with random timing.

A candidate is not a winner. It only earns a second test, on new data, with the same rules. The full protocol, including every dated amendment, is in the [preregistration](notes/liquidatefun-experiment-prereg-2026-11-27.md) (Portuguese); M6 has its own [specification](notes/liquidatefun-m6-spec-2026-12-23.md).

## How it works

```mermaid
flowchart LR
    A[Hyperliquid and other<br/>market feeds] --> B[Async event bus]
    B --> C[Candles and<br/>order-book metrics]
    C --> D[Strategies]
    D --> E[Risk checks]
    E --> F[Paper execution<br/>fees, slippage, funding]
    G[Liquidation and<br/>order data] --> H[Models M1–M6]
    H --> F
    F --> I[(SQLite ledgers)]
    I --> J[Read-only dashboard]
```

Research services cannot reach the order path, and the dashboard never writes to a trading ledger. Details are in [ARCHITECTURE.md](ARCHITECTURE.md).

![Summary and open positions across all running paper strategies](docs/assets/dashboard-overview.png)

## Method

- **Rules before data.** Each test starts from a committed document that fixes the rules, the sample size and the pass criteria.
- **Changes only look forward.** An amendment is dated and applies to data not yet collected.
- **Costs are included.** Taker 0.045% per side, plus slippage and funding.
- **One final reading.** Interim results are visible, but they never end a test early or change its rules.
- **Failures stay public.** Closed strategies and their numbers remain in the repository.

### Other paper tests in progress

| Test | Protocol |
|---|---|
| Spot–perp carry (CarryA1) | [Preregistration](docs/ops/PREREGISTER_CARRY_SHADOW.md) |
| Token-unlock short (UnlockShort) | [Preregistration](docs/ops/PREREGISTER_UNLOCK_SHADOW.md) |
| Boros locked spread | [Preregistration](docs/ops/PREREGISTER_BOROS_SPREAD.md) |
| Residual momentum (ResMom) | [Preregistration](notes/resmom-forward-prereg-2026-10-28.md) |
| VWAP deviation with volatility gate (sealed) | [Preregistration](docs/ops/PREREGISTER_VWAP_IV_GATE_2026-10-08.md) |

The main engine currently executes no strategy. It only tracks signals from its shadow list.

## What has been tested and closed

Most ideas failed. That is the point of testing them before risking money.

| Strategy | Outcome | Evidence |
|---|---|---|
| JevJudge (AI judge) | Closed: −679 USD, 325 paper trades, profit factor 0.84 | [Final readout](docs/ops/PREREGISTER_JEV_OOS_KILL_2026-10-08.md) |
| ChecklistMeta | Closed: −905 USD, 184 paper trades | [Audit](docs/ops/STRATEGY_AUDIT.md) |
| VolatilityBreakout | Demoted to signal tracking: −454 USD, 26 paper trades | [Audit](docs/ops/STRATEGY_AUDIT.md) |
| VWAP deviation (ungated) | Closed: −221 USD, 44 paper trades | [Audit](docs/ops/STRATEGY_AUDIT.md) |
| OrderBookScalper | Closed: profit factor 0.21 over 25,000 signals | [Audit](docs/ops/STRATEGY_AUDIT.md) |
| TopTraderFlow | Closed: profit factor 0.31 over 3,800 signals | [Audit](docs/ops/STRATEGY_AUDIT.md) |
| Trend following, mean reversion, breakouts, grids, funding arbitrage, order flow | Closed | [Audit](docs/ops/STRATEGY_AUDIT.md) |

## Quick start

Requires Python 3.11 or newer. No API keys are needed to look around in paper mode.

```bash
git clone https://github.com/braindeadpt/Trading-bot-hyperliquid_V1.git
cd Trading-bot-hyperliquid_V1
pip install -r requirements.txt
python main.py --mode paper
```

The dashboard opens at `http://localhost:5000`. If it asks for a token, set `BOT_DASHBOARD_TOKEN` before starting. The model experiment (M1–M6) runs as separate services and needs its own data and AI keys.

For a server, use Docker Compose: see the [Linux deployment guide](docs/ops/LINUX_DEPLOY.md).

## Development

```bash
python scripts/ops/run_ci_tests.py        # full offline test suite
python main.py --audit                    # security audit
python scripts/ops/install_git_hooks.py   # checks before each commit and push
```

About 2,900 automated tests run on every pull request, together with a security audit and a check for look-ahead bias.

| Folder | Contents |
|---|---|
| `src/` | Engine, strategies, exchanges, risk, dashboard |
| `config/` | Settings, hashed so that silent changes fail CI |
| `scripts/` | Operations and research tools |
| `deploy/` | Docker Compose, backups, health checks |
| `docs/`, `notes/` | Protocols, audits and research records |
| `archive/` | Closed strategies, kept for reference |

More: [architecture](ARCHITECTURE.md) · [security model](docs/ops/SECURITY.md) · [documentation index](docs/README.md) · [rules for coding agents](AGENTS.md)

## Disclaimer

This is a personal research tool. Nothing here is financial advice or a promise of performance, and paper results do not transfer to live markets.
