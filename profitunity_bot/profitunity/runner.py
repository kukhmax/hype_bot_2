"""Логика по одному символу: сигналы на закрытии бара + исполнение на тиках."""
from __future__ import annotations

import asyncio
import logging
import time

import pandas as pd

from .core import Cfg
from .live import snapshot
from .paper import OrderFailed

log = logging.getLogger("runner")


def _p(x) -> str:
    return "-" if x is None else f"{x:.6g}"


class Runner:
    def __init__(self, symbol, cfg: Cfg, broker, slip, notifier, htf_rule, tf_s, notify_setups=False, dlog=None):
        self.symbol, self.cfg, self.broker, self.slip, self.notify = symbol, cfg, broker, slip, notifier
        self.htf_rule, self.tf_s, self.notify_setups = htf_rule, tf_s, notify_setups
        self.snap = None
        self.last_bar_ts = None
        self.busy = False
        self.line_exit = {1: False, -1: False}
        self._setup_sent: dict[int, float] = {}
        self.dlog = dlog
        self.last_tick_at = 0.0
        self.last_bar_at = 0.0
        self._risk_at = 0.0
        self._close_fails: dict[int, int] = {}

    def _d(self, event: str, **kw) -> None:
        if self.dlog is not None:
            self.dlog.log(event, symbol=self.symbol, **kw)

    async def _flush(self) -> None:
        for m in self.broker.drain_alerts():
            await self.notify.send(m)

    # ------------------------------------------------------- закрытие бара
    async def on_bar_close(self, raw: pd.DataFrame) -> None:
        self.snap = snapshot(raw, self.cfg, self.htf_rule, pd.Timedelta(seconds=self.tf_s))
        self.last_bar_ts = raw.index[-1]
        self.last_bar_at = time.time()
        self.broker.risk_tick()
        await self._flush()
        cl = self.snap["closed"]
        await self.broker.trail(self.symbol, cl["close"], cl["fu_new"], cl["fd_new"])
        for side in (1, -1):                       # выход по линии - исполнится на первом тике нового бара
            line = cl.get(self.cfg.exit_line) if self.cfg.exit_line != "none" else None
            if line is not None and self.broker.count(self.symbol, side):
                self.line_exit[side] = cl["close"] < line if side == 1 else cl["close"] > line
            else:
                self.line_exit[side] = False
        if self.notify_setups:
            await self._notify_setups()

    async def _notify_setups(self) -> None:
        s = self.snap
        for side, lvl, ok, stop in ((1, s["up_lvl"], s["ok_up"], s["last_fd"]),
                                    (-1, s["dn_lvl"], s["ok_dn"], s["last_fu"])):
            t = s["teeth"]
            valid = (not self.cfg.teeth_filter) or (t is not None and lvl is not None and
                                                    ((lvl > t) if side == 1 else (lvl < t)))
            if lvl is not None and ok and valid and self._setup_sent.get(side) != lvl:
                self._setup_sent[side] = lvl
                await self.notify.send(f"👀 {self.symbol}: {'Buy' if side == 1 else 'Sell'} Stop @ {_p(lvl)}, "
                                       f"стоп {_p(stop)}, Аллигатор: {s['state']}")

    # ---------------------------------------------------------------- тики
    async def on_tick(self, ts, price: float) -> None:
        self.broker.marks[self.symbol] = price
        now = time.time()
        self.last_tick_at = now
        if self.busy or self.snap is None:
            return
        self.busy = True
        try:
            if now - self._risk_at > 5:
                self._risk_at = now
                self.broker.risk_tick()
            risk = getattr(self.broker, "risk", None)
            if risk is not None and risk.flatten_requested and self.broker.positions_of(self.symbol):
                await self._flatten(ts, price, "risk_flatten")
            else:
                await self._exits(ts, price)
                await self._entries(ts, price)
            await self._flush()
        except Exception:
            log.exception("%s: ошибка обработки тика", self.symbol)
        finally:
            self.busy = False

    async def _flatten(self, ts, price: float, reason: str) -> int:
        n = 0
        for p in list(self.broker.positions_of(self.symbol)):
            if await self._close(p, price, ts, reason, trigger=price):
                n += 1
        return n

    async def flatten(self, reason: str = "manual_flat") -> int:
        """Закрыть все позиции символа по рынку (команда /flat, аварийные остановки)."""
        from datetime import datetime, timezone
        price = self.broker.marks.get(self.symbol)
        if price is None:
            return 0
        while self.busy:                              # дождаться текущего тика
            await asyncio.sleep(0.05)
        self.busy = True
        try:
            return await self._flatten(datetime.now(timezone.utc), price, reason)
        finally:
            self.busy = False

    async def _exits(self, ts, price: float) -> None:
        for p in self.broker.positions_of(self.symbol):
            if self.line_exit[p.side]:
                await self._close(p, price, ts, "line", trigger=price)
            elif p.side == 1:
                if price <= p.stop:
                    await self._close(p, price, ts, "stop", trigger=p.stop)
                elif p.tp is not None and price >= p.tp:
                    await self._close(p, price, ts, "tp", trigger=p.tp)
            else:
                if price >= p.stop:
                    await self._close(p, price, ts, "stop", trigger=p.stop)
                elif p.tp is not None and price <= p.tp:
                    await self._close(p, price, ts, "tp", trigger=p.tp)
        for side in (1, -1):
            if self.line_exit[side] and not self.broker.count(self.symbol, side):
                self.line_exit[side] = False

    async def _close(self, p, price, ts, reason, trigger) -> bool:
        if reason == "tp":                          # лимитный ордер: без проскальзывания, комиссия maker
            fill, bps = trigger, 0.0
        else:                                       # рыночное исполнение: стакан + проскальзывание
            fill, bps = await self.slip.estimate(self.symbol, -p.side, p.units * price, price, trigger)
        try:
            t = await self.broker.close(p, fill, ts, reason, bps, maker=(reason == "tp"))
        except Exception as e:                      # позиция остаётся в учёте, повтор на следующем тике
            n = self._close_fails[p.id] = self._close_fails.get(p.id, 0) + 1
            log.error("%s #%d: не удалось закрыть (%s): %s", self.symbol, p.id, reason, e)
            self._d("close_failed", id=p.id, reason=reason, error=str(e), attempt=n)
            if n in (1, 10, 100):
                await self.notify.send(f"❗ {self.symbol} #{p.id}: не удалось закрыть ({reason}), попытка {n}: {e}")
            return False
        self._close_fails.pop(p.id, None)
        self._d("exit", id=p.id, reason=t["reason"], pnl=t["pnl"], R=t["R"], exit=t["exit"])
        icon = "✅" if t["pnl"] > 0 else "❌"
        await self.notify.send(
            f"{icon} {self.symbol} {t['side']} закрыта ({t['reason']})\n"
            f"вход {_p(t['entry'])} → выход {_p(t['exit'])}, проскальз. {t['slip_out_bps']} bps\n"
            f"PnL {t['pnl']:+.2f}$ ({t['R']:+.2f}R), капитал {t['equity_after']}$")
        return True

    async def _entries(self, ts, price: float) -> None:
        s, cfg = self.snap, self.cfg
        for side in (1, -1):
            lvl = s["up_lvl"] if side == 1 else s["dn_lvl"]
            if lvl is None or (price < lvl if side == 1 else price > lvl):
                continue
            key = f"{self.symbol}|{side}"
            if self.broker.used.get(key) == lvl:    # уровень уже пробит (как в бэктесте - сгорает)
                continue
            self.broker.used[key] = lvl
            self.broker.save()
            name = "LONG" if side == 1 else "SHORT"

            def skip(reason: str, **kw) -> None:
                log.info("%s %s @ %s: вход пропущен - %s", self.symbol, name, _p(lvl), reason)
                self._d("entry_skipped", side=name, level=lvl, price=price, reason=reason, **kw)

            t = s["teeth"]
            if cfg.teeth_filter and not (t is not None and ((lvl > t) if side == 1 else (lvl < t))):
                skip("фильтр Зубов", teeth=t)
                continue
            if not (s["ok_up"] if side == 1 else s["ok_dn"]):
                skip("фильтры режима/AO/зон/HTF", state=s["state"], htf=s["htf"], zone=s["zone_prev"])
                continue
            if self.broker.count(self.symbol, -side):
                skip("открыта позиция в обратную сторону")
                continue
            if self.broker.count(self.symbol, side) >= cfg.max_pos:
                skip(f"лимит каскада {cfg.max_pos}")
                continue
            if self.broker.total() >= self.broker.max_total:
                skip(f"лимит позиций {self.broker.max_total}")
                continue
            if (cfg.cascade_hungry_only and self.broker.count(self.symbol, side)
                    and not s["hungry_up" if side == 1 else "hungry_dn"]):
                skip("каскад - только при «голоден»", state=s["state"])
                continue

            stop = s["last_fd"] if side == 1 else s["last_fu"]
            stop = t if stop is None else stop
            if stop is None or (lvl - stop) * side <= 0:
                skip("нет корректного стопа", stop=stop)
                continue
            units0 = self.broker.size(lvl, stop)
            fill, bps = await self.slip.estimate(self.symbol, side, units0 * lvl, price, lvl)
            dist = (fill - stop) * side
            atr = s["atr_prev"]
            if dist <= 0 or (cfg.max_risk_atr and atr and dist > cfg.max_risk_atr * atr):
                skip(f"риск {dist:.4g} > {cfg.max_risk_atr} ATR", dist=dist, atr=atr)
                continue
            units = self.broker.size(fill, stop)
            ok, why = self.broker.risk_check(self.symbol, side, units * fill, units * dist)
            if not ok:
                skip("риск-менеджер: " + why)
                continue
            tp = fill + side * cfg.tp_r * dist if cfg.tp_r > 0 else None
            ctx = {"state": s["state"], "htf": s["htf"], "ao": s["ao_prev"], "zone": s["zone_prev"]}
            try:
                pos = await self.broker.open(self.symbol, side, fill, units, stop, tp, lvl, bps, ts, ctx)
            except OrderFailed as e:
                skip(f"ордер не исполнен: {e}")
                await self.notify.send(f"❗ {self.symbol} {name} @ {_p(lvl)}: вход не выполнен - {e}")
                continue
            self._d("entry", id=pos.id, side=name, level=lvl, fill=pos.entry, stop=stop, tp=tp, units=pos.units,
                    slip_bps=bps, state=s["state"])
            await self.notify.send(
                f"🟢 {self.symbol} {name} #{pos.id} ({getattr(self.broker, 'mode', 'paper')})\n"
                f"уровень {_p(lvl)}, вход {_p(pos.entry)} (проскальз. {bps:.1f} bps)\n"
                f"стоп {_p(pos.stop)}, тейк {_p(tp)}, объём {pos.units:.6g}\n"
                f"Аллигатор: {s['state']}, HTF {s['htf']}, зона {s['zone_prev']}")
