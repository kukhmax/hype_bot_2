#!/usr/bin/env python3
"""Walk-forward по календарным окнам на пуле активов (малая сетка, без AO).

Окно: train N лет -> test следующий год. Конфиг выбирается по t-статистике средней R на пуле train,
затем проверяется на test. Для сравнения: фиксированные конфиги на тех же test-окнах.
    python research/walkforward.py --dir data/history_binance --suffix USDT-USDT BTC ETH SOL
"""
from __future__ import annotations

import argparse
import itertools
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from profitunity.core import Cfg, backtest, htf_direction, prepare  # noqa: E402
from profitunity.data import load_csv  # noqa: E402

GRID = dict(regime=["hungry_or_asleep", "hungry"], mouth_k=[0.3, 0.5, 0.8], exit_line=["teeth", "lips"],
            tp_r=[0.0, 3.0], max_risk_atr=[3.0, 5.0])          # 48 комбинаций
BASE = Cfg(name="wf", teeth_filter=True, use_zone="not_against", use_htf=True, max_pos=3)
FIXED = {"фикс: hungry_or_asleep/teeth/0.5/tp0/3ATR": replace(BASE, regime="hungry_or_asleep", exit_line="teeth", mouth_k=0.5, tp_r=0.0, max_risk_atr=3.0),
         "фикс: hungry/teeth/0.5/tp0/3ATR": replace(BASE, regime="hungry", exit_line="teeth", mouth_k=0.5, tp_r=0.0, max_risk_atr=3.0)}

_D = {}


def _init(d):
    global _D
    _D = d


def _run(task):
    cfg, name, a, b = task
    d, htf = _D[name]
    tr, _ = backtest(d.iloc[a:b], cfg, htf[a:b])
    return tr.R.to_numpy() if len(tr) else np.array([])


def tstat(R, min_n):
    return -1e9 if len(R) < min_n or R.std(ddof=1) == 0 else R.mean() / R.std(ddof=1) * np.sqrt(len(R))


def pf(R):
    gl = -R[R < 0].sum()
    return round(R[R > 0].sum() / gl, 2) if gl else float("inf")


def span(d, t0, t1):
    return int(d.index.searchsorted(t0)), int(d.index.searchsorted(t1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="+")
    ap.add_argument("--dir", default="data/history_binance")
    ap.add_argument("--suffix", default="USDT-USDT")
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--htf", default="1D")
    ap.add_argument("--train-years", type=int, default=3)
    ap.add_argument("--first-test", type=int, default=2022)
    ap.add_argument("--last-test", type=int, default=2026)
    ap.add_argument("--min-trades", type=int, default=60)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--out", default="research/walkforward_4h.csv")
    a = ap.parse_args()

    data = {}
    for n in a.names:
        d = prepare(load_csv(f"{a.dir}/{n}-{a.suffix}_{a.tf}.csv"))
        data[n] = (d, htf_direction(d, a.htf).to_numpy())
    cfgs = [replace(BASE, **dict(zip(GRID, v))) for v in itertools.product(*GRID.values())]
    print(f"комбинаций: {len(cfgs)}, активы: {a.names}")
    rows, oos_sel, oos_fix = [], [], {k: [] for k in FIXED}
    with ProcessPoolExecutor(a.jobs, initializer=_init, initargs=(data,)) as ex:
        for y in range(a.first_test, a.last_test + 1):
            t_tr0 = pd.Timestamp(f"{y - a.train_years}-01-01"); t_te0 = pd.Timestamp(f"{y}-01-01"); t_te1 = pd.Timestamp(f"{y + 1}-01-01")
            tr_tasks, te_tasks = [], []
            for n in a.names:
                d = data[n][0]
                s0, s1 = span(d, t_tr0, t_te0); e0, e1 = span(d, t_te0, t_te1)
                if s1 - s0 < 500 or e1 - e0 < 50:
                    continue
                tr_tasks += [(c, n, s0, s1) for c in cfgs]
                te_tasks.append((n, e0, e1))
            if not tr_tasks:
                continue
            res = list(ex.map(_run, tr_tasks, chunksize=8))
            per = len(cfgs)
            pooled = [np.concatenate([res[k * per + i] for k in range(len(res) // per)]) for i in range(per)]
            sc = [tstat(R, a.min_trades) for R in pooled]
            best_i = int(np.argmax(sc)); best = cfgs[best_i]
            R_sel = np.concatenate(list(ex.map(_run, [(best, n, e0, e1) for n, e0, e1 in te_tasks])))
            oos_sel.append(R_sel)
            row = {"test": y, "train_n": len(pooled[best_i]), "train_t": round(sc[best_i], 2), "train_avgR": round(pooled[best_i].mean(), 3),
                   "выбран": f"{best.regime[:7]}/{best.exit_line}/mk{best.mouth_k}/tp{best.tp_r:g}/{best.max_risk_atr:g}ATR",
                   "test_n": len(R_sel), "test_avgR": round(R_sel.mean(), 3) if len(R_sel) else np.nan, "test_PF": pf(R_sel) if len(R_sel) else np.nan}
            for k, c in FIXED.items():
                Rf = np.concatenate(list(ex.map(_run, [(c, n, e0, e1) for n, e0, e1 in te_tasks])))
                oos_fix[k].append(Rf)
                row[k.split(":")[1].split("/")[0].strip() + "_avgR"] = round(Rf.mean(), 3) if len(Rf) else np.nan
            rows.append(row)
            print(row, flush=True)
    pd.set_option("display.width", 250)
    t = pd.DataFrame(rows)
    print("\n", t.to_string(index=False))
    t.to_csv(a.out, index=False)

    def summary(name, parts):
        R = np.concatenate(parts)
        rng = np.random.default_rng(1)
        ci = np.percentile(rng.choice(R, (4000, len(R))).mean(axis=1), [2.5, 97.5])
        print(f"{name:55s} сделок {len(R):4d} | PF {pf(R)} | avgR {R.mean():+.3f} | ДИ95 [{ci[0]:+.2f}; {ci[1]:+.2f}] | t {R.mean() / R.std(ddof=1) * np.sqrt(len(R)):.2f}")

    print("\n=== OOS по всем test-окнам (пул) ===")
    summary("walk-forward (выбор по train)", oos_sel)
    for k, v in oos_fix.items():
        summary(k, v)


if __name__ == "__main__":
    main()
