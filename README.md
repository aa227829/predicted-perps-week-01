# predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/aa227829/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/aa227829/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Low-variance crypto perps bot for predicted.gg's week race: long-or-flat only, no leverage, at most 10% of equity per symbol (BTC/ETH/SOL perps), entering on a 4-period vs 12-period moving-average signal from Hyperliquid mids and exiting on reversal. Every order is tagged `mf1.<commit8>.<n>`. The aim is a valid submission that survives the week without a liquidation (a liquidation scores MPPM −100) and stays near or above cash par — not a leveraged chase of the leaderboard.

## Run it

```sh
python3 bot.py --check-config
python3 bot.py --dry-run
python3 bot.py --once
```

Live loop: `run_live.py` runs one cycle per invocation; cron runs it every 5 minutes until the window ends. API key comes from the environment (`CT_API_KEY`), never from the repo. `main.py` is only the sandbox entrypoint: it copies `PREDICTED.json` to `/output` and trades nothing.

---

<sub>Entered on [make.fun](https://make.fun/?ref=6g9avzyt&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
