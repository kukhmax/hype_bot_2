"""Реплей истории через Runner с «точными» тиками - для сравнения с core.backtest.

Внутри бара цена идёт O -> L -> H -> C, останавливаясь точно на уровнях входа/стопов/тейков
(как непрерывное движение), поэтому исполнение по триггерам детерминировано.
"""
from __future__ import annotations

import asyncio
from datetime import timezone

import pandas as pd

from profitunity.core import Cfg
from profitunity.feed import SlippageModel
from profitunity.paper import PaperBroker
from profitunity.runner import Runner


class MemJournal:
    def __init__(self):
        self.trades = []

    def refresh(self, *a): pass

    def record(self, trade, *a):
        self.trades.append(trade)


def _levels(runner: Runner):
    lv = []
    s = runner.snap
    for x in (s["up_lvl"], s["dn_lvl"]):
        if x is not None:
            lv.append(x)
    for p in runner.broker.positions_of(runner.symbol):
        lv.append(p.stop)
        if p.tp is not None:
            lv.append(p.tp)
    return lv


async def _leg(runner, a, b, ts_fn, on_price=None):
    """Движение a -> b с остановками на уровнях; уровни пересчитываются после каждого тика."""
    cur = a
    guard = 0
    while cur != b and guard < 200:
        guard += 1
        d = 1 if b > cur else -1
        ahead = [x for x in _levels(runner) if (x - cur) * d > 0 and (b - x) * d >= 0]
        nxt = min(ahead, key=lambda x: abs(x - cur)) if ahead else b
        cur = nxt
        if on_price:
            on_price(cur)
        await runner.on_tick(ts_fn(), cur)


async def replay_async(d: pd.DataFrame, cfg: Cfg, t0: int, htf_rule=None, paper: dict | None = None,
                       broker=None, on_price=None, on_bar=None, symbol: str = "X"):
    paper = paper or dict(equity=10_000, risk_pct=cfg.risk_pct, max_lev=cfg.max_lev,
                          max_total_positions=999, fee_taker=cfg.fee, fee_maker=cfg.fee)
    j = MemJournal()
    if broker is None:
        broker = PaperBroker(paper, j, "/dev/null/never_loaded.json")
        broker.save = lambda: None                   # без записи на диск
    else:
        j = broker.journal
    slip = SlippageModel(0.0, 0.0, False, 50, None)
    delta = d.index[1] - d.index[0]
    runner = Runner(symbol, cfg, broker, slip, _Silent(), htf_rule, int(delta.total_seconds()))
    raw = d[["open", "high", "low", "close"]]
    await runner.on_bar_close(raw.iloc[:t0])
    for t in range(t0, len(d)):
        row = raw.iloc[t]
        start = raw.index[t]
        k = [0]

        def ts_fn():
            k[0] += 1
            return (start + delta * (k[0] / 1000)).to_pydatetime().replace(tzinfo=timezone.utc)

        if on_price:
            on_price(float(row.open))
        await runner.on_tick(ts_fn(), float(row.open))
        await _leg(runner, float(row.open), float(row.low), ts_fn, on_price)
        await _leg(runner, float(row.low), float(row.high), ts_fn, on_price)
        await _leg(runner, float(row.high), float(row.close), ts_fn, on_price)
        await runner.on_bar_close(raw.iloc[:t + 1])
        if on_bar:
            await on_bar(t, runner, broker)
    return pd.DataFrame(j.trades), broker


class _Silent:
    async def send(self, *_): pass


def replay(*a, **k):
    return asyncio.run(replay_async(*a, **k))
