"""Сквозной тест: Runner + LiveBroker + подставная биржа на синтетической истории.

Инвариант на каждом баре: нетто-позиция биржи == сумма позиций бота, у каждой позиции на бирже есть стоп с её ценой.
Биржевые стопы срабатывают по ценам тиков (как настоящие), бот обязан это корректно учесть.
"""
import asyncio

import pytest

from fake_exchange import FakeHL
from profitunity.core import Cfg
from profitunity.data import make_synthetic
from profitunity.livebroker import LiveBroker
from replay import MemJournal, replay_async

SYM = "BTC/USDC:USDC"
PAPER = dict(equity=10_000, risk_pct=0.01, max_lev=3, max_total_positions=10, fee_taker=0.00045, fee_maker=0.00015)


async def _nosleep(_):
    return None


@pytest.mark.parametrize("seed", [3, 11])
def test_live_runner_invariants_over_history(tmp_path, seed):
    raw = make_synthetic(1600, seed=seed)
    ex = FakeHL({SYM: float(raw.close.iloc[0])})
    b = LiveBroker(PAPER, MemJournal(), str(tmp_path / "s.json"), ex, leverage=3, sleep=_nosleep)
    cfg = Cfg(teeth_filter=True, regime="hungry_or_asleep", max_pos=3, exit_line="teeth", max_risk_atr=3.0, slip=0.0,
              fee=0.00045)
    checked = {"bars": 0, "with_pos": 0, "stop_moves": 0}
    last_stops = {}

    def on_price(px):
        ex.move(SYM, px)
        b.marks[SYM] = px

    async def on_bar(t, runner, broker):
        exp = sum(p.side * p.units for p in broker.positions)
        assert ex.pos.get(SYM, 0.0) == pytest.approx(exp, abs=1e-6), f"бар {t}: позиции расходятся"
        open_stops = {o["id"]: o for o in ex.orders.values() if o["status"] == "open" and "triggerPrice" in o}
        assert len(open_stops) == len(broker.positions), f"бар {t}: лишние/недостающие стопы"
        for p in broker.positions:
            o = open_stops[p.stop_oid]
            assert o["triggerPrice"] == pytest.approx(p.stop), f"бар {t}: цена стопа на бирже != в боте"
            assert o["amount"] == pytest.approx(p.units, abs=1e-3)
            if p.id in last_stops and last_stops[p.id] != p.stop:
                checked["stop_moves"] += 1
            last_stops[p.id] = p.stop
        checked["bars"] += 1
        checked["with_pos"] += bool(broker.positions)
        if t % 50 == 0:                                         # периодическая сверка не должна ничего менять
            assert await broker.reconcile() == []

    trades, _ = asyncio.run(replay_async(raw, cfg, 400, None, broker=b, on_price=on_price, on_bar=on_bar, symbol=SYM))
    assert len(b.journal.trades) >= 10, "слишком мало сделок для проверки"
    assert checked["with_pos"] > 20 and checked["stop_moves"] > 0, checked
    reasons = {t["reason"] for t in b.journal.trades}
    assert reasons & {"stop", "trailing_stop"}                  # биржевые стопы действительно срабатывали
    # итоговая сверка: бот и биржа согласованы по капиталу (реализованный PnL биржи == учёт бота с точностью до комиссий)
    assert abs((ex.balance - 10_000) - sum(t["pnl"] + t["fees"] for t in b.journal.trades)) < 5.0
