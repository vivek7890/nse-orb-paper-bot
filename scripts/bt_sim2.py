#!/usr/bin/env python3
"""Backtest round 2: volume filter, ranking, entry window, targets, trailing stop, stop placement. Read-only."""
import argparse, sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bt_sim as b  # noqa: E402


def V(**kw):
    base = dict(sides="both", buf=0.001, limit=True, max_trades=3, max_open=2, vol=0.0, rank="alpha",
                cutoff=b.M_LAST_ENTRY_END, rr=2.0, trail=False, stop="low", min_range=0.0)
    base.update(kw)
    return base


VARIANTS = {
    "base(=round1)": V(),
    "vol1.5": V(vol=1.5),
    "vol2": V(vol=2.0),
    "rank_vol": V(rank="vol"),
    "rank_strength": V(rank="strength"),
    "vol1.5+rank_vol": V(vol=1.5, rank="vol"),
    "cut10:30": V(cutoff=10 * 60 + 30),
    "cut11:30": V(cutoff=11 * 60 + 30),
    "rr1": V(rr=1.0),
    "rr3": V(rr=3.0),
    "rr2_trail": V(trail=True),
    "notarget_trail": V(rr=None, trail=True),
    "stop_mid": V(stop="mid"),
    "minrange0.5%": V(min_range=0.005),
    "minrange0.8%": V(min_range=0.008),
    "combo_A": V(vol=1.5, rank="vol", cutoff=11 * 60 + 30),
    "combo_B": V(vol=1.5, min_range=0.008, cutoff=11 * 60 + 30, trail=True),
}


def avgvol(m, t):
    vs = [m[x][4] for x in range(t - 20, t) if x in m]
    return sum(vs) / len(vs) if vs else 0.0


