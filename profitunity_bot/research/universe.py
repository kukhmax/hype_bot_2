#!/usr/bin/env python3
"""Фиксированный конфиг (без подгонки) на широком наборе активов: по активам, по группам, пул.

    python research/universe.py --dir data/history_top15 --suffix USDC-USDC --tf 4h --htf 1D --crypto BTC ETH SOL HYPE ZEC
"""
from __future__ import annotations

import argparse
import glob
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from yearly import BASE, collect  # noqa: E402


def pf(R):
    gl = -R[R < 0].sum()
    return round(R[R > 0].sum() / gl, 2) if gl else float("inf")


def stat(R):
    if len(R) < 5:
        return {"сделок": len(R)}
    rng = np.random.default_rng(1)
    ci = np.percentile(rng.choice(R, (3000, len(R))).mean(axis=1), [2.5, 97.5])
    return {"сделок": len(R), "win%": round((R > 0).mean() * 100, 1), "PF": pf(R), "avgR": round(R.mean(), 3),
            "ДИ95": f"[{ci[0]:+.2f}; {ci[1]:+.2f}]", "t": round(R.mean() / R.std(ddof=1) * np.sqrt(len(R)), 2)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--suffix", required=True)
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--htf", default="1D")
    ap.add_argument("--crypto", nargs="*", default=[], help="какие базовые тикеры считать криптой (остальное - TradFi)")
    ap.add_argument("--min-bars", type=int, default=600)
    ap.add_argument("--out")
    a = ap.parse_args()
    names = []
    for f in sorted(glob.glob(f"{a.dir}/*-{a.suffix}_{a.tf}.csv")):
        n = os.path.basename(f)[: -len(f"-{a.suffix}_{a.tf}.csv")]
        if sum(1 for _ in open(f)) - 1 >= a.min_bars:
            names.append(n)
    t = collect(a.dir, a.suffix, names, a.tf, a.htf, BASE)
    rows = [{"актив": n, "группа": "крипто" if n in a.crypto else "TradFi", **stat(g.R.to_numpy())}
            for n, g in t.groupby("asset")]
    res = pd.DataFrame(rows).set_index("актив")
    pd.set_option("display.width", 200)
    print(f"{a.dir} | {a.tf} | активов с историей >= {a.min_bars} баров: {len(names)}\n")
    print(res.to_string())
    t["группа"] = np.where(t.asset.isin(a.crypto), "крипто", "TradFi")
    print()
    for g, d in list(t.groupby("группа")) + [("ВСЕ", t)]:
        print(f"{g:8s}", stat(d.R.to_numpy()))
    if a.out:
        res.to_csv(a.out)


if __name__ == "__main__":
    main()
