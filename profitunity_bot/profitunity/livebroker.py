"""Реальный брокер Hyperliquid: рыночные входы/выходы через ccxt.pro.

Наследует PaperBroker (учёт позиций, комиссии, капитал, журнал) и переопределяет
только сетевые методы open()/close(). Стоп, тейк и выход по линии отрабатывает
сам бот на тиках (логика Runner), поэтому на бирже выставляются исключительно
рыночные ордера:

  * вход  - market без reduceOnly;
  * выход - market с reduceOnly (безопасно: не переворачивает позицию).

ВАЖНО: у Hyperliquid market-ордер требует параметр price (защита от
проскальзывания) - передаём последнюю известную цену. Так как защитные ордера
на бирже не выставляются, при остановке бота открытые позиции остаются без
стоп-защиты.
"""
from __future__ import annotations

import logging

from .paper import PaperBroker, Position, fmt_ts

log = logging.getLogger("live")


class LiveBroker(PaperBroker):
    mode = "live"

    def __init__(self, paper: dict, journal, state_path: str, ex, leverage: float | None = None,
                 config_hash: str = ""):
        super().__init__(paper, journal, state_path, config_hash)
        self.ex = ex
        self.leverage = float(leverage) if leverage else None
        self._ready: set[str] = set()

    # ------------------------------------------------------------------ старт
    async def init(self) -> None:
        await self.ex.load_markets()
        try:
            bal = await self.ex.fetch_balance()
            usdc = bal.get("USDC") or {}
            if usdc.get("total") is not None:
                self.equity = float(usdc["total"])
                log.info("Капитал с биржи: %.2f USDC", self.equity)
        except Exception as e:
            log.warning("Не удалось получить баланс (%s), капитал %.2f", e, self.equity)

    async def _prepare(self, symbol: str) -> None:
        if symbol in self._ready:
            return
        if self.leverage:
            try:
                await self.ex.set_leverage(self.leverage, symbol)
            except Exception as e:
                log.warning("%s: не удалось задать плечо %s (%s)", symbol, self.leverage, e)
        self._ready.add(symbol)

    def _ref_price(self, symbol: str, fallback: float) -> float:
        return float(self.marks.get(symbol) or fallback)

    @staticmethod
    def _fill_from_order(o: dict, ref: float) -> tuple[float, float | None, float | None]:
        fill = float(o.get("average") or o.get("price") or ref)
        filled = float(o.get("filled") or 0) or None
        fee = o.get("fee") or {}
        cost = fee.get("cost") if isinstance(fee, dict) else None
        return fill, filled, (float(cost) if cost is not None else None)

    # ------------------------------------------------------------------ вход
    async def open(self, symbol, side, fill, units, stop, tp, level, slip_bps, ts, ctx) -> Position:
        await self._prepare(symbol)
        units = float(self.ex.amount_to_precision(symbol, units))
        if units <= 0:
            raise ValueError(f"{symbol}: объём после округления точности = 0")
        ref = self._ref_price(symbol, fill)
        o = await self.ex.create_order(symbol, "market", "buy" if side == 1 else "sell", units, ref)
        real_fill, filled, fee_in = self._fill_from_order(o, ref)
        filled = filled or units
        p = Position(self.next_id, symbol, side, real_fill, filled, stop, tp, stop,
                     filled * abs(real_fill - stop), fmt_ts(ts), level, round(slip_bps, 2),
                     fee_in if fee_in is not None else self.fee_taker * filled * real_fill, dict(ctx or {}))
        self.next_id += 1
        self.positions.append(p)
        self.save()
        self.journal.refresh(self.positions, self.marks, self.equity0)
        log.info("%s: открыта %s %.6g @ %.6g (ордер %s)", symbol,
                 "LONG" if side == 1 else "SHORT", filled, real_fill, o.get("id"))
        return p

    # ------------------------------------------------------------------ выход
    async def close(self, p: Position, fill, ts, reason, slip_bps, maker=False) -> dict:
        ref = self._ref_price(p.symbol, fill)
        o = await self.ex.create_order(p.symbol, "market", "sell" if p.side == 1 else "buy",
                                       p.units, ref, {"reduceOnly": True})
        real_fill, _, fee_out = self._fill_from_order(o, ref)
        if fee_out is None:
            fee_out = self.fee_taker * p.units * real_fill
        log.info("%s: закрыта #%d (%s) %.6g @ %.6g (ордер %s)", p.symbol, p.id, reason,
                 p.units, real_fill, o.get("id"))
        return self._finalize(p, real_fill, fee_out, ts, reason, slip_bps)
