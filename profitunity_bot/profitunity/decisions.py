"""Структурированный лог решений (JSON Lines): почему вход выполнен или пропущен, выходы, сбои ордеров."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone


class DecisionLog:
    def __init__(self, path: str | None):
        self.path = path
        if path:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def log(self, event: str, **fields) -> None:
        if not self.path:
            return
        rec = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), "event": event, **fields}
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass                                    # лог не должен ронять торговлю
