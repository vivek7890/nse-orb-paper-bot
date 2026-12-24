#!/usr/bin/env python3
"""Round 2: single-factor filters/exits vs baseline on saved journals (read-only).
Usage: python3 scripts/replay_round2.py [data/demo]   (needs scripts/replay_variants.py next to it)"""
import glob, json, os, sys
from datetime import time
from math import floor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import replay_variants as rv

BASE = dict(rr=2.0, cutoff=time(14, 45), stop="low", be=True, sides="long", buf=0.0, vol=0.0,
            vwap=False, trend="none", exit_t=time(15, 15), trail=False)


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
                d = rv.ts(e["start"])
                o, h, l, c = (float(e[k]) for k in ("o", "h", "l", "c"))
                v = float(e.get("v") or 0)
            except (KeyError, ValueError, TypeError):
                continue
            by.setdefault(e["symbol"], {})[d] = (o, h, l, c, v)
    return {s: sorted((d,) + x for d, x in m.items()) for s, m in by.items()}


def simulate(day, candles, prev, cfg):
    rng = {}
    for sym, cs in candles.items():
        if len(cs) < 300:
            continue
        rc = [c for c in cs if rv.R0 <= c[0].time() < rv.R1]
        if len(rc) >= 10:
            hi, lo = max(c[2] for c in rc), min(c[3] for c in rc)
        elif sym in rv.STATE_RANGES.get(day, {}):
            hi, lo = rv.STATE_RANGES[day][sym]
        else:
            continue
        if (hi - lo) / lo <= rv.MAX_RANGE:
            rng[sym] = (hi, lo)
    bars, ind, last_bar = {}, {}, {}
    for sym in rng:
        sv = sx = 0.0
        vols = []
        for c in candles[sym]:
            t = c[0].time()
            if t < rv.R1 or t >= rv.SQUARE:
                continue
            tp = (c[2] + c[3] + c[4]) / 3
            sv += c[5]
            sx += tp * c[5]
            vwap = sx / sv if sv > 0 else c[4]
            avg = sum(vols) / len(vols) if len(vols) >= 3 else None
            vols.append(c[5])
            bars.setdefault(c[0], {})[sym] = c
            ind[(c[0], sym)] = (vwap, avg)
            last_bar[sym] = c
    pos, entered, out, n_entries = [], set(), [], 0

    def close(p, px, when, reason):
        if p["side"] == "L":
            px *= (1 - rv.SLIP)
            gross = (px - p["entry"]) * p["qty"]
            chg = rv.charges(p["qty"], p["entry"], px)
        else:
            px *= (1 + rv.SLIP)
            gross = (p["entry"] - px) * p["qty"]
            chg = rv.charges(p["qty"], px, p["entry"])
        out.append(dict(day=day, sym=p["sym"], why=reason, gross=gross, chg=chg, net=gross - chg))
        pos.remove(p)

    for m in sorted(bars):
        if m.time() >= cfg["exit_t"]:
            for p in list(pos):
                close(p, p["lastpx"], m, "TIMEEXIT")
        for p in list(pos):
            c = bars[m].get(p["sym"])
            if c is None or m <= p["t"]:
                continue
            _, o, h, l, cl, _v = c
            p["lastpx"] = cl
            if p["side"] == "L":
                if o <= p["stop"]:
                    close(p, o, m, "STOP")
                elif l <= p["stop"]:
                    close(p, p["stop"], m, "STOP")
                elif h >= p["target"]:
                    close(p, p["target"], m, "TARGET")
                else:
                    if cfg["be"] and not p["be"] and h >= p["entry"] + p["risk"]:
                        p["stop"], p["be"] = p["entry"], True
                    if cfg["trail"] and p["be"]:
                        p["stop"] = max(p["stop"], h - p["risk"])
            else:
                if o >= p["stop"]:
                    close(p, o, m, "STOP")
                elif h >= p["stop"]:
                    close(p, p["stop"], m, "STOP")
                elif l <= p["target"]:
                    close(p, p["target"], m, "TARGET")
                else:
                    if cfg["be"] and not p["be"] and l <= p["entry"] - p["risk"]:
                        p["stop"], p["be"] = p["entry"], True
                    if cfg["trail"] and p["be"]:
                        p["stop"] = min(p["stop"], l + p["risk"])
        if m.time() >= cfg["cutoff"] or m.time() >= cfg["exit_t"]:
            continue
        for sym in sorted(bars[m]):
            if sym in entered or n_entries >= rv.MAX_TRADES or len(pos) >= rv.MAX_OPEN:
                continue
            hi, lo = rng[sym]
            c = bars[m][sym]
            cl = c[4]
            vwap, avg = ind[(m, sym)]
            if cfg["vol"] and avg is not None and c[5] < cfg["vol"] * avg:
                continue
            pv = prev.get(sym)
            tr = cfg["trend"]
            side = None
            if cl > hi * (1 + cfg["buf"]):
                if (not cfg["vwap"] or cl > vwap) and (tr == "none" or pv is None or
                                                       (cl > pv[2] if tr == "pdc" else cl > pv[0])):
                    side = "L"
            elif cfg["sides"] == "both" and cl < lo * (1 - cfg["buf"]):
                if (not cfg["vwap"] or cl < vwap) and (tr == "none" or pv is None or
                                                       (cl < pv[2] if tr == "pdc" else cl < pv[1])):
                    side = "S"
            if side is None:
                continue
            mid = (hi + lo) / 2
            if side == "L":
                fill, stop, est = cl * (1 + rv.SLIP), (lo if cfg["stop"] == "low" else mid), cl * (1 + rv.BUF)
                rps, risk = est - stop, fill - stop
            else:
                fill, stop, est = cl * (1 - rv.SLIP), (hi if cfg["stop"] == "low" else mid), cl * (1 - rv.BUF)
                rps, risk = stop - est, stop - fill
            if rps <= 0 or risk <= 0:
                continue
            qty = floor(rv.RISK / rps)
            if qty < 1:
                continue
            target = fill + cfg["rr"] * risk if side == "L" else fill - cfg["rr"] * risk
            pos.append(dict(sym=sym, side=side, entry=fill, qty=qty, stop=stop, target=target, risk=risk,
                            be=False, t=m, lastpx=cl))
            entered.add(sym)
            n_entries += 1
    for p in list(pos):
        lb = last_bar[p["sym"]]
        close(p, lb[4], lb[0], "SQUAREOFF")
    return out


