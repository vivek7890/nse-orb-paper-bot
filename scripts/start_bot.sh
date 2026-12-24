#!/bin/bash
BOTDIR="$HOME/nse-trading-bot"
LOGDIR="$BOTDIR/runs/cron"
mkdir -p "$LOGDIR"
LOGFILE="$LOGDIR/$(date +%Y-%m-%d).log"

DOW=$(date +%u)
if [ "$DOW" -ge 6 ]; then
    echo "$(date): weekend, skipping" >> "$LOGFILE"
    exit 0
fi

if pgrep -f "trading_bot paper" > /dev/null; then
    echo "$(date): bot already running, skipping" >> "$LOGFILE"
    exit 0
fi

# If today's watchlist is missing (e.g. laptop was off at 09:05), run the scanner now
WL_CHECK="$BOTDIR/data/demo/watchlist.json"
WL_D=$(python3 -c "import json; print(json.load(open('$WL_CHECK')).get('date',''))" 2>/dev/null)
if [ "$WL_D" != "$(date +%Y-%m-%d)" ]; then
    echo "$(date): watchlist not from today, running scanner first" >> "$LOGFILE"
    cd "$BOTDIR"
    timeout 420 "$BOTDIR/.venv/bin/python3" scripts/scan_watchlist.py --tenant demo --top 20 >> "$LOGFILE" 2>&1
    echo "$(date): scanner finished (exit $?)" >> "$LOGFILE"
fi

# Read watchlist from scanner output if available and from today
WATCHLIST_FILE="$BOTDIR/data/demo/watchlist.json"
WATCHLIST_ARGS=""
if [ -f "$WATCHLIST_FILE" ]; then
    WL_DATE=$(python3 -c "import json; d=json.load(open('$WATCHLIST_FILE')); print(d.get('date',''))" 2>/dev/null)
    TODAY=$(date +%Y-%m-%d)
    if [ "$WL_DATE" = "$TODAY" ]; then
        SYMBOLS=$(python3 -c "import json; d=json.load(open('$WATCHLIST_FILE')); print(','.join(d.get('symbols',[])))" 2>/dev/null)
        if [ -n "$SYMBOLS" ]; then
            WATCHLIST_ARGS="--watchlist $SYMBOLS"
            echo "$(date): using scanned watchlist: $SYMBOLS" >> "$LOGFILE"
        fi
    else
        echo "$(date): watchlist.json is from $WL_DATE (not today), using default" >> "$LOGFILE"
    fi
else
    echo "$(date): no watchlist.json found, using default" >> "$LOGFILE"
fi

echo "$(date): starting bot" >> "$LOGFILE"
cd "$BOTDIR"
source .venv/bin/activate
PYTHONPATH=src nohup $BOTDIR/.venv/bin/python -m trading_bot paper \
    --tenant-id demo \
    --config-dir config \
    --data-dir data \
    $WATCHLIST_ARGS \
    >> "$LOGFILE" 2>&1 &
echo "$(date): bot started PID=$!" >> "$LOGFILE"
