# News-Based-Algo

## Real-Time News Execution & Structured Trade Replication Engine

---

# 1 — Executive Overview

**News-Based-Algo** is a real-time, event-driven trade execution engine designed to replicate structured multi-leg trading logic based on external trading signals.

The system treats a live MetaTrader 5 account as a **signal source**, detects newly opened positions, and executes a controlled three-leg trade structure on a separate execution account.

This framework bridges:

- Live signal generation
- Quantitative execution structure
- Structured risk distribution
- Automated replication
- VPS-ready deployment

It is designed as a production-grade foundation for systematic macro-driven execution strategies, directly aligned to locked parameters from the **News-Based-Algo_BACKTEST_v2** research framework.

---

# 2 — Core Concept

### Signal Source

A dedicated MT5 account generates trade signals. The bot monitors open positions, symbol, direction (BUY/SELL), volume, and entry time. This account is treated as an external alpha generator.

### Execution Account (Copier)

Upon detecting a new signal, the bot automatically deploys a **3-leg structure**:

1. **MKT** — immediate market order, guaranteed participation leg
2. **L1** — limit order at retracement depth 1 (post-spike pullback)
3. **L2** — limit order at retracement depth 2 (deeper pullback)

MKT ensures immediate participation at signal time. L1/L2 are the primary sizing structure, capturing post-spike retracement commonly seen during macro events. All parameters are directly aligned to locked backtest research values.

Each leg is independently tagged for traceability and managed through its full lifecycle.

---

# 3 — System Architecture

```
SOURCE MT5 ACCOUNT
        |
        |  (position opened)
        v
Source Listener (positions_get)
        |
        v
Signal Object (symbol, side, volume)
        |
        v
Asset Param Resolver
(merges global params + per-asset overrides)
        |
        v
COPIER MT5 ACCOUNT
        |
        |-- MKT order        (immediate market entry)
        |-- L1 limit         (retracement depth 1)
        +-- L2 limit         (retracement depth 2)
        |
        v
Exit Engine (runs on exit_poll_sec cadence)
        |
        |-- Partial profit close at 3:1R (75% of position)
        |-- Chandelier trailing stop (remaining 25%)
        |-- Break-even floor at 1:1R
        +-- Optional time exit
```

---

# 4 — Project Structure

```
News-Based-Algo/
|
|-- config/
|   |-- config.yaml                  # Execution configuration -- all parameters
|   +-- symbol_map.yaml              # SOURCE -> COPIER symbol mapping
|
|-- data/
|   +-- runtime/
|       |-- source_cursor.json       # Tracks processed SOURCE tickets
|       |-- trailing_state.json      # Tracks trailing state per ticket
|       |-- pending_orders.json      # Tracks pending limit order IDs
|       +-- copier_executor_state.json  # Expiry support cache per symbol
|
|-- logs/
|   |-- source_deals.jsonl           # Source signal detection log
|   |-- copier_trades.jsonl          # Execution, ATR, trailing decisions
|   +-- engine.log.jsonl             # Runtime errors and auto-recovery
|
|-- src/
|   |-- main.py                      # Engine loop, account switching, orchestration
|   |-- settings.py                  # Environment variable loader
|   |-- mt5_client.py                # MT5 connection wrapper with retry logic
|   |-- source_listener.py           # Detects new SOURCE positions
|   |-- copier_executor.py           # Places 3-leg structured trades
|   |-- exit_engine.py               # Chandelier trailing + partial profit engine
|   |-- order_manager.py             # Pending limit lifecycle manager
|   |-- asset_params.py              # Per-asset parameter resolver
|   |-- symbol_map.py                # Loads symbol mapping from config
|   +-- utils.py                     # JSON/log helpers, atomic file writes
|
|-- .env                             # MT5 credentials (never commit)
|-- .env.example                     # Credentials template
|-- .gitignore
|-- requirements.txt
+-- README.md
```

---

# 5 — Why This System Matters

### Structured Execution vs Simple Copy Trading

| Traditional Copy Trading | This System |
|---|---|
| 1 position mirrored to 1 position | 1 signal converted to structured 3-leg plan |
| No layered entries | Retracement scaling improves average entry |
| Fixed lot sizing | Equity-based risk sizing per leg type |
| No exit management | Chandelier trailing plus partial profit booking |
| Uniform parameters across all assets | Per-asset parameter routing (GOLD vs OIL) |

It transforms raw signals into a macro execution strategy directly aligned to quantitative research findings.

---

# 6 — Implemented Features

### Phase 1 — Signal Detection

