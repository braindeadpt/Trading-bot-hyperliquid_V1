# Architecture — Hyperliquid Research Bot

> Rewritten 2026-12-22. The previous version of this document was the
> original 2025 design blueprint (two strategies — TrendFollow/MeanReversion
> — and a "Cypherpunk dashboard") and bore no resemblance to the running
> system. This revision describes the system as it actually is, and stays
> high-level on purpose: details live in `AGENTS.md` (agent-facing,
> maintained), `docs/ops/DATA_ARCHITECTURE.md`, and the preregistrations
> linked from `README.md`. If this file and those disagree, believe those
> and fix this one.

## What the system is

A personal **research runtime** for Hyperliquid perpetuals — not a trading
product. Its purpose is to run preregistered experiments under a strict
evidence protocol (preregister before data, amendments forward-only,
single final read). Everything runs **paper-only**; mainnet execution is
blocked pending out-of-sample validation and data-readiness gates.

## Runtime shape (production: bots-01, Linux)

Seventeen Docker services defined in `deploy/linux/compose.yaml`, sharing a
single image and host-mounted data volumes under `/srv/hl/data`:

- **hyperliquid** — the main bot: exchange WebSocket feeds → async
  `DataBus` pub/sub → candle aggregation → strategy evaluation → risk
  gating → paper execution. Also serves the dashboard (via the
  `dashboard_proxy` sidecar, which terminates the tailnet-facing listener).
- **shadow daemons** (boros/carry/resmom/unlock/latency) — independent
  evidence-collection processes, each with its own SQLite ledger,
  heartbeat, and healthchecks.io ping.
- **Liquidate.Fun experiment** (`lf-recorder`, `lf-paper`, `lf-agent`,
  `lf-m5`, `lf-m6`) — the M1–M6 paper-trading experiment fleet: data
  recorder, paper execution daemons for the preregistered model specs, the
  M4 decision agent, the M5 research loop, and the M6 event agent.
- **ops services** — overnight research runner, healthcheck pingers,
  backup.

On Windows the same code runs as a single process (`main.py`) plus
scheduled tasks; the compose fleet is the canonical deployment.

## Data flow

```
Hyperliquid/Binance WebSockets ──► DataBus (asyncio pub/sub)
                                        │
                    ┌───────────────────┼─────────────────────┐
                    ▼                   ▼                     ▼
            CandleBuilder        strategies/shadows      tape/L2 recorders
                    │                   │                     │
                    ▼                   ▼                     ▼
              SQLite (WAL)  ◄──  risk gate → execution   evidence ledgers
                    │
                    ▼
            Flask + Socket.IO dashboard (read-only over the DBs)
```

Key properties:

- **Event-driven, fully async.** No polling in the hot path; components
  communicate through `DataBus` topics (see `AGENTS.md` §9).
- **SQLite everywhere, WAL mode.** Each daemon owns its database file;
  cross-process readers open `mode=ro` with explicit timeouts. Evidence is
  never rewritten — corrections are new rows.
- **The dashboard is a read-only projection.** It never writes to any
  trading or research database; degradation on missing data is explicit,
  never fabricated zeros.
- **Research and execution are physically separated.** Research daemons
  cannot reach the order path: the exchange clients they use are
  read-only, and the separation is enforced in code review and by the
  no-`execution`-import test in the Liquidate.Fun suite.

## Strategy system

- **Execution roster** (`strategy.phase08.execution_strategies`):
  currently **empty**. JevJudge, the last entry, was closed on 2026-11-11 at
  its preregistered readout (net PF 0.84 over 325 trades).
- **Shadow roster** — signal-tracked telemetry, never executed.
- **Retired/closed families** live in `archive/strategies_closed/` and are
  never instantiated. Re-entry requires the baseline-signal gate
  (`AGENTS.md` §12).
- Liquidate.Fun **M1–M6** are a separate preregistered experiment fleet
  with its own ledger (`data/liquidatefun/paper.db`), not part of the
  engine roster.

## Security model

- Static security auditor (`src/security/audit.py`) runs in CI and at
  boot: no `eval`/`exec`/`pickle`, no `os.system` in core logic, no
  hardcoded secrets, path validation on file writes.
- Secrets live in the encrypted vault (`src/security/vault.py`) or
  environment — never in `settings.yaml`.
- The dashboard binds loopback; public access is proxied and authenticated
  (token header injection at the proxy, fail-closed `require_auth`).
- M5's LLM-facing tools are closed and fail-closed: SQL is validated
  structurally *and* re-checked by a `sqlite3` authorizer, web fetching is
  pinned to an allowlist of hosts on port 443 with per-hop redirect
  revalidation, and all web content is treated as untrusted data.

## Operations

- **Gate before push**: `scripts/ops/run_pre_push_gate.py` — CI battery
  (pytest `unit`+`integration_offline`), security audit, and the
  config-hash check against the frozen preregistration manifests.
- **Observability**: healthchecks.io pings per service (fail-closed),
  Telegram/Discord notifier for circuit breakers and daily digests.
- **Backups**: `deploy/linux/backup.sh` (restic) covers the live DB, all
  shadow ledgers, and the Liquidate.Fun experiment databases.

## What is deliberately NOT here

No mainnet execution path is active. No strategy is promoted on evidence
yet. The system optimizes for *not fooling itself*: small samples, frozen
protocols, and honest degradation are features, not omissions.
