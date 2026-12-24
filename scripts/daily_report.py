#!/usr/bin/env python3
"""Send daily P&L summary to Telegram."""
import json, os, sys
from pathlib import Path
from datetime import date
import urllib.request, urllib.parse

def send(token, chat_id, text):
    body = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body, headers={"Content-Type": "application/json"}
    )
    urllib.request.urlopen(req, timeout=10).read()

def load_env(path):
    env = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env

def main():
    bot_dir = Path(__file__).parent.parent
    env = load_env(bot_dir / "config/demo.env")
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        print("Telegram not configured"); sys.exit(1)

    today = date.today().isoformat()
    summary_path = bot_dir / "data/demo" / today / "summary.json"
    if not summary_path.exists():
        send(token, chat_id, f"📊 {today}: No trading data found (bot may not have run today).")
        return

    s = json.loads(summary_path.read_text())
    trades = s.get("trades", [])
    gross = float(s.get("gross_pnl", 0))
    charges = float(s.get("charges", 0))
    net = float(s.get("net_realized_pnl", 0))
    equity = float(s.get("ending_equity", 0))
    capital = float(s.get("starting_capital", 100000))

    wins = sum(1 for t in trades if float(t.get("net", 0)) > 0)
    losses = sum(1 for t in trades if float(t.get("net", 0)) < 0)
    win_rate = f"{wins/(wins+losses)*100:.0f}%" if (wins+losses) > 0 else "N/A"

    pnl_icon = "🟢" if net >= 0 else "🔴"
    msg = (
        f"📊 Daily P&L Report — {today}\n"
        f"{'─'*30}\n"
        f"{pnl_icon} Net P&L:     ₹{net:+.2f}\n"
        f"   Gross P&L:  ₹{gross:+.2f}\n"
        f"   Charges:    ₹{charges:.2f}\n"
        f"{'─'*30}\n"
        f"📈 Trades:     {len(trades)} (W:{wins} L:{losses})\n"
        f"🎯 Win Rate:   {win_rate}\n"
        f"💰 Equity:     ₹{equity:,.2f}\n"
        f"   Return:     {(equity-capital)/capital*100:+.2f}%\n"
    )

    if trades:
        msg += f"{'─'*30}\n"
        for t in trades:
            sym = t.get("symbol", "?")
            side = t.get("side", "?")
            net_t = float(t.get("net", 0))
            icon = "🟢" if net_t > 0 else "🔴"
            msg += f"{icon} {sym} {side}: ₹{net_t:+.2f}\n"

    send(token, chat_id, msg)
    print("Report sent.")

if __name__ == "__main__":
    main()
