"""Telegram-уведомления (необязательно)."""
from __future__ import annotations

import asyncio
import logging
import urllib.parse
import urllib.request

log = logging.getLogger("notify")


class Notifier:
    def __init__(self, token: str | None, chat_id: str | None):
        self.token, self.chat_id = token, chat_id
        self.enabled = bool(token and chat_id)

    async def send(self, text: str) -> None:
        log.info(text.replace("\n", " | "))
        if self.enabled:
            await asyncio.to_thread(self._post, text)

    def _post(self, text: str) -> None:
        try:
            data = urllib.parse.urlencode({"chat_id": self.chat_id, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{self.token}/sendMessage",
                                   data=data, timeout=10).read()
        except Exception as e:  # сеть не должна ронять бота
            log.warning("Telegram: %s", e)