def simulate_day2(day, syms, mins, cfg):
    rng = {}
    for s in syms:
        m = mins.get(s)
        if not m:
            continue
        rc = [m[t] for t in range(b.M_OPEN, b.M_RANGE_END) if t in m]
        if len(rc) < 15:
            continue
        hi, lo = max(c[1] for c in rc), min(c[2] for c in rc)
        w = (hi - lo) / hi
        if w > b.MAX_RANGE or w < cfg["min_range"]:
            continue
        rng[s] = (hi, lo)
    pos, done, trades = {}, set(), []
    st = dict(entries=0, realized=0.0, fees=0.0)
    limit_amt = b.EQUITY * b.DAILY_LIMIT_PCT

    def close(s, p, ex, why, t):
        if p["side"] == "L":
            fill = ex * (1 - b.SLIP)
            gross, fee = (fill - p["entry"]) * p["qty"], b.charges("S", p["qty"], fill)
        else:
            fill = ex * (1 + b.SLIP)
            gross, fee = (p["entry"] - fill) * p["qty"], b.charges("B", p["qty"], fill)
        st["realized"] += gross
        st["fees"] += fee
        trades.append(dict(day=day, sym=s, side=p["side"], qty=p["qty"], gross=gross, net=gross - p["fee_in"] - fee))
        del pos[s]

    for t in range(b.M_RANGE_END, b.M_SQUARE):
        for s, p in list(pos.items()):
            c = mins[s].get(t)
            if p["t"] >= t or c is None:
                continue
            o, h, l, cl, _ = c
            ex = why = None
            if p["side"] == "L":
                if l <= p["stop"]:
                    ex, why = min(p["stop"], o), "STOP"
                elif p["target"] is not None and h >= p["target"]:
                    ex, why = p["target"], "TARGET"
                else:
                    p["ext"] = max(p["ext"], h)
                    if cfg["trail"]:
                        if p["ext"] >= p["entry"] + p["R"]:
                            p["stop"] = max(p["stop"], p["ext"] - p["R"])
                    elif not p["be"] and h >= p["entry"] + p["R"]:
                        p["be"], p["stop"] = True, p["entry"]
            else:
                if h >= p["stop"]:
                    ex, why = max(p["stop"], o), "STOP"
                elif p["target"] is not None and l <= p["target"]:
                    ex, why = p["target"], "TARGET"
                else:
                    p["ext"] = min(p["ext"], l)
                    if cfg["trail"]:
                        if p["ext"] <= p["entry"] - p["R"]:
                            p["stop"] = min(p["stop"], p["ext"] + p["R"])
                    elif not p["be"] and l <= p["entry"] - p["R"]:
                        p["be"], p["stop"] = True, p["entry"]
            if ex is None and t == b.M_SQUARE - 1:
                ex, why = cl, "SQUAREOFF"
            if ex is not None:
                close(s, p, ex, why, t)
        if t + 1 > cfg["cutoff"] or st["entries"] >= cfg["max_trades"]:
            continue
        cands = []
        for s in syms:
            if s in pos or s in done or s not in rng or t not in mins[s]:
                continue
            hi, lo = rng[s]
            c = mins[s][t]
            cl = c[3]
            if cl > hi * (1 + cfg["buf"]):
                side = "L"
            elif cfg["sides"] == "both" and cl < lo * (1 - cfg["buf"]):
                side = "S"
            else:
                continue
            vr = 0.0
            if cfg["vol"] > 0 or cfg["rank"] == "vol":
                av = avgvol(mins[s], t)
                vr = c[4] / av if av > 0 else 0.0
                if vr < cfg["vol"]:
                    continue
            strength = ((cl - hi) if side == "L" else (lo - cl)) / (hi - lo)
            cands.append((vr, strength, s, side, cl))
        if cfg["rank"] == "vol":
            cands.sort(key=lambda x: -x[0])
        elif cfg["rank"] == "strength":
            cands.sort(key=lambda x: -x[1])
        for vr, strength, s, side, cl in cands:
            if st["entries"] >= cfg["max_trades"] or len(pos) >= cfg["max_open"]:
                break
            hi, lo = rng[s]
            est = cl * (1 + b.BUF_MKT) if side == "L" else cl * (1 - b.BUF_MKT)
            if cfg["stop"] == "mid":
                stop = (hi + lo) / 2
            else:
                stop = lo if side == "L" else hi
            per = est - stop if side == "L" else stop - est
            if per <= 0:
                continue
            qty = int(b.EQUITY * b.RISK_PCT // per)
            avail = b.EQUITY + st["realized"] - st["fees"] - sum(p["entry"] * p["qty"] for p in pos.values())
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
            fill = cl * (1 + b.SLIP) if side == "L" else cl * (1 - b.SLIP)
            fee_in = b.charges("B" if side == "L" else "S", qty, fill)
            R = abs(fill - stop)
            if cfg["rr"] is None:
                target = None
            else:
                target = fill + cfg["rr"] * R if side == "L" else fill - cfg["rr"] * R
            st["fees"] += fee_in
            st["entries"] += 1
            done.add(s)
            pos[s] = dict(side=side, qty=qty, entry=fill, stop=stop, target=target, R=R, be=False, t=t,
                          fee_in=fee_in, ext=fill)
    for s, p in list(pos.items()):
        close(s, p, mins[s][max(mins[s])][3], "SQUAREOFF", b.M_SQUARE - 1)
    return trades


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="all", choices=["all", "calm20", "active20"])
    a = ap.parse_args()
    data = b.load_all()
    all_days = sorted({d for s in data for d in data[s]})
    split = all_days[len(all_days) // 2]
    n_months = len({d[:7] for d in all_days})
    uni = {d: b.universe(a.universe, i, all_days, data, d) for i, d in enumerate(all_days)}
    print(f"{len(data)} symbols, {len(all_days)} days, universe={a.universe}, halves split after {split}")
    rows = []
    for name, cfg in VARIANTS.items():
        trades = []
        for d in all_days:
            if uni[d]:
                trades += simulate_day2(d, uni[d], {s: data[s][d] for s in data if d in data[s]}, cfg)
        if not trades:
            rows.append((0, f"{name:16} no trades"))
            continue
        n, net = len(trades), sum(t["net"] for t in trades)
        gross = sum(t["gross"] for t in trades)
        h1 = sum(t["net"] for t in trades if t["day"] <= split)
        mo = defaultdict(float)
        for t in trades:
            mo[t["day"][:7]] += t["net"]
        wr = sum(1 for t in trades if t["net"] > 0) / n * 100
        rows.append((net, f"{name:16} trades {n:4} win {wr:4.1f}% gross {gross:7.0f} charges {gross - net:6.0f} "
                          f"NET {net:7.0f} | H1 {h1:7.0f} H2 {net - h1:7.0f} | +months {sum(1 for v in mo.values() if v > 0)}/{n_months} "
                          f"| avg {net / n:6.1f}"))
    for _, line in sorted(rows, key=lambda r: -r[0]):
        print(line)


if __name__ == "__main__":
    main()
