"""Правила блюпринта на уровне Runner/Broker с заранее заданным снимком рынка."""
import asyncio
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

import profitunity.runner as runner_mod
from profitunity.core import Cfg
from profitunity.feed import SlippageModel
from profitunity.live import snapshot
from profitunity.paper import PaperBroker
from profitunity.runner import Runner
from replay import MemJournal, _Silent

TS = datetime(2024, 1, 1, tzinfo=timezone.utc)
PAPER = dict(equity=10_000, risk_pct=0.01, max_lev=3, max_total_positions=10, fee_taker=0.0005, fee_maker=0.0002)


def make_snap(**kw):
    s = dict(ts_next=None, up_lvl=100.0, dn_lvl=None, last_fu=110.0, last_fd=95.0, ok_up=True, ok_dn=True,
             teeth=90.0, atr_prev=2.0, state="hungry_up", htf=0, ao_prev=1.0, zone_prev=0,
             hungry_up=True, hungry_dn=False,
             closed=dict(close=101.0, fu_new=None, fd_new=None, teeth=90.0, lips=95.0))
    s.update(kw)
    return s


def mk(cfg=None):
    cfg = cfg or Cfg(teeth_filter=True, max_pos=3, max_risk_atr=0.0)
    b = PaperBroker(PAPER, MemJournal(), "/dev/null/x.json")
    b.save = lambda: None
    r = Runner("X", cfg, b, SlippageModel(0, 0, False), _Silent(), None, 3600)
    return r, b


def run(coro):
    return asyncio.run(coro)


def tick(r, price):
    run(r.on_tick(TS, price))


# ---- фильтр Зубов и «смена статуса» (стр. 6, 9, 11)
def test_teeth_filter_blocks_fractal_below_teeth():
    r, b = mk()
    r.snap = make_snap(up_lvl=100.0, teeth=105.0)           # фрактал ниже Зубов - INVALID
    tick(r, 100.5)
    assert b.total() == 0


def test_teeth_filter_status_change():
    r, b = mk()
    r.snap = make_snap(up_lvl=100.0, teeth=105.0)
    tick(r, 99.0)                                           # цены ниже уровня - ничего
    assert b.total() == 0
    r.snap = make_snap(up_lvl=100.0, teeth=98.0)            # Зубы ушли вниз: фрактал сменил статус
    tick(r, 100.5)
    assert b.total() == 1 and b.positions[0].side == 1


def test_sell_requires_fractal_below_teeth():
    r, b = mk()
    r.snap = make_snap(up_lvl=None, dn_lvl=100.0, teeth=95.0, last_fu=105.0, hungry_up=False, hungry_dn=True)
    tick(r, 99.5)
    assert b.total() == 0                                   # фрактал вниз выше Зубов - INVALID для Sell


# ---- вход по уровню, стоп под противоположным фракталом (стр. 1, 6)
def test_entry_at_level_with_fractal_stop():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 99.9)
    assert b.total() == 0
    tick(r, 100.0)
    p = b.positions[0]
    assert p.entry == 100.0 and p.stop == 95.0


def test_level_is_used_once():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 100.0)
    tick(r, 99.0)
    tick(r, 100.2)
    assert b.total() == 1                                   # уровень сгорел после пробоя


# ---- каскад только при «голоден» (стр. 8)
def test_cascade_blocked_when_not_hungry():
    r, b = mk()
    r.snap = make_snap(up_lvl=100.0)
    tick(r, 100.0)
    r.snap = make_snap(up_lvl=103.0, hungry_up=False, state="asleep")
    tick(r, 103.0)
    assert b.total() == 1


def test_cascade_allowed_when_hungry():
    r, b = mk()
    r.snap = make_snap(up_lvl=100.0)
    tick(r, 100.0)
    r.snap = make_snap(up_lvl=103.0, hungry_up=True)
    tick(r, 103.0)
    assert b.total() == 2


def test_first_entry_allowed_when_asleep():
    r, b = mk()
    r.snap = make_snap(hungry_up=False, state="asleep")
    tick(r, 100.0)
    assert b.total() == 1


def test_no_opposite_position():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 100.0)
    r.snap = make_snap(up_lvl=None, dn_lvl=97.0, last_fu=110.0, teeth=99.0, hungry_up=False, hungry_dn=True)
    tick(r, 96.5)                                           # вход Sell при открытом Buy запрещён
    assert [p.side for p in b.positions] == [1]


# ---- фрактальная лестница (стр. 10, 11, 15)
def test_trailing_ladder_long_only_up():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 100.0)
    assert run(b.trail("X", 110.0, None, 98.0)) and b.positions[0].stop == 98.0
    assert not run(b.trail("X", 110.0, None, 96.0))         # назад стоп не идёт
    assert b.positions[0].stop == 98.0
    assert not run(b.trail("X", 110.0, None, 111.0))        # фрактал выше цены - не подходит
    assert b.positions[0].stop == 98.0


