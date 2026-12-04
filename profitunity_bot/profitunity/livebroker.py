"""Реальный брокер Hyperliquid (ccxt.pro): рыночные входы, ЗАЩИТНЫЕ СТОПЫ НА БИРЖЕ, сверка с биржей.

Безопасность (закрывает B1-B4, S1-S3 из PLAN_LIVE.md):
  * после каждого входа сразу выставляется стоп-ордер (trigger market, reduceOnly); не выставился - позиция
    аварийно закрывается;
  * фрактальная лестница переставляет стоп НА БИРЖЕ (сначала новый, потом отмена старого);
  * исполнение ордера проверяется по ответу биржи и по позиции; нулевое заполнение = позиции нет;
  * reconcile() сверяет позиции/ордера/капитал с биржей: закрытые биржей позиции учитываются, чужие -
    блокируют символ, пропавшие стопы выставляются заново;
  * изолированная маржа, проверка минимального ордера, ограничение проскальзывания.
Тейк и выход по линии исполняет сам бот рыночным ордером (reduceOnly).
"""
from __future__ import annotations

import asyncio
import logging

from .paper import OrderFailed, PaperBroker, Position, fmt_ts

log = logging.getLogger("live")
TERMINAL_BAD = ("canceled", "cancelled", "rejected", "expired")


