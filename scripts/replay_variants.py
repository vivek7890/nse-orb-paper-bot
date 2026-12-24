#!/usr/bin/env python3
"""Offline ORB replay on saved journal candles (read-only). Usage: python3 scripts/replay_variants.py [data/demo]"""
import glob, itertools, json, os, sys
from datetime import datetime, time, timedelta, timezone
from math import floor

IST = timezone(timedelta(hours=5, minutes=30))
DATA = sys.argv[1] if len(sys.argv) > 1 else "data/demo"
RISK, SLIP, BUF, MAX_RANGE, MAX_TRADES, MAX_OPEN = 500.0, 0.0005, 0.005, 0.03, 3, 2
R0, R1, SQUARE = time(9, 15), time(9, 30), time(15, 15)


def ts(v):
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, IST)
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return d.replace(tzinfo=IST) if d.tzinfo is None else d.astimezone(IST)


def charges(qty, buy_px, sell_px):
    b, s = qty * buy_px, qty * sell_px
    brok = min(20.0, 0.001 * b) + min(20.0, 0.001 * s)
    exch, sebi = 0.0000297 * (b + s), 0.000001 * (b + s)
    return brok + 0.00025 * s + exch + sebi + 0.00003 * b + 0.18 * (brok + exch + sebi)


def load_day(path):
    by = {}
    with open(path) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("kind") != "candle":
                continue
            try:
                d = ts(e["start"])
                o, h, l, c = (float(e[k]) for k in ("o", "h", "l", "c"))
            except (KeyError, ValueError, TypeError):
                continue
            by.setdefault(e["symbol"], {})[d] = (o, h, l, c)
    return {s: sorted((d,) + v for d, v in m.items()) for s, m in by.items()}


def load_state_ranges(day_dir):
    out = {}
    try:
        st = json.load(open(os.path.join(day_dir, "state.json")))
        for w in st.get("watchlist") or []:
            lo, hi = w.get("range_low"), w.get("range_high")
            if lo is not None and hi is not None and not w.get("range_invalid"):
                out[w["symbol"]] = (float(hi), float(lo))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return out


STATE_RANGES = {}


def simulate(day, candles, cfg):
    rr, cutoff, stop_mode, be, sides = cfg
    rng = {}
    for sym, cs in candles.items():
        if len(cs) < 300:
            continue
        rc = [c for c in cs if R0 <= c[0].time() < R1]
        if len(rc) >= 10:
            hi, lo = max(c[2] for c in rc), min(c[3] for c in rc)
        elif sym in STATE_RANGES.get(day, {}):
            hi, lo = STATE_RANGES[day][sym]
        else:
            continue
        if (hi - lo) / lo <= MAX_RANGE:
            rng[sym] = (hi, lo)
    bars, last_bar = {}, {}
    for sym in rng:
        for c in candles[sym]:
            if c[0].time() >= R1 and c[0].time() < SQUARE:
                bars.setdefault(c[0], {})[sym] = c
                last_bar[sym] = c
    pos, entered, out, n_entries = [], set(), [], 0

    def close(p, px, when, reason):
        if p["side"] == "L":
            px *= (1 - SLIP)
            gross = (px - p["entry"]) * p["qty"]
            chg = charges(p["qty"], p["entry"], px)
        else:
            px *= (1 + SLIP)
            gross = (p["entry"] - px) * p["qty"]
            chg = charges(p["qty"], px, p["entry"])
        out.append(dict(day=day, sym=p["sym"], side=p["side"], t_in=p["t"], entry=p["entry"], t_out=when,
                        exit=px, why=reason, qty=p["qty"], gross=gross, chg=chg, net=gross - chg))
        pos.remove(p)

    for m in sorted(bars):
        for p in list(pos):
            c = bars[m].get(p["sym"])
            if c is None or m <= p["t"]:
                continue
            _, o, h, l, cl = c
            if p["side"] == "L":
                if o <= p["stop"]:
                    close(p, o, m, "STOP")
                elif l <= p["stop"]:
                    close(p, p["stop"], m, "STOP")
                elif h >= p["target"]:
                    close(p, p["target"], m, "TARGET")
                elif be and not p["be"] and h >= p["entry"] + p["risk"]:
                    p["stop"], p["be"] = p["entry"], True
            else:
                if o >= p["stop"]:
                    close(p, o, m, "STOP")
                elif h >= p["stop"]:
                    close(p, p["stop"], m, "STOP")
                elif l <= p["target"]:
                    close(p, p["target"], m, "TARGET")
                elif be and not p["be"] and l <= p["entry"] - p["risk"]:
                    p["stop"], p["be"] = p["entry"], True
        if m.time() >= cutoff:
            continue
        for sym in sorted(bars[m]):
            if sym in entered or n_entries >= MAX_TRADES or len(pos) >= MAX_OPEN:
                continue
            hi, lo = rng[sym]
            cl = bars[m][sym][4]
            mid = (hi + lo) / 2
            if cl > hi:
                side, fill, stop, est = "L", cl * (1 + SLIP), (lo if stop_mode == "low" else mid), cl * (1 + BUF)
                rps, risk = est - stop, cl * (1 + SLIP) - stop
            elif sides == "both" and cl < lo:
                side, fill, stop, est = "S", cl * (1 - SLIP), (hi if stop_mode == "low" else mid), cl * (1 - BUF)
                rps, risk = stop - est, stop - cl * (1 - SLIP)
            else:
                continue
            if rps <= 0 or risk <= 0:
                continue
            qty = floor(RISK / rps)
            if qty < 1:
                continue
            target = fill + rr * risk if side == "L" else fill - rr * risk
            pos.append(dict(sym=sym, side=side, entry=fill, qty=qty, stop=stop, target=target, risk=risk, be=False, t=m))
            entered.add(sym)
            n_entries += 1
    for p in list(pos):
        lb = last_bar[p["sym"]]
        close(p, lb[4], lb[0], "SQUAREOFF")
    return out