- Connects to SOURCE MT5 terminal
- Detects newly opened positions via `positions_get`
- Deduplicates by ticket ID with cursor persistence across restarts
- Maps SOURCE symbol to COPIER symbol via `symbol_map.yaml`
- Emits structured `SourceSignal` objects
- Logs all detected signals and unmapped symbol warnings

### Phase 2 — Structured Multi-Leg Execution

For each detected signal, the engine switches to COPIER and executes MKT plus L1 and L2 with independent sizing. Each leg is tagged via `magic_number` and a structured comment (`CP_SYMBOL_SIDE_LEG_TICKET`). Handles expiry fallback: broker retcode 10022 is cached per symbol, and GTC is used for all subsequent limits on that symbol automatically.

### Phase 3 — ATR + Spread-Aware Volatility Engine

Execution geometry is fully volatility-aware and broker-safe.

**Limit placement:**
```
base_dist = max(ATR x atr_limit_mult, spread_floor, impulse x impulse_mult)
offset_n  = base_dist x limit_fracs[n]
```

Limits placed below bid (BUY) or above ask (SELL) by offset_n.

**Spread floor for pending placement:**
```
spread_floor = max(spread x spread_floor_mult, spread_floor_points x point)
```

Prevents limits from being placed inside the spread during widening events.

**Spread-aware stop loss:**
```
sl_dist = max(ATR x atr_sl_mult, spread x sl_spread_mult)
```

SL is never inside the spread and is consistent with event-scale volatility.

### Phase 4 — Equity-Based Risk Engine

Position sizing is dynamically calculated per leg type.

Volume modes: `FIXED` | `COPY` | `RISK`

RISK mode formula:
```
risk_amount = equity x risk_fraction
lots = risk_amount / (sl_dist / point x tick_value_per_point)
```

MKT leg uses `risk_market` (0.5%). L1/L2 legs use `risk_limit` (0.25% each).
Equity modes supported: `ACCOUNT` | `EQUITY0` | `MIN` | `MAX`

### Phase 4.5 — Exit Engine

A fully modular exit system managing all open COPIER positions belonging to this bot.

**Partial Profit Booking**

At `partial_profit_R` (3:1R), closes `partial_profit_pct`% (75%) of the position at market. Fires once per ticket — guarded by persisted state so it never double-triggers. Applies to all legs on all assets. Volume safety: rounds DOWN to `volume_step`, ensures `volume_min` remains open. Fallback guarantee: if broker send fails, flag is still set and the full position continues trailing uninterrupted.

**Chandelier Trailing Stop**
```
Long:  HighestHigh(chand_lb completed bars) - chand_mult x ATR
Short: LowestLow(chand_lb completed bars)  + chand_mult x ATR
```

Only tightens SL, never loosens. Excludes the still-forming current bar from the lookback window. The tighten-only rule on `new_sl` ensures a smooth monotonic trail regardless of bar-to-bar chandelier fluctuation.

**Initial SL Preservation**

On first sight of each ticket, the original SL is recorded in persistent state. This ensures R calculations remain correct throughout the position's life, even after the SL is moved to break-even.

**Break-Even Floor**

At trail activation (1:1R), SL is simultaneously floored at entry price. Guarantees the position cannot lose money once trailing begins. On subsequent cycles, the chandelier naturally moves above entry.

**Trailing Gates (applied in order each cycle)**

| Gate | Parameter | Purpose |
|---|---|---|
| Warmup | `trail_start_min` | No SL modifications in first N minutes |
| Time exit | `max_hold_min` | Optional forced close after N minutes |
| Breather | `breather_min` | Minimum time between attempts per ticket |
| R-activation | `trail_activate_R` | Trail only begins at 1:1R |
| Minimum step | `min_sl_step_points` | Suppress micro-modifications |
| Stops clamp | broker `trade_stops_level` | Hard guard before every send |

### Phase 4.6 — Per-Asset Parameter Routing

A dedicated resolver (`asset_params.py`) merges global strategy parameters with per-asset overrides from `config.yaml` at signal time and at exit time.

Applied at entry (via `copier_executor.py`) — controls ATR period, SL multipliers, limit geometry, and expiry per symbol. Applied at exit (via `exit_engine.py`) — controls chandelier lookback, ATR period, and breather per position.

Adding a new asset override requires only a new block in `config.yaml` — no code changes.

### Phase 4.7 — Pending Order Lifecycle Management

`order_manager.py` actively cancels stale GTC pending limits after `limit_cancel_after_min`. State-based cancellation tracks L1/L2 order IDs written by the executor at placement time. A discovery fallback scans all open orders by magic number and comment prefix, catching any limits not recorded in state. The dual-path design ensures no orphaned limits survive even after crashes or restarts.

