# Hypothesis XSMOM-D — Cross-sectional momentum on the stock universe, daily bars, monthly rebalance

Status: DRAFT (not approved; nothing may be run until the owner approves this file)

Family: cross-sectional stock momentum (daily). Variants tried in family: 0.

## Why this and not another intraday signal
The paper record (10 Jul – 17 Dec 2026, 1,010 trades) shows the intraday detectors have no edge:
cash engine win rate 42.4%, average win ₹421 vs average loss ₹355, expectancy −₹25 per ₹98k trade,
before any cost; the options engine lost ₹82k on 20 trades, 25% win rate with a 30%/50% premium
bracket whose breakeven is 37.5%. Every formal intraday hypothesis (ORB-CPR-15, ORBX-15, PCL-15)
failed its gates, and NIFTY 1-minute data 2015-2026 is consumed for the breakout and level families.
Cross-sectional momentum is the best-documented equity premium that (a) uses data this repo already
holds and has never sliced, (b) trades rarely enough that costs do not eat the edge, and (c) has
independent evidence in Indian equities, so a positive result here would not be a data-mining artefact.

## Economic reason
Jegadeesh & Titman (1993, 2001) show that stocks with the highest 12-month past return (skipping the most
recent month) outperform the lowest over the next 1–12 months; Asness, Moskowitz & Pedersen (*JF* 2013)
find the same premium across 8 markets and asset classes. For India, Sehgal & Balakrishnan (2002) and
Ansari & Khan (2012) document significant momentum profits on NSE/BSE stocks. The usual explanation is
investor under-reaction to news and flows that build slowly (analyst revisions, institutional rebalancing),
so prices drift for months. The other side is the investor who sells winners early (disposition effect)
and holds losers. The premium is known to crash in sharp reversals (2009, 2020), so the test must report
the worst drawdown and not only the mean.

## Exact rules
- Universe: every symbol in `candles` (`interval = '1d'`) that is an equity (indices BANKNIFTY, CNXIT,
  NIFTYMIDSELECT, INDIAVIX and any other index symbol excluded) and has at least 260 daily bars before
  the rebalance date. **Survivorship caveat**: the table holds today's constituents only (109 equities
  have history back to 2013), so delisted or demoted names are absent. Momentum results on such a universe
  are biased upward; the bar below is raised for it and the first paper period is the real test.
- Bar size: daily. Rebalance on the last trading day of each calendar month at the **next day's open**.
- Feature on rebalance day t (uses closes through t−1 only, never t):
  `MOM = close[t−22] / close[t−253] − 1` (12-month return skipping the most recent month).
- Portfolio: long the top 15 by MOM, equal rupee weight, no shorts, no leverage. A name already held that
  stays in the top 30 is kept (reduces turnover); a name that falls below rank 30 is sold at the next open.
- Stop: none at stock level. Portfolio rule: none in variant 1 (a market-timing overlay such as "cash when
  NIFTY < 200-day mean" is a separate variant and must be pre-registered as such).
- Time exit: the position is reviewed only at rebalance dates.
- Skip rule: a symbol with a missing bar in the last 5 sessions before the rebalance is not ranked.

## Parameters
| name | value | why this value | range to examine in walk-forward |
|---|---|---|---|
| lookback | 253 bars | the 12-month window of the literature | 126 / 253 (report only) |
| skip | 22 bars | the standard 1-month skip (short-term reversal) | fixed |
| top_n | 15 | ≈ top 15% of 109 names; enough names to diversify single-stock risk | 10 / 15 / 20 (report only) |
| hold_rank | 30 | hysteresis to cut turnover | fixed |
| rebalance | monthly | monthly is the standard; weekly raises costs | fixed |
| cost | 0.30% per side | delivery brokerage+STT (~0.12%) + impact on Nifty-500 names | 0.30 / 0.50 (sensitivity) |

## Data
- Test set: `candles` 1d, 2013-01-01 .. 2026-12-16, 109 equities with history to 2013 (plus any that
  qualify later with 260 bars). No overlap with data consumed in `ledger.md` (those are NIFTY index 1m).
- Benchmark: equal-weight buy-and-hold of the same universe, rebalanced monthly (removes the universe's
  own survivorship drift from the comparison), and NIFTY 50 total return as a second reference.
- Walk-forward: 36 months in-sample / 12 months out-of-sample, rolled yearly (2016–2026 OOS = 11 windows).
  Nothing is fitted in-sample in variant 1 (all parameters are fixed), so IS/OOS mainly checks stability.

## Bar to clear
- OOS monthly excess return over the equal-weight universe: bootstrap 95% CI lower bound > 0.
- Positive excess return in at least 7 of 11 OOS years, after 0.30% per-side costs.
- Max drawdown no worse than 1.25 × the equal-weight universe's over the same period.
- Ledger rising bar: variants tried in family = 0, so no extra margin; the survivorship bias is handled
  by the equal-weight benchmark, not by a lower bar.
- Then 6 months of paper at the real rebalance (monthly, next-day open fills from the broker) before any
  rupee is risked; the live order bridge stays disarmed throughout.

## Pre-registered slices (reported with Holm adjustment, none becomes a filter)
- Calendar year; bull vs bear year (NIFTY up/down); large (Nifty 50) vs mid (rest) names;
  with vs without the 200-day market filter (variant 2 candidate, report only).

## What this needs that does not exist yet
- A daily cross-sectional backtest harness (strategies/backtest.py is built for intraday bracket trades).
  Building it is implementation and waits for approval of this file.
- Universe membership history, if the owner wants to remove the survivorship bias properly
  (NSE index constituent change lists are public; this is a data task, not a strategy change).

## Approval
- Owner: [ ] approved on <date>
