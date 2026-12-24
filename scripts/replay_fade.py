#!/usr/bin/env python3
"""Replay of the range-FADE idea (failed breakouts) vs breakout references. Read-only.
Usage: python3 scripts/replay_fade.py [data/demo]  (needs replay_variants.py and replay_round2.py)"""
import glob, os, sys
from datetime import time
from math import floor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import replay_variants as rv
import replay_round2 as r2

CAP = 50000.0  # max notional per fade position (capital 1,00,000 / 2 open positions)


def sim_fade(day, candles, cfg):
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
    bars, last_bar = {}, {}
    for sym in rng:
        for c in candles[sym]:
            if rv.R1 <= c[0].time() < rv.SQUARE:
                bars.setdefault(c[0], {})[sym] = c
                last_bar[sym] = c
    pos, entered, out, n_entries = [], set(), [], 0

    def close(p, px, reason):
        if p["side"] == "L":
            px *= 1 - rv.SLIP
            gross = (px - p["entry"]) * p["qty"]
            chg = rv.charges(p["qty"], p["entry"], px)
        else:
            px *= 1 + rv.SLIP
            gross = (p["entry"] - px) * p["qty"]
            chg = rv.charges(p["qty"], px, p["entry"])
        out.append(dict(day=day, sym=p["sym"], why=reason, gross=gross, chg=chg, net=gross - chg))
        pos.remove(p)

    for m in sorted(bars):
        for p in list(pos):
            c = bars[m].get(p["sym"])
            if c is None or m <= p["t"]:
                continue
            _, o, h, l, cl, _v = c
            if p["side"] == "L":
                if o <= p["stop"]:
                    close(p, o, "STOP")
                elif l <= p["stop"]:
                    close(p, p["stop"], "STOP")
                elif h >= p["target"]:
                    close(p, p["target"], "TARGET")
            else:
                if o >= p["stop"]:
                    close(p, o, "STOP")
                elif h >= p["stop"]:
                    close(p, p["stop"], "STOP")
                elif l <= p["target"]:
                    close(p, p["target"], "TARGET")
        if m.time() >= cfg["cutoff"]:
            continue
        for sym in sorted(bars[m]):
            if sym in entered or n_entries >= rv.MAX_TRADES or len(pos) >= rv.MAX_OPEN:
                continue
            hi, lo = rng[sym]
            _, o, h, l, cl, _v = bars[m][sym]
            side = None
            if l < lo and cl > lo:
                side = "L"
            elif cfg["sides"] == "both" and h > hi and cl < hi:
                side = "S"
            if side is None:
                continue
            mid = (hi + lo) / 2
            if side == "L":
                fill, stop = cl * (1 + rv.SLIP), l
                target = mid if cfg["target"] == "mid" else hi
                risk, rps = fill - stop, cl * (1 + rv.BUF) - stop
                bad = target <= fill
            else:
                fill, stop = cl * (1 - rv.SLIP), h
                target = mid if cfg["target"] == "mid" else lo
                risk, rps = stop - fill, stop - cl * (1 - rv.BUF)
                bad = target >= fill
            if bad or risk <= 0 or rps <= 0 or risk / cl < cfg["min_risk"]:
                continue
            qty = min(floor(rv.RISK / rps), floor(CAP / fill))
            if qty < 1:
                continue
            pos.append(dict(sym=sym, side=side, entry=fill, qty=qty, stop=stop, target=target, t=m))
            entered.add(sym)
            n_entries += 1
    for p in list(pos):
        close(p, last_bar[p["sym"]][4], "SQUAREOFF")
    return out


def main():
    days, prevs, last = {}, {}, {}
    for path in sorted(glob.glob(os.path.join(rv.DATA, "20??-??-??", "journal.jsonl"))):
        d = os.path.basename(os.path.dirname(path))
        c = r2.load_day(path)
        if not c:
            continue
        days[d] = c
        rv.STATE_RANGES[d] = rv.load_state_ranges(os.path.dirname(path))
        prevs[d] = dict(last)
        for s, cs in c.items():
            if len(cs) >= 300:
                last[s] = (max(x[2] for x in cs), min(x[3] for x in cs), cs[-1][4])
    print("days:", ", ".join(days))

    def tot(r):
        return len(r), sum(1 for t in r if t["net"] > 0), sum(t["gross"] for t in r), sum(t["chg"] for t in r), sum(t["net"] for t in r)

    rows = []
    for tgt in ("mid", "far"):
        for cut in (time(14, 45), time(12, 0)):
            for mr in (0.0, 0.002):
                for sides in ("long", "both"):
                    cfg = dict(target=tgt, cutoff=cut, min_risk=mr, sides=sides)
                    r = []
                    for d in days:
                        r += sim_fade(d, days[d], cfg)
                    rows.append(("FADE target=%s cut=%s minrisk=%.1f%% %s" % (tgt, cut.strftime("%H:%M"), mr * 100, sides),) + tot(r))
    rows.sort(key=lambda x: -x[5])
    print("\n%-52s %6s %5s %9s %9s %9s" % ("variant", "trades", "wins", "gross", "charges", "net"))
    for row in rows:
        print("%-52s %6d %5d %9.2f %9.2f %9.2f" % row)
    print("\nREFERENCE (breakout rules, same days):")
    for name, kw in (("breakout long only", {}), ("breakout long+short", dict(sides="both")),
                     ("breakout long+short, buffer 0.2%", dict(sides="both", buf=0.002))):
        r = []
        for d in days:
            r += r2.simulate(d, days[d], prevs[d], dict(r2.BASE, **kw))
        print("%-52s %6d %5d %9.2f %9.2f %9.2f" % ((name,) + tot(r)))
    print("\nNOTE: fade positions capped at Rs 50,000 notional. Small sample: leads only, not proof.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
