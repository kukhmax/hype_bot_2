"""Ядро Profitunity: индикаторы, фильтры входа, бэктест.

Все значения на баре i известны к его открытию или к закрытию бара i-1:
  * Аллигатор сдвинут минимум на 3 бара, поэтому jaw/teeth/lips[i] не зависят от бара i;
  * фрактал записывается на баре подтверждения (k+2);
  * ATR, AO, зона и старший ТФ берутся по предыдущему закрытому бару.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


# ------------------------------------------------------------- индикаторы
def smma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1 / n, adjust=False).mean()


def alligator(df: pd.DataFrame) -> pd.DataFrame:
    med = (df.high + df.low) / 2
    return pd.DataFrame({
        "jaw": smma(med, 13).shift(8),     # синяя   - Челюсть
        "teeth": smma(med, 8).shift(5),    # красная - Зубы
        "lips": smma(med, 5).shift(3),     # зелёная - Губы
    }, index=df.index)


def prepare(df: pd.DataFrame, atr_n: int = 14) -> pd.DataFrame:
    d = df[["open", "high", "low", "close"]].copy()
    d = d.join(alligator(d))
    med = (d.high + d.low) / 2
    pc = d.close.shift()
    tr = pd.concat([d.high - d.low, (d.high - pc).abs(), (d.low - pc).abs()], axis=1).max(axis=1)
    d["atr"] = tr.rolling(atr_n).mean()
    d["ao"] = med.rolling(5).mean() - med.rolling(34).mean()
    d["ac"] = d.ao - d.ao.rolling(5).mean()
    up = (d.ao > d.ao.shift()) & (d.ac > d.ac.shift())      # зелёная зона
    dn = (d.ao < d.ao.shift()) & (d.ac < d.ac.shift())      # красная зона
    d["zone"] = np.where(up, 1, np.where(dn, -1, 0))

    # Строгие фракталы (равный экстремум невалиден). Уровень = high/low свечи,
    # записывается на баре подтверждения k+2.
    n = len(d)
    fu = np.full(n, np.nan)
    fd = np.full(n, np.nan)
    if n >= 5:
        h, l = d.high.to_numpy(), d.low.to_numpy()
        mh, ml = h[2:-2], l[2:-2]
        cu = (mh > h[:-4]) & (mh > h[1:-3]) & (mh > h[3:-1]) & (mh > h[4:])
        cd = (ml < l[:-4]) & (ml < l[1:-3]) & (ml < l[3:-1]) & (ml < l[4:])
        fu[4:][cu] = mh[cu]
        fd[4:][cd] = ml[cd]
    d["fu"], d["fd"] = fu, fd
    return d


def htf_direction(d: pd.DataFrame, rule: str) -> pd.Series:
    """Направление Аллигатора старшего ТФ: +1 / -1 / 0 по последнему ЗАКРЫТОМУ бару."""
    agg = d[["open", "high", "low", "close"]].resample(rule).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    a = alligator(agg)
    up = (a.lips > a.teeth) & (a.teeth > a.jaw)
    dn = (a.lips < a.teeth) & (a.teeth < a.jaw)
    direction = pd.Series(np.where(up, 1, np.where(dn, -1, 0)), index=agg.index).shift(1)
    return direction.reindex(d.index, method="ffill").fillna(0)


# ------------------------------------------------------------------ фильтры
@dataclass(frozen=True)
class Cfg:
    name: str = "base"
    teeth_filter: bool = False      # фрактал выше (Buy) / ниже (Sell) Зубов в момент пробоя
    regime: str = "any"             # any | hungry | hungry_or_asleep
    mouth_k: float = 0.5            # ширина пасти > k * ATR  =>  "голоден"
    max_risk_atr: float = 0.0       # 0 = выкл.; иначе пропуск, если стоп дальше N*ATR
    use_ao: bool = False            # AO > 0 для Buy, AO < 0 для Sell
    use_zone: str = "none"          # none | not_against | with  (зоны AO+AC)
    use_htf: bool = False           # Аллигатор старшего ТФ не против
    max_pos: int = 1                # >1 = каскадные добавления
    cascade_hungry_only: bool = True  # добавлять позиции только когда Аллигатор голоден (блюпринт, стр. 8)
    exit_line: str = "none"         # none | teeth | lips - выход по закрытию за линией
    tp_r: float = 0.0               # 0 = без тейка; иначе тейк = tp_r * риск
    risk_pct: float = 0.01          # риск на позицию от капитала
    fee: float = 0.0005             # комиссия на сторону
    slip: float = 0.0002            # проскальзывание (в бэктесте)
    max_lev: float = 3.0            # ограничение плеча


def masks(d: pd.DataFrame, cfg: Cfg, htf: np.ndarray | None = None):
    """Разрешения на вход (Buy / Sell) для каждого бара + служебные массивы."""
    n = len(d)
    jaw, teeth, lips = (d[x].to_numpy() for x in ("jaw", "teeth", "lips"))
    prev = lambda a, fill: np.r_[fill, a[:-1]]
    atr_prev = prev(d.atr.to_numpy(), np.nan)
    ao_prev = prev(d.ao.to_numpy(), np.nan)
    zone_prev = prev(d.zone.to_numpy(), 0)

    wide = np.abs(lips - jaw) > cfg.mouth_k * atr_prev
    hungry_up = (lips > teeth) & (teeth > jaw) & wide
    hungry_dn = (lips < teeth) & (teeth < jaw) & wide
    asleep = ~wide

    if cfg.regime == "hungry":
        ok_up, ok_dn = hungry_up.copy(), hungry_dn.copy()
    elif cfg.regime == "hungry_or_asleep":
        ok_up, ok_dn = hungry_up | asleep, hungry_dn | asleep
    else:
        ok_up, ok_dn = np.ones(n, bool), np.ones(n, bool)

    if cfg.use_ao:
        ok_up &= ao_prev > 0
        ok_dn &= ao_prev < 0
    if cfg.use_zone == "with":
        ok_up &= zone_prev > 0
        ok_dn &= zone_prev < 0
    elif cfg.use_zone == "not_against":
        ok_up &= zone_prev >= 0
        ok_dn &= zone_prev <= 0
    if cfg.use_htf and htf is not None:
        ok_up &= htf >= 0
        ok_dn &= htf <= 0

    extra = {"hungry_up": hungry_up, "hungry_dn": hungry_dn, "asleep": asleep,
             "ao_prev": ao_prev, "zone_prev": zone_prev}
    return ok_up, ok_dn, atr_prev, extra


# ----------------------------------------------------------------- бэктест
def backtest(d: pd.DataFrame, cfg: Cfg, htf: np.ndarray | None = None, equity0: float = 10_000.0,
             funding: np.ndarray | None = None):
    """funding[i] - суммарная ставка funding за бар i (лонги платят при >0, шорты получают)."""
    o, h, l, c = (d[x].to_numpy() for x in ("open", "high", "low", "close"))
    teeth, lips = d.teeth.to_numpy(), d.lips.to_numpy()
    fu, fd = d.fu.to_numpy(), d.fd.to_numpy()
    n = len(d)
    ok_up, ok_dn, atr_prev, ex = masks(d, cfg, htf)
    exit_arr = {"teeth": teeth, "lips": lips}.get(cfg.exit_line)

    eq = equity0
    curve = np.full(n, equity0)
    pos: list[dict] = []
    trades: list[dict] = []
    up_lvl = dn_lvl = None
    last_fu = last_fd = np.nan
    exit_long = exit_short = False

    def close(p, px, i, why, slip=True):
        nonlocal eq
        s = p["side"]
        if slip:
            px = px * (1 - cfg.slip) if s == 1 else px * (1 + cfg.slip)
        pnl = s * p["units"] * (px - p["entry"]) - cfg.fee * p["units"] * (px + p["entry"]) - p["fund"]
        eq += pnl
        trades.append({"side": s, "i_in": p["i"], "i_out": i, "entry": p["entry"],
                       "exit": px, "pnl": pnl, "R": pnl / p["risk_cash"], "why": why})

    for i in range(50, n):
        # 1) выход по линии - по открытию бара
        if exit_long or exit_short:
            for p in pos[:]:
                if (p["side"] == 1 and exit_long) or (p["side"] == -1 and exit_short):
                    close(p, o[i], i, "line")
                    pos.remove(p)
            exit_long = exit_short = False

        # 2) стопы (приоритет, консервативно) и тейки
        for p in pos[:]:
            if p["side"] == 1:
                if l[i] <= p["stop"]:
                    close(p, min(p["stop"], o[i]), i, "stop")
                    pos.remove(p)
                elif p["tp"] is not None and h[i] >= p["tp"]:
                    close(p, max(p["tp"], o[i]), i, "tp", slip=False)
                    pos.remove(p)
            else:
                if h[i] >= p["stop"]:
                    close(p, max(p["stop"], o[i]), i, "stop")
                    pos.remove(p)
                elif p["tp"] is not None and l[i] <= p["tp"]:
                    close(p, min(p["tp"], o[i]), i, "tp", slip=False)
                    pos.remove(p)

        # 3) входы
        longs = sum(1 for p in pos if p["side"] == 1)
        shorts = len(pos) - longs
        if up_lvl is not None and h[i] >= up_lvl:
            valid = (not cfg.teeth_filter) or (up_lvl > teeth[i])
            add_ok = longs == 0 or not cfg.cascade_hungry_only or ex["hungry_up"][i]
            if valid and ok_up[i] and shorts == 0 and longs < cfg.max_pos and add_ok:
                fill = max(up_lvl, o[i]) * (1 + cfg.slip)
                stop = last_fd if not np.isnan(last_fd) else teeth[i]
                dist = fill - stop
                risk_ok = cfg.max_risk_atr == 0 or dist <= cfg.max_risk_atr * atr_prev[i]
                if dist > 0 and risk_ok:
                    units = min(eq * cfg.risk_pct / dist, eq * cfg.max_lev / fill)
                    p = {"side": 1, "entry": fill, "units": units, "stop": stop, "i": i,
                         "tp": fill + cfg.tp_r * dist if cfg.tp_r > 0 else None,
                         "risk_cash": units * dist, "fund": 0.0}
                    pos.append(p)
                    if l[i] <= stop:
                        close(p, stop, i, "stop")
                        pos.remove(p)
            up_lvl = None

        longs = sum(1 for p in pos if p["side"] == 1)
        shorts = len(pos) - longs
        if dn_lvl is not None and l[i] <= dn_lvl:
            valid = (not cfg.teeth_filter) or (dn_lvl < teeth[i])
            add_ok = shorts == 0 or not cfg.cascade_hungry_only or ex["hungry_dn"][i]
            if valid and ok_dn[i] and longs == 0 and shorts < cfg.max_pos and add_ok:
                fill = min(dn_lvl, o[i]) * (1 - cfg.slip)
                stop = last_fu if not np.isnan(last_fu) else teeth[i]
                dist = stop - fill
                risk_ok = cfg.max_risk_atr == 0 or dist <= cfg.max_risk_atr * atr_prev[i]
                if dist > 0 and risk_ok:
                    units = min(eq * cfg.risk_pct / dist, eq * cfg.max_lev / fill)
                    p = {"side": -1, "entry": fill, "units": units, "stop": stop, "i": i,
                         "tp": fill - cfg.tp_r * dist if cfg.tp_r > 0 else None,
                         "risk_cash": units * dist, "fund": 0.0}
                    pos.append(p)
                    if h[i] >= stop:
                        close(p, stop, i, "stop")
                        pos.remove(p)
            dn_lvl = None

        # 4) новые фракталы: уровни входа + трейлинг "фрактальной лестницей"
        if not np.isnan(fu[i]):
            last_fu = fu[i]
            up_lvl = fu[i]
            for p in pos:
                if p["side"] == -1 and c[i] < fu[i] < p["stop"]:
                    p["stop"] = fu[i]
        if not np.isnan(fd[i]):
            last_fd = fd[i]
            dn_lvl = fd[i]
            for p in pos:
                if p["side"] == 1 and p["stop"] < fd[i] < c[i]:
                    p["stop"] = fd[i]

        # 5) выход по линии на следующем открытии
        if exit_arr is not None:
            exit_long = any(p["side"] == 1 for p in pos) and c[i] < exit_arr[i]
            exit_short = any(p["side"] == -1 for p in pos) and c[i] > exit_arr[i]

        if funding is not None and funding[i]:
            for p in pos:                              # позиция пережила бар - платит/получает funding
                p["fund"] += p["side"] * p["units"] * c[i] * funding[i]
        curve[i] = eq + sum(p["side"] * p["units"] * (c[i] - p["entry"]) - p["fund"] for p in pos)

    for p in pos[:]:
        close(p, c[-1], n - 1, "end")
    curve[-1] = eq
    return pd.DataFrame(trades), curve


def stats(trades: pd.DataFrame, curve: np.ndarray) -> dict:
    if trades.empty:
        return {"сделок": 0, "win%": np.nan, "PF": np.nan, "avgR": np.nan, "ret%": 0.0, "maxDD%": 0.0}
    gw = trades.pnl[trades.pnl > 0].sum()
    gl = -trades.pnl[trades.pnl < 0].sum()
    peak = np.maximum.accumulate(curve)
    return {
        "сделок": len(trades),
        "win%": round((trades.pnl > 0).mean() * 100, 1),
        "PF": round(gw / gl, 2) if gl > 0 else np.inf,
        "avgR": round(trades.R.mean(), 3),
        "ret%": round((curve[-1] / curve[0] - 1) * 100, 1),
        "maxDD%": round((curve / peak - 1).min() * 100, 1),
    }
