"""Риск-менеджер: общие для paper и live ограничения на входы + аварийные остановки.

Через него проходит каждый вход. Выходы и защитные стопы он НЕ блокирует.
Состояние (пик капитала, дневной старт, серия убытков, остановка) сохраняется в state.json брокера.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class RiskCfg:
    max_account_lev: float = 3.0        # суммарный номинал позиций / капитал
    max_open_risk_pct: float = 0.03     # суммарный риск открытых позиций (до стопа) / капитал
    max_positions: int = 6              # всего позиций
    max_same_dir: int = 4               # позиций в одну сторону (BTC/ETH/SOL ходят вместе)
    daily_loss_pct: float = 0.03        # убыток за UTC-день -> стоп новых входов до следующего дня
    max_dd_pct: float = 0.10            # просадка от пика -> полная остановка (нужен /resume confirm)
    dd_action: str = "halt"             # halt | flatten (ещё и закрыть всё)
    max_consec_losses: int = 5          # 0 = выкл.
    halt_file: str | None = None        # существование файла = kill-switch


def _utc_day(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%d")


class RiskManager:
    KINDS = ("manual", "daily", "drawdown", "streak", "file")

    def __init__(self, cfg: RiskCfg | None = None):
        self.cfg = cfg or RiskCfg()
        self.peak = 0.0
        self.day = ""
        self.day_start = 0.0
        self.consec = 0
        self.halts: dict[str, str] = {}          # вид -> причина
        self.flatten_requested = False

    # ------------------------------------------------------------ состояние
    def to_dict(self) -> dict:
        return {"peak": self.peak, "day": self.day, "day_start": self.day_start,
                "consec": self.consec, "halts": dict(self.halts)}

    def load(self, s: dict | None) -> None:
        if not s:
            return
        self.peak, self.day, self.day_start = s.get("peak", 0.0), s.get("day", ""), s.get("day_start", 0.0)
        self.consec, self.halts = s.get("consec", 0), dict(s.get("halts", {}))

    @property
    def halted(self) -> bool:
        return bool(self.halts) or self._file_halt()

    def reason(self) -> str:
        r = list(self.halts.values())
        if self._file_halt():
            r.append(f"kill-switch файл {self.cfg.halt_file}")
        return "; ".join(r)

    def _file_halt(self) -> bool:
        return bool(self.cfg.halt_file and os.path.exists(self.cfg.halt_file))

    # ------------------------------------------------------------ управление
    def halt(self, reason: str, kind: str = "manual") -> None:
        self.halts[kind] = reason

    def resume(self, confirm: bool = False) -> str:
        """Снимает остановки. Просадка и серия убытков - только с confirm=True."""
        left = []
        for kind in list(self.halts):
            if kind in ("drawdown", "streak") and not confirm:
                left.append(kind)
                continue
            del self.halts[kind]
            if kind == "streak":
                self.consec = 0
            if kind == "drawdown":
                self.flatten_requested = False
        if self._file_halt():
            left.append("file")
        return "остановлено: " + ", ".join(left) + (" (нужен /resume confirm или удалить файл)" if left else "") if left else "ok"

    # ------------------------------------------------------------ события
    def update_equity(self, equity: float, now: datetime) -> list[str]:
        """Вызывать при каждом изменении капитала. Возвращает новые сообщения-алерты."""
        msgs = []
        c = self.cfg
        if equity > self.peak:
            self.peak = equity
        day = _utc_day(now)
        if day != self.day:
            self.day, self.day_start = day, equity
            if "daily" in self.halts:
                del self.halts["daily"]
                msgs.append("🟢 новый день: дневной лимит убытка снят")
        if self.day_start > 0 and c.daily_loss_pct and "daily" not in self.halts:
            loss = 1 - equity / self.day_start
            if loss >= c.daily_loss_pct:
                self.halt(f"дневной убыток {loss:.1%} >= {c.daily_loss_pct:.1%}", "daily")
                msgs.append(f"🛑 {self.halts['daily']}: новые входы запрещены до следующего дня")
        if self.peak > 0 and c.max_dd_pct and "drawdown" not in self.halts:
            dd = 1 - equity / self.peak
            if dd >= c.max_dd_pct:
                self.halt(f"просадка {dd:.1%} >= {c.max_dd_pct:.1%} от пика", "drawdown")
                self.flatten_requested = c.dd_action == "flatten"
                msgs.append(f"🛑 {self.halts['drawdown']}: бот остановлен"
                            + (", закрываю все позиции" if self.flatten_requested else ""))
        return msgs

    def on_trade_closed(self, pnl: float, equity: float, now: datetime) -> list[str]:
        self.consec = self.consec + 1 if pnl < 0 else 0
        msgs = []
        if self.cfg.max_consec_losses and self.consec >= self.cfg.max_consec_losses and "streak" not in self.halts:
            self.halt(f"{self.consec} убыточных сделок подряд", "streak")
            msgs.append(f"🛑 {self.halts['streak']}: новые входы запрещены (нужен /resume confirm)")
        return msgs + self.update_equity(equity, now)

    # ------------------------------------------------------------ проверка входа
    @staticmethod
    def open_risk(p) -> float:
        """Риск позиции прямо сейчас: сколько потеряем при срабатывании текущего стопа (не меньше 0)."""
        return max(0.0, p.side * (p.entry - p.stop)) * p.units

    def check_entry(self, symbol: str, side: int, notional: float, risk_cash: float, equity: float,
                    positions: list, now: datetime | None = None) -> tuple[bool, str]:
        c = self.cfg
        if self.halted:
            return False, "остановка: " + self.reason()
        if equity <= 0:
            return False, "капитал <= 0"
        if len(positions) >= c.max_positions:
            return False, f"лимит позиций {c.max_positions}"
        if sum(1 for p in positions if p.side == side) >= c.max_same_dir:
            return False, f"лимит позиций в одну сторону {c.max_same_dir}"
        lev = (sum(p.units * p.entry for p in positions) + notional) / equity
        if lev > c.max_account_lev + 1e-9:
            return False, f"суммарное плечо {lev:.2f} > {c.max_account_lev}"
        risk = (sum(self.open_risk(p) for p in positions) + risk_cash) / equity
        if risk > c.max_open_risk_pct + 1e-9:
            return False, f"суммарный риск {risk:.2%} > {c.max_open_risk_pct:.2%}"
        return True, ""