def main():
    days = {}
    for path in sorted(glob.glob(os.path.join(DATA, "20??-??-??", "journal.jsonl"))):
        d = os.path.basename(os.path.dirname(path))
        c = load_day(path)
        if c:
            days[d] = c
            STATE_RANGES[d] = load_state_ranges(os.path.dirname(path))
    if not days:
        print("no journal files under", DATA)
        return 1
    print("days:", ", ".join(days))
    for d, c in days.items():
        n = [len(v) for v in c.values()]
        print("  %s: %d symbols, candles per symbol %d-%d" % (d, len(c), min(n), max(n)))

    def run(cfg):
        res = []
        for d, c in days.items():
            res += simulate(d, c, cfg)
        return res

    base = (2.0, time(14, 45), "low", True, "long")
    print("\nBASELINE (long only, 2R, cutoff 14:45, stop = range low, breakeven at 1R):")
    for t in run(base):
        print("  %s %-10s %s in %s %.2f out %s %.2f %-9s qty %3d net %8.2f" % (
            t["day"], t["sym"], t["side"], t["t_in"].strftime("%H:%M"), t["entry"],
            t["t_out"].strftime("%H:%M"), t["exit"], t["why"], t["qty"], t["net"]))
    per_day = {}
    for t in run(base):
        per_day[t["day"]] = per_day.get(t["day"], 0) + t["net"]
    print("  per day:", {k: round(v, 2) for k, v in per_day.items()})

    rows = []
    for rr, cut, sm, sides in itertools.product((1.0, 1.5, 2.0, 3.0), (time(14, 45), time(13, 30), time(11, 30)),
                                                ("low", "mid"), ("long", "both")):
        cfg = (rr, cut, sm, True, sides)
        r = run(cfg)
        net = sum(t["net"] for t in r)
        rows.append((net, cfg, len(r), sum(1 for t in r if t["net"] > 0),
                     sum(t["gross"] for t in r), sum(t["chg"] for t in r)))
    rows.sort(key=lambda x: -x[0])
    print("\nVARIANTS ranked by net P&L (all with breakeven at 1R):")
    print("%-5s %-26s %6s %5s %9s %9s %9s" % ("rank", "rr / cutoff / stop / sides", "trades", "wins", "gross", "charges", "net"))
    for i, (net, cfg, n, w, g, ch) in enumerate(rows, 1):
        tag = "  <- baseline" if cfg == base else ""
        if i <= 12 or cfg == base:
            print("%-5d %-26s %6d %5d %9.2f %9.2f %9.2f%s" % (
                i, "%.1f / %s / %s / %s" % (cfg[0], cfg[1].strftime("%H:%M"), cfg[2], cfg[4]), n, w, g, ch, net, tag))
    print("\nNOTE: small sample (%d days). Use this to pick ideas to paper-test, not as proof." % len(days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
