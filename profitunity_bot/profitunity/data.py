"""Загрузка исторических данных (для бэктеста и оптимизатора)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def load_ohlcv(symbol: str, tf: str, bars: int, exchange: str = "hyperliquid") -> pd.DataFrame:
    import ccxt

    ex = getattr(ccxt, exchange)({"enableRateLimit": True})
    step = ex.parse_timeframe(tf) * 1000
    since = ex.milliseconds() - bars * step
    rows: list = []
    while len(rows) < bars:
        chunk = ex.fetch_ohlcv(symbol, tf, since=since, limit=1000)
        if not chunk:
            break
        rows += chunk
        nxt = chunk[-1][0] + step
        if nxt <= since:                         # нет прогресса (биржа игнорирует since)
            break
        since = nxt
        if len(chunk) < 1000:
            break
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("ts")
    df["ts"] = pd.to_datetime(df["ts"], unit="ms")
    return df.set_index("ts")[["open", "high", "low", "close"]]


def load_csv(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["ts"] = pd.to_datetime(df["ts"])
    return df.set_index("ts")[["open", "high", "low", "close"]]


def make_synthetic(n: int = 20000, seed: int = 7, start: str = "2022-01-01") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    drift = np.zeros(n)
    vol = np.zeros(n)
    i = 0
    while i < n:
        length = int(rng.integers(100, 600))
        trending = rng.random() < 0.4
        drift[i:i + length] = rng.choice([-1, 1]) * rng.uniform(0.0004, 0.0012) if trending else 0.0
        vol[i:i + length] = rng.uniform(0.002, 0.006)
        i += length
    ret = drift + vol * rng.standard_normal(n)
    close = 100 * np.exp(np.cumsum(ret))
    open_ = np.r_[close[0], close[:-1]]
    up = np.abs(rng.standard_normal(n)) * vol * close * 0.6
    dn = np.abs(rng.standard_normal(n)) * vol * close * 0.6
    idx = pd.date_range(start, periods=n, freq="h")
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) + up,
                         "low": np.minimum(open_, close) - dn, "close": close}, index=idx)
