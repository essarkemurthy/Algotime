# Signal monitor (`algotime.monitor`)

An alerts-only watcher for NIFTY. During market hours it pulls 1-minute bars from
Breeze every 30 s, builds strategy-size bars from **completed** minutes only, runs the
**same pure signal functions the backtests use** (`strategies/*.py`) on every completed
bar, applies the guards, and sends a Telegram alert. You decide and place any trade
yourself. The package contains no order call; `tests/test_monitor_no_orders.py` fails
the suite if one is ever imported.

```
python -m algotime.monitor --strategy <id> [--strategy <id>] --config config.yaml [--dry-run]
python scripts/replay.py --date 2023-08-30 --strategy orbx15 [--allow-failed] [--auto-approve]
```

## Enabling a strategy

A strategy is a registry id bound to one module and one hypothesis:

| id | module | hypothesis | bar | ledger status (2026-12-16) |
|---|---|---|---|---|
| `orbx15` | `strategies/orbx_nifty.py` | ORBX-15 | 5 m | FAIL |
| `orb_cpr15` | `strategies/orb_cpr_nifty.py` | ORB-CPR-15 | 5 m | FAIL |
| `pcl15` | `strategies/pcl_nifty.py` | PCL-15 | 15 m | FAIL |

It loads only if **all three** hold:

1. `hypotheses/<ID>.md` exists.
2. `hypotheses/ledger.md` has a row whose `id` cell starts with `<ID>`.
3. That row's `status` cell is not a FAIL.

The status tag is read from the cell: a cell containing `FAIL` is `FAILED` (refuses to
load), one containing `PASS` is `PASSED_GATES`, anything else is `UNVALIDATED`. The tag
is the first word of every alert: `[UNVALIDATED] ORBX15 LONG  NIFTY  10:15 bar close`.
Nothing in the monitor edits the ledger or a gate.

**Today every registered strategy is FAILED, so the live monitor has nothing to load.**
It will start alerting the day a hypothesis file plus ledger row exist for a strategy whose
module exposes the same per-bar function pattern (`prepare`, `daily_features`,
`DayState.on_bar` or `find_signal`); adding one is a one-class adapter in
`algotime/monitor/registry.py` and is an owner decision, not something the monitor does.

To add a new strategy to the registry: write `hypotheses/<ID>.md` and the ledger row first
(ledger rule 1), get the owner's approval, then add an adapter class with `id`,
`hypothesis`, `module_name`, `new_day()` and `on_bar()` that **calls the module's own
function** and translates its Signal into `MonitorSignal`. Do not re-implement rules.

### Per-hypothesis overrides

The guards read `monitor.<key>: <value>` lines from the hypothesis file. The only key today
is `monitor.min_bar_index` (default 3 from `config.yaml`): a hypothesis that legitimately
fires inside the first three bars states `monitor.min_bar_index: 0`.

## What an alert means

```
[UNVALIDATED] ORBX15 LONG  NIFTY  10:15 bar close
Entry (next bar open): ~19,441 | Stop: 19,416 (-24 pts) | Target: 19,477 (+37 pts)
R = 24 pts = ₹1,586 per lot-equivalent | BE after +1R | exit 15:15
Option: BUY 19,450 CE @ ~98.5 (ask 99.0) / SELL 19,600 CE @ ~41.0 (bid 40.5) 05-Sep | net debit 57.5 mid / 58.5 ask | max loss ₹3,803 | stop 35.1 (-40%) | spread 1.5 pts
Context: ATR 143 | gap +80 | adx 42.7, rsi 73.0
#1 | Suppress if: gap/risk guard (none triggered)
[Approve] [Reject] [Snooze 15m]
```

- Entry is the **signal bar's close as a reference**; the real fill is the next bar's open.
  Stop and target are the module's rule (`stop_dist`, `target_r`, breakeven trigger, time exit).
- `R = pts × lot (65)` is the index-level lot-equivalent, not option P&L.
- The option line is **informational**: a debit vertical (buy ATM, sell ATM ± 150) on the
  nearest listed weekly at least one session away, mid and ask debit, max loss = ask debit × 65,
  premium stop at −40 %, both legs' bid-ask in points. `WIDE SPREAD` when that exceeds 3 % of
  the premium, `STALE QUOTES` when the chain is older than 90 s, `OPTION QUOTES UNAVAILABLE`
  when the chain call failed (the alert still goes).
- The signal is only measured at index level; the spread is not a validated edge.

Replies: **Approve** records that you took the trade and starts outcome tracking (entry at
the next bar's open, the strategy's exit rule on 1-minute bars until it fires or 15:15; a
short outcome message follows with R, MAE/MFE). **Reject** records the pass. **Snooze 15m**
re-sends the alert once after 15 minutes. Commands: `/pnl -1200` (your realised P&L for the
day, used by the daily-loss guard), `/status`, `/pause`, `/resume`, `/levels`.

## Guards (all in `config.yaml`)

| guard | default | effect |
|---|---|---|
| `daily_loss_limit_inr` | 3,750 | no alerts once today's realised P&L (your `/pnl`, else tracked outcomes) is at or below −limit |
| `max_alerts_per_day` | 2 | |
| `cutoff` | 14:00 | no alert whose signal bar closes after it |
| `min_bar_index` | 3 | none in the first 3 bars unless the hypothesis overrides |
| `risk_cap_inr` | 2,300 | suppressed when stop × 65 **or** the spread's max loss exceeds it |
| `gap_atr_max` | 1.0 | no alerts on days with \|open − previous close\| > 1 × ATR(14) |
| `cooldown_bars` | 3 | after an alert or a tracked exit |
| `stale_restart_minutes` | 10 | after a restart, older rebuilt setups are journaled, not sent |

