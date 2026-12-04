"""Управление ботом из Telegram: /status /positions /halt /resume /flat /help.

Принимаются только сообщения из TELEGRAM_CHAT_ID. Остальные игнорируются молча.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger("control")
HELP = ("/status - капитал, режим, остановки\n/positions - открытые позиции\n/halt - остановить новые входы\n"
        "/resume - снять ручную остановку (/resume confirm - снять и лимит просадки/серию убытков)\n"
        "/flat - закрыть все позиции и остановить входы")


class Controller:
    def __init__(self, broker, risk, runners: dict, notifier, token: str | None, chat_id: str | None,
                 fetch_updates=None, poll_s: float = 2.0):
        self.broker, self.risk, self.runners, self.notify = broker, risk, runners, notifier
        self.token, self.chat_id, self.poll_s = token, str(chat_id) if chat_id else None, poll_s
        self._fetch = fetch_updates or self._http_updates
        self.offset = 0

    # ------------------------------------------------------------ команды
    async def handle(self, text: str, chat_id) -> str | None:
        if self.chat_id is None or str(chat_id) != self.chat_id:
            return None                                       # чужой чат - игнор
        parts = (text or "").strip().split()
        if not parts or not parts[0].startswith("/"):
            return None
        cmd, args = parts[0].split("@")[0].lower(), [a.lower() for a in parts[1:]]
        b = self.broker
        if cmd == "/status":
            return (f"режим {b.mode}, капитал {b.equity:.2f}, позиций {len(b.positions)}\n"
                    + ("🛑 " + self.risk.reason() if self.risk.halted else "🟢 торговля разрешена")
                    + f"\nпик {self.risk.peak:.2f}, серия убытков {self.risk.consec}")
        if cmd == "/positions":
            if not b.positions:
                return "позиций нет"
            return "\n".join(f"#{p.id} {p.symbol} {'LONG' if p.side == 1 else 'SHORT'} {p.units:.6g} @ {p.entry:.6g}, "
                             f"стоп {p.stop:.6g}" for p in b.positions)
        if cmd == "/halt":
            self.risk.halt("ручная остановка (/halt)", "manual")
            b.save()
            return "🛑 новые входы остановлены. Открытые позиции сопровождаются."
        if cmd == "/resume":
            res = self.risk.resume(confirm="confirm" in args)
            b.save()
            return "🟢 остановки сняты" if res == "ok" else res
        if cmd == "/flat":
            self.risk.halt("ручное закрытие (/flat)", "manual")
            n = 0
            for r in self.runners.values():
                n += await r.flatten("manual_flat")
            b.save()
            return f"🛑 закрыто позиций: {n}, входы остановлены"
        if cmd in ("/help", "/start"):
            return HELP
        return None

    # ------------------------------------------------------------ опрос Telegram
    def _http_updates(self, offset: int) -> list[dict]:
        q = urllib.parse.urlencode({"offset": offset, "timeout": 20})
        with urllib.request.urlopen(f"https://api.telegram.org/bot{self.token}/getUpdates?{q}", timeout=30) as r:
            return json.loads(r.read()).get("result", [])

    async def poll_once(self) -> int:
        updates = await asyncio.to_thread(self._fetch, self.offset)
        n = 0
        for u in updates:
            self.offset = max(self.offset, u["update_id"] + 1)
            m = u.get("message") or {}
            reply = await self.handle(m.get("text", ""), (m.get("chat") or {}).get("id"))
            if reply:
                n += 1
                await self.notify.send(reply)
        return n

    async def run(self) -> None:
        if not (self.token and self.chat_id):
            return
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Telegram getUpdates: %s", e)
                await asyncio.sleep(10)
            await asyncio.sleep(self.poll_s)
