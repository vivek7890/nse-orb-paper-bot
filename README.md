# NSE ORB paper-trading bot (educational)

A Python bot that paper-trades an Opening Range Breakout (ORB) strategy on NSE
stocks using live market data from Angel One SmartAPI, with a small Flask
dashboard. **Paper trading only: the code refuses to place real orders.**

## Read this first: it did not make money

I tested this strategy honestly, and it lost.

- **Backtest:** 75 trading days (4 Sep to 24 Dec 2026), 48 NIFTY 50 stocks,
  1-minute candles, about 185 trades per variant, ₹1,00,000 account,
  ₹500 risk per trade, with brokerage, STT, exchange fees, GST, stamp duty
  and slippage included.
- **Result:** every variant I tried was negative after costs. The best one
  lost about ₹6,000 to ₹7,600 over 75 days. Charges averaged about ₹53 per
  trade, which was larger than the average edge before costs.
- **Live paper trading:** 15 closed trades up to 24 Dec 2026, net about -₹2,738.
- **Caveats:** one market period (Sep to Dec), many variants tested (so some
  results could be luck), and the simulator is slightly optimistic.

Use this repo to learn how to build and honestly test a trading system
(candles, risk limits, position sizing, costs, backtesting, a dashboard),
not as a way to make money.

## What is inside
- ORB strategy with optional short side and breakout buffer (off by default)
- Risk engine: per-trade risk, daily loss limit, max open positions
- Paper broker and trade log with Indian charges model
- Dashboard (Flask) and cron-friendly scripts
- `scripts/bt_fetch.py`, `scripts/bt_sim.py`, `scripts/bt_sim2.py`: download
  1-minute history and run the backtests above
- Unit tests under `tests/`. A few older tests are known to fail.

## Getting started
1. Create a virtualenv and install the project (see `pyproject.toml`).
2. Copy the files in `examples/` and fill in your own Angel One SmartAPI
   details. Never commit them. Keep `config/` and `data/` out of git.
3. Run in paper mode, for example:
   `PYTHONPATH=src python -m trading_bot paper --tenant-id demo --config-dir config --data-dir data`

## Disclaimer
This project is for education only. It is not investment advice, a
recommendation, or a research report, and the author is not a SEBI-registered
adviser. Markets involve risk of loss. No warranty is given. Check your
broker's API terms and the rules that apply to you before connecting any
account. You are responsible for anything you run.

## Licence
MIT. See `LICENSE`.

## Also by me
Not into trading bots? I also made a Google Sheets Portfolio Tracker for Indian investors (paid, optional; this repo stays free and open source):
https://4708182581087.gumroad.com/l/portfolio-tracker-india
