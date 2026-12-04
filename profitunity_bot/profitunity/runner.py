"""Логика по одному символу: сигналы на закрытии бара + исполнение на тиках."""
from __future__ import annotations

import logging

import pandas as pd

from .core import Cfg
from .live import snapshot

log = logging.getLogger("runner")


def _p(x) -> str:
    return "-" if x is None else f"{x:.6g}"


class Runner:
    def __init__(self, symbol, cfg: Cfg, broker, slip, notifier, htf_rule, tf_s, notify_setups=False):
        self.symbol, self.cfg, self.broker, self.slip, self.notify = symbol, cfg, broker, slip, notifier
        self.htf_rule, self.tf_s, self.notify_setups = htf_rule, tf_s, notify_setups
        self.snap = None
        self.last_bar_ts = None
        self.busy = False
        self.line_exit = {1: False, -1: False}
        self._setup_sent: dict[int, float] = {}

    # ------------------------------------------------------- закрытие бара
    async def on_bar_close(self, raw: pd.DataFrame) -> None:
        self.snap = snapshot(raw, self.cfg, self.htf_rule, pd.Timedelta(seconds=self.tf_s))
        self.last_bar_ts = raw.index[-1]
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
        if self.busy or self.snap is None:
            return
        self.busy = True
        try:
            await self._exits(ts, price)
            await self._entries(ts, price)
        except Exception:
            log.exception("%s: ошибка обработки тика", self.symbol)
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

    async def _close(self, p, price, ts, reason, trigger) -> None:
        if reason == "tp":                          # лимитный ордер: без проскальзывания, комиссия maker
            fill, bps = trigger, 0.0
        else:                                       # рыночное исполнение: стакан + проскальзывание
            fill, bps = await self.slip.estimate(self.symbol, -p.side, p.units * price, price, trigger)
        t = await self.broker.close(p, fill, ts, reason, bps, maker=(reason == "tp"))
        icon = "✅" if t["pnl"] > 0 else "❌"
        await self.notify.send(
            f"{icon} {self.symbol} {t['side']} закрыта ({t['reason']})\n"
            f"вход {_p(t['entry'])} → выход {_p(t['exit'])}, проскальз. {t['slip_out_bps']} bps\n"
            f"PnL {t['pnl']:+.2f}$ ({t['R']:+.2f}R), капитал {t['equity_after']}$")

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

            t = s["teeth"]
            valid = (not cfg.teeth_filter) or (t is not None and ((lvl > t) if side == 1 else (lvl < t)))
            if not (valid and (s["ok_up"] if side == 1 else s["ok_dn"])):
                continue
            if (self.broker.count(self.symbol, -side) or self.broker.count(self.symbol, side) >= cfg.max_pos
                    or self.broker.total() >= self.broker.max_total):
                continue

            if (cfg.cascade_hungry_only and self.broker.count(self.symbol, side)
                    and not s["hungry_up" if side == 1 else "hungry_dn"]):
                continue                            # каскад - только при «голоден»

            stop = s["last_fd"] if side == 1 else s["last_fu"]
            stop = t if stop is None else stop
            if stop is None or (lvl - stop) * side <= 0:
                continue
            units0 = self.broker.size(lvl, stop)
            fill, bps = await self.slip.estimate(self.symbol, side, units0 * lvl, price, lvl)
            dist = (fill - stop) * side
            atr = s["atr_prev"]
            if dist <= 0 or (cfg.max_risk_atr and atr and dist > cfg.max_risk_atr * atr):
                log.info("%s: вход пропущен (риск %.4g > %.1f ATR)", self.symbol, dist, cfg.max_risk_atr)
                continue
            units = self.broker.size(fill, stop)
            tp = fill + side * cfg.tp_r * dist if cfg.tp_r > 0 else None
            ctx = {"state": s["state"], "htf": s["htf"], "ao": s["ao_prev"], "zone": s["zone_prev"]}
            pos = await self.broker.open(self.symbol, side, fill, units, stop, tp, lvl, bps, ts, ctx)
            await self.notify.send(
                f"🟢 {self.symbol} {'LONG' if side == 1 else 'SHORT'} #{pos.id} ({getattr(self.broker, 'mode', 'paper')})\n"
                f"уровень {_p(lvl)}, вход {_p(fill)} (проскальз. {bps:.1f} bps)\n"
                f"стоп {_p(stop)}, тейк {_p(tp)}, объём {units:.6g}\n"
                f"Аллигатор: {s['state']}, HTF {s['htf']}, зона {s['zone_prev']}")
