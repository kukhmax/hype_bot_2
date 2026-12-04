"""LiveBroker на подставной бирже: защитные стопы, проверка исполнения, сбои, сверка (B1, B2, B4, S1-S3)."""
import asyncio
from datetime import datetime, timezone

import pytest

from fake_exchange import FakeHL
from profitunity.livebroker import LiveBroker
from profitunity.paper import OrderFailed
from replay import MemJournal

SYM = "BTC/USDC:USDC"
TS = datetime(2024, 1, 1, tzinfo=timezone.utc)
PAPER = dict(equity=10_000, risk_pct=0.01, max_lev=3, max_total_positions=10, fee_taker=0.00045, fee_maker=0.00015)


def run(c):
    return asyncio.run(c)


async def nosleep(_):
    return None


def mk(tmp_path, ex=None, **kw):
    ex = ex or FakeHL({SYM: 100.0})
    b = LiveBroker(PAPER, MemJournal(), str(tmp_path / "state.json"), ex, leverage=3, sleep=nosleep, **kw)
    b.marks[SYM] = ex.prices[SYM]
    return b, ex


def open_long(b, units=10.0, stop=95.0, level=100.0):
    return run(b.open(SYM, 1, level, units, stop, None, level, 1.0, TS, {}))


def stops(ex):
    return [o for o in ex.orders.values() if o["status"] == "open" and "triggerPrice" in o]


