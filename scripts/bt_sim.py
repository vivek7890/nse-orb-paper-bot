#!/usr/bin/env python3
"""Backtest ORB on downloaded 1-minute history. Read-only; touches nothing live."""
import argparse, json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BT = ROOT / "data" / "backtest"
EQUITY, RISK_PCT, DAILY_LIMIT_PCT = 100000.0, 0.005, 0.01
SLIP, BUF_MKT, MAX_RANGE, RR = 0.0005, 0.005, 0.03, 2.0
M_OPEN, M_RANGE_END, M_LAST_ENTRY_END, M_SQUARE = 9 * 60 + 15, 9 * 60 + 30, 14 * 60 + 45, 15 * 60 + 15


def V(**kw):
    base = dict(sides="long", buf=0.0, limit=True, max_trades=3, max_open=2)
    base.update(kw)
    return base


VARIANTS = {
    "long_base": V(),
    "long_buf0.1": V(buf=0.001),
    "both_base": V(sides="both"),
    "both_buf0.1": V(sides="both", buf=0.001),
    "both_buf0.2": V(sides="both", buf=0.002),
    "long_base_nolimit": V(limit=False),
    "both_buf0.1_nolimit": V(sides="both", buf=0.001, limit=False),
    "both_buf0.1_5trades": V(sides="both", buf=0.001, max_trades=5),
}


def charges(side, qty, price):
    t = qty * price
    brk, exch, sebi = min(20.0, 0.001 * t), t * 0.0000297, t * 0.000001
    stt = t * 0.00025 if side == "S" else 0.0
    stamp = t * 0.00003 if side == "B" else 0.0
    return brk + exch + sebi + stt + stamp + 0.18 * (brk + exch + sebi)


def load_all():
    out = {}
    for f in sorted(BT.glob("*.json")):
        d = json.loads(f.read_text())
        days = {}
        for day, rows in d["candles"].items():
            m = {int(r[0][:2]) * 60 + int(r[0][3:5]): tuple(r[1:6]) for r in rows}
            if len(m) >= 300:
                days[day] = m
        out[d["symbol"]] = days
    return out


