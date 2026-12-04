#!/usr/bin/env python3
"""Walk-forward оптимизация параметров Profitunity.

Окно за окном: на train подбирается лучшая комбинация, на следующем за ним test (не виденном
при подборе) она проверяется. Честная оценка - только пулированные результаты test-окон.

    python optimize.py --symbol BTC/USDC:USDC --tf 1h --bars 20000 --jobs 4
    python optimize.py --csv data.csv --quick
"""
from __future__ import annotations

import argparse
import itertools
import os
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import numpy as np
import pandas as pd

from profitunity.core import Cfg, backtest, htf_direction, prepare, stats
from profitunity.data import load_csv, load_ohlcv, make_synthetic

GRID = dict(
    regime=["hungry_or_asleep", "hungry"],
    mouth_k=[0.3, 0.5, 0.8],
    max_risk_atr=[2.0, 3.0, 5.0],
    tp_r=[0.0, 2.0, 3.0],
    exit_line=["none", "teeth"],
    use_ao=[False, True],
    use_zone=["none", "not_against"],
    use_htf=[False, True],
)
QUICK = dict(regime=["hungry_or_asleep", "hungry"], mouth_k=[0.5], max_risk_atr=[3.0],
             tp_r=[0.0, 3.0], exit_line=["none", "teeth"], use_ao=[False, True],
             use_zone=["none"], use_htf=[False, True])

_D = _H = None


def _init(d, h):
    global _D, _H
    _D, _H = d, h


def _run(task):
    cfg, a, b = task
    tr, cv = backtest(_D.iloc[a:b], cfg, None if _H is None else _H[a:b])
    return tr.R.to_numpy() if len(tr) else np.array([]), stats(tr, cv)


def score(R: np.ndarray, min_trades: int) -> float:
    """t-статистика средней R: штрафует малое число сделок и большой разброс."""
    if len(R) < min_trades or R.std(ddof=1) == 0:
        return -1e9
    return R.mean() / R.std(ddof=1) * np.sqrt(len(R))


def pf_R(R: np.ndarray) -> float:
    loss = -R[R < 0].sum()
    return round(R[R > 0].sum() / loss, 2) if loss > 0 else float("inf")


def to_toml(cfg: Cfg) -> str:
    keys = ["teeth_filter", "regime", "mouth_k", "max_risk_atr", "use_ao", "use_zone", "use_htf",
            "max_pos", "exit_line", "tp_r"]
    fmt = lambda v: str(v).lower() if isinstance(v, bool) else (f'"{v}"' if isinstance(v, str) else str(v))
    return "[strategy]\n" + "\n".join(f"{k} = {fmt(getattr(cfg, k))}" for k in keys)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC/USDC:USDC")
    ap.add_argument("--tf", default="1h")
    ap.add_argument("--bars", type=int, default=20000)
    ap.add_argument("--exchange", default="hyperliquid")
    ap.add_argument("--csv")
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--htf", default="4h")
    ap.add_argument("--train", type=int, default=8000, help="баров в train-окне")
    ap.add_argument("--test", type=int, default=2000, help="баров в test-окне (= шаг)")
    ap.add_argument("--min-trades", type=int, default=30)
    ap.add_argument("--max-pos", type=int, default=3)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--quick", action="store_true", help="урезанная сетка")
    ap.add_argument("--out", default="optimize_results.csv")
    a = ap.parse_args()

    raw = make_synthetic() if a.synthetic else load_csv(a.csv) if a.csv else load_binance(a.symbol, a.tf, a.bars, a.exchange)
    d = prepare(raw)
    htf = htf_direction(d, a.htf).to_numpy() if a.htf else None
    grid = QUICK if a.quick else GRID
    base = Cfg(name="opt", teeth_filter=True, max_pos=a.max_pos)
    cfgs = [replace(base, **dict(zip(grid, vals))) for vals in itertools.product(*grid.values())]
    starts = list(range(0, len(d) - a.train - a.test + 1, a.test))
    print(f"Баров: {len(d)} | комбинаций: {len(cfgs)} | окон: {len(starts)} "
          f"(train {a.train} / test {a.test}) | процессов: {a.jobs}")

    rows, oos_R, chain = [], [], 1.0
    with ProcessPoolExecutor(a.jobs, initializer=_init, initargs=(d, htf)) as ex:
        for w, s0 in enumerate(starts, 1):
            tr_a, tr_b, te_b = s0, s0 + a.train, s0 + a.train + a.test
            res = list(ex.map(_run, [(c, tr_a, tr_b) for c in cfgs], chunksize=max(1, len(cfgs) // (a.jobs * 4))))
            scores = [score(R, a.min_trades) for R, _ in res]
            k = int(np.argmax(scores))
            best = cfgs[k]
            R_te, st_te = _run_local(d, htf, best, tr_b, te_b)
            oos_R.append(R_te)
            chain *= 1 + st_te["ret%"] / 100
            rows.append({
                "окно": w, "train": f"{d.index[tr_a]:%Y-%m-%d}..{d.index[tr_b - 1]:%Y-%m-%d}",
                "test": f"{d.index[tr_b]:%Y-%m-%d}..{d.index[te_b - 1]:%Y-%m-%d}",
                "score_train": round(scores[k], 2), "PF_train": res[k][1]["PF"],
                "сделок_test": st_te["сделок"], "PF_test": st_te["PF"], "avgR_test": st_te["avgR"],
                "ret%_test": st_te["ret%"], "DD%_test": st_te["maxDD%"],
                "regime": best.regime, "mouth_k": best.mouth_k, "risk_atr": best.max_risk_atr,
                "tp_r": best.tp_r, "exit": best.exit_line, "ao": best.use_ao,
                "zone": best.use_zone, "htf": best.use_htf,
            })
            print(f"окно {w}/{len(starts)}: train score {scores[k]:.2f} -> test PF {st_te['PF']}, "
                  f"сделок {st_te['сделок']}, ret {st_te['ret%']}%")
            if w == len(starts):
                last_best = best

    table = pd.DataFrame(rows)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    print("\n", table.to_string(index=False))
    table.to_csv(a.out, index=False)

    R = np.concatenate([r for r in oos_R if len(r)]) if any(len(r) for r in oos_R) else np.array([])
    print("\n=== Итог по OOS (только test-окна) ===")
    if len(R):
        print(f"сделок {len(R)} | win% {(R > 0).mean() * 100:.1f} | PF(R) {pf_R(R)} | "
              f"средний R {R.mean():.3f} | цепочка доходности {(chain - 1) * 100:.1f}%")
        pf_in = table.PF_train.replace([np.inf], np.nan).mean()
        pf_out = table.PF_test.replace([np.inf], np.nan).mean()
        print(f"средний PF: train {pf_in:.2f} vs test {pf_out:.2f}  "
              f"(сильное падение = переобучение)")
    else:
        print("в test-окнах не было сделок")
    freq = Counter((r["regime"], r["mouth_k"], r["risk_atr"], r["tp_r"], r["exit"], r["ao"], r["zone"], r["htf"])
                   for r in rows).most_common(1)[0]
    print(f"\nЧаще всего выбиралась комбинация (в {freq[1]} из {len(rows)} окон): {freq[0]}")
    print("\nКонфиг последнего окна для config.toml:\n" + to_toml(last_best))


def _run_local(d, htf, cfg, a, b):
    tr, cv = backtest(d.iloc[a:b], cfg, None if htf is None else htf[a:b])
    return (tr.R.to_numpy() if len(tr) else np.array([])), stats(tr, cv)


if __name__ == "__main__":
    main()
