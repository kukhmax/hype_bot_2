#!/usr/bin/env python3
"""Выгрузка истории для этапа 2 (запускать локально - нужен доступ к бирже).

    pip install -r requirements.txt
    python scripts/download_data.py                              # Hyperliquid: BTC/ETH/SOL, 15m/1h/4h
    python scripts/download_data.py --tfs 1h 4h --funding
    python scripts/download_data.py --top 15 --tfs 4h --out data/history_top15   # топ-15 перпов по обороту
    python scripts/download_data.py --exchange binanceusdm --symbols BTC/USDT:USDT ETH/USDT:USDT \\
        --tfs 1h --bars 40000 --out data/history_binance      # глубокая история как прокси

Результат: <out>/<символ>_<ТФ>.csv (ts,open,high,low,close,volume; ts - UTC),
<out>/<символ>_funding.csv (с --funding) и manifest.json (строки, диапазон, пропуски, sha256).
Докачка после сбоя (например, 429): добавьте --skip-existing.
Дальше: python backtest.py --csv data/history/BTC-USDC-USDC_1h.csv --htf 4h
ВАЖНО: Hyperliquid отдаёт лишь последние ~5000 свечей на ТФ (15m ~ 52 дня, 1h ~ 208 дней, 4h ~ 2.3 года).
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from profitunity.history import (TF_MS, check_gaps, describe_csv, fetch_funding_all, fetch_ohlcv_all,  # noqa: E402
                                 file_sha256, safe_name, top_symbols, write_manifest)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exchange", default="hyperliquid")
    ap.add_argument("--symbols", nargs="+", default=["BTC/USDC:USDC", "ETH/USDC:USDC", "SOL/USDC:USDC"])
    ap.add_argument("--top", type=int, help="вместо --symbols: топ-N перпов биржи по суточному обороту")
    ap.add_argument("--quote", help="валюта котировки для --top (по умолчанию USDC для hyperliquid, иначе USDT)")
    ap.add_argument("--tfs", nargs="+", default=["15m", "1h", "4h"], choices=list(TF_MS))
    ap.add_argument("--bars", type=int, default=5000, help="сколько баров запрашивать на ТФ (HL отдаёт максимум ~5000)")
    ap.add_argument("--funding", action="store_true", help="дополнительно выгрузить историю funding")
    ap.add_argument("--out", default="data/history")
    ap.add_argument("--pause", type=float, default=0.5, help="пауза между запросами, с")
    ap.add_argument("--skip-existing", action="store_true", help="не перекачивать уже имеющиеся файлы (докачка после сбоя)")
    a = ap.parse_args()

    import ccxt

    ex = getattr(ccxt, a.exchange)({"enableRateLimit": True})
    ex.load_markets()
    if a.top:
        a.symbols = top_symbols(ex, a.top, a.quote or ("USDC" if a.exchange == "hyperliquid" else "USDT"))
        print(f"Топ-{a.top} по обороту: {', '.join(a.symbols)}\n")
    os.makedirs(a.out, exist_ok=True)
    entries = []
    failed = []
    for sym in a.symbols:
        for tf in a.tfs:
            name = f"{safe_name(sym)}_{tf}.csv"
            path = os.path.join(a.out, name)
            if a.skip_existing and os.path.exists(path):
                entries.append(describe_csv(path, tf, sym))
                print(f"{name}: уже есть, пропуск")
                continue
            try:
                df = fetch_ohlcv_all(ex, sym, tf, a.bars, pause=a.pause)
            except Exception as e:
                print(f"[ОШИБКА] {sym} {tf}: {e}")
                failed.append(f"{sym} {tf}")
                continue
            if df.empty:
                print(f"[ПУСТО] {sym} {tf}")
                failed.append(f"{sym} {tf}")
                continue
            df.to_csv(path, index_label="ts")
            gaps = check_gaps(df, tf)
            entries.append({"file": name, "symbol": sym, "tf": tf, "rows": len(df),
                            "from": str(df.index[0]), "to": str(df.index[-1]),
                            "gaps": len(gaps), "gap_examples": gaps[:5], "sha256": file_sha256(path)})
            print(f"{name}: {len(df)} баров {df.index[0]} .. {df.index[-1]}, пропусков: {len(gaps)}")
        if a.funding:
            name = f"{safe_name(sym)}_funding.csv"
            path = os.path.join(a.out, name)
            if a.skip_existing and os.path.exists(path):
                entries.append(describe_csv(path, "funding", sym))
                print(f"{name}: уже есть, пропуск")
                continue
            try:
                since = ex.milliseconds() - a.bars * TF_MS["1h"]
                fd = fetch_funding_all(ex, sym, since, pause=a.pause)
                fd.to_csv(path, index_label="ts")
                entries.append({"file": name, "symbol": sym, "tf": "funding", "rows": len(fd),
                                "from": str(fd.index[0]) if len(fd) else None,
                                "to": str(fd.index[-1]) if len(fd) else None, "sha256": file_sha256(path)})
                print(f"{name}: {len(fd)} записей")
            except Exception as e:
                print(f"[ОШИБКА] funding {sym}: {e}")
                failed.append(f"{sym} funding")
    m = write_manifest(a.out, entries, a.exchange)
    print(f"\nГотово: {len(entries)} файлов, манифест {m}")
    if failed:
        print("Не удалось: " + ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