def test_trailing_ladder_short_only_down():
    r, b = mk()
    r.snap = make_snap(up_lvl=None, dn_lvl=100.0, last_fu=105.0, teeth=102.0, hungry_up=False, hungry_dn=True)
    tick(r, 100.0)
    assert b.positions[0].side == -1 and b.positions[0].stop == 105.0
    assert run(b.trail("X", 90.0, 102.0, None)) and b.positions[0].stop == 102.0
    assert not run(b.trail("X", 90.0, 104.0, None))
    assert b.positions[0].stop == 102.0


def test_stop_closes_position_and_marks_trailing():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 100.0)
    run(b.trail("X", 110.0, None, 98.0))
    tick(r, 97.9)
    assert b.total() == 0
    assert b.journal.trades[0]["reason"] == "trailing_stop"


# ---- Аллигатор как предохранитель (стр. 5)
def test_line_exit_on_next_tick_after_close_below_teeth(monkeypatch):
    r, b = mk(Cfg(teeth_filter=True, max_pos=3, exit_line="teeth"))
    r.snap = make_snap()
    tick(r, 100.0)
    snap = make_snap(closed=dict(close=96.0, fu_new=None, fd_new=None, teeth=97.0, lips=98.0))
    monkeypatch.setattr(runner_mod, "snapshot", lambda *a, **k: snap)
    idx = pd.date_range("2024", periods=3, freq="h")
    run(r.on_bar_close(pd.DataFrame({"open": 1, "high": 1, "low": 1, "close": 1}, index=idx)))
    assert b.total() == 1                                   # сама свеча позицию не закрывает
    tick(r, 99.0)                                           # даже выше стопа: выход по линии на первом тике
    assert b.total() == 0 and b.journal.trades[0]["reason"] == "line"


def test_no_line_exit_when_close_above_teeth(monkeypatch):
    r, b = mk(Cfg(teeth_filter=True, max_pos=3, exit_line="teeth"))
    r.snap = make_snap()
    tick(r, 100.0)
    snap = make_snap(closed=dict(close=99.0, fu_new=None, fd_new=None, teeth=97.0, lips=98.0))
    monkeypatch.setattr(runner_mod, "snapshot", lambda *a, **k: snap)
    idx = pd.date_range("2024", periods=3, freq="h")
    run(r.on_bar_close(pd.DataFrame({"open": 1, "high": 1, "low": 1, "close": 1}, index=idx)))
    tick(r, 99.5)
    assert b.total() == 1


# ---- преследование рынка (стр. 12): уровень сдвигается к новому, более низкому фракталу
def _bars(highs, lows):
    idx = pd.date_range("2024-01-01", periods=len(highs), freq="h")
    mid = [(h + l) / 2 for h, l in zip(highs, lows)]
    return pd.DataFrame({"open": mid, "high": highs, "low": lows, "close": mid}, index=idx)


def test_chasing_moves_level_to_lower_fractal():
    cfg = Cfg()
    delta = pd.Timedelta(hours=1)
    h1 = [1, 2, 10, 2, 1]                                   # фрактал вверх 10
    l1 = [0.5, 1.5, 9, 1.5, 0.5]
    s1 = snapshot(_bars(h1, l1), cfg, None, delta)
    assert s1["up_lvl"] == 10
    h2 = h1 + [1.5, 2, 8, 2, 1.5]                           # новый, более низкий фрактал 8
    l2 = l1 + [1, 1.5, 7, 1.5, 1]
    s2 = snapshot(_bars(h2, l2), cfg, None, delta)
    assert s2["up_lvl"] == 8


def test_pierced_fractal_is_not_active():
    cfg = Cfg()
    h = [1, 2, 10, 2, 1, 11]                                # 10 пробит баром с high 11
    l = [0.5, 1.5, 9, 1.5, 0.5, 5]
    s = snapshot(_bars(h, l), cfg, None, pd.Timedelta(hours=1))
    assert s["up_lvl"] is None and s["last_fu"] == 10


# ---- лимит риска и размер позиции
def test_risk_limit_atr_skips_far_stop():
    r, b = mk(Cfg(teeth_filter=True, max_pos=3, max_risk_atr=1.0))
    r.snap = make_snap(atr_prev=2.0)                        # стоп в 5, лимит 1*ATR=2
    tick(r, 100.0)
    assert b.total() == 0


def test_position_size_risks_one_percent():
    r, b = mk(Cfg(teeth_filter=True, max_pos=3, risk_pct=0.01, max_lev=100))
    r.snap = make_snap(last_fd=95.0)
    tick(r, 100.0)
    p = b.positions[0]
    assert p.units * 5 == pytest.approx(100.0, rel=1e-9)    # 1% от 10 000 при риске 5 на единицу


def test_leverage_cap():
    r, b = mk(Cfg(teeth_filter=True, max_pos=3, max_lev=3.0))
    r.snap = make_snap(last_fd=99.9)
    tick(r, 100.0)
    p = b.positions[0]
    assert p.units * 100 <= 3 * 10_000 + 1e-6
