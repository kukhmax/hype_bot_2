"""Источники данных: биржа (ccxt.pro, WebSocket + REST) и симулятор (реплей истории)."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

import pandas as pd

log = logging.getLogger("feed")


def tf_to_seconds(tf: str) -> int:
    return int(tf[:-1]) * {"m": 60, "h": 3600, "d": 86400}[tf[-1]]


# -------------------------------------------------------- проскальзывание
def walk_book(levels, qty: float):
    """VWAP исполнения рыночного ордера объёмом qty по стакану."""
    if not levels or qty <= 0:
        return None
    rem, cost = qty, 0.0
    for px, amt in levels:
        take = min(rem, amt)
        cost += take * px
        rem -= take
        if rem <= 1e-12:
            break
    if rem > 1e-12:                      # стакана не хватило - остаток по худшей цене
        cost += rem * levels[-1][0]
    return cost / qty


MIN_BARS = 60          # меньше - индикаторы (Челюсть 13+8, HTF) не посчитать


class SlippageModel:
    """Ожидаемая цена исполнения: проход по стакану (если доступен) + latency, иначе фикс. bps.
    Результат всегда не лучше цены триггера (стоп-уровня)."""

    def __init__(self, base_bps=3.0, extra_bps=1.0, use_book=True, levels=50, book_fn=None):
        self.base_bps, self.extra_bps = base_bps, extra_bps
        self.use_book, self.levels, self.book_fn = use_book, levels, book_fn

    async def estimate(self, symbol: str, direction: int, notional: float, price_now: float, trigger: float):
        est = None
        if self.use_book and self.book_fn is not None:
            try:
                book = await self.book_fn(symbol, self.levels)
                est = walk_book(book["asks" if direction > 0 else "bids"], notional / price_now)
            except Exception as e:
                log.warning("Стакан %s недоступен (%s), использую фикс. проскальзывание", symbol, e)
        if est is None:
            est = price_now * (1 + direction * self.base_bps / 1e4)
        else:
            est *= 1 + direction * self.extra_bps / 1e4
        fill = max(trigger, est) if direction > 0 else min(trigger, est)
        return fill, (fill / trigger - 1) * 1e4 * direction


# ------------------------------------------------------------ биржа (live)
class LiveFeed:
    def __init__(self, exchange_id: str, timeframe: str, use_ws: bool = True, poll_s: float = 2.0, exchange=None):
        if exchange is None:                    # данные без ключей: публичный ccxt.pro-коннект
            import ccxt.pro as ccxtpro
            exchange = getattr(ccxtpro, exchange_id)({"enableRateLimit": True})
        self.ex = exchange
        self.tf, self.tf_s = timeframe, tf_to_seconds(timeframe)
        self.use_ws, self.poll_s = use_ws, poll_s

    async def history(self, symbol: str, bars: int) -> pd.DataFrame:
        raw = await self.ex.fetch_ohlcv(symbol, self.tf, limit=min(bars, 1000))
        df = pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms")
        df = df.set_index("ts")[["open", "high", "low", "close"]]
        now = pd.Timestamp.now(tz="UTC").tz_localize(None)
        return df[df.index + pd.Timedelta(seconds=self.tf_s) <= now]      # только закрытые бары

    async def order_book(self, symbol: str, limit: int):
        return await self.ex.fetch_order_book(symbol, limit)

    async def ticks(self, symbol: str):
        last_ts, ids, fails = 0, set(), 0
        while True:
            try:
                if self.use_ws:
                    now_ms = self.ex.milliseconds()
                    for t in await self.ex.watch_trades(symbol):
                        ts, tid = t["timestamp"], t.get("id")
                        if ts < now_ms - 15_000 or ts < last_ts or (ts == last_ts and tid in ids):
                            continue
                        if ts > last_ts:
                            last_ts, ids = ts, set()
                        ids.add(tid)
                        yield datetime.fromtimestamp(ts / 1000, tz=timezone.utc), float(t["price"])
                else:
                    tk = await self.ex.fetch_ticker(symbol)
                    yield datetime.now(timezone.utc), float(tk["last"])
                    await asyncio.sleep(self.poll_s)
                fails = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fails += 1
                log.warning("%s: ошибка потока (%s), попытка %d", symbol, e, fails)
                if self.use_ws and fails >= 3:
                    log.warning("WebSocket недоступен - перехожу на REST-поллинг")
                    self.use_ws = False
                await asyncio.sleep(min(30, 2 * fails))

    async def _tick_loop(self, runner):
        async for ts, price in self.ticks(runner.symbol):
            await runner.on_tick(ts, price)

    async def _bar_loop(self, runner, bars: int, settle_s: float):
        while True:
            now = time.time()
            nxt = (now // self.tf_s + 1) * self.tf_s
            await asyncio.sleep(max(0.0, nxt - now) + settle_s)
            for attempt in range(8):
                try:
                    raw = await self.history(runner.symbol, bars)
                    if len(raw) >= MIN_BARS and (runner.last_bar_ts is None or raw.index[-1] > runner.last_bar_ts):
                        await runner.on_bar_close(raw)
                        break
                except Exception as e:
                    log.warning("%s: не удалось получить свечи (%s)", runner.symbol, e)
                await asyncio.sleep(2 + 2 * attempt)

    async def run(self, runners: dict, bars: int, settle_s: float = 3.0):
        for sym, r in list(runners.items()):
            try:
                raw = await self.history(r.symbol, bars)
            except Exception as e:
                raw = None
                log.error("%s: не удалось получить историю (%s)", sym, e)
            if raw is None or len(raw) < MIN_BARS:
                log.error("%s: истории недостаточно (%d баров, нужно >= %d) - монета ОТКЛЮЧЕНА "
                          "(на тестнете у части монет нет свечей)", sym, 0 if raw is None else len(raw), MIN_BARS)
                runners.pop(sym)
                continue
            await r.on_bar_close(raw)
        if not runners:
            raise RuntimeError("ни у одной монеты нет достаточной истории")
        log.info("Прогрев завершён, слежу за рынком: %s", ", ".join(runners))
        tasks = []
        for r in runners.values():
            tasks += [self._tick_loop(r), self._bar_loop(r, bars, settle_s)]
        await asyncio.gather(*tasks)

    async def close(self):
        await self.ex.close()


# --------------------------------------------------------------- симулятор
class SimFeed:
    """Реплей истории с синтетическими тиками внутри бара (O -> H/L -> L/H -> C).
    Нужен, чтобы проверить бота и журнал без сети."""

    def __init__(self, data: dict, warmup: int = 600, ticks_per_leg: int = 8, seed: int = 1):
        import numpy as np

        self.data, self.warmup, self.k = data, warmup, ticks_per_leg
        self.rng = np.random.default_rng(seed)

    def _path(self, row, t0, delta):
        o, h, l, c = row.open, row.high, row.low, row.close
        pts = [o, h, l, c] if self.rng.random() < 0.5 else [o, l, h, c]
        prices = []
        for a, b in zip(pts[:-1], pts[1:]):
            prices += [a + (b - a) * (j + 1) / self.k for j in range(self.k)]
        m = len(prices)
        for j, px in enumerate(prices):
            ts = (t0 + delta * ((j + 1) / m)).to_pydatetime().replace(tzinfo=timezone.utc)
            yield ts, float(px)

    async def run(self, runners: dict, bars: int, **_):
        idx = next(iter(self.data.values())).index
        delta = idx[1] - idx[0]
        for sym, r in runners.items():
            await r.on_bar_close(self.data[sym].iloc[:self.warmup])
        for t in range(self.warmup, len(idx)):
            for sym, r in runners.items():
                df = self.data[sym]
                for ts, px in self._path(df.iloc[t], idx[t], delta):
                    await r.on_tick(ts, px)
                await r.on_bar_close(df.iloc[max(0, t + 1 - bars):t + 1])

    async def close(self):
        pass
