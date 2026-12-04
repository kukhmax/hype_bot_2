"""core.backtest и Runner (живая логика) должны давать одни и те же сделки на одном ряду."""
import numpy as np
import pandas as pd
import pytest

from profitunity.core import Cfg, backtest, prepare
from profitunity.data import make_synthetic
from replay import replay

T0 = 400
SKIP = 100          # первые сделки после старта реплея не сравниваем (разное начальное состояние)

CONFIGS = {
    "base": Cfg(teeth_filter=True, regime="hungry_or_asleep", max_pos=1, max_risk_atr=3.0, slip=0.0),
    "line_exit": Cfg(teeth_filter=True, regime="hungry_or_asleep", max_pos=1, exit_line="teeth",
                     max_risk_atr=3.0, slip=0.0),
    "cascade_tp": Cfg(teeth_filter=True, regime="hungry_or_asleep", max_pos=3, tp_r=3.0,
                      exit_line="teeth", max_risk_atr=3.0, use_zone="not_against", slip=0.0),
    "hungry_ao": Cfg(teeth_filter=True, regime="hungry", max_pos=3, use_ao=True, slip=0.0),
}


@pytest.mark.parametrize("name", CONFIGS)
@pytest.mark.parametrize("seed", [3, 11])
def test_backtest_equals_runner(name, seed):
    cfg = CONFIGS[name]
    raw = make_synthetic(3000, seed=seed)
    d = prepare(raw)
    bt, _ = backtest(d, cfg)
    bt = bt[(bt.i_in >= T0 + SKIP) & (bt.why != "end")].copy()
    rt, _ = replay(raw, cfg, T0)
    idx = raw.index
    rt["i_in"] = [idx.get_loc(pd.Timestamp(x).floor("h")) for x in rt.open_ts]
    rt["i_out"] = [idx.get_loc(pd.Timestamp(x).floor("h")) for x in rt.close_ts]
    rt["s"] = np.where(rt.side == "LONG", 1, -1)
    rt = rt[rt.i_in >= T0 + SKIP]

    assert len(bt) >= 20, "слишком мало сделок для сравнения"
    key_b = bt.set_index(["side", "i_in"]).index
    key_r = rt.set_index(["s", "i_in"]).index
    common = key_b.intersection(key_r)
    share = len(common) / max(len(key_b), len(key_r))
    # допустимые расхождения: порядок экстремумов внутри бара (вход и стоп в одном баре)
    assert share >= 0.95, f"совпадение входов {share:.1%}"

    m = bt.merge(rt, left_on=["side", "i_in"], right_on=["s", "i_in"], suffixes=("_b", "_r"))
    same_exit = m[m.i_out_b == m.i_out_r]
    assert len(same_exit) >= 0.9 * len(m)
    assert ((m.entry_b / m.entry_r - 1).abs() < 1e-9).all(), "цены входа расходятся"
    assert ((same_exit.exit_b / same_exit.exit_r - 1).abs() < 1e-6).all(), "цены выхода расходятся"
    assert ((same_exit.R_b - same_exit.R_r).abs() < 5e-3).all(), "R расходится"
