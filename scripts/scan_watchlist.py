#!/usr/bin/env python3
"""Pre-market NIFTY 50 ORB scanner — picks top-N symbols by ATR% and volume.

Runs at 09:28 IST before the bot starts. Writes data/<tenant>/watchlist.json.
Usage: python3 scripts/scan_watchlist.py [--tenant demo] [--top 5] [--days 5]
"""
import json, sys, time, argparse
from pathlib import Path
from datetime import date, timedelta, datetime
import zoneinfo

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))

IST = zoneinfo.ZoneInfo("Asia/Calcutta")

NIFTY50 = [
    "RELIANCE","TCS","HDFCBANK","BHARTIARTL","ICICIBANK",
    "INFOSYS","SBIN","HINDUNILVR","ITC","KOTAKBANK",
    "LT","AXISBANK","BAJFINANCE","MARUTI","ASIANPAINT",
    "HCLTECH","SUNPHARMA","TITAN","ULTRACEMCO","ADANIENT",
    "ONGC","NTPC","BAJAJFINSV","POWERGRID","WIPRO",
    "M&M","NESTLEIND","JSWSTEEL","COALINDIA","TATASTEEL",
    "INDUSINDBK","TATAMOTORS","TECHM","DRREDDY","CIPLA",
    "HINDALCO","GRASIM","APOLLOHOSP","DIVISLAB","BPCL",
    "TATACONSUM","EICHERMOT","HEROMOTOCO","BRITANNIA","ADANIPORTS",
    "SHRIRAMFIN","BEL","TRENT","BAJAJ-AUTO","SBILIFE",
]

def load_env(path: Path) -> dict:
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env

def prev_trading_days(n: int) -> list[date]:
    """Return last n weekdays before today."""
    days, d = [], date.today()
    while len(days) < n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            days.append(d)
    return days

def score_symbol(client, token: str, days: list[date]) -> dict | None:
    """Fetch ONE_DAY candles for past N days. Returns scoring dict or None on error."""
    try:
        from_ = days[-1].strftime("%Y-%m-%d 09:15")
        to   = days[0].strftime("%Y-%m-%d 15:30")
        resp = client.candles("NSE", token, "ONE_DAY", from_, to)
        candles = resp if isinstance(resp, list) else (resp or {}).get("data") or []
        if len(candles) < 2:
            return None
        atrs, vols, closes = [], [], []
        for c in candles:
            # [timestamp, open, high, low, close, volume]
            if len(c) < 6:
                continue
            o, h, l, cl, vol = float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5])
            if cl <= 0:
                continue
            atr_pct = (h - l) / cl * 100
            atrs.append(atr_pct)
            vols.append(vol)
            closes.append(cl)
        if not atrs:
            return None
        avg_atr = sum(atrs) / len(atrs)
        avg_vol = sum(vols) / len(vols)
        last_price = closes[-1]
        return {"avg_atr_pct": avg_atr, "avg_vol": avg_vol, "last_price": last_price}
    except Exception as e:
        return None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", default="demo")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--min-price", type=float, default=100)
    ap.add_argument("--max-atr-pct", type=float, default=3.0)
    args = ap.parse_args()

    env_path = ROOT / "config" / f"{args.tenant}.env"
    if not env_path.exists():
        sys.exit(f"No config for tenant {args.tenant!r}")
    env = load_env(env_path)

    # Import bot's own SmartAPI client + instruments resolver
    from trading_bot.brokers.smartapi.client import SmartApiClient, SmartApiCredentials
    from trading_bot.brokers.smartapi.instruments import load_master, resolve_from_records

    creds = SmartApiCredentials(
        api_key=env.get("ANGEL_API_KEY", ""),
        client_code=env.get("ANGEL_CLIENT_CODE", ""),
        pin=env.get("ANGEL_PIN", ""),
        totp_secret=env.get("ANGEL_TOTP_SECRET", ""),
    )
    client = SmartApiClient(creds, public_ip=env.get("ANGEL_PUBLIC_IP", ""))

    cache_dir = ROOT / "data" / args.tenant / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    master = load_master(cache_dir, date.today())

    days = prev_trading_days(args.days)
    print(f"Scoring {len(NIFTY50)} NIFTY50 symbols using last {args.days} days ({days[-1]} to {days[0]})")

    scores = []
    for sym in NIFTY50:
        try:
            results = resolve_from_records([sym], master)
            if not results:
                raise ValueError("not found")
            token = results[0].token
        except Exception:
            print(f"  {sym}: token not found, skipping")
            continue
        time.sleep(1.0)  # ~3 req/s — well under Angel One rate limit
        s = None
        for delay in (0, 2, 4, 8):  # retry on failure (Angel One candle API 403s)
            time.sleep(delay)
            s = score_symbol(client, token, days)
            if s is not None:
                break
        if s is None:
            print(f"  {sym}: no data")
            continue
        if s["last_price"] < args.min_price:
            print(f"  {sym}: price ₹{s['last_price']:.0f} below min, skipping")
            continue
        # Score: high volume + tight ATR (lower ATR% = cleaner range = better ORB candidate)
        # Normalise: rank by percentile later; for now use vol/atr ratio
        s["symbol"] = sym
        s["score"] = s["avg_vol"] / max(s["avg_atr_pct"], 0.1)
        print(f"  {sym}: ATR {s['avg_atr_pct']:.2f}% vol {s['avg_vol']/1e6:.1f}M score {s['score']:.0f}")
        scores.append(s)

    if not scores:
        sys.exit("No symbols scored — check API connectivity")

    # Filter by max ATR, then rank by score descending
    filtered = [s for s in scores if s["avg_atr_pct"] <= args.max_atr_pct]
    if len(filtered) < args.top:
        print(f"Only {len(filtered)} symbols within ATR {args.max_atr_pct}% — relaxing filter")
        filtered = scores
    filtered.sort(key=lambda x: x["score"], reverse=True)
    top = filtered[:args.top]

    symbols = [s["symbol"] for s in top]
    print(f"\nTop {args.top}: {symbols}")

    out = {
        "date": date.today().isoformat(),
        "generated_at": datetime.now(IST).isoformat(),
        "symbols": symbols,
        "scores": top,
    }
    out_path = ROOT / "data" / args.tenant / "watchlist.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=2, default=str))
    print(f"Written to {out_path}")

if __name__ == "__main__":
    main()
