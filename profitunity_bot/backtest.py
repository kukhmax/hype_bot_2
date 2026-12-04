#!/usr/bin/env python3
"""Сравнение фильтров Profitunity: каждый следующий шаг добавляет один фильтр.

    python backtest.py --symbol BTC/USDC:USDC --tf 1h --bars 20000
    python backtest.py --csv data.csv          # колонки: ts,open,high,low,close
    python backtest.py --synthetic
"""
from __future__ import annotations

import argparse
from dataclasses import replace

import pandas as pd

from profitunity.core import Cfg, backtest, htf_direction, prepare, stats
from profitunity.data import load_csv, load_ohlcv, make_synthetic


def ladder(htf_on: bool) -> list[Cfg]:
    c0 = Cfg(name="0 Только фрактал")
    c1 = replace(c0, name="1 +Зубы", teeth_filter=True)
    c2 = replace(c1, name="2 +Режим Аллигатора", regime="hungry_or_asleep")
    c3 = replace(c2, name="3 +Выход по Зубам", exit_line="teeth")
    c4 = replace(c3, name="4 +Лимит риска 3ATR", max_risk_atr=3.0)
    c5 = replace(c4, name="5 +AO", use_ao=True)
    c6 = replace(c5, name="6 +Зоны AO/AC", use_zone="not_against")
    out = [c0, c1, c2, c3, c4, c5, c6]
    last = c6
    if htf_on:
        last = replace(c6, name="7 +Старший ТФ", use_htf=True)
        out.append(last)
    tp = replace(last, name="8 +Тейк 3R", tp_r=3.0)
    cas = replace(tp, name="9 +Каскад x3", max_pos=3)
    out += [tp, cas, replace(cas, name="10 Тренд+каскад", regime="hungry")]
    return out


def compare(d: pd.DataFrame, htf_rule: str | None, split: float = 0.7) -> pd.DataFrame:
    htf = htf_direction(d, htf_rule).to_numpy() if htf_rule else None
    cut = int(len(d) * split)
    rows = []
    for cfg in ladder(htf is not None):
        tr, cv = backtest(d, cfg, htf)
        tr_i, cv_i = backtest(d.iloc[:cut], cfg, None if htf is None else htf[:cut])
        tr_o, cv_o = backtest(d.iloc[cut:], cfg, None if htf is None else htf[cut:])
        s = stats(tr, cv)
        s["PF_IS"] = stats(tr_i, cv_i)["PF"]
        so = stats(tr_o, cv_o)
        s["PF_OOS"], s["DD_OOS%"] = so["PF"], so["maxDD%"]
        rows.append({"конфиг": cfg.name, **s})
    return pd.DataFrame(rows).set_index("конфиг")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC/USDC:USDC")
    ap.add_argument("--tf", default="1h")
    ap.add_argument("--bars", type=int, default=20000)
    ap.add_argument("--exchange", default="hyperliquid")
    ap.add_argument("--csv")
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--htf", default="4h", help="старший ТФ (pandas resample), '' = выкл.")
    ap.add_argument("--out", default="backtest_results.csv")
    a = ap.parse_args()

    raw = make_synthetic() if a.synthetic else load_csv(a.csv) if a.csv else load_ohlcv(a.symbol, a.tf, a.bars, a.exchange)
    d = prepare(raw)
    res = compare(d, a.htf or None)
    pd.set_option("display.width", 220)
    print(f"\nБаров: {len(d)} | IS = первые 70%, OOS = последние 30%\n")
    print(res.to_string())
    res.to_csv(a.out)


if __name__ == "__main__":
    main()
