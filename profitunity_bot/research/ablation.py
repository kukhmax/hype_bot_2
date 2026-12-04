#!/usr/bin/env python3
"""Этап 2: чистое сравнение вариантов (AO, режим, издержки) на реальных данных, пул по активам.

    python research/ablation.py --tf 4h --htf 1D BTC-USDC-USDC ETH-USDC-USDC SOL-USDC-USDC
Для каждого варианта: сделок, win%, PF, средняя R, 95% bootstrap-ДИ средней R, t, maxDD по активам.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from profitunity.core import Cfg, backtest, htf_direction, prepare, stats  # noqa: E402
from profitunity.data import load_csv  # noqa: E402


def boot_ci(R: np.ndarray, n=4000, seed=1):
    rng = np.random.default_rng(seed)
    m = rng.choice(R, (n, len(R))).mean(axis=1)
    return np.percentile(m, [2.5, 97.5])


def run(variants: dict[str, Cfg], data: dict, htf_rule: str, split: float | None = None):
    rows = []
    for name, cfg in variants.items():
        Rs, dds, rets = [], [], []
        for sym, d in data.items():
            htf = htf_direction(d, htf_rule).to_numpy() if htf_rule else None
            a, b = (0, len(d)) if split is None else (int(len(d) * split), len(d))
            tr, cv = backtest(d.iloc[a:b], cfg, None if htf is None else htf[a:b])
            if len(tr):
                Rs.append(tr.R.to_numpy())
            st = stats(tr, cv)
            dds.append(st["maxDD%"]); rets.append(st["ret%"])
        R = np.concatenate(Rs) if Rs else np.array([])
        if len(R) < 5:
            rows.append({"вариант": name, "сделок": len(R)}); continue
        lo, hi = boot_ci(R)
        gl = -R[R < 0].sum()
        rows.append({"вариант": name, "сделок": len(R), "win%": round((R > 0).mean() * 100, 1),
                     "PF(R)": round(R[R > 0].sum() / gl, 2) if gl else np.inf, "avgR": round(R.mean(), 3),
                     "ДИ95_R": f"[{lo:+.2f}; {hi:+.2f}]", "t": round(R.mean() / R.std(ddof=1) * np.sqrt(len(R)), 2),
                     "ret%/актив": round(float(np.mean(rets)), 1), "worstDD%": min(dds)})
    return pd.DataFrame(rows).set_index("вариант")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="+")
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--htf", default="1D")
    ap.add_argument("--dir", default="data/history")
    ap.add_argument("--oos", action="store_true", help="считать только последние 30% (OOS)")
    ap.add_argument("--out")
    a = ap.parse_args()
    data = {n: prepare(load_csv(f"{a.dir}/{n}_{a.tf}.csv")) for n in a.names}
    base = Cfg(name="base", teeth_filter=True, regime="hungry_or_asleep", exit_line="teeth", max_risk_atr=3.0,
               use_zone="not_against", use_htf=True, max_pos=3)
    V = {
        "A  без AO": base,
        "B  с AO": replace(base, use_ao=True),
        "C  без AO, regime=hungry": replace(base, regime="hungry"),
        "D  с AO, regime=hungry": replace(base, use_ao=True, regime="hungry"),
        "E  без AO, комиссии+slip x2": replace(base, fee=base.fee * 2, slip=base.slip * 2),
        "F  с AO, комиссии+slip x2": replace(base, use_ao=True, fee=base.fee * 2, slip=base.slip * 2),
        "G  без AO, без HTF": replace(base, use_htf=False),
        "H  без AO, tp 3R": replace(base, tp_r=3.0),
        "I  без AO, mouth_k 0.3": replace(base, mouth_k=0.3),
        "J  без AO, mouth_k 0.8": replace(base, mouth_k=0.8),
    }
    pd.set_option("display.width", 220)
    res = run(V, data, a.htf, 0.7 if a.oos else None)
    print(f"\n{a.tf}, активы: {', '.join(a.names)}, {'OOS (последние 30%)' if a.oos else 'вся история'}\n")
    print(res.to_string())
    if a.out:
        res.to_csv(a.out)


if __name__ == "__main__":
    main()
