"""Выгрузка исторических свечей и funding в CSV (для этапа 2: бэктест и walk-forward).

Логика отделена от скрипта, чтобы её можно было проверить на подставной бирже.
Hyperliquid отдаёт только последние ~5000 свечей на каждый ТФ (1h ~ 208 дней, 4h ~ 2.3 года),
для более глубокой истории можно взять прокси-биржу (например binanceusdm) - см. scripts/download_data.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone

import pandas as pd

TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
         "2h": 7_200_000, "4h": 14_400_000, "8h": 28_800_000, "12h": 43_200_000, "1d": 86_400_000}


def with_retry(fn, tries: int = 8, base: float = 2.0, sleep=time.sleep):
    """Повтор при лимитах биржи (HTTP 429 / rate limit / временные сетевые ошибки), пауза растёт вдвое."""
    for k in range(tries):
        try:
            return fn()
        except Exception as e:
            msg = str(e).lower()
            transient = any(x in msg for x in ("429", "too many", "rate limit", "timed out", "timeout",
                                               "temporarily", "503", "502", "connection"))
            if not transient or k == tries - 1:
                raise
            sleep(min(120.0, base * 2 ** k))


def safe_name(symbol: str) -> str:
    return symbol.replace("/", "-").replace(":", "-")


def fetch_ohlcv_all(ex, symbol: str, tf: str, max_bars: int, now_ms: int | None = None,
                    page: int = 1000, pause: float = 0.0) -> pd.DataFrame:
    """Свечи от (сейчас - max_bars*ТФ) до последней ЗАКРЫТОЙ. Пагинация вперёд по since."""
    step = TF_MS[tf]
    now_ms = now_ms if now_ms is not None else ex.milliseconds()
    since = now_ms - max_bars * step
    rows: list = []
    last_first = None
    while since < now_ms:
        chunk = with_retry(lambda: ex.fetch_ohlcv(symbol, tf, since=since, limit=page))
        if not chunk:
            break
        if last_first is not None and chunk[0][0] <= last_first:      # нет прогресса
            chunk = [r for r in chunk if r[0] > rows[-1][0]]
            if not chunk:
                break
        rows += chunk
        last_first = chunk[0][0]
        nxt = chunk[-1][0] + step
        if nxt <= since:
            break
        since = nxt
        if pause:
            time.sleep(pause)
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("ts").sort_values("ts")
    df = df[df.ts + step <= now_ms]                                    # только закрытые бары
    df["ts"] = pd.to_datetime(df.ts, unit="ms")
    return df.set_index("ts")


def fetch_funding_all(ex, symbol: str, since_ms: int, now_ms: int | None = None, page: int = 500,
                      pause: float = 0.0) -> pd.DataFrame:
    now_ms = now_ms if now_ms is not None else ex.milliseconds()
    rows: list = []
    since = since_ms
    while since < now_ms:
        chunk = with_retry(lambda: ex.fetch_funding_rate_history(symbol, since=since, limit=page))
        if not chunk:
            break
        new = [r for r in chunk if not rows or r["timestamp"] > rows[-1]["timestamp"]]
        if not new:
            break
        rows += new
        since = new[-1]["timestamp"] + 1
        if pause:
            time.sleep(pause)
    df = pd.DataFrame({"ts": [pd.to_datetime(r["timestamp"], unit="ms") for r in rows],
                       "rate": [float(r["fundingRate"]) for r in rows]})
    return df.drop_duplicates("ts").set_index("ts")


def check_gaps(df: pd.DataFrame, tf: str) -> list[tuple[str, str]]:
    """Пропуски в ряду: пары (после какого бара, до какого)."""
    if len(df) < 2:
        return []
    step = pd.Timedelta(milliseconds=TF_MS[tf])
    d = df.index.to_series().diff()
    bad = d[d > step]
    return [(str(df.index[df.index.get_loc(t) - 1]), str(t)) for t in bad.index]


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def write_manifest(out_dir: str, entries: list[dict], exchange: str) -> str:
    path = os.path.join(out_dir, "manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                   "exchange": exchange, "files": entries}, f, ensure_ascii=False, indent=1)
    return path


def describe_csv(path: str, tf: str, symbol: str) -> dict:
    """Запись манифеста для уже скачанного файла."""
    df = pd.read_csv(path, parse_dates=["ts"]).set_index("ts")
    e = {"file": os.path.basename(path), "symbol": symbol, "tf": tf, "rows": len(df),
         "from": str(df.index[0]) if len(df) else None, "to": str(df.index[-1]) if len(df) else None,
         "sha256": file_sha256(path)}
    if tf in TF_MS:
        g = check_gaps(df, tf)
        e.update(gaps=len(g), gap_examples=g[:5])
    return e


def funding_per_bar(fund: pd.DataFrame, index: pd.DatetimeIndex, tf: str, fill: float | None = None):
    """Сумма ставок funding за каждый бар (open, open+ТФ]. Вне покрытия данных - fill (по умолчанию средняя ставка за час * часов в баре)."""
    import numpy as np

    step = pd.Timedelta(milliseconds=TF_MS[tf])
    out = np.zeros(len(index))
    if fund is None or fund.empty:
        return out
    rate = fund.rate.copy()
    rate.index = rate.index.round("h")                     # HL отдаёт ts с мс-шумом
    rate = rate[~rate.index.duplicated()]
    cs = rate.cumsum()
    lo, hi = rate.index[0], rate.index[-1]
    mean_h = float(rate.mean()) if fill is None else fill / (step / pd.Timedelta(hours=1))
    for k, t in enumerate(index):
        a, b = t, t + step
        if b <= lo or a >= hi:
            out[k] = mean_h * (step / pd.Timedelta(hours=1))
        else:
            out[k] = rate[(rate.index > a) & (rate.index <= b)].sum()
    return out


def top_symbols(ex, n: int, quote: str = "USDC") -> list[str]:
    """Топ-N линейных перпов по суточному обороту (quoteVolume), только активные, с заданной валютой котировки."""
    tickers = ex.fetch_tickers()
    rows = []
    for sym, t in tickers.items():
        m = ex.markets.get(sym) or {}
        if not (m.get("swap") and m.get("linear", True) and m.get("active", True)) or m.get("quote") != quote:
            continue
        vol = t.get("quoteVolume")
        if vol:
            rows.append((float(vol), sym))
    rows.sort(reverse=True)
    return [s for _, s in rows[:n]]