---

# 7 — Per-Asset Parameter Configuration

Parameters are resolved in two layers:

1. **Global** (`strategy:` section in config.yaml) — applies to OIL and SP500
2. **Asset override** (`asset_overrides:` section) — replaces specific keys for named symbols

```
Effective param = asset_overrides[symbol][key]  if present
               else  strategy[key]
```

### Locked Parameters — Global (OIL + SP500)

All values locked from backtest research stages A–D.

| Parameter | Value | Backtest Source |
|---|---|---|
| `atr_period` | 10 | Stage D |
| `atr_sl_mult` | 2.5 | Stage C |
| `sl_spread_mult` | 2.0 | Stage C |
| `spread_floor_mult` | 1.0 | Stage B |
| `limit_fracs` | [0.35, 0.55] | Stage B |
| `limit_expiry_min` | 25 min | 300 S5 bars x 5s |
| `chand_lb` | 50 | Stage D |
| `chand_mult` | 1.5 | Stage D |
| `breather_min` | 0.5 min | 6 S5 bars x 5s |
| `trail_activate_R` | 1.0 | 1:1R activation |
| `trail_be_R` | 1.0 | BE at activation |
| `partial_profit_R` | 3.0 | Book at 3:1R |
| `partial_profit_pct` | 75.0 | Close 75% |

### Locked Parameters — GOLD Override (XAUUSD)

All values locked from backtest grid stages G1–G4.

| Parameter | Global | GOLD | Reason |
|---|---|---|---|
| `atr_period` | 10 | 20 | Slower ATR more stable for GOLD noise |
| `atr_sl_mult` | 2.5 | 3.5 | Global 2.5 too tight — SL hits on noise |
| `sl_spread_mult` | 2.0 | 3.0 | Wider floor — SL hits reduced 34 to 12 |
| `spread_floor_mult` | 1.0 | 2.5 | Must clear GOLD's 1.04pt spread |
| `limit_fracs` | [0.35, 0.55] | [0.45, 0.65] | GOLD retracements deeper post-headline |
| `limit_expiry_min` | 25 | 10 | Fast fills only — 120 S5 bars x 5s |
| `limit_cancel_after_min` | 25 | 10 | Aligned to expiry window |
| `breather_min` | 0.5 | 1.0 | GOLD shock lasts 60s not 30s |
| `chand_lb` | 50 | 100 | Wider lookback for stable trail on choppy GOLD |
| `chand_mult` | 1.5 | 1.5 | Confirmed same — tight trail correct for both |

---

# 8 — Symbol Mapping

`config/symbol_map.yaml` maps SOURCE account symbol names to COPIER account symbol names.

```yaml
SOURCE_TO_COPIER:
  XAUUSD: XAUUSD
  XTIUSD: XTIUSD
  US500:  US500
```

Update if your broker uses different symbol names on either account.

---

# 9 — Execution Configuration Reference

`config/config.yaml`

```yaml
engine:
  poll_interval_sec: 0.5

strategy:
  exit_mode: "TRAIL_ONLY"
  tp_R: 4.0

  atr_period: 10
  atr_candles: 1440
  atr_limit_mult: 1.0
  atr_sl_mult: 2.5
  impulse_mult: 1.0

  sl_spread_mult: 2.0
  spread_floor_mult: 1.0
  spread_floor_points: 0

  limit_fracs: [0.35, 0.55]
  limit_expiry_min: 25
  limit_cancel_after_min: 25

  chand_lb: 50
  chand_mult: 1.5

  exit_poll_sec: 10
  trail_timeframe: "M1"
  max_hold_min: null

  trail_start_min: 3.0
  trail_activate_R: 1.0
  trail_be_R: 1.0
  breakeven_buffer_points: 0
  min_sl_step_points: 20
  breather_min: 0.5

  partial_profit_R: 3.0
  partial_profit_pct: 75.0

asset_overrides:
  XAUUSD:
    atr_period: 20
    atr_sl_mult: 3.5
    sl_spread_mult: 3.0
    spread_floor_mult: 2.5
    limit_fracs: [0.45, 0.65]
    limit_expiry_min: 10
    limit_cancel_after_min: 10
    breather_min: 1.0
    chand_lb: 100
    chand_mult: 1.5

copier:
  magic_number: 88001
  comment_prefix: "CP_"
  volume_mode: "RISK"
  fixed_lot: 0.10
  volume_mult: 1.0
  sl_points: null
  tp_points: null

risk:
  equity_mode: "ACCOUNT"
  equity0: 1000.0
  risk_market: 0.005
  risk_limit: 0.0025
```

