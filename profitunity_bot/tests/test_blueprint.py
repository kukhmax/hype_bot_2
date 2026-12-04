"""Соответствие блюпринту Profitunity (номера страниц PDF в комментариях)."""
import asyncio
import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from profitunity.core import Cfg, backtest, masks, prepare
from profitunity.data import make_synthetic
from profitunity.paper import PaperBroker


def bars(highs, lows=None):
    lows = lows or [h - 1 for h in highs]
    idx = pd.date_range("2024-01-01", periods=len(highs), freq="h")
    return pd.DataFrame({"open": highs, "high": highs, "low": lows, "close": highs}, index=idx)


# ---- фракталы (стр. 5-6)
def test_fractal_up_strict():
    d = prepare(bars([1, 2, 3, 2, 1]))
    assert d.fu.notna().sum() == 1 and d.fu.iloc[4] == 3        # записан на баре подтверждения k+2


def test_fractal_equal_extreme_invalid():                       # вариант Г
    assert prepare(bars([1, 2, 3, 3, 1])).fu.notna().sum() == 0


def test_fractal_side_bars_order_irrelevant():                  # варианты А и Б
    assert prepare(bars([1, 2, 3, 2, 1])).fu.notna().sum() == 1
    assert prepare(bars([0.5, 2.5, 3, 1, 2])).fu.notna().sum() == 1


def test_double_fractal_allowed():                              # вариант В
    d = prepare(bars([1, 2, 3, 2, 1], [3, 2, 1, 2, 3]))
    assert d.fu.notna().sum() == 1 and d.fd.notna().sum() == 1


# ---- нет look-ahead
def test_no_lookahead():
    d = make_synthetic(600)
    a = prepare(d)
    d2 = d.copy()
    d2.iloc[400:] *= 1.5
    b = prepare(d2)
    for c in ["jaw", "teeth", "lips", "atr", "ao", "fu", "fd"]:
        assert np.allclose(a[c].iloc[:395].fillna(0), b[c].iloc[:395].fillna(0)), c


# ---- каскад только при «голоден» (стр. 8)
def test_cascade_only_when_hungry():
    d = prepare(make_synthetic(20000))
    base = Cfg(teeth_filter=True, regime="hungry_or_asleep", max_pos=3, cascade_hungry_only=False)
    strict = replace(base, cascade_hungry_only=True)
    t_free, _ = backtest(d, base)
    t_strict, _ = backtest(d, strict)
    assert len(t_strict) < len(t_free)
    _, _, _, ex = masks(d, strict)
    hungry = {1: ex["hungry_up"], -1: ex["hungry_dn"]}
    # в каждый момент, когда уже есть позиция той же стороны, новая открыта только при «голоден»
    for side in (1, -1):
        ts = t_strict[t_strict.side == side]
        for _, tr in ts.iterrows():
            others = ts[(ts.i_in < tr.i_in) & (ts.i_out > tr.i_in)]
            if len(others):
                assert hungry[side][int(tr.i_in)]


def test_single_position_unaffected_by_cascade_flag():
    d = prepare(make_synthetic(8000))
    a, _ = backtest(d, Cfg(teeth_filter=True, max_pos=1, cascade_hungry_only=True))
    b, _ = backtest(d, Cfg(teeth_filter=True, max_pos=1, cascade_hungry_only=False))
    assert len(a) == len(b)


# ---- paper и live не смешиваются
class _J:
    def refresh(self, *a): pass
    def record(self, *a): pass


PAPER = dict(equity=1000, risk_pct=0.01, max_lev=3, max_total_positions=3, fee_taker=0.0005, fee_maker=0.0002)


def test_state_mode_mismatch_refused(tmp_path):
    path = str(tmp_path / "state.json")
    PaperBroker(PAPER, _J(), path, "h").save()
    assert json.load(open(path))["mode"] == "paper"
    from profitunity.livebroker import LiveBroker
    with pytest.raises(RuntimeError, match="отдельный каталог"):
        LiveBroker(PAPER, _J(), path, ex=None, leverage=3)


def test_optimize_imports_loader():
    import optimize
    assert hasattr(optimize, "load_ohlcv") and not hasattr(optimize, "load_binance")


# ---- funding в бэктесте
def test_funding_reduces_long_pnl_and_pays_short():
    d = prepare(make_synthetic(6000, seed=5))
    cfg = Cfg(teeth_filter=True, max_pos=1, slip=0.0)
    base, _ = backtest(d, cfg)
    f = np.full(len(d), 1e-4)                               # лонги платят 0.01% за бар
    with_f, _ = backtest(d, cfg, funding=f)
    # до первой сделки капитал одинаков -> сравниваем по сделкам, открытым на исходном капитале
    for side in (1, -1):
        b = base[base.side == side].iloc[0]
        w = with_f[(with_f.side == side) & (with_f.i_in == b.i_in)].iloc[0]
        assert b.entry == w.entry
        if side == 1:
            assert w.pnl < b.pnl                            # лонг платит
        else:
            assert w.pnl > b.pnl                            # шорт получает


def test_zero_funding_is_identity():
    d = prepare(make_synthetic(4000, seed=6))
    cfg = Cfg(teeth_filter=True, max_pos=3)
    a, _ = backtest(d, cfg)
    b, _ = backtest(d, cfg, funding=np.zeros(len(d)))
    pd.testing.assert_frame_equal(a, b)
