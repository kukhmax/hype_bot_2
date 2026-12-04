#!/usr/bin/env python3
"""Устойчивость по эпохам: заранее заданные конфиги (без подгонки) на длинной истории, разбивка по годам.

    python research/yearly.py --dir data/history_binance --suffix USDT-USDT --tf 4h --htf 1D BTC ETH SOL
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from profitunity.core import Cfg, backtest, htf_direction, prepare  # noqa: E402
from profitunity.data import load_csv  # noqa: E402

BASE = Cfg(name="base", teeth_filter=True, regime="hungry_or_asleep", exit_line="teeth", max_risk_atr=3.0,
           use_zone="not_against", use_htf=True, max_pos=3)
VARIANTS = {"hungry_or_asleep": BASE, "hungry": replace(BASE, regime="hungry")}


def pf(R):
    gl = -R[R < 0].sum()
    return round(R[R > 0].sum() / gl, 2) if gl else float("inf")


def collect(dir_, suffix, names, tf, htf_rule, cfg, funding=None):
    out = []
    for n in names:
        d = prepare(load_csv(f"{dir_}/{n}-{suffix}_{tf}.csv"))
        htf = htf_direction(d, htf_rule).to_numpy() if htf_rule else None
        tr, _ = backtest(d, cfg, htf, funding=None if funding is None else funding(n, d))
        if len(tr):
            tr = tr.assign(asset=n, ts=d.index[tr.i_in.to_numpy()], ts_out=d.index[tr.i_out.to_numpy()])
            out.append(tr)
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="+")
    ap.add_argument("--dir", default="data/history_binance")
    ap.add_argument("--suffix", default="USDT-USDT")
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--htf", default="1D")
    a = ap.parse_args()
    pd.set_option("display.width", 200)
    for vname, cfg in VARIANTS.items():
        t = collect(a.dir, a.suffix, a.names, a.tf, a.htf, cfg)
        t["year"] = t.ts.dt.year
        rows = []
        for y, g in t.groupby("year"):
            R = g.R.to_numpy()
            rows.append({"год": y, "сделок": len(R), "win%": round((R > 0).mean() * 100, 1), "PF": pf(R), "avgR": round(R.mean(), 3),
                         **{n: round(g[g.asset == n].R.sum(), 1) for n in a.names}})
        R = t.R.to_numpy()
        rows.append({"год": "ВСЕ", "сделок": len(R), "win%": round((R > 0).mean() * 100, 1), "PF": pf(R), "avgR": round(R.mean(), 3),
                     **{n: round(t[t.asset == n].R.sum(), 1) for n in a.names}})
        print(f"\n=== {vname} | {a.tf} | {', '.join(a.names)} | колонки по активам - сумма R за год")
        print(pd.DataFrame(rows).set_index("год").to_string())
        pos_years = sum(1 for r in rows[:-1] if r["avgR"] > 0)
        print(f"прибыльных лет: {pos_years} из {len(rows) - 1}")


if __name__ == "__main__":
    main()