---

# 10 — Runtime Behaviour

The engine runs continuously from a single entry point:

```
1.  Connect SOURCE terminal
2.  Poll SOURCE positions on poll_interval_sec cadence
3.  Detect new ticket -> emit SourceSignal
4.  Resolve effective parameters for signal symbol (global + asset override)
5.  Switch to COPIER terminal
6.  Execute 3 legs: MKT + L1 + L2 with per-asset ATR geometry and sizing
7.  Record pending order IDs for lifecycle management
8.  Reconnect SOURCE
9.  On exit_poll_sec cadence, switch to COPIER and:
      a. Run exit engine: partial profit check + chandelier trail per position
      b. Run order manager: cancel stale pending limits
      c. Reconnect SOURCE
10. Log all activity to JSONL
11. On exception: log error, recover SOURCE connection, continue loop
```

---

# 11 — Logging and Transparency

All activity is recorded in structured JSONL logs. Each log entry includes a UTC timestamp and a `type` field for filtering.

### `logs/source_deals.jsonl`
- `SOURCE_NEW_POSITION_SIGNAL` — detected SOURCE position
- `SOURCE_POSITION_UNMAPPED_SYMBOL` — symbol not in symbol_map.yaml

### `logs/copier_trades.jsonl`
- `COPIER_EXECUTOR_START` — signal received, override status
- `COPIER_ATR_SNAPSHOT` — full ATR and geometry snapshot including effective per-asset params
- `COPIER_RISK_SIZING` — equity, SL distance, lot sizes
- `COPIER_ORDER_SEND_DEBUG` — send time in ms, retcode, fill mode used
- `COPIER_EXPIRY_FALLBACK` — expiry rejection cached, GTC resent
- `COPIER_ORDER_ATTEMPT` — final outcome per leg
- `EXIT_PARTIAL_CLOSE` — partial profit execution at 3:1R
- `EXIT_TRAIL_SL` — chandelier SL modification with full R and geometry detail
- `EXIT_WARMUP_SKIP` — position too young to trail
- `EXIT_ACTIVATE_GATE` — position not yet at 1:1R
- `ORDERMGR_CANCEL` — stale limit cancelled by state-based path
- `ORDERMGR_CANCEL_DISCOVERED` — orphaned limit found and cancelled by discovery scan

### `logs/engine.log.jsonl`
- `ERROR` — unhandled exception with message and UTC timestamp

---

# 12 — How to Run

### First-time directory setup (PowerShell from project root)

```powershell
mkdir config, data\runtime, logs, src
New-Item src\__init__.py -ItemType File
```

### Install dependencies

```
pip install -r requirements.txt
```

### Start the engine

```
python -m src.main
```

---

# 13 — Setup

### 1. Credentials

Copy `.env.example` to `.env` and populate:

```
SOURCE_MT5_LOGIN=your_source_login
SOURCE_MT5_PASSWORD=your_source_password
SOURCE_MT5_SERVER=your_source_server
SOURCE_MT5_TERMINAL_PATH=C:\Path\To\Source\terminal64.exe

COPIER_MT5_LOGIN=your_copier_login
COPIER_MT5_PASSWORD=your_copier_password
COPIER_MT5_SERVER=your_copier_server
COPIER_MT5_TERMINAL_PATH=C:\Path\To\Copier\terminal64.exe
```

### 2. Symbol mapping

Edit `config/symbol_map.yaml` to match your broker's symbol names on both accounts.

### 3. Configuration

`config/config.yaml` is pre-populated with locked backtest research values. No adjustment is needed unless intentionally tuning. GOLD overrides are pre-configured under `asset_overrides`.

---

# 14 — Current Status and Next Development Phases

### Phases Fully Implemented

| Phase | Feature |
|---|---|
| 1 | Signal detection — polling, dedup, symbol mapping |
| 2 | Structured 3-leg execution — MKT + L1 + L2 |
| 3 | ATR + spread-aware limit and SL geometry |
| 4 | Equity-based risk engine — RISK / FIXED / COPY |
| 4.5 | Exit engine — chandelier trailing, all gates |
| 4.6 | Partial profit booking at 3:1R (75% close) |
| 4.7 | Per-asset parameter routing (GOLD vs OIL/SP500) |
| 4.8 | Pending order lifecycle management |

### Phase 5 — Two-ATR Architecture (Next)