def main():
    days, prevs, last = {}, {}, {}
    for path in sorted(glob.glob(os.path.join(rv.DATA, "20??-??-??", "journal.jsonl"))):
        d = os.path.basename(os.path.dirname(path))
        c = load_day(path)
        if not c:
            continue
        days[d] = c
        rv.STATE_RANGES[d] = rv.load_state_ranges(os.path.dirname(path))
        prevs[d] = dict(last)
        for sym, cs in c.items():
            if len(cs) >= 300:
                last[sym] = (max(x[2] for x in cs), min(x[3] for x in cs), cs[-1][4])
    if not days:
        print("no journals under", rv.DATA)
        return 1
    print("days:", ", ".join(days), "| prev-day data present for:",
          ", ".join(d for d in days if prevs[d]) or "none")

    def stats(cfg):
        r = []
        for d in days:
            r += simulate(d, days[d], prevs[d], cfg)
        return len(r), sum(1 for t in r if t["net"] > 0), sum(t["gross"] for t in r), sum(t["net"] for t in r)

    A = dict(buf=0.001, vwap=True, vol=1.5)
    variants = [
        ("baseline", {}),
        ("rr 1.0", dict(rr=1.0)),
        ("buffer 0.1%", dict(buf=0.001)),
        ("buffer 0.2%", dict(buf=0.002)),
        ("volume >= 1.5x avg", dict(vol=1.5)),
        ("volume >= 2x avg", dict(vol=2.0)),
        ("VWAP side filter", dict(vwap=True)),
        ("prev-day close filter", dict(trend="pdc")),
        ("prev-day high/low break", dict(trend="pdh")),
        ("time exit 13:30", dict(exit_t=time(13, 30))),
        ("time exit 12:00", dict(exit_t=time(12, 0))),
        ("trailing stop (1R)", dict(trail=True)),
        ("STACK buf+vwap+vol", dict(A)),
        ("STACK + exit 13:30", dict(A, exit_t=time(13, 30))),
        ("STACK + prev-day close", dict(A, trend="pdc")),
    ]
    print("\n%-26s | %-31s | %-31s" % ("", "LONG ONLY", "LONG + SHORT"))
    print("%-26s | %6s %5s %9s %9s | %6s %5s %9s %9s" % ("variant", "trades", "wins", "gross", "net",
                                                        "trades", "wins", "gross", "net"))
    for name, kw in variants:
        row = []
        for sides in ("long", "both"):
            n, w, g, net = stats(dict(BASE, **kw, sides=sides))
            row += [n, w, g, net]
        print("%-26s | %6d %5d %9.2f %9.2f | %6d %5d %9.2f %9.2f" % ((name,) + tuple(row)))
    print("\nNOTE: %d days, ~15 variants tried on the same data: some will look good by luck." % len(days))
    print("Treat only patterns that show up in several rows as leads; paper-test them live before trusting.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
