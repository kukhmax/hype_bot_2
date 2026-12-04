"""Журнал сделок: CSV (источник истины) + Excel (пересобирается из CSV)."""
from __future__ import annotations

import csv
import logging
import os

import pandas as pd

log = logging.getLogger("journal")

COLS = [  # ключ, заголовок в Excel, ширина
    ("id", "ID", 6), ("symbol", "Символ", 12), ("side", "Сторона", 9),
    ("state", "Состояние Аллигатора", 20), ("open_ts", "Вход (UTC)", 20), ("close_ts", "Выход (UTC)", 20),
    ("hold_h", "Удержание, ч", 12), ("level", "Уровень фрактала", 16), ("entry", "Цена входа", 14),
    ("slip_in_bps", "Проскальз. входа, bps", 14), ("initial_stop", "Начальный стоп", 14),
    ("take_profit", "Тейк", 14), ("exit", "Цена выхода", 14), ("slip_out_bps", "Проскальз. выхода, bps", 14),
    ("reason", "Причина выхода", 16), ("units", "Объём", 12), ("notional", "Номинал, $", 12),
    ("fees", "Комиссии, $", 12), ("pnl", "PnL, $", 12), ("pnl_pct", "PnL, % номинала", 14),
    ("R", "R", 8), ("equity_after", "Капитал после, $", 16), ("htf", "HTF", 6), ("ao", "AO", 10),
    ("zone", "Зона", 6),
]
KEYS = [c[0] for c in COLS]


class Journal:
    def __init__(self, out_dir: str, xlsx_name: str = "trades.xlsx"):
        os.makedirs(out_dir, exist_ok=True)
        self.csv = os.path.join(out_dir, "trades.csv")
        self.xlsx = os.path.join(out_dir, xlsx_name)
        self.tmp = os.path.join(out_dir, "_tmp_" + xlsx_name)

    def record(self, trade: dict, positions, marks, equity0: float) -> None:
        new = not os.path.exists(self.csv)
        with open(self.csv, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=KEYS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(trade)
        self.refresh(positions, marks, equity0)

    def refresh(self, positions, marks, equity0: float) -> None:
        try:
            trades = pd.read_csv(self.csv) if os.path.exists(self.csv) else pd.DataFrame(columns=KEYS)
            with pd.ExcelWriter(self.tmp, engine="openpyxl") as w:
                trades.rename(columns={k: h for k, h, _ in COLS}).to_excel(w, sheet_name="Сделки", index=False)
                ws = w.sheets["Сделки"]
                ws.freeze_panes = "A2"
                for i, (_, _, width) in enumerate(COLS, start=1):
                    ws.column_dimensions[ws.cell(1, i).column_letter].width = width
                summ, per_sym = self._summary(trades, equity0)
                summ.to_excel(w, sheet_name="Сводка", index=False)
                w.sheets["Сводка"].column_dimensions["A"].width = 34
                w.sheets["Сводка"].column_dimensions["B"].width = 16
                per_sym.to_excel(w, sheet_name="Сводка", index=False, startrow=len(summ) + 3)
                self._open_sheet(positions, marks).to_excel(w, sheet_name="Открытые", index=False)
                for col in "ABCDEFGHIJK":
                    w.sheets["Открытые"].column_dimensions[col].width = 16
            os.replace(self.tmp, self.xlsx)
        except Exception as e:  # файл открыт в Excel и т.п. - CSV уже записан
            log.warning("Excel не обновлён (%s). Данные сохранены в %s", e, self.csv)

    @staticmethod
    def _summary(t: pd.DataFrame, equity0: float):
        if t.empty:
            return (pd.DataFrame({"Метрика": ["Сделок"], "Значение": [0]}),
                    pd.DataFrame(columns=["Символ", "Сделок", "PnL, $", "Средний R"]))
        gw, gl = t.pnl[t.pnl > 0].sum(), -t.pnl[t.pnl < 0].sum()
        eq = pd.concat([pd.Series([equity0]), t.equity_after]).reset_index(drop=True)
        rows = [
            ("Сделок", len(t)),
            ("Win rate, %", round((t.pnl > 0).mean() * 100, 1)),
            ("Profit factor", round(gw / gl, 2) if gl > 0 else "inf"),
            ("Средний R", round(t.R.mean(), 3)),
            ("Чистый PnL, $", round(t.pnl.sum(), 2)),
            ("Капитал, $", round(eq.iloc[-1], 2)),
            ("Доходность, %", round((eq.iloc[-1] / equity0 - 1) * 100, 2)),
            ("Макс. просадка (по закрытым), %", round((eq / eq.cummax() - 1).min() * 100, 2)),
            ("Ср. проскальз. входа, bps", round(t.slip_in_bps.mean(), 2)),
            ("Ср. проскальз. выхода, bps", round(t.slip_out_bps.mean(), 2)),
            ("Комиссии всего, $", round(t.fees.sum(), 2)),
        ]
        per = (t.groupby("symbol").agg(Сделок=("pnl", "size"), PnL=("pnl", "sum"), R=("R", "mean"))
               .round(3).reset_index().rename(columns={"symbol": "Символ", "PnL": "PnL, $", "R": "Средний R"}))
        return pd.DataFrame(rows, columns=["Метрика", "Значение"]), per

    @staticmethod
    def _open_sheet(positions, marks) -> pd.DataFrame:
        rows = []
        for p in positions:
            mark = marks.get(p.symbol, p.entry)
            rows.append({
                "ID": p.id, "Символ": p.symbol, "Сторона": "LONG" if p.side == 1 else "SHORT",
                "Вход (UTC)": p.open_ts, "Цена входа": p.entry, "Стоп": p.stop, "Тейк": p.tp,
                "Объём": p.units, "Текущая цена": mark,
                "Нереализ. PnL, $": round(p.side * p.units * (mark - p.entry), 2),
                "Уровень фрактала": p.level,
            })
        return pd.DataFrame(rows, columns=["ID", "Символ", "Сторона", "Вход (UTC)", "Цена входа", "Стоп", "Тейк",
                                           "Объём", "Текущая цена", "Нереализ. PnL, $", "Уровень фрактала"])
