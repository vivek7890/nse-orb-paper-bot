#!/usr/bin/env python3
"""Nightly replay log (read-only on journals; writes data/demo/replay_log.csv).
Usage: nightly_replay.py [YYYY-MM-DD]   (default: today)
       nightly_replay.py --all          (backfill every journal day)
       nightly_replay.py --summary      (totals per variant across logged days)"""
import csv, glob, os, sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import replay_variants as rv
import replay_round2 as r2

DATA = "data/demo"
LOG = os.path.join(DATA, "replay_log.csv")
HEAD = ["date", "variant", "sides", "trades", "wins", "gross", "net"]
VARIANTS = [("baseline", {}), ("buffer0.1", dict(buf=0.001)), ("buffer0.2", dict(buf=0.002)),
            ("vwap", dict(vwap=True)), ("vol1.5", dict(vol=1.5)), ("prevclose", dict(trend="pdc")),
            ("rr1.0", dict(rr=1.0)), ("stack", dict(buf=0.001, vwap=True, vol=1.5))]


def load_all():
    days, prevs, last = {}, {}, {}
    for path in sorted(glob.glob(os.path.join(DATA, "20??-??-??", "journal.jsonl"))):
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
    return days, prevs


def read_log():
    if not os.path.exists(LOG):
        return []
    with open(LOG, newline="") as f:
        return list(csv.DictReader(f))


def write_log(rows):
    with open(LOG, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HEAD)
        w.writeheader()
        w.writerows(rows)


def day_rows(d, days, prevs):
    if not any(len(cs) >= 300 for cs in days[d].values()):
        print("%s: journal incomplete (no symbol with 300+ candles), skipped" % d)
        return None
    rows = []
    for name, kw in VARIANTS:
        for sides in ("long", "both"):
            r = r2.simulate(d, days[d], prevs[d], dict(r2.BASE, **kw, sides=sides))
            rows.append(dict(date=d, variant=name, sides=sides, trades=len(r),
                             wins=sum(1 for t in r if t["net"] > 0),
                             gross=round(sum(t["gross"] for t in r), 2), net=round(sum(t["net"] for t in r), 2)))
    return rows


def summary():
    rows = read_log()
    if not rows:
        print("no log yet")
        return
    agg, dates = {}, set()
    for r in rows:
        dates.add(r["date"])
        a = agg.setdefault((r["variant"], r["sides"]), [0, 0, 0.0, 0.0])
        a[0] += int(r["trades"]); a[1] += int(r["wins"]); a[2] += float(r["gross"]); a[3] += float(r["net"])
    print("days logged: %d (%s .. %s)" % (len(dates), min(dates), max(dates)))
    print("%-12s %-5s %7s %5s %10s %10s" % ("variant", "sides", "trades", "wins", "gross", "net"))
    for (v, s), a in sorted(agg.items(), key=lambda kv: -kv[1][3]):
        print("%-12s %-5s %7d %5d %10.2f %10.2f" % (v, s, a[0], a[1], a[2], a[3]))


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else date.today().isoformat()
    if arg == "--summary":
        summary()
        return 0
    days, prevs = load_all()
    targets = list(days) if arg == "--all" else [arg]
    keep = read_log()
    for d in targets:
        if d not in days:
            print("%s: no journal, nothing logged" % d)
            continue
        new = day_rows(d, days, prevs)
        if new is None:
            continue
        keep = [r for r in keep if r["date"] != d] + new
        print("%s: logged %d rows" % (d, len(new)))
    keep.sort(key=lambda r: (r["date"], r["variant"], r["sides"]))
    write_log(keep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
