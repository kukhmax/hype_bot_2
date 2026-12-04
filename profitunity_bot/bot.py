#!/usr/bin/env python3
"""Paper-бот Profitunity: поток цен в реальном времени -> сигналы -> виртуальные сделки -> Excel.

    python bot.py --config config.toml          # живые данные биржи (боевых ордеров нет!)
    python bot.py --config config.toml --sim    # проверка на синтетике без сети
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import signal
import tomllib
import json

from profitunity.core import Cfg
from profitunity.data import make_synthetic
from profitunity.feed import LiveFeed, SimFeed, SlippageModel, tf_to_seconds
from profitunity.journal import Journal
from profitunity.livebroker import LiveBroker
from profitunity.notify import Notifier
from profitunity.paper import PaperBroker
from profitunity.runner import Runner

log = logging.getLogger("bot")


def build_cfg(conf: dict) -> Cfg:
    known = Cfg.__dataclass_fields__
    kw = {k: v for k, v in conf["strategy"].items() if k in known}
    p = conf["paper"]
    kw.update(name="live", risk_pct=p["risk_pct"], max_lev=p["max_lev"], fee=p["fee_taker"])
    return Cfg(**kw)


async def heartbeat(broker, minutes: float):
    while True:
        await asyncio.sleep(minutes * 60)
        log.info("♥ капитал %.2f | открыто: %s", broker.equity,
                 ", ".join(f"{p.symbol} {'L' if p.side == 1 else 'S'}@{p.entry:.6g}" for p in broker.positions) or "нет")


async def amain(args) -> None:
    with open(args.config, "rb") as f:
        conf = tomllib.load(f)
    mk, pp, out = conf["market"], conf["paper"], conf["output"]
    mode = "paper" if args.sim else conf.get("execution", {}).get("mode", "paper")
    out_dir = args.out or ("data_sim" if args.sim else os.path.join(out["dir"], mode))   # paper и live не смешиваются
    os.makedirs(out_dir, exist_ok=True)
    cfg = build_cfg(conf)
    chash = hashlib.sha256(json.dumps({k: conf[k] for k in ("market", "strategy", "paper")},
                                      sort_keys=True, default=str).encode()).hexdigest()[:12]
    tf = mk["timeframe"]
    notifier = Notifier(None if args.sim else os.getenv("TELEGRAM_BOT_TOKEN"),
                        None if args.sim else os.getenv("TELEGRAM_CHAT_ID"))

    journal = Journal(out_dir, out["excel"])
    state_path = os.path.join(out_dir, "state.json")
    conf_ex = conf["exchange"]
    ex = None

    if args.sim:
        tf = "1h"
        symbols = mk["symbols"][:3]
        data = {s: make_synthetic(args.sim_bars + 600, seed=10 + i) for i, s in enumerate(symbols)}
        feed = SimFeed(data, warmup=600)
        book_fn = None
        broker = PaperBroker(pp, journal, state_path, chash)
    else:
        symbols = mk["symbols"]
        if mode == "live":                       # реальные ордера: нужен кошелёк + приватный ключ API-кошелька
            import ccxt.pro as ccxtpro
            wallet, key = os.getenv("HL_WALLET_ADDRESS"), os.getenv("HL_PRIVATE_KEY")
            if not (wallet and key):
                raise RuntimeError("live-режим требует HL_WALLET_ADDRESS и HL_PRIVATE_KEY (см. .env.example)")
            ex = getattr(ccxtpro, conf_ex["id"])({"enableRateLimit": True,
                                                  "walletAddress": wallet, "privateKey": key})
        feed = LiveFeed(conf_ex["id"], tf, use_ws=conf_ex.get("ws", True), exchange=ex)
        book_fn = feed.order_book
        broker = (LiveBroker(pp, journal, state_path, ex, conf.get("execution", {}).get("leverage"), chash)
                  if mode == "live" else PaperBroker(pp, journal, state_path, chash))

    await broker.init()                          # live: подтянет реальный капитал с биржи
    journal.refresh(broker.positions, broker.marks, broker.equity0)

    slip = SlippageModel(pp["slip_bps"], pp.get("latency_bps", 1.0), pp.get("use_orderbook", True),
                         pp.get("book_levels", 50), book_fn)
    runners = {s: Runner(s, cfg, broker, slip, notifier, mk.get("htf") or None, tf_to_seconds(tf),
                         conf.get("telegram", {}).get("notify_setups", False)) for s in symbols}

    unit = "USDC" if mode == "live" else "$"
    await notifier.send(f"🤖 Profitunity {mode}-бот запущен: {', '.join(symbols)} {tf}, "
                        f"капитал {broker.equity:.2f} {unit}")
    stop = asyncio.Event()
    if hasattr(signal, "SIGTERM"):
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    main_task = asyncio.create_task(feed.run(runners, mk.get("history_bars", 1000)))
    hb = asyncio.create_task(heartbeat(broker, conf.get("output", {}).get("heartbeat_min", 30)))
    waiter = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({main_task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if main_task.done() and main_task.exception():
            raise main_task.exception()
    finally:
        for t in (main_task, hb, waiter):
            t.cancel()
        broker.save()
        await feed.close()
        log.info("Остановлено. Капитал %.2f, открытых позиций %d", broker.equity, len(broker.positions))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--sim", action="store_true", help="реплей синтетической истории вместо биржи")
    ap.add_argument("--sim-bars", type=int, default=2500)
    ap.add_argument("--out", help="папка для журнала/состояния")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(amain(a))
    except KeyboardInterrupt:
        pass