A suppressed setup is written to the journal with `decision = SUPPRESSED` and the guard
names, logged as `suppressed …`, and listed in the 15:35 summary. Note that with lot 65 the
risk cap suppresses any index-level stop wider than 35 points; on 2023 data most ORBX stops
were 40–120 points. That is the configured behaviour, not a bug.

## Data integrity rules

- A strategy bar closes only when every minute in it has arrived, or a later minute proves
  it over, or 90 s have passed since its close. A bar with a hole is **flagged incomplete**:
  it stays in the indicator series (that is what a resampled backtest sees) but no signal
  fires on it.
- The minute still forming is never used. ADX/RSI/ATR are recomputed through the current
  bar only; Wilder smoothing is causal, so earlier values never change when later bars arrive.
- Warm-up: 60 sessions of history (PostgreSQL `candles` when `DB_URL` is set, else Breeze).
  Wilder indicators carry memory, so a different warm-up start shifts ADX/RSI slightly; the
  parity tests use the same series start as the backtest.
- On restart mid-session today's bars are rebuilt from Breeze; signals already in the journal
  are never re-sent.
- Health: heartbeat every 30 min, `FEED STALLED` once when the last completed minute is >3
  min old (polling backs off 30→60→120→300 s), `FEED RECOVERED` once, `SESSION EXPIRED` when
  Breeze rejects the token (paste a new one into `.env`; the monitor retries every 2 min),
  daily summary at 15:35.

## Replay

`scripts/replay.py` drives the identical engine from `nifty_1m` (or `--csv`) with the clock
set to each bar; alerts go to `logs/replay_<date>.log`. `--allow-failed` replays a FAILED
strategy for research (tagged `[FAILED]`; the live monitor still refuses it);
`--auto-approve` tracks every alert's outcome. Parity tests
(`tests/test_monitor.py::TestParitySynthetic`, `tests/test_monitor_parity_db.py`) assert the
replay's signals equal the backtest's on synthetic data and on 20 sampled historical days.

Known approximation: PCL-15 alerts the **first** setup of the day only (the backtest re-arms
after a simulated exit) and plans stop/targets from the signal close rather than the next
bar's open, so its parity is partial; ORBX-15 and ORB-CPR-15 are exact.

## Bitcoin provision (Delta Exchange India)

The same engine can watch **BTCUSD** (Delta India perpetual, 0.001 BTC per contract,
quoted and settled in USD) through `algotime/monitor/delta.py`, a read-only REST client:
candles, products, tickers and the wallet-balances probe, all `GET`. It has no code path
for an order; `tests/test_monitor_no_orders.py` fails if a Delta order path or a non-GET
verb ever appears.

```
python scripts/delta_check.py                       # key probe (masked), contract spec, last candles
python scripts/delta_check.py --csv data/btc_1m.csv --days 30   # 1-minute bars for replay --csv
python -m algotime.monitor --config config.btc.yaml --dry-run
```

- **Credentials**: `DELTA_API_KEY` / `DELTA_API_SECRET` in `.env`, created with *Read Data*
  permission only and this machine's IP whitelisted. Candles are public, so the key is
  optional; when present it is probed once on start and a rejected key goes out as
  `SESSION EXPIRED` (retry every 2 minutes). `DELTA_BASE_URL` switches to the testnet.
- **Sessions**: `market: crypto`, `session_open: "00:00"`, `session_close: "24:00"`. One
  session per IST calendar day, every day; the day rolls over at midnight and the summary
  for it goes out at `summary_time` (00:05) the next morning. Warm-up is `warmup_sessions`
  calendar days of 1-minute bars (30 days = 44,640 bars, 23 calls, about 15 s).
- **No strategy is registered for Bitcoin.** The NSE modules are NIFTY session strategies
  (opening range at 09:15, exits at 15:15) and the ledger forbids reusing them untested.
  A BTC idea follows the same path: `hypotheses/<id>.md`, owner approval, backtest, ledger
  row, then an adapter in `registry.py`. Until then `strategies: []` and the monitor runs
  in **levels/heartbeat mode**: previous-day high/low, pivot, CPR and VWAP crossings
  (one message per level per day), `alive` every 60 minutes, `FEED STALLED`, daily summary.
  On a restart, crossings older than `stale_restart_minutes` are marked but not re-sent.
- **Money**: guards are in rupees. `inr_per_point` converts a 1 USD move per contract
  (0.001 USD) into rupees; set it from USDINR. Options are off (`options.enabled: false`).
- **Rate limits**: Delta allows 20,000 weight per 5 minutes; candles weigh 3. The monitor
  uses about 6 weight a minute while polling.

## 30-session paper protocol (enforced by you, not by code)

1. Run the monitor for at least **30 sessions** with every alert journaled before any real
   money. Record Approve/Reject but do not trade, or trade paper only.
2. Real money only after **all** of: the strategy shows `PASSED_GATES` in the ledger; the
   30-session journal shows the live alert count per session inside the backtest's range
   (report alerts per session against backtest signals per session); no unexplained feed gaps
   (`events` table: stalls, incomplete bars).
3. First live phase: one lot, the same guards.
4. Weekly, from the journal: signals, approvals, win rate, average R, MAE/MFE, option-spread
   cost against the 3-point index-level assumption. **Do not tune any parameter from this log.**

```sql
-- weekly report, sqlite3 data/monitor_journal.sqlite
SELECT trade_date, strategy, side, signal_ts, decision, risk_pts, spread FROM signals ORDER BY id;
SELECT s.trade_date, o.* FROM outcomes o JOIN signals s ON s.id = o.signal_id ORDER BY s.id;
```