class LiveBroker(PaperBroker):
    def __init__(self, paper: dict, journal, state_path: str, ex, leverage: float | None = None,
                 config_hash: str = "", risk=None, *, testnet: bool = False, margin_mode: str = "isolated",
                 max_slippage: float = 0.003, stop_slippage: float = 0.03, min_notional: float = 10.0,
                 orphan_policy: str = "alert", sleep=asyncio.sleep):
        if margin_mode == "isolated" and not leverage:
            raise ValueError("isolated-маржа требует execution.leverage > 0")
        self.mode = "testnet" if testnet else "live"      # до super(): проверка режима в state.json
        super().__init__(paper, journal, state_path, config_hash, risk)
        self.ex = ex
        self.leverage = int(leverage) if leverage else None
        self.margin_mode, self.max_slippage, self.stop_slippage = margin_mode, max_slippage, stop_slippage
        self.min_notional, self.orphan_policy, self._sleep = min_notional, orphan_policy, sleep
        self._ready: set[str] = set()

    # ------------------------------------------------------------------ утилиты
    @staticmethod
    def _signed(q: dict) -> float:
        sz = float(q.get("contracts") or 0)
        return sz if q.get("side") == "long" else -sz

    @staticmethod
    def _account_value(bal: dict) -> float | None:
        try:
            return float(bal["info"]["marginSummary"]["accountValue"])
        except (KeyError, TypeError, ValueError):
            u = bal.get("USDC") or {}
            return float(u["total"]) if u.get("total") is not None else None

    def _ref_price(self, symbol: str, fallback: float) -> float:
        return float(self.marks.get(symbol) or fallback)

    async def _exch_size(self, symbol: str) -> float:
        return sum(self._signed(q) for q in await self.ex.fetch_positions([symbol]) if q.get("symbol") == symbol)

    @staticmethod
    def _parse_fill(o: dict, ref: float):
        filled = float(o.get("filled") or 0)
        px = o.get("average") or o.get("price")
        fee = o.get("fee") or {}
        cost = fee.get("cost") if isinstance(fee, dict) else None
        return filled, float(px) if px else ref, (float(cost) if cost is not None else None)

    async def _retry(self, fn, tries: int = 3, base: float = 0.5):
        for k in range(tries):
            try:
                return await fn()
            except Exception:
                if k == tries - 1:
                    raise
                await self._sleep(base * 2 ** k)

    # ------------------------------------------------------------------ старт / капитал
    async def init(self) -> None:
        await self.ex.load_markets()
        await self.sync_equity()
        for m in await self.reconcile():
            log.warning("reconcile при старте: %s", m)
            self.alerts.append(m)

    async def sync_equity(self) -> None:
        """Капитал с биржи (accountValue) минус нереализованный PnL по нашим позициям = реализованный капитал."""
        try:
            val = self._account_value(await self.ex.fetch_balance())
        except Exception as e:
            log.warning("Не удалось получить баланс (%s), капитал %.2f", e, self.equity)
            return
        if val is None:
            return
        unreal = sum(p.side * p.units * (self.marks.get(p.symbol, p.entry) - p.entry) for p in self.positions)
        self.equity = val - unreal
        log.info("Капитал с биржи: %.2f", val)

    async def _prepare(self, symbol: str) -> None:
        if symbol in self._ready:
            return
        try:
            await self.ex.set_leverage(self.leverage, symbol, {"marginMode": self.margin_mode})
        except Exception as e:
            raise OrderFailed(f"не удалось задать {self.margin_mode}-маржу/плечо {self.leverage}x: {e}")
        self._ready.add(symbol)

    # ------------------------------------------------------------------ ордера
    async def _market(self, symbol: str, side: int, amount: float, ref: float, reduce_only: bool) -> dict:
        params = {"slippage": self.max_slippage}
        if reduce_only:
            params["reduceOnly"] = True
        o = await self.ex.create_order(symbol, "market", "buy" if side == 1 else "sell", amount, ref, params)
        if o.get("filled") is None or o.get("status") in (None, "open"):
            try:
                o = await self.ex.fetch_order(o["id"], symbol)
            except Exception as e:
                log.warning("%s: не удалось уточнить ордер %s (%s)", symbol, o.get("id"), e)
        return o

    async def _place_stop(self, p: Position) -> str:
        amt = float(self.ex.amount_to_precision(p.symbol, p.units))
        o = await self._retry(lambda: self.ex.create_order(
            p.symbol, "market", "sell" if p.side == 1 else "buy", amt, p.stop,
            {"stopLossPrice": p.stop, "reduceOnly": True, "slippage": self.stop_slippage}))
        return str(o["id"])

    async def _cancel(self, symbol: str, oid: str | None) -> None:
        if not oid:
            return
        try:
            await self.ex.cancel_order(oid, symbol)
        except Exception as e:                      # уже исполнен/отменён - не ошибка
            log.info("%s: отмена %s: %s", symbol, oid, e)

    async def _on_stop_moved(self, p: Position) -> None:
        """Фрактальная лестница на бирже: сначала новый стоп, потом отмена старого (нет «окна без защиты»)."""
        old = p.stop_oid
        try:
            p.stop_oid = await self._place_stop(p)
        except Exception as e:
            p.stop_oid = old                        # остаётся прежний стоп - защита не хуже; reconcile переставит
            self.alerts.append(f"⚠️ {p.symbol} #{p.id}: не удалось переставить стоп на {p.stop:.6g}: {e}")
            return
        if old and old != p.stop_oid:
            await self._cancel(p.symbol, old)

    async def _stop_status(self, p: Position):
        """('filled', цена) | ('open', None) | ('gone', None) | ('unknown', None)."""
        if not p.stop_oid:
            return "unknown", None
        try:
            o = await self.ex.fetch_order(p.stop_oid, p.symbol)
        except Exception:
            return "unknown", None
        st = o.get("status")
        if st == "closed" and float(o.get("filled") or 0) > 0:
            px = o.get("average") or o.get("price")
            if not px:
                px = await self._vwap(p.symbol, p.stop_oid)
            return "filled", float(px) if px else p.stop
        if st in TERMINAL_BAD:
            return "gone", None
        return ("open", None) if st == "open" else ("unknown", None)

    async def _vwap(self, symbol: str, oid: str):
        try:
            tr = [t for t in await self.ex.fetch_my_trades(symbol, limit=50) if str(t.get("order")) == str(oid)]
            q = sum(float(t["amount"]) for t in tr)
            return sum(float(t["amount"]) * float(t["price"]) for t in tr) / q if q else None
        except Exception:
            return None

    # ------------------------------------------------------------------ вход
    async def open(self, symbol, side, fill, units, stop, tp, level, slip_bps, ts, ctx) -> Position:
        await self._prepare(symbol)
        units = float(self.ex.amount_to_precision(symbol, units))
        ref = self._ref_price(symbol, fill)
        if units <= 0 or units * ref < self.min_notional:
            raise OrderFailed(f"объём {units} (~{units * ref:.2f}$) меньше минимального ордера {self.min_notional}$")
        try:
            before = await self._exch_size(symbol)
        except Exception as e:
            raise OrderFailed(f"не удалось прочитать позицию перед входом: {e}")
        o: dict = {}
        try:
            o = await self._market(symbol, side, units, ref, False)
            filled, real_fill, fee_in = self._parse_fill(o, ref)
            if o.get("status") in TERMINAL_BAD and filled <= 0:
                raise OrderFailed(f"ордер {o.get('status')}")
        except OrderFailed:
            raise
        except Exception as e:                      # исход неизвестен (таймаут и т.п.) - проверяем по позиции
            try:
                after = await self._exch_size(symbol)
            except Exception as e2:
                self.blocked[symbol] = "исход входного ордера неизвестен"
                raise OrderFailed(f"исход ордера неизвестен ({e}; {e2}), символ заблокирован")
            delta = (after - before) * side
            if delta < 0.5 * units:
                raise OrderFailed(f"ордер не прошёл: {e}")
            filled, real_fill, fee_in = delta, ref, None
            self.alerts.append(f"⚠️ {symbol}: ответ на вход потерян ({e}), по позиции открыто {delta:.6g}")
        if filled <= 0:
            raise OrderFailed("ордер не исполнен (IOC без заполнения)")

        p = Position(self.next_id, symbol, side, real_fill, filled, stop, tp, stop,
                     filled * abs(real_fill - stop), fmt_ts(ts), level, round(slip_bps, 2),
                     fee_in if fee_in is not None else self.fee_taker * filled * real_fill, dict(ctx or {}))
        self.next_id += 1
        self.positions.append(p)
        self.save()
        log.info("%s: открыта %s %.6g @ %.6g (ордер %s)", symbol, "LONG" if side == 1 else "SHORT",
                 filled, real_fill, o.get("id"))

        try:
            if (real_fill - stop) * side <= 0:
                raise OrderFailed("цена входа уже за стопом")
            p.stop_oid = await self._place_stop(p)
            self.save()
        except Exception as e:
            log.error("%s #%d: стоп не выставлен: %s", symbol, p.id, e)
            try:                                    # без защиты не держим: аварийное закрытие
                co = await self._market(symbol, -side, filled, self._ref_price(symbol, real_fill), True)
                cf, cpx, cfee = self._parse_fill(co, real_fill)
                self._finalize(p, cpx, cfee if cfee is not None else self.fee_taker * filled * cpx,
                               ts, "emergency_no_stop", 0.0)
                raise OrderFailed(f"защитный стоп не выставлен ({e}), позиция закрыта")
            except OrderFailed:
                raise
            except Exception as e2:                 # самое плохое: позиция есть, стопа нет
                self.alerts.append(f"🚨 {symbol} #{p.id}: НЕТ СТОПА и не удалось закрыть ({e}; {e2}). Проверьте позицию вручную!")
                self.blocked[symbol] = "позиция без стопа"
        self.journal.refresh(self.positions, self.marks, self.equity0)
        return p

    # ------------------------------------------------------------------ выход
    async def close(self, p: Position, fill, ts, reason, slip_bps, maker=False) -> dict:
        sym = p.symbol
        st, px = await self._stop_status(p)
        if st == "filled":                          # биржевой стоп уже сработал
            return self._finalize(p, px, self.fee_taker * p.units * px, ts, "stop", slip_bps)
        if st in ("open", "unknown"):
            await self._cancel(sym, p.stop_oid)     # снимаем стоп, чтобы не было двойного закрытия
        size = abs(await self._exch_size(sym))
        others = sum(q.units for q in self.positions_of(sym) if q is not p and q.side == p.side)
        closable = min(p.units, max(0.0, size - others))
        if closable <= 1e-12:                       # биржа уже закрыла позицию (стоп сработал между проверками)
            st2, px2 = await self._stop_status(p)
            if st2 == "filled":
                return self._finalize(p, px2, self.fee_taker * p.units * px2, ts, "stop", slip_bps)
            px = self._ref_price(sym, fill)
            self.alerts.append(f"⚠️ {sym} #{p.id}: на бирже позиции нет, учтена закрытой по {px:.6g} (оценка)")
            return self._finalize(p, px, self.fee_taker * p.units * px, ts, "exchange_closed", slip_bps)
        try:
            o = await self._market(sym, -p.side, closable, self._ref_price(sym, fill), True)
            filled, real_fill, fee_out = self._parse_fill(o, fill)
            if filled <= 0:
                raise OrderFailed(f"ордер на закрытие не исполнен ({o.get('status')})")
        except Exception:
            try:                                    # закрыть не удалось - возвращаем защиту
                p.stop_oid = await self._place_stop(p)
            except Exception as e2:
                self.alerts.append(f"🚨 {sym} #{p.id}: закрытие не удалось и стоп не восстановлен: {e2}")
            raise
        if fee_out is None:
            fee_out = self.fee_taker * closable * real_fill
        log.info("%s: закрыта #%d (%s) %.6g @ %.6g (ордер %s)", sym, p.id, reason, closable, real_fill, o.get("id"))
        return self._finalize(p, real_fill, fee_out, ts, reason, slip_bps)

    # ------------------------------------------------------------------ сверка с биржей
    async def reconcile(self) -> list[str]:
        """Сверка позиций, стоп-ордеров и капитала с биржей. Возвращает сообщения для алертов."""
        from datetime import datetime, timezone
        msgs: list[str] = []
        now = datetime.now(timezone.utc)
        exch: dict[str, float] = {}
        for q in await self.ex.fetch_positions():
            sz = self._signed(q)
            if sz:
                exch[q["symbol"]] = exch.get(q["symbol"], 0.0) + sz
        orders = {str(o["id"]): o for o in await self.ex.fetch_open_orders()}

        for sym in sorted({p.symbol for p in self.positions} | set(exch)):
            mine = self.positions_of(sym)
            expected = sum(p.side * p.units for p in mine)
            actual = exch.get(sym, 0.0)
            tol = max(1e-9, 1e-4 * max(abs(expected), abs(actual)))

            if mine and abs(actual) <= tol:                       # биржа закрыла всё
                for p in list(mine):
                    st, px = await self._stop_status(p)
                    price = px if st == "filled" else self.marks.get(sym, p.stop)
                    self._finalize(p, price, self.fee_taker * p.units * price, now, "exchange_closed", 0.0)
                msgs.append(f"⚠️ {sym}: на бирже позиции нет, в боте было {len(mine)} - закрыты по "
                            f"{'стопу' if st == 'filled' else 'оценке'}")
                self.blocked.pop(sym, None)
                continue

            if abs(actual - expected) > tol:                      # частичное расхождение
                for p in list(mine):
                    st, px = await self._stop_status(p)
                    if st == "filled":
                        self._finalize(p, px, self.fee_taker * p.units * px, now, "stop", 0.0)
                mine = self.positions_of(sym)
                expected = sum(p.side * p.units for p in mine)
                if abs(actual - expected) > tol:
                    if not mine and self.orphan_policy == "close":
                        await self._market(sym, -1 if actual > 0 else 1, abs(actual),
                                           self._ref_price(sym, 0.0) or 1.0, True)
                        msgs.append(f"⚠️ {sym}: чужая позиция {actual:+.6g} закрыта (orphan_policy=close)")
                        self.blocked.pop(sym, None)
                    else:
                        self.blocked[sym] = f"reconcile: на бирже {actual:+.6g}, в боте {expected:+.6g}"
                        msgs.append(f"🚨 {sym}: расхождение позиций - на бирже {actual:+.6g}, в боте {expected:+.6g}. "
                                    "Входы по символу заблокированы, проверьте вручную")
                    continue
            elif sym in self.blocked and str(self.blocked[sym]).startswith("reconcile"):
                del self.blocked[sym]
                msgs.append(f"🟢 {sym}: расхождение устранено")

            for p in self.positions_of(sym):                      # защита: у каждой позиции должен быть стоп
                o = orders.get(str(p.stop_oid)) if p.stop_oid else None
                trig = None if o is None else (o.get("triggerPrice") or o.get("stopPrice"))
                if o is None:
                    try:
                        p.stop_oid = await self._place_stop(p)
                        msgs.append(f"⚠️ {sym} #{p.id}: стоп-ордера не было - выставлен заново @ {p.stop:.6g}")
                    except Exception as e:
                        msgs.append(f"🚨 {sym} #{p.id}: НЕТ СТОПА, выставить не удалось: {e}")
                elif trig is not None and abs(float(trig) - p.stop) > 1e-9 * max(1.0, p.stop) + 1e-12 \
                        and abs(float(trig) / p.stop - 1) > 1e-4:
                    await self._on_stop_moved(p)
                    msgs.append(f"⚠️ {sym} #{p.id}: стоп на бирже {trig} != {p.stop:.6g} - переставлен")
        await self.sync_equity()
        if self.risk is not None:
            self.alerts += self.risk.update_equity(self.account_equity(), now)
        self.save()
        self.journal.refresh(self.positions, self.marks, self.equity0)
        return msgs