**Problem:** SL placement and chandelier trail both use the same ATR period. For news events, the post-fill price can temporarily continue in the spike direction before reversing — this was diagnosed as the cause of 19 OIL premature stop-outs in under 15 seconds in the backtest.

**Fix:** Add `atr_period_sl` — a separate slower ATR (~120 M1 bars = 2-hour context) used only for SL placement at entry. The current `atr_period` continues to drive the chandelier trail. Files requiring changes: `config/config.yaml`, `copier_executor.py`.

### Phase 6 — Advanced Risk Controls (Planned)

- Max concurrent positions per symbol
- Max total portfolio exposure cap
- Daily loss guardrail
- Cross-asset exposure balancing

### Phase 7 — Portfolio Monitoring Layer (Planned)

- Real-time equity curve tracking
- Leg-level trade analytics
- Strategy attribution per asset

### Phase 8 — VPS Production Deployment (Planned)

- Auto-start on boot
- Process watchdog with auto-restart
- Log rotation
- Health monitoring and alerting

---

# 15 — Design Principles

- **Modularity** — every component independently replaceable
- **Explicit state tracking** — all runtime state persisted to JSON, survives crashes and restarts
- **Deterministic execution** — same inputs always produce same outputs
- **Broker-safe constraints** — stops level clamping, fill mode fallback, expiry caching
- **Per-asset isolation** — GOLD parameters never affect OIL or SP500 execution
- **Structured logging** — full audit trail at every decision point with typed log entries

---

# 16 — Research Alignment

This live bot is the execution implementation of the **News-Based-Algo_BACKTEST_v2** research framework. All parameters are locked from completed optimisation stages.

| Backtest Stage | What Was Locked | Applied In |
|---|---|---|
| Stage A | Exit logic, ATR period | `config.yaml` strategy section |
| Stage B | Limit fracs, expiry, spread floor | `config.yaml` strategy section |
| Stage C | SL multipliers | `config.yaml` strategy section |
| Stage D | Chandelier params, exit mode | `config.yaml` strategy section |
| G1–G4 | All GOLD-specific params | `config.yaml` asset_overrides XAUUSD |

**Final backtest results (27 Feb 2026):**

| Asset | Trades | Return | Max DD | Win Rate | Sharpe |
|---|---|---|---|---|---|
| GOLD | 72 | +22.29% | -2.88% | 83.33% | 6.13 |
| OIL | 270 | +77.83% | -2.21% | 79.63% | 10.55 |
| SP500 | 66 | +17.00% | -1.04% | 66.67% | 3.55 |
| **PORTFOLIO** | **408** | **+117.12%** | **-2.84%** | **78.19%** | **12.34** |

---

# 17 — Build Findings

### Testing 1 — Signal Detection Latency

| Signal | SOURCE time | COPIER start | Lag |
|---|---|---|---|
| XAUUSD BUY | 14:36:49.099 | 14:36:49.303 | ~204ms |
| XAUUSD SELL | 14:37:53.746 | 14:37:53.949 | ~203ms |
| XTIUSD BUY | 14:38:42.302 | 14:38:42.508 | ~206ms |

Listener to copier handoff is solid at approximately 200ms.

### Testing 1 — Order Send Timings

The copier places 3 orders per signal sequentially. Timings below are broker and MT5 processing time — not engine overhead.

**XAUUSD BUY — first signal, expiry cache not yet set:**

| Order | Result | Time |
|---|---|---|
| MKT | OK | 368ms |
| L1 expiry attempt | Fail retcode 10022 | 88ms |
| L1 resend GTC | OK | 871ms |
| L2 GTC | OK | 439ms |
| **Total** | | **~1,766ms** |

**XAUUSD SELL — expiry cached as unsupported:**

| Order | Result | Time |
|---|---|---|
| MKT | OK | 346ms |
| L1 GTC direct | OK | 367ms |
| L2 GTC | OK | 357ms |
| **Total** | | **~1,070ms** |

**XTIUSD BUY — first signal:**

| Order | Result | Time |
|---|---|---|
| MKT | OK | 411ms |
| L1 expiry fail | Fail retcode 10022 | 136ms |
| L1 resend GTC | OK | 505ms |
| L2 GTC | OK | 347ms |
| **Total** | | **~1,399ms** |

The expiry-cache patch is working correctly. Second XAUUSD signal shows `expiry_supported_cached: false` and no expiry attempt is made.

---

*Last updated: March 2026 — Phases 1 through 4.8 fully implemented.*
*Parameters aligned to backtest research stages A–D and G1–G4.*
*Next: Two-ATR architecture (Phase 5) and VPS production deployment (Phase 8).*
