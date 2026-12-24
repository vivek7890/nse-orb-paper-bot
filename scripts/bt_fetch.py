#!/usr/bin/env python3
"""Download 1-minute candle history to data/backtest/<SYMBOL>.json (resumable). Touches nothing live."""
import argparse, ast, json, sys, time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "data" / "backtest"


def load_env(path):
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.replace("export ", "").strip()] = v.strip().strip('"').strip("'")
    return env


def nifty50():
    tree = ast.parse((ROOT / "scripts" / "scan_watchlist.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "NIFTY50" for t in node.targets):
            return list(ast.literal_eval(node.value))
    raise SystemExit("NIFTY50 not found in scan_watchlist.py; pass --symbols A,B,C")


def weekdays(n):
    days, d = [], date.today()
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", default="demo")
    ap.add_argument("--days", type=int, default=80, help="weekdays back from today")
    ap.add_argument("--symbols", default="", help="comma list; default = NIFTY50 from the scanner")
    ap.add_argument("--chunk", type=int, default=10, help="weekdays per request")
    args = ap.parse_args()

    env = load_env(ROOT / "config" / f"{args.tenant}.env")
    from trading_bot.brokers.smartapi.client import SmartApiClient, SmartApiCredentials
    from trading_bot.brokers.smartapi.instruments import load_master, resolve_from_records
    creds = SmartApiCredentials(api_key=env.get("ANGEL_API_KEY", ""), client_code=env.get("ANGEL_CLIENT_CODE", ""),
                                pin=env.get("ANGEL_PIN", ""), totp_secret=env.get("ANGEL_TOTP_SECRET", ""))
    client = SmartApiClient(creds, public_ip=env.get("ANGEL_PUBLIC_IP", ""))
    cache_dir = ROOT / "data" / args.tenant / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    master = load_master(cache_dir, date.today())

    syms = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or nifty50()
    days = weekdays(args.days)
    chunks = [days[i:i + args.chunk] for i in range(0, len(days), args.chunk)]
    OUT.mkdir(parents=True, exist_ok=True)
    today_open = date.today() in days and datetime.now().hour * 60 + datetime.now().minute < 15 * 60 + 35
    failures = []
    print(f"{len(syms)} symbols x {len(chunks)} chunks ({days[0]} to {days[-1]}); resumable, safe to Ctrl+C")

    for sym in syms:
        f = OUT / f"{sym}.json"
        data = json.loads(f.read_text()) if f.exists() else {"symbol": sym, "fetched": [], "candles": {}}
        try:
            token = resolve_from_records([sym], master)[0].token
        except Exception:
            print(f"  {sym}: token not found, skipping")
            continue
        got = 0
        for ch in chunks:
            ds = [d.isoformat() for d in ch]
            if all(x in data["fetched"] for x in ds):
                continue
            rows, err = None, ""
            for delay in (0, 2, 4, 8, 16):
                time.sleep(delay + 1.0)
                try:
                    resp = client.candles("NSE", token, "ONE_MINUTE", f"{ch[0]} 09:15", f"{ch[-1]} 15:30")
                    r = resp if isinstance(resp, list) else (resp or {}).get("data") or []
                    if r:
                        rows = r
                        break
                    err = "empty response"
                except Exception as e:  # noqa: BLE001 - Angel One 403s etc.
                    err = str(e)[:80]
            if rows is None:
                failures.append((sym, ds[0], err))
                continue
            fresh = {}
            for r in rows:
                if len(r) < 6:
                    continue
                ts = str(r[0])
                fresh.setdefault(ts[:10], []).append([ts[11:16], float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])])
            data["candles"].update(fresh)
            for x in ds:
                if today_open and x == date.today().isoformat():
                    continue
                if x not in data["fetched"]:
                    data["fetched"].append(x)
            got += len(fresh)
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, separators=(",", ":")))
            tmp.replace(f)
        print(f"  {sym}: {len(data['candles'])} days on file (+{got} new)")
    print(f"done. failed chunks: {len(failures)}")
    for s, d, e in failures[:20]:
        print(f"   {s} from {d}: {e}")


if __name__ == "__main__":
    main()
