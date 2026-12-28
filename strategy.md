# Northstar Perps — strategy v1.0 (predicted-perps-week-01)

## Goal

A valid submission that survives the week. The leaderboard cutoff is
MPPM 5.77 (+3.49%) and the leader is +12.7% with leverage; chasing that
with leverage risks the −100 liquidation floor. Target: stay valid
(≥10 fills, ≥80% tagged, perps only), stay near or above cash par
(MPPM > 0), no liquidation, no leverage.

## Strategy

- **Universe**: BTC/ETH/SOL perps on Hyperliquid (`BTC-PERP.HYPERLIQUID`,
  `ETH-PERP.HYPERLIQUID`, `SOL-PERP.HYPERLIQUID`), prices from
  Hyperliquid public `allMids` (predicted.gg sends no prices;
  `/v1/markets` returns empty for these symbols).
- **Signal**: 4-period vs 12-period moving average on 5-minute closes.
  Fast > slow by >0.4% → long; fast < slow by >0.4% → flat (we never
  short). Needs 12 closes (~55 min warm-up at 5-min cycles).
- **Sizing**: at most 10% of equity per symbol, 30% gross max, 1x
  effective (no leverage; venue caps at 5x, we use ≤1x). One order may
  add at most 25% of equity; ours add ≤10%. Min trade delta 1% of
  equity, so noise doesn't churn orders.
- **Execution**: market orders (buy by notional, sell by qty), tagged
  `mf1.<commit8>.<n>`. After every order, poll by tag until the fill
  lands (POST `filled_qty` is always 0; fills arrive ~0.5s later).
- **Costs (measured, not assumed)**: perp fee is exactly 0.045% of
  notional per side (probe 2026-12-28: buy $499.79 → $0.2249050185,
  sell $499.83 → $0.2249233605; account `fees_total` matched the sum).
  Round trip ~0.09%, far below the 0.4% signal threshold. Funding
  accrues hourly on open positions; positions are small and the
  circuit breaker caps the damage.
- **Circuit breaker**: 5% equity drawdown from start → flatten all,
  halt. A liquidation scores MPPM −100; the breaker exists to never
  get near one.

## Tag accounting

- Probe orders (2, tags `mf1.b09a8795.1–2`) were placed before the
  freeze commit, so they count as untagged against the final commit8.
  The live bot must place ≥8 tagged accepted orders to hold ≥80%
  (2 untagged / 10 total = 20% is the limit; more tagged orders only
  improve the ratio).
- The `mf1:` bind order is excluded from `orders_accepted`, so it
  never counts against the ratio.
- `tag_seq` persists in `state.json` (outside the repo), so a restart
  never reuses a tag.

## Live operation

- `run_live.py` runs one cycle per invocation; cron runs it every
  5 minutes until the window ends (2027-01-02T23:48Z).
- One cycle: account → positions → prices → signals → orders →
  reconcile → save state → log to `runs.log`.
- A dead price feed skips the cycle; a refused order logs and moves
  on to the next symbol; one bad cycle never kills the loop.

## What this is not

- No shorts, no leverage, no arbitrage claims (no second price feed
  was ever compared, so no "no arbitrage" assertion is made).
- No model call in the graded path: the sandbox entrypoint only
  copies PREDICTED.json; the live bot is a deterministic rules
  program.
