"""Подставная биржа с семантикой Hyperliquid (ccxt): нетто-позиция, trigger-стопы reduceOnly, сбои."""
from __future__ import annotations


class FakeHL:
    def __init__(self, prices: dict, balance: float = 10_000.0):
        self.prices = dict(prices)
        self.pos: dict[str, float] = {}             # symbol -> signed size (нетто)
        self.entry: dict[str, float] = {}
        self.orders: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.balance = balance
        self._n = 0
        self.calls: list[tuple] = []                # журнал вызовов для проверки порядка
        # управление сбоями
        self.reject_market = False
        self.fill_ratio = 1.0                       # доля исполнения рыночного ордера
        self.lose_response = False                  # ордер исполняется, но клиент получает таймаут
        self.fail_stop = 0                          # сколько раз подряд падает постановка стопа
        self.fail_reduce_market = 0                 # сколько раз подряд падает reduceOnly market
        self.fail_positions = False
        self.leverage_calls: list[tuple] = []

    # ---- справочные
    async def load_markets(self): return {}

    def amount_to_precision(self, symbol, amount):
        from decimal import ROUND_DOWN, Decimal
        return str(Decimal(str(amount)).quantize(Decimal("0.0001"), rounding=ROUND_DOWN))

    async def set_leverage(self, lev, symbol, params=None):
        self.leverage_calls.append((lev, symbol, dict(params or {})))

    # ---- чтение
    def unrealized(self):
        return sum(sz * (self.prices[s] - self.entry[s]) for s, sz in self.pos.items())

    async def fetch_balance(self):
        return {"USDC": {"total": self.balance},
                "info": {"marginSummary": {"accountValue": str(self.balance + self.unrealized())}}}

    async def fetch_positions(self, symbols=None):
        if self.fail_positions:
            raise ConnectionError("positions unavailable")
        out = []
        for s, sz in self.pos.items():
            if abs(sz) > 1e-12 and (symbols is None or s in symbols):
                out.append({"symbol": s, "contracts": abs(sz), "side": "long" if sz > 0 else "short",
                            "entryPrice": self.entry[s]})
        return out

    async def fetch_open_orders(self, symbol=None):
        return [dict(o) for o in self.orders.values() if o["status"] == "open" and (symbol is None or o["symbol"] == symbol)]

    async def fetch_order(self, oid, symbol=None):
        if oid not in self.orders:
            raise KeyError(f"order {oid} not found")
        return dict(self.orders[oid])

    async def fetch_my_trades(self, symbol=None, since=None, limit=None):
        return [t for t in self.trades if symbol is None or t["symbol"] == symbol]

    # ---- торговля
    def _new_id(self):
        self._n += 1
        return str(1000 + self._n)

    def _apply(self, symbol, side, amount, px):
        signed = amount if side == "buy" else -amount
        cur = self.pos.get(symbol, 0.0)
        new = cur + signed
        if abs(cur) < 1e-12 or cur * signed > 0:
            tot = abs(cur) + amount
            self.entry[symbol] = (self.entry.get(symbol, px) * abs(cur) + px * amount) / tot
        else:
            closed = min(abs(cur), amount)
            self.balance += (px - self.entry[symbol]) * closed * (1 if cur > 0 else -1)
        self.pos[symbol] = new
        if abs(new) < 1e-12:
            self.pos.pop(symbol, None)
            self.entry.pop(symbol, None)

    async def create_order(self, symbol, type, side, amount, price=None, params=None):
        params = params or {}
        self.calls.append(("create_order", symbol, type, side, float(amount), price, dict(params)))
        if params.get("stopLossPrice") is not None:
            if self.fail_stop > 0:
                self.fail_stop -= 1
                raise ConnectionError("stop placement failed")
            oid = self._new_id()
            self.orders[oid] = {"id": oid, "symbol": symbol, "side": side, "amount": float(amount), "filled": 0.0,
                                "status": "open", "triggerPrice": float(params["stopLossPrice"]),
                                "reduceOnly": bool(params.get("reduceOnly")), "average": None}
            return dict(self.orders[oid])
        # рыночный ордер
        if params.get("reduceOnly") and self.fail_reduce_market > 0:
            self.fail_reduce_market -= 1
            raise ConnectionError("reduce-only market failed")
        oid = self._new_id()
        px = self.prices[symbol]
        if self.reject_market:
            self.orders[oid] = {"id": oid, "symbol": symbol, "side": side, "amount": float(amount), "filled": 0.0,
                                "status": "rejected", "average": None}
            return dict(self.orders[oid])
        amt = float(amount) * self.fill_ratio
        if params.get("reduceOnly"):
            cur = self.pos.get(symbol, 0.0)
            amt = min(amt, abs(cur)) if (cur > 0) == (side == "sell") else 0.0
        if amt <= 0:
            self.orders[oid] = {"id": oid, "symbol": symbol, "side": side, "amount": float(amount), "filled": 0.0,
                                "status": "canceled", "average": None}
            return dict(self.orders[oid])
        self._apply(symbol, side, amt, px)
        self.orders[oid] = {"id": oid, "symbol": symbol, "side": side, "amount": float(amount), "filled": amt,
                            "status": "closed", "average": px, "fee": {"cost": amt * px * 0.00045}}
        self.trades.append({"order": oid, "symbol": symbol, "amount": amt, "price": px})
        if self.lose_response:
            self.lose_response = False
            raise TimeoutError("request timed out")
        return dict(self.orders[oid])

    async def cancel_order(self, oid, symbol=None):
        self.calls.append(("cancel_order", oid))
        o = self.orders.get(oid)
        if o is None or o["status"] != "open":
            raise KeyError(f"order {oid} not open")
        o["status"] = "canceled"
        return dict(o)

    # ---- движение рынка (для тестов)
    def move(self, symbol, price, fill_price=None):
        """Цена идёт к price; сработавшие стопы исполняются по fill_price (по умолчанию - по триггеру)."""
        self.prices[symbol] = price
        for o in list(self.orders.values()):
            if o["symbol"] != symbol or o["status"] != "open" or "triggerPrice" not in o:
                continue
            hit = price <= o["triggerPrice"] if o["side"] == "sell" else price >= o["triggerPrice"]
            if hit:
                px = fill_price if fill_price is not None else o["triggerPrice"]
                cur = self.pos.get(symbol, 0.0)
                amt = min(o["amount"], abs(cur))
                if amt > 0:
                    self._apply(symbol, o["side"], amt, px)
                o.update(status="closed", filled=amt, average=px)
                self.trades.append({"order": o["id"], "symbol": symbol, "amount": amt, "price": px})
