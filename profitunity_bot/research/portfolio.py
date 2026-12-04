#!/usr/bin/env python3
"""Портфельная симуляция в R-пространстве: общий капитал, лимиты на число позиций и суммарный риск,
Монте-Карло перестановкой порядка сделок для оценки просадки.

    python research/portfolio.py BTC ETH SOL --dir data/history_binance --suffix USDT-USDT
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from yearly import BASE, collect  # noqa: E402


def simulate(trades: pd.DataFrame, risk_pct: float, max_open: int | None, max_open_risk: float | None,
             equity0: float = 10_000.0):
    """Каждая сделка рискует risk_pct текущего капитала; вход пропускается, если превышен лимит."""
    ev = []
    for k, t in trades.iterrows():
        out = max(t.ts_out, t.ts + pd.Timedelta(seconds=1))        # вход и стоп в одном баре: выход строго после входа
        ev.append((t.ts, 1, k)); ev.append((out, 0, k))            # при равном времени чужие выходы раньше входов
    ev.sort(key=lambda x: (x[0], x[1]))
    eq, open_, taken, skipped = equity0, {}, 0, 0
    curve = [(trades.ts.min(), eq)]
    for ts, is_in, k in ev:
        t = trades.loc[k]
        if is_in:
            if (max_open is not None and len(open_) >= max_open) or \
               (max_open_risk is not None and (len(open_) + 1) * risk_pct > max_open_risk + 1e-12):
                skipped += 1
                continue
            open_[k] = eq * risk_pct
            taken += 1
        elif k in open_:
            eq += t.R * open_.pop(k)
            curve.append((ts, eq))
    c = pd.Series([x[1] for x in curve], index=[x[0] for x in curve])
    dd = (c / c.cummax() - 1).min()
    years = (c.index[-1] - c.index[0]).days / 365.25
    cagr = (c.iloc[-1] / equity0) ** (1 / years) - 1 if c.iloc[-1] > 0 else -1
    return {"сделок": taken, "пропущено": skipped, "итог$": round(c.iloc[-1]), "CAGR%": round(cagr * 100, 1),
            "maxDD%": round(dd * 100, 1), "Calmar": round(cagr / abs(dd), 2) if dd else np.nan}


def mc_dd(R: np.ndarray, risk_pct: float, n=3000, seed=1):
    rng = np.random.default_rng(seed)
    out = np.empty(n)
    for i in range(n):
        eq = np.cumprod(1 + rng.permutation(R) * risk_pct)
        out[i] = (eq / np.maximum.accumulate(np.r_[1.0, eq])[1:] - 1).min()
    return np.percentile(out, [50, 5, 1]) * 100


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="+")
    ap.add_argument("--dir", default="data/history_binance")
    ap.add_argument("--suffix", default="USDT-USDT")
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--htf", default="1D")
    a = ap.parse_args()
    t = collect(a.dir, a.suffix, a.names, a.tf, a.htf, BASE).sort_values("ts").reset_index(drop=True)
    print(f"сделок {len(t)}, период {t.ts.min():%Y-%m-%d} .. {t.ts_out.max():%Y-%m-%d}")
    print("макс. одновременно открытых позиций без лимитов:",
          max(((t.ts <= x) & (t.ts_out > x)).sum() for x in t.ts.sample(min(len(t), 600), random_state=1)))
    rows = []
    for risk in (0.0025, 0.005, 0.01):
        for label, mo, mr in (("без лимитов", None, None), ("<=6 поз", 6, None), ("<=4 поз, риск<=2%", 4, 0.02),
                              ("<=3 поз, риск<=1.5%", 3, 0.015)):
            if mr is not None and mr < risk:
                continue
            rows.append({"риск/сделка": f"{risk:.2%}", "лимиты": label, **simulate(t, risk, mo, mr)})
    pd.set_option("display.width", 200)
    print(pd.DataFrame(rows).to_string(index=False))
    print("\nМонте-Карло (перестановка порядка сделок, без лимитов): просадка, % - медиана / худшие 5% / худший 1%")
    for risk in (0.0025, 0.005, 0.01):
        p = mc_dd(t.R.to_numpy(), risk)
        print(f"  риск {risk:.2%}: {p[0]:.1f} / {p[1]:.1f} / {p[2]:.1f}")


if __name__ == "__main__":
    main()
