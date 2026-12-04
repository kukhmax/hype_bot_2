"""Бумажный брокер: позиции, комиссии, капитал, сохранение состояния."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

import numpy as np

log = logging.getLogger("paper")
FMT = "%Y-%m-%d %H:%M:%S"


def fmt_ts(ts) -> str:
    return ts.astimezone(timezone.utc).strftime(FMT) if ts.tzinfo else ts.strftime(FMT)


@dataclass
class Position:
    id: int
    symbol: str
    side: int                   # +1 long / -1 short
    entry: float
    units: float
    stop: float
    tp: float | None
    initial_stop: float
    risk_cash: float
    open_ts: str
    level: float
    slip_in_bps: float
    fee_in: float
    ctx: dict = field(default_factory=dict)


class PaperBroker:
    mode = "paper"

    def __init__(self, paper: dict, journal, state_path: str, config_hash: str = ""):
        self.config_hash = config_hash
        self.equity0 = float(paper["equity"])
        self.risk_pct = float(paper["risk_pct"])
        self.max_lev = float(paper["max_lev"])
        self.max_total = int(paper["max_total_positions"])
        self.fee_taker = float(paper["fee_taker"])
        self.fee_maker = float(paper["fee_maker"])
        self.journal, self.state_path = journal, state_path
        self.equity = self.equity0
        self.positions: list[Position] = []
        self.next_id = 1
        self.used: dict[str, float] = {}      # уже отработанные уровни: "SYMBOL|side" -> уровень
        self.marks: dict[str, float] = {}     # последние цены
        self._load()

    # ---- состояние
    def _load(self) -> None:
        if not os.path.exists(self.state_path):
            return
        with open(self.state_path, encoding="utf-8") as f:
            s = json.load(f)
        saved = s.get("mode", "paper")
        if saved != self.mode:
            raise RuntimeError(f"{self.state_path}: состояние режима '{saved}', а бот запущен в '{self.mode}'. "
                               "Используйте отдельный каталог данных для каждого режима.")
        self.equity, self.next_id, self.used = s["equity"], s["next_id"], s.get("used", {})
        self.positions = [Position(**p) for p in s["positions"]]
        log.info("Состояние восстановлено: капитал %.2f, открытых позиций %d", self.equity, len(self.positions))

    def save(self) -> None:
        s = {"mode": self.mode, "config_hash": self.config_hash, "equity": self.equity,
             "next_id": self.next_id, "used": self.used,
             "positions": [asdict(p) for p in self.positions]}
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_path)

    # ---- запросы
    def positions_of(self, symbol: str):
        return [p for p in self.positions if p.symbol == symbol]

    def count(self, symbol: str, side: int) -> int:
        return sum(1 for p in self.positions if p.symbol == symbol and p.side == side)

    def total(self) -> int:
        return len(self.positions)

    def size(self, fill: float, stop: float) -> float:
        dist = abs(fill - stop)
        return min(self.equity * self.risk_pct / dist, self.equity * self.max_lev / fill)

    # ---- действия
    async def init(self) -> None:
        """Бумажному брокеру внешние подключения не нужны (нужно для единого интерфейса)."""

    async def open(self, symbol, side, fill, units, stop, tp, level, slip_bps, ts, ctx) -> Position:
        p = Position(self.next_id, symbol, side, fill, units, stop, tp, stop,
                     units * abs(fill - stop), fmt_ts(ts), level, round(slip_bps, 2),
                     self.fee_taker * units * fill, ctx)
        self.next_id += 1
        self.positions.append(p)
        self.save()
        self.journal.refresh(self.positions, self.marks, self.equity0)
        return p

    async def trail(self, symbol: str, close: float, fu_new, fd_new) -> bool:
        """Фрактальная лестница: стоп подтягивается к новому противоположному фракталу."""
        changed = False
        for p in self.positions_of(symbol):
            if p.side == 1 and fd_new is not None and p.stop < fd_new < close:
                p.stop, changed = fd_new, True
            elif p.side == -1 and fu_new is not None and close < fu_new < p.stop:
                p.stop, changed = fu_new, True
        if changed:
            self.save()
            self.journal.refresh(self.positions, self.marks, self.equity0)
        return changed

    async def close(self, p: Position, fill: float, ts, reason: str, slip_bps: float, maker: bool = False) -> dict:
        fee_out = (self.fee_maker if maker else self.fee_taker) * p.units * fill
        return self._finalize(p, fill, fee_out, ts, reason, slip_bps)

    def _finalize(self, p: Position, fill: float, fee_out: float, ts, reason: str, slip_bps: float) -> dict:
        fees = p.fee_in + fee_out
        pnl = p.side * p.units * (fill - p.entry) - fees
        self.equity += pnl
        if reason == "stop" and p.stop != p.initial_stop:
            reason = "trailing_stop"
        hold = (datetime.strptime(fmt_ts(ts), FMT) - datetime.strptime(p.open_ts, FMT)).total_seconds() / 3600
        notional = p.units * p.entry
        trade = {
            "id": p.id, "symbol": p.symbol, "side": "LONG" if p.side == 1 else "SHORT",
            "state": p.ctx.get("state"), "open_ts": p.open_ts, "close_ts": fmt_ts(ts),
            "hold_h": round(hold, 2), "level": p.level, "entry": p.entry, "slip_in_bps": p.slip_in_bps,
            "initial_stop": p.initial_stop, "take_profit": p.tp, "exit": fill,
            "slip_out_bps": round(slip_bps, 2), "reason": reason, "units": p.units,
            "notional": round(notional, 2), "fees": round(fees, 4), "pnl": round(pnl, 4),
            "pnl_pct": round(pnl / notional * 100, 3), "R": round(pnl / p.risk_cash, 3),
            "equity_after": round(self.equity, 2), "htf": p.ctx.get("htf"),
            "ao": p.ctx.get("ao"), "zone": p.ctx.get("zone"),
        }
        self.positions.remove(p)
        self.save()
        self.journal.record(trade, self.positions, self.marks, self.equity0)
        return trade
