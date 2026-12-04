"""Контроль «живости»: нет тиков / не пришло закрытие бара / аварийные состояния -> алерт в Telegram."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger("watchdog")


class Watchdog:
    def __init__(self, runners: dict, notifier, tf_s: int, stale_s: float = 180.0, bar_grace_s: float = 90.0,
                 interval_s: float = 15.0, clock=time.time):
        self.runners, self.notify, self.tf_s = runners, notifier, tf_s
        self.stale_s, self.bar_grace_s, self.interval_s, self.clock = stale_s, bar_grace_s, interval_s, clock
        self._alerted: set[tuple[str, str]] = set()
        self.started = clock()

    def check(self, now: float | None = None) -> list[str]:
        """Возвращает новые сообщения (дубли не повторяются, при восстановлении - сообщение об этом)."""
        now = self.clock() if now is None else now
        out = []
        for sym, r in self.runners.items():
            last_tick = r.last_tick_at or self.started
            last_bar = r.last_bar_at or self.started
            has_pos = bool(r.broker.positions_of(sym))
            for kind, bad, text in (
                ("tick", now - last_tick > self.stale_s,
                 f"⚠️ {sym}: нет тиков {now - last_tick:.0f} c" + (" при ОТКРЫТОЙ позиции (стоп на бирже защищает)" if has_pos else "")),
                ("bar", now - last_bar > self.tf_s + self.bar_grace_s,
                 f"⚠️ {sym}: нет закрытия бара {now - last_bar:.0f} c (ТФ {self.tf_s} c)"),
            ):
                key = (sym, kind)
                if bad and key not in self._alerted:
                    self._alerted.add(key)
                    out.append(text)
                elif not bad and key in self._alerted:
                    self._alerted.discard(key)
                    out.append(f"✅ {sym}: {'тики' if kind == 'tick' else 'бары'} восстановлены")
        return out

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.interval_s)
            try:
                for m in self.check():
                    await self.notify.send(m)
            except Exception:
                log.exception("watchdog")
