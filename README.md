# stocks-race-bot

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/killerresearch/stocks-race-bot/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/killerresearch/stocks-race-bot/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

Dip-ladder bot for NVDAx, QQQx, SPYx and TSLAx (xStocks on Solana, bars-replay/v1). These thin on-chain stock pools swing several percent intraday on a near-flat daily drift, so the bot buys z-score dips in tranches (−1.0 / −1.75 / −2.5, 12% of equity each) and sells the whole position when the price recovers to its 120-bar mean, when it is up 1.5%, or on a crash brake (z ≤ −3.0 or a strong downtrend). Long-only, no leverage, deterministic, standard library only. Local backtests on proxy bars (GeckoTerminal pool candles, forward-filled to a 1-minute grid): dev window +$34.59, prior window +$20.92, third window +$16.93, max drawdown ≤1.10%, 197–261 trades.

## Run it

```sh
python3 main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
