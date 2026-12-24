"""NSE intraday trading bot (Angel One SmartAPI or 5paisa market data, paper execution).

Broker-independent domain models, an order state machine, a deterministic
risk engine, an Opening Range Breakout strategy and a paper-trading runner
fed by live SmartAPI quotes. There is NO live order path: the SmartAPI client
has no order methods and LIVE mode / LIVE executors are refused.
"""

__version__ = "0.2.0-paper"
