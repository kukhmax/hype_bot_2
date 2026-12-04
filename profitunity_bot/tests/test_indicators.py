"""Аллигатор и осцилляторы против независимой наивной реализации (стр. 3)."""
import numpy as np
import pandas as pd

from profitunity.core import alligator, prepare
from profitunity.data import make_synthetic


def smma_naive(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    out[n - 1] = x[:n].mean()
    for i in range(n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def shift(a: np.ndarray, k: int) -> np.ndarray:
    return np.r_[np.full(k, np.nan), a[:-k]]


def test_alligator_matches_reference():
    d = make_synthetic(1000)
    med = ((d.high + d.low) / 2).to_numpy()
    a = alligator(d)
    ref = {"jaw": shift(smma_naive(med, 13), 8),      # Челюсть 13 / сдвиг 8
           "teeth": shift(smma_naive(med, 8), 5),     # Зубы 8 / сдвиг 5
           "lips": shift(smma_naive(med, 5), 3)}      # Губы 5 / сдвиг 3
    for k, v in ref.items():
        assert np.allclose(a[k].to_numpy()[300:], v[300:], rtol=1e-6), k


def test_alligator_line_order_in_uptrend():
    idx = pd.date_range("2024", periods=300, freq="h")
    p = np.linspace(100, 200, 300)
    d = pd.DataFrame({"open": p, "high": p + 1, "low": p - 1, "close": p}, index=idx)
    a = alligator(d).iloc[-1]
    assert a.lips > a.teeth > a.jaw                    # пасть раскрыта вверх: губы > зубы > челюсть


def test_ao_definition():
    d = prepare(make_synthetic(500))
    med = (d.high + d.low) / 2
    ref = med.rolling(5).mean() - med.rolling(34).mean()
    assert np.allclose(d.ao.dropna(), ref.dropna())
