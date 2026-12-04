"""Риск-менеджер, watchdog, Telegram-управление, лог решений, интеграция с Runner (B5, B6, B7)."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from profitunity.control import Controller
from profitunity.core import Cfg
from profitunity.decisions import DecisionLog
from profitunity.feed import SlippageModel
from profitunity.paper import OrderFailed, PaperBroker
from profitunity.risk import RiskCfg, RiskManager
from profitunity.runner import Runner
from profitunity.watchdog import Watchdog
from replay import MemJournal, _Silent
from test_runner_rules import make_snap

T = datetime(2024, 3, 1, 12, tzinfo=timezone.utc)
PAPER = dict(equity=10_000, risk_pct=0.01, max_lev=3, max_total_positions=10, fee_taker=0.0005, fee_maker=0.0002)


def run(c):
    return asyncio.run(c)


def pos(symbol="BTC", side=1, units=1.0, entry=100.0, stop=95.0):
    return SimpleNamespace(symbol=symbol, side=side, units=units, entry=entry, stop=stop)


# ------------------------------------------------------------ лимиты входа (B5)
def test_leverage_cap_aggregate():
    r = RiskManager(RiskCfg(max_account_lev=3.0, max_open_risk_pct=1.0))
    held = [pos(units=20, entry=100)]                              # номинал 2000 при капитале 1000 = 2x
    assert r.check_entry("ETH", 1, 900, 10, 1000, held)[0]         # итого 2.9x
    ok, why = r.check_entry("ETH", 1, 1100, 10, 1000, held)        # итого 3.1x
    assert not ok and "плечо" in why


def test_open_risk_cap_uses_current_stop_not_initial():
    r = RiskManager(RiskCfg(max_open_risk_pct=0.02, max_account_lev=99))
    risky = [pos(units=10, entry=100, stop=95)]                    # риск 50 = 5% при капитале 1000
    assert not r.check_entry("ETH", 1, 100, 1, 1000, risky)[0]
    locked = [pos(units=10, entry=100, stop=101)]                  # стоп выше входа: риска нет
    assert r.check_entry("ETH", 1, 100, 10, 1000, locked)[0]
    assert r.open_risk(locked[0]) == 0


def test_same_direction_and_total_position_caps():
    r = RiskManager(RiskCfg(max_same_dir=2, max_positions=3, max_account_lev=99, max_open_risk_pct=1))
    two_long = [pos("A"), pos("B")]
    assert not r.check_entry("C", 1, 10, 1, 1000, two_long)[0]
    assert r.check_entry("C", -1, 10, 1, 1000, two_long)[0]
    assert not r.check_entry("C", -1, 10, 1, 1000, two_long + [pos("D", -1)])[0]


# ------------------------------------------------------------ аварийные остановки (B6)
def test_daily_loss_halts_then_resets_next_day():
    r = RiskManager(RiskCfg(daily_loss_pct=0.03, max_dd_pct=0))
    r.update_equity(10_000, T)
    assert not r.halted
    msgs = r.update_equity(9_650, T + timedelta(hours=2))
    assert r.halted and "daily" in r.halts and msgs
    assert not r.check_entry("X", 1, 10, 1, 9650, [])[0]
    msgs = r.update_equity(9_650, T + timedelta(days=1))           # новый UTC-день
    assert not r.halted and any("новый день" in m for m in msgs)


def test_drawdown_halt_requires_confirm_and_can_flatten():
    r = RiskManager(RiskCfg(max_dd_pct=0.10, daily_loss_pct=0, dd_action="flatten"))
    r.update_equity(10_000, T)
    r.update_equity(8_900, T + timedelta(days=1))
    assert r.halted and r.flatten_requested
    assert "нужен" in r.resume()                                   # без confirm не снимается
    assert r.halted
    assert r.resume(confirm=True) == "ok" and not r.halted and not r.flatten_requested


def test_losing_streak_halt():
    r = RiskManager(RiskCfg(max_consec_losses=3, daily_loss_pct=0, max_dd_pct=0))
    for _ in range(2):
        r.on_trade_closed(-10, 10_000, T)
    assert not r.halted
    r.on_trade_closed(+5, 10_000, T)                               # победа обнуляет серию
    for _ in range(3):
        msgs = r.on_trade_closed(-10, 10_000, T)
    assert r.halted and "streak" in r.halts and msgs
    assert r.resume(confirm=True) == "ok" and r.consec == 0


def test_kill_switch_file(tmp_path):
    f = tmp_path / "HALT"
    r = RiskManager(RiskCfg(halt_file=str(f)))
    assert r.check_entry("X", 1, 10, 1, 1000, [])[0]
    f.write_text("1")
    ok, why = r.check_entry("X", 1, 10, 1, 1000, [])
    assert not ok and "kill-switch" in why
    f.unlink()
    assert r.check_entry("X", 1, 10, 1, 1000, [])[0]


def test_risk_state_persists_through_broker_state(tmp_path):
    path = str(tmp_path / "s.json")
    r = RiskManager(RiskCfg())
    b = PaperBroker(PAPER, MemJournal(), path, "h", r)
    r.update_equity(10_000, T)
    r.halt("тест", "manual")
    b.save()
    r2 = RiskManager(RiskCfg())
    PaperBroker(PAPER, MemJournal(), path, "h", r2)
    assert r2.halted and r2.peak == 10_000 and "manual" in r2.halts


# ------------------------------------------------------------ интеграция с Runner
def mk(risk=None, cfg=None, dlog=None):
    cfg = cfg or Cfg(teeth_filter=True, max_pos=3, max_risk_atr=0.0)
    b = PaperBroker(PAPER, MemJournal(), "/dev/null/x.json", "h", risk)
    b.save = lambda: None
    r = Runner("X", cfg, b, SlippageModel(0, 0, False), _Silent(), None, 3600, dlog=dlog)
    return r, b


def tick(r, price):
    run(r.on_tick(T, price))


def test_runner_skips_entry_when_risk_manager_says_no(tmp_path):
    log = tmp_path / "d.jsonl"
    rm = RiskManager(RiskCfg(max_account_lev=0.1))
    r, b = mk(rm, dlog=DecisionLog(str(log)))
    r.snap = make_snap()
    tick(r, 100.0)
    assert b.total() == 0
    rec = [json.loads(x) for x in log.read_text().splitlines()]
    assert rec[0]["event"] == "entry_skipped" and "риск-менеджер" in rec[0]["reason"] and "плечо" in rec[0]["reason"]


def test_runner_logs_entry_and_filter_skip(tmp_path):
    log = tmp_path / "d.jsonl"
    r, b = mk(dlog=DecisionLog(str(log)))
    r.snap = make_snap(up_lvl=100.0, teeth=105.0)
    tick(r, 100.5)
    r.snap = make_snap(up_lvl=102.0, teeth=90.0)
    tick(r, 102.0)
    ev = [json.loads(x) for x in log.read_text().splitlines()]
    assert [e["event"] for e in ev] == ["entry_skipped", "entry"]
    assert ev[0]["reason"] == "фильтр Зубов" and ev[1]["stop"] == 95.0


def test_runner_handles_order_failure_without_position():
    r, b = mk()

    async def failing(*a, **k):
        raise OrderFailed("биржа отказала")
    b.open = failing
    r.snap = make_snap()
    tick(r, 100.0)
    assert b.total() == 0                                          # исключение не пробило обработку тика


def test_runner_close_failure_keeps_position_and_retries():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 100.0)
    real_close = b.close
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("down")
        return await real_close(*a, **k)
    b.close = flaky
    tick(r, 94.0)                                                  # стоп 95 пробит, закрытие упало
    assert b.total() == 1
    tick(r, 94.0)                                                  # повтор на следующем тике
    assert b.total() == 0


def test_runner_flatten_closes_all_and_drawdown_flatten():
    r, b = mk()
    r.snap = make_snap(up_lvl=100.0)
    tick(r, 100.0)
    r.snap = make_snap(up_lvl=103.0)
    tick(r, 103.0)
    assert b.total() == 2
    assert run(r.flatten("manual_flat")) == 2 and b.total() == 0
    # автоматическая ликвидация при флаге риск-менеджера
    rm = RiskManager(RiskCfg())
    r2, b2 = mk(rm)
    r2.snap = make_snap()
    tick(r2, 100.0)
    rm.flatten_requested = True
    tick(r2, 100.5)
    assert b2.total() == 0


# ------------------------------------------------------------ watchdog (B7)
def test_watchdog_alerts_once_and_recovers():
    r, b = mk()
    clock = {"t": 1000.0}
    w = Watchdog({"X": r}, _Silent(), tf_s=3600, stale_s=60, bar_grace_s=30, clock=lambda: clock["t"])
    r.last_tick_at, r.last_bar_at = 1000.0, 1000.0
    assert w.check(1030.0) == []
    m = w.check(1100.0)
    assert len(m) == 1 and "нет тиков" in m[0]
    assert w.check(1120.0) == []                                   # не повторяется
    r.last_tick_at = 1130.0
    assert any("восстановлены" in x for x in w.check(1135.0))
    assert any("нет закрытия бара" in x for x in w.check(1000.0 + 3600 + 31))


def test_watchdog_mentions_open_position():
    r, b = mk()
    r.snap = make_snap()
    tick(r, 100.0)
    w = Watchdog({"X": r}, _Silent(), tf_s=3600, stale_s=10, clock=lambda: 0.0)
    r.last_tick_at, r.last_bar_at = 1.0, 1.0
    assert "ОТКРЫТОЙ позиции" in w.check(100.0)[0]


# ------------------------------------------------------------ Telegram-управление
def ctl(tmp_path=None):
    rm = RiskManager(RiskCfg())
    r, b = mk(rm)
    sent = []

    class N:
        async def send(self, t):
            sent.append(t)
    return Controller(b, rm, {"X": r}, N(), "tok", "42", fetch_updates=lambda off: []), r, b, rm, sent


def test_control_ignores_foreign_chat_and_non_commands():
    c, r, b, rm, _ = ctl()
    assert run(c.handle("/halt", 999)) is None and not rm.halted
    assert run(c.handle("привет", 42)) is None


def test_control_halt_resume_status():
    c, r, b, rm, _ = ctl()
    assert "остановлены" in run(c.handle("/halt", 42)) and rm.halted
    assert "остановка" in run(c.handle("/status", 42))
    assert "сняты" in run(c.handle("/resume", 42)) and not rm.halted


def test_control_resume_drawdown_needs_confirm():
    c, r, b, rm, _ = ctl()
    rm.halt("просадка", "drawdown")
    assert rm.halted and "нужен" in run(c.handle("/resume", 42)) and rm.halted
    run(c.handle("/resume confirm", 42))
    assert not rm.halted


def test_control_flat_closes_and_halts():
    c, r, b, rm, _ = ctl()
    r.snap = make_snap()
    tick(r, 100.0)
    assert b.total() == 1
    out = run(c.handle("/flat", 42))
    assert "закрыто позиций: 1" in out and b.total() == 0 and rm.halted
    assert run(c.handle("/positions", 42)) == "позиций нет"


def test_control_polling_offsets_and_replies():
    rm = RiskManager(RiskCfg())
    r, b = mk(rm)
    sent = []

    class N:
        async def send(self, t):
            sent.append(t)
    batches = [[{"update_id": 5, "message": {"text": "/help", "chat": {"id": 42}}},
                {"update_id": 6, "message": {"text": "/halt", "chat": {"id": 7}}}]]
    c = Controller(b, rm, {"X": r}, N(), "tok", "42", fetch_updates=lambda off: batches.pop(0) if batches else [])
    assert run(c.poll_once()) == 1 and c.offset == 7 and not rm.halted and "/status" in sent[0]


def test_symbol_whitelist():
    import pytest
    import bot
    bot.check_symbols(["BTC/USDC:USDC", "ZEC/USDC:USDC"], ["BTC", "ZEC"])
    for bad in ("XYZ-NVDA/USDC:USDC", "xyz:GOLD/USDC:USDC", "DOGE/USDC:USDC"):
        with pytest.raises(RuntimeError):
            bot.check_symbols([bad], ["BTC", "ZEC"])


def test_feed_drops_symbol_without_history():
    import asyncio
    import pandas as pd
    from profitunity.feed import LiveFeed as Feed
    f = Feed.__new__(Feed)
    good = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0},
                        index=pd.date_range("2024", periods=100, freq="4h"))

    async def hist(sym, bars):
        return good if sym == "A" else good.iloc[:0]
    f.history = hist
    seen = []

    class R:
        def __init__(s, sym): s.symbol = sym
        async def on_bar_close(s, raw): seen.append(s.symbol)
    runners = {"A": R("A"), "B": R("B")}

    async def go():
        t = asyncio.ensure_future(f.run(runners, 100))
        await asyncio.sleep(0.2)
        t.cancel()
    asyncio.run(go())
    assert seen == ["A"] and list(runners) == ["A"]
