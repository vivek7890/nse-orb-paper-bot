#!/bin/bash
LOGDIR="$HOME/nse-trading-bot/runs/cron"
mkdir -p "$LOGDIR"
LOGFILE="$LOGDIR/$(date +%Y-%m-%d).log"

PID=$(pgrep -f "trading_bot paper")
if [ -n "$PID" ]; then
    echo "$(date): stopping bot PID=$PID" >> "$LOGFILE"
    kill "$PID"
else
    echo "$(date): bot not running" >> "$LOGFILE"
fi