# ---------------------------------------------------------------- вход и защитный стоп (B1)
def test_open_places_exchange_stop_and_isolated_margin(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    assert ex.pos[SYM] == pytest.approx(10.0) and p.units == pytest.approx(10.0)
    st = stops(ex)
    assert len(st) == 1 and st[0]["triggerPrice"] == 95.0 and st[0]["side"] == "sell" and st[0]["reduceOnly"]
    assert st[0]["amount"] == pytest.approx(10.0) and p.stop_oid == st[0]["id"]
    assert ex.leverage_calls == [(3, SYM, {"marginMode": "isolated"})]       # не cross


def test_short_stop_is_buy_above(tmp_path):
    b, ex = mk(tmp_path)
    run(b.open(SYM, -1, 100.0, 10.0, 105.0, None, 100.0, 1.0, TS, {}))
    st = stops(ex)[0]
    assert st["side"] == "buy" and st["triggerPrice"] == 105.0 and ex.pos[SYM] == pytest.approx(-10.0)


def test_below_min_notional_sends_nothing(tmp_path):
    b, ex = mk(tmp_path)
    with pytest.raises(OrderFailed, match="минимального"):
        run(b.open(SYM, 1, 100.0, 0.05, 95.0, None, 100.0, 1.0, TS, {}))
    assert not ex.calls and not b.positions


# ---------------------------------------------------------------- исполнение ордера (B4)
def test_rejected_order_is_not_a_position(tmp_path):
    b, ex = mk(tmp_path)
    ex.reject_market = True
    with pytest.raises(OrderFailed):
        open_long(b)
    assert not b.positions and not stops(ex) and not ex.pos


def test_unfilled_ioc_is_not_a_position(tmp_path):
    b, ex = mk(tmp_path)
    ex.fill_ratio = 0.0
    with pytest.raises(OrderFailed):
        open_long(b)
    assert not b.positions and not stops(ex)


def test_partial_fill_sizes_position_and_stop(tmp_path):
    b, ex = mk(tmp_path)
    ex.fill_ratio = 0.4
    p = open_long(b)
    assert p.units == pytest.approx(4.0) and ex.pos[SYM] == pytest.approx(4.0)
    assert stops(ex)[0]["amount"] == pytest.approx(4.0)


def test_lost_response_but_executed_is_recovered_by_position(tmp_path):
    b, ex = mk(tmp_path)
    ex.lose_response = True
    p = open_long(b)
    assert p.units == pytest.approx(10.0) and len(stops(ex)) == 1
    assert any("ответ на вход потерян" in a for a in b.alerts)


def test_lost_response_not_executed_is_failure(tmp_path):
    b, ex = mk(tmp_path)

    async def boom(*a, **k):
        raise TimeoutError("timeout")
    ex.create_order = boom
    with pytest.raises(OrderFailed):
        open_long(b)
    assert not b.positions


# ---------------------------------------------------------------- стоп не выставился -> аварийное закрытие
def test_stop_failure_flattens_position(tmp_path):
    b, ex = mk(tmp_path)
    ex.fail_stop = 99
    with pytest.raises(OrderFailed, match="стоп не выставлен"):
        open_long(b)
    assert not ex.pos and not b.positions and not stops(ex)
    assert b.journal.trades and b.journal.trades[0]["reason"] == "emergency_no_stop"


def test_stop_and_emergency_close_both_fail_keeps_position_and_alerts(tmp_path):
    b, ex = mk(tmp_path)
    ex.fail_stop = 99
    ex.fail_reduce_market = 99
    p = open_long(b)                                        # позиция есть, но без стопа
    assert p in b.positions and p.stop_oid is None and ex.pos[SYM] > 0
    assert any("НЕТ СТОПА" in a for a in b.alerts) and SYM in b.blocked


def test_entry_already_beyond_stop_is_flattened(tmp_path):
    b, ex = mk(tmp_path)
    with pytest.raises(OrderFailed):
        run(b.open(SYM, 1, 100.0, 10.0, 101.0, None, 100.0, 1.0, TS, {}))   # стоп выше цены входа
    assert not ex.pos


# ---------------------------------------------------------------- фрактальная лестница на бирже
def test_trailing_replaces_exchange_stop_new_before_cancel(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    old = p.stop_oid
    ex.calls.clear()
    assert run(b.trail(SYM, 110.0, None, 98.0))
    st = stops(ex)
    assert len(st) == 1 and st[0]["triggerPrice"] == 98.0 and p.stop_oid == st[0]["id"] != old
    kinds = [c[0] for c in ex.calls]
    assert kinds == ["create_order", "cancel_order"]        # сначала новый стоп, потом отмена старого


def test_trailing_failure_keeps_old_stop(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    old = p.stop_oid
    ex.fail_stop = 99
    run(b.trail(SYM, 110.0, None, 98.0))
    assert p.stop_oid == old and len(stops(ex)) == 1 and stops(ex)[0]["triggerPrice"] == 95.0
    assert any("не удалось переставить стоп" in a for a in b.alerts)


# ---------------------------------------------------------------- закрытие
def test_close_cancels_stop_and_sends_reduce_only(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    ex.prices[SYM] = 104.0
    b.marks[SYM] = 104.0
    t = run(b.close(p, 104.0, TS, "line", 0.0))
    assert not ex.pos and not stops(ex) and not b.positions
    assert t["reason"] == "line" and t["exit"] == 104.0
    assert ex.calls[-1][6].get("reduceOnly") is True


def test_close_when_exchange_stop_already_filled_does_not_send_market(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    ex.move(SYM, 94.0, fill_price=94.5)                     # биржевой стоп сработал
    n_orders = len(ex.orders)
    t = run(b.close(p, 94.0, TS, "stop", 0.0))
    assert len(ex.orders) == n_orders                       # новых ордеров нет
    assert t["exit"] == 94.5 and t["reason"] == "stop" and not b.positions


def test_close_failure_restores_stop_and_keeps_position(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    ex.fail_reduce_market = 1
    ex.prices[SYM] = 104.0
    with pytest.raises(Exception):
        run(b.close(p, 104.0, TS, "line", 0.0))
    assert p in b.positions and ex.pos[SYM] > 0
    assert len(stops(ex)) == 1 and p.stop_oid == stops(ex)[0]["id"]      # защита восстановлена


def test_close_one_of_cascade_leaves_the_other(tmp_path):
    b, ex = mk(tmp_path)
    p1 = open_long(b, units=10, stop=95)
    p2 = run(b.open(SYM, 1, 103.0, 5.0, 98.0, None, 103.0, 1.0, TS, {}))
    assert ex.pos[SYM] == pytest.approx(15.0)
    ex.prices[SYM] = 104.0
    run(b.close(p1, 104.0, TS, "line", 0.0))
    assert ex.pos[SYM] == pytest.approx(5.0) and b.positions == [p2]
    assert len(stops(ex)) == 1 and stops(ex)[0]["id"] == p2.stop_oid


# ---------------------------------------------------------------- сверка (B2)
def test_bot_died_exchange_stop_filled_then_reconcile_accounts_it(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    ex.move(SYM, 94.0, fill_price=94.2)                     # бот «мёртв», биржа закрыла по стопу
    b2 = LiveBroker(PAPER, MemJournal(), str(tmp_path / "state.json"), ex, leverage=3, sleep=nosleep)
    assert b2.positions and b2.positions[0].id == p.id      # состояние восстановлено
    msgs = run(b2.reconcile())
    assert not b2.positions and msgs
    t = b2.journal.trades[0]
    assert t["exit"] == 94.2 and t["pnl"] < 0


def test_reconcile_exchange_flat_unknown_close(tmp_path):
    b, ex = mk(tmp_path)
    open_long(b)
    ex.pos.clear(); ex.entry.clear()                        # закрыли вручную в интерфейсе
    for o in ex.orders.values():
        if o["status"] == "open":
            o["status"] = "canceled"
    msgs = run(b.reconcile())
    assert not b.positions and b.journal.trades[0]["reason"] == "exchange_closed" and msgs


def test_reconcile_orphan_blocks_symbol(tmp_path):
    b, ex = mk(tmp_path)
    ex.pos[SYM] = 3.0; ex.entry[SYM] = 100.0                # позиция, о которой бот не знает
    msgs = run(b.reconcile())
    assert SYM in b.blocked and any("расхождение" in m for m in msgs)
    ok, why = b.risk_check(SYM, 1, 1000, 10)
    assert not ok and "заблокирован" in why
    assert ex.pos[SYM] == 3.0                               # чужое не трогаем


def test_reconcile_orphan_close_policy(tmp_path):
    b, ex = mk(tmp_path, orphan_policy="close")
    ex.pos[SYM] = 3.0; ex.entry[SYM] = 100.0
    run(b.reconcile())
    assert not ex.pos and SYM not in b.blocked


def test_reconcile_missing_stop_is_replaced(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    ex.orders[p.stop_oid]["status"] = "canceled"            # стоп пропал
    msgs = run(b.reconcile())
    assert len(stops(ex)) == 1 and p.stop_oid == stops(ex)[0]["id"] and any("выставлен заново" in m for m in msgs)


def test_reconcile_wrong_stop_price_is_fixed(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    ex.orders[p.stop_oid]["triggerPrice"] = 90.0
    run(b.reconcile())
    assert len(stops(ex)) == 1 and stops(ex)[0]["triggerPrice"] == 95.0


def test_reconcile_consistent_is_quiet_and_clears_block(tmp_path):
    b, ex = mk(tmp_path)
    open_long(b)
    b.blocked[SYM] = "reconcile: старое"
    msgs = run(b.reconcile())
    assert SYM not in b.blocked and msgs == [f"🟢 {SYM}: расхождение устранено"]
    assert run(b.reconcile()) == []


def test_equity_sync_subtracts_unrealized(tmp_path):
    b, ex = mk(tmp_path)
    open_long(b)
    ex.prices[SYM] = 110.0
    b.marks[SYM] = 110.0
    run(b.sync_equity())
    assert b.equity == pytest.approx(10_000.0)              # accountValue 10 100 минус нереализованные 100
    assert b.account_equity() == pytest.approx(10_100.0)


# ---------------------------------------------------------------- режимы и настройки
def test_testnet_state_cannot_be_used_by_live(tmp_path):
    b, ex = mk(tmp_path, testnet=True)
    assert b.mode == "testnet"
    b.save()
    with pytest.raises(RuntimeError, match="отдельный каталог"):
        LiveBroker(PAPER, MemJournal(), str(tmp_path / "state.json"), ex, leverage=3)


def test_isolated_requires_leverage(tmp_path):
    with pytest.raises(ValueError):
        LiveBroker(PAPER, MemJournal(), str(tmp_path / "s.json"), FakeHL({SYM: 1}), leverage=0)


def test_margin_setup_failure_blocks_trading(tmp_path):
    b, ex = mk(tmp_path)

    async def bad(*a, **k):
        raise RuntimeError("nope")
    ex.set_leverage = bad
    with pytest.raises(OrderFailed, match="маржу"):
        open_long(b)
    assert not ex.calls


def test_close_race_stop_fills_between_checks_uses_stop_price(tmp_path):
    b, ex = mk(tmp_path)
    p = open_long(b)
    calls = {"n": 0}
    real = b._stop_status

    async def late(pp):                                     # первая проверка: стоп ещё «open», затем он срабатывает
        calls["n"] += 1
        if calls["n"] == 1:
            r = await real(pp)
            ex.move(SYM, 94.0, fill_price=94.3)
            return r
        return await real(pp)
    b._stop_status = late
    t = run(b.close(p, 94.0, TS, "stop", 0.0))
    assert t["exit"] == 94.3 and t["reason"] == "stop" and not ex.pos
