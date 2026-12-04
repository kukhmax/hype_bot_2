"""Состояние стратегии "на сейчас" по закрытым барам (для живого бота).

snapshot() даёт то же, что видел бы бэктест на открытии следующего бара:
активные уровни Buy Stop / Sell Stop, разрешения фильтров, Зубы, ATR и т.д.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .core import Cfg, htf_direction, masks, prepare


def _f(x):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else float(x)


def snapshot(raw: pd.DataFrame, cfg: Cfg, htf_rule: str | None, tf_delta: pd.Timedelta) -> dict:
    base = raw[["open", "high", "low", "close"]]
    lc = float(base.close.iloc[-1])
    # Строка-заглушка = формирующийся бар. Её OHLC ни на что не влияет:
    # линии Аллигатора сдвинуты, ATR/AO/зона/HTF берутся по предыдущему бару.
    ph = pd.DataFrame({"open": [lc], "high": [lc], "low": [lc], "close": [lc]},
                      index=[base.index[-1] + tf_delta])
    d = prepare(pd.concat([base, ph]))
    n = len(d) - 1                                   # индекс формирующегося бара
    htf = htf_direction(d, htf_rule).to_numpy() if (cfg.use_htf and htf_rule) else None
    ok_up, ok_dn, atr_prev, ex = masks(d, cfg, htf)

    h, l = d.high.to_numpy(), d.low.to_numpy()

    def level(arr, is_high):
        idx = np.flatnonzero(~np.isnan(arr[:n]))      # фракталы, подтверждённые ДО формирующегося бара
        if not len(idx):
            return None, None
        j = idx[-1]
        lvl = float(arr[j])
        seg = h[j + 1:n] if is_high else l[j + 1:n]
        pierced = bool(len(seg)) and (seg.max() >= lvl if is_high else seg.min() <= lvl)
        return (None if pierced else lvl), lvl

    up_lvl, last_fu = level(d.fu.to_numpy(), True)
    dn_lvl, last_fd = level(d.fd.to_numpy(), False)

    if ex["hungry_up"][n]:
        state = "hungry_up"
    elif ex["hungry_dn"][n]:
        state = "hungry_dn"
    elif ex["asleep"][n]:
        state = "asleep"
    else:
        state = "transition"

    k = n - 1                                         # последний закрытый бар
    return {
        "ts_next": d.index[n],
        "up_lvl": up_lvl, "dn_lvl": dn_lvl,
        "last_fu": last_fu, "last_fd": last_fd,
        "ok_up": bool(ok_up[n]), "ok_dn": bool(ok_dn[n]),
        "teeth": _f(d.teeth.iloc[n]),
        "atr_prev": _f(atr_prev[n]),
        "state": state,
        "hungry_up": bool(ex["hungry_up"][n]), "hungry_dn": bool(ex["hungry_dn"][n]),
        "htf": int(htf[n]) if htf is not None else 0,
        "ao_prev": _f(ex["ao_prev"][n]),
        "zone_prev": int(ex["zone_prev"][n]),
        "closed": {                                   # данные закрытого бара для трейлинга / выхода по линии
            "close": float(d.close.iloc[k]),
            "fu_new": _f(d.fu.iloc[k]), "fd_new": _f(d.fd.iloc[k]),
            "teeth": _f(d.teeth.iloc[k]), "lips": _f(d.lips.iloc[k]),
        },
    }