def simulate_day(day, syms, mins, cfg):
    rng = {}
    for s in syms:
        m = mins.get(s)
        if not m:
            continue
        rc = [m[t] for t in range(M_OPEN, M_RANGE_END) if t in m]
        if len(rc) < 15:
            continue
        hi, lo = max(c[1] for c in rc), min(c[2] for c in rc)
        if (hi - lo) / hi > MAX_RANGE:
            continue
        rng[s] = (hi, lo)
    pos, done, trades = {}, set(), []
    st = dict(entries=0, realized=0.0, fees=0.0)
    limit_amt = EQUITY * DAILY_LIMIT_PCT

    def close(s, p, ex, why, t):
        if p["side"] == "L":
            fill = ex * (1 - SLIP)
            gross, fee = (fill - p["entry"]) * p["qty"], charges("S", p["qty"], fill)
        else:
            fill = ex * (1 + SLIP)
            gross, fee = (p["entry"] - fill) * p["qty"], charges("B", p["qty"], fill)
        st["realized"] += gross
        st["fees"] += fee
        trades.append(dict(day=day, sym=s, side=p["side"], qty=p["qty"], t_in=p["t"], t_out=t, entry=p["entry"],
                           exit=fill, why=why, gross=gross, net=gross - p["fee_in"] - fee))
        del pos[s]

    for t in range(M_RANGE_END, M_SQUARE):
        for s, p in list(pos.items()):
            c = mins[s].get(t)
            if p["t"] >= t or c is None:
                continue
            o, h, l, cl, _ = c
            ex = why = None
            if p["side"] == "L":
                if l <= p["stop"]:
                    ex, why = min(p["stop"], o), "STOP"
                elif h >= p["target"]:
                    ex, why = p["target"], "TARGET"
                elif not p["be"] and h >= p["entry"] + p["R"]:
                    p["be"], p["stop"] = True, p["entry"]
            else:
                if h >= p["stop"]:
                    ex, why = max(p["stop"], o), "STOP"
                elif l <= p["target"]:
                    ex, why = p["target"], "TARGET"
                elif not p["be"] and l <= p["entry"] - p["R"]:
                    p["be"], p["stop"] = True, p["entry"]
            if ex is None and t == M_SQUARE - 1:
                ex, why = cl, "SQUAREOFF"
            if ex is not None:
                close(s, p, ex, why, t)
        if t + 1 > M_LAST_ENTRY_END or st["entries"] >= cfg["max_trades"]:
            continue
        for s in syms:
            if st["entries"] >= cfg["max_trades"] or len(pos) >= cfg["max_open"]:
                break
            if s in pos or s in done or s not in rng or t not in mins[s]:
                continue
            hi, lo = rng[s]
            cl = mins[s][t][3]
            if cl > hi * (1 + cfg["buf"]):
                side = "L"
            elif cfg["sides"] == "both" and cl < lo * (1 - cfg["buf"]):
                side = "S"
            else:
                continue
            est = cl * (1 + BUF_MKT) if side == "L" else cl * (1 - BUF_MKT)
            stop = lo if side == "L" else hi
            per = est - stop if side == "L" else stop - est
            if per <= 0:
                continue
            qty = int(EQUITY * RISK_PCT // per)
            avail = EQUITY + st["realized"] - st["fees"] - sum(p["entry"] * p["qty"] for p in pos.values())
            qty = min(qty, int(max(avail, 0) // est))
            if qty <= 0:
                continue
            if cfg["limit"]:
                unreal = 0.0
                for ps, pp in pos.items():
                    mk = next((mins[ps][x][3] for x in range(t, t - 6, -1) if x in mins[ps]), pp["entry"])
                    unreal += (mk - pp["entry"]) * pp["qty"] * (1 if pp["side"] == "L" else -1)
                loss = max(0.0, -(st["realized"] - st["fees"] + unreal))
                if loss >= limit_amt or loss + per * qty > limit_amt:
                    continue
            fill = cl * (1 + SLIP) if side == "L" else cl * (1 - SLIP)
            fee_in = charges("B" if side == "L" else "S", qty, fill)
            R = abs(fill - stop)
            target = fill + RR * R if side == "L" else fill - RR * R
            st["fees"] += fee_in
            st["entries"] += 1
            done.add(s)
            pos[s] = dict(side=side, qty=qty, entry=fill, stop=stop, target=target, R=R, be=False, t=t, fee_in=fee_in)
    for s, p in list(pos.items()):
        last = mins[s][max(mins[s])][3]
        close(s, p, last, "SQUAREOFF", M_SQUARE - 1)
    return trades


def day_range(m):
    hi, lo, last = max(c[1] for c in m.values()), min(c[2] for c in m.values()), m[max(m)][3]
    return (hi - lo) / last * 100, last


def universe(kind, i, all_days, data, day):
    have = [s for s in data if day in data[s]]
    if kind == "all":
        return sorted(have)
    if kind == "state":
        p = ROOT / "data" / "demo" / day / "state.json"
        if not p.exists():
            return []
        wl = {w["symbol"] for w in json.loads(p.read_text()).get("watchlist", [])}
        return sorted(s for s in have if s in wl)
    scored = []
    for s in have:
        prev = [day_range(data[s][d]) for d in all_days[max(0, i - 5):i] if d in data[s]]
        if len(prev) >= 3 and prev[-1][1] >= 100:
            scored.append((sum(x[0] for x in prev) / len(prev), s))
    scored.sort(reverse=(kind == "active20"))
    return sorted(s for _, s in scored[:20])


def report(name, trades):
    n = len(trades)
    if not n:
        print(f"{name:22} no trades")
        return
    wins, net = sum(1 for t in trades if t["net"] > 0), sum(t["net"] for t in trades)
    gross, fees = sum(t["gross"] for t in trades), sum(t["gross"] - t["net"] for t in trades)
    daily = defaultdict(float)
    for t in trades:
        daily[t["day"]] += t["net"]
    peak = cum = dd = 0.0
    for d in sorted(daily):
        cum += daily[d]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    longs = [t for t in trades if t["side"] == "L"]
    shorts = [t for t in trades if t["side"] == "S"]
    print(f"{name:22} trades {n:4}  win {wins / n * 100:4.1f}%  gross {gross:8.0f}  charges {fees:7.0f}  "
          f"NET {net:8.0f}  avg {net / n:6.1f}  maxDD {dd:7.0f}  L {len(longs)}/{sum(t['net'] for t in longs):.0f}"
          f"  S {len(shorts)}/{sum(t['net'] for t in shorts):.0f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="all", choices=["all", "state", "calm20", "active20"])
    ap.add_argument("--variant", default="")
    ap.add_argument("--dates", default="", help="comma list YYYY-MM-DD")
    ap.add_argument("--detail", action="store_true")
    a = ap.parse_args()
    data = load_all()
    all_days = sorted({d for s in data for d in data[s]})
    want = set(a.dates.split(",")) if a.dates else set(all_days)
    variants = {a.variant: VARIANTS[a.variant]} if a.variant else VARIANTS
    uni = {d: universe(a.universe, i, all_days, data, d) for i, d in enumerate(all_days) if d in want}
    print(f"{len(data)} symbols, {len(want & set(all_days))} days ({min(want & set(all_days))} to {max(want & set(all_days))}), universe={a.universe}")
    monthly = {}
    for name, cfg in variants.items():
        trades = []
        for d in sorted(uni):
            if not uni[d]:
                continue
            mins = {s: data[s][d] for s in data if d in data[s]}
            trades += simulate_day(d, uni[d], mins, cfg)
        report(name, trades)
        mo = defaultdict(float)
        for t in trades:
            mo[t["day"][:7]] += t["net"]
        monthly[name] = mo
        if a.detail:
            for t in sorted(trades, key=lambda x: (x["day"], x["t_in"])):
                print(f"   {t['day']} {t['sym']:11} {t['side']} {t['t_in'] // 60:02d}:{t['t_in'] % 60:02d}->"
                      f"{t['t_out'] // 60:02d}:{t['t_out'] % 60:02d} qty {t['qty']:4} in {t['entry']:8.2f} "
                      f"out {t['exit']:8.2f} {t['why']:9} net {t['net']:8.1f}")
    if not a.detail:
        print("\nNET by month:")
        for name, mo in monthly.items():
            print(f"  {name:22} " + " | ".join(f"{m} {v:+.0f}" for m, v in sorted(mo.items())))


if __name__ == "__main__":
    main()
