# Polymarket Up/Down Arbitrage Bot

[![CI](https://github.com/warfield2016/polymarket-arb-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/warfield2016/polymarket-arb-bot/actions/workflows/ci.yml)

Compares Polymarket's 15-minute BTC and ETH "Up or Down" markets with live Binance prices, and trades when a contract is cheaper than its estimated fair value.

Runs in paper mode by default. No wallet or API key is needed to try it.

## How it works

```
Binance trades ──► volatility + fair value ──┐
                                             ├──► edge > threshold? ──► order ──► position + PnL
Polymarket order book ──► best ask + fee ────┘
```

1. **Find markets.** Looks up the current BTC and ETH windows through the Gamma API and reads each market's opening price.
2. **Estimate fair value.** Models the chance that price finishes above the open with a lognormal model, using realized volatility sampled once per second.
3. **Measure edge.** `fair value - best ask - taker fee`. Using the ask and the market's own fee schedule matters: an edge measured from the mid price usually disappears once you pay to enter.
4. **Trade and settle.** Enters each 15-minute window at most once, then settles when it expires.

Risk controls: maximum open positions, fixed position size, a daily loss limit that stops trading, and no entries in the last 60 seconds.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python main.py
```

Press Ctrl+C to stop. Trades are exported to `logs/` as CSV.

| Setting | Default | Meaning |
|---|---|---|
| `POSITION_SIZE` | 100 | USDC per trade |
| `MAX_CONCURRENT_POSITIONS` | 5 | Open position limit |
| `DAILY_LOSS_LIMIT` | 1000 | Stop trading after this loss |
| `MIN_EDGE_THRESHOLD` | 0.05 | Minimum edge after fees |

## Project layout

```
feeds/       Binance and Polymarket WebSocket clients with auto-reconnect
markets/     market discovery
strategy/    fair value model and signal engine
execution/   order manager, position tracker, loss limit
tests/       parsing, pricing, fees, and an end-to-end paper trade
```

```bash
pip install pytest && pytest
```

## Limits

- **Not shown to be profitable.** In a 33-minute paper run on live data, the bot made four trades and lost all four. That is too few to judge, but a large edge that persists for minutes more likely means the model disagrees with the market than that money is being left on the table.
- **Settlement source differs.** These markets settle on a Chainlink price stream. The bot estimates with Binance, so paper results near the strike can differ from the official outcome.
- **Paper fills are simplified.** They assume your full size fills near the best ask.
- **Live mode is experimental.** `--live` sends real orders through `py-clob-client` and has not been validated with real funds.

Built for research and learning. Not financial advice. Check that prediction markets are allowed where you live.
