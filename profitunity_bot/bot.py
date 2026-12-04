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

from profitunity.control import Controller
from profitunity.core import Cfg
from profitunity.decisions import DecisionLog
from profitunity.data import make_synthetic
from profitunity.feed import LiveFeed, SimFeed, SlippageModel, tf_to_seconds
from profitunity.journal import Journal
from profitunity.livebroker import LiveBroker
from profitunity.notify import Notifier
from profitunity.paper import PaperBroker
from profitunity.risk import RiskCfg, RiskManager
from profitunity.runner import Runner
from profitunity.watchdog import Watchdog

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


def check_symbols(symbols, allowed):
    """Белый список монет: HIP-3/TradFi (xyz:*, XYZ-*) и всё, чего нет в allowed_symbols, - отказ на старте."""
    bad = []
    for s in symbols:
        base = s.split("/")[0]
        if ":" in base or "-" in base or base.lower().startswith("xyz") or (allowed and base not in allowed):
            bad.append(s)
    if bad:
        raise RuntimeError(f"монеты вне белого списка (market.allowed_symbols): {', '.join(bad)}")


def build_risk(conf: dict, out_dir: str) -> RiskManager:
    known = RiskCfg.__dataclass_fields__
    kw = {k: v for k, v in conf.get("risk", {}).items() if k in known}
    kw.setdefault("halt_file", os.path.join(out_dir, "HALT"))     # kill-switch: создайте файл HALT в каталоге данных
    return RiskManager(RiskCfg(**kw))


def exec_settings(conf: dict) -> dict:
    e = conf.get("execution", {})
    return dict(mode=e.get("mode", "paper"), testnet=bool(e.get("testnet", False)),
                leverage=e.get("leverage", 3), margin_mode=e.get("margin_mode", "isolated"),
                max_slippage=float(e.get("max_slippage_bps", 30)) / 1e4,
                stop_slippage=float(e.get("stop_slippage_pct", 3.0)) / 100,
                min_notional=float(e.get("min_notional", 10.0)), orphan_policy=e.get("orphan_policy", "alert"),
                reconcile_s=float(e.get("reconcile_s", 60)))


async def reconcile_loop(broker, notifier, every_s: float):
    fails = 0
    while True:
        await asyncio.sleep(every_s)
        try:
            for m in await broker.reconcile():
                await notifier.send(m)
            fails = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            fails += 1
            log.error("reconcile: %s", e)
            if fails in (3, 10, 60):
                await notifier.send(f"🚨 сверка с биржей не работает {fails} раз подряд: {e}")


async def amain(args) -> None:
    with open(args.config, "rb") as f:
        conf = tomllib.load(f)
    mk, pp, out = conf["market"], conf["paper"], conf["output"]
    xs = exec_settings(conf)
    mode = "paper" if args.sim else xs["mode"]
    label = "testnet" if (mode == "live" and xs["testnet"]) else mode        # имя режима = каталог данных
    out_dir = args.out or ("data_sim" if args.sim else os.path.join(out["dir"], label))   # режимы не смешиваются
    os.makedirs(out_dir, exist_ok=True)
    cfg = build_cfg(conf)
    chash = hashlib.sha256(json.dumps({k: conf[k] for k in ("market", "strategy", "paper")},
                                      sort_keys=True, default=str).encode()).hexdigest()[:12]
    tf = mk["timeframe"]
    token, chat = (None, None) if args.sim else (os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID"))
    notifier = Notifier(token, chat)

    journal = Journal(out_dir, out["excel"])
    state_path = os.path.join(out_dir, "state.json")
    conf_ex = conf["exchange"]
    risk = build_risk(conf, out_dir)
    dlog = DecisionLog(os.path.join(out_dir, "decisions.jsonl"))
    ex = None

    if args.sim:
        tf = "1h"
        symbols = mk["symbols"][:3]
        data = {s: make_synthetic(args.sim_bars + 600, seed=10 + i) for i, s in enumerate(symbols)}
        feed = SimFeed(data, warmup=600)
        book_fn = None
        broker = PaperBroker(pp, journal, state_path, chash, risk)
    else:
        symbols = mk["symbols"]
        check_symbols(symbols, mk.get("allowed_symbols"))
        if mode == "live":                       # реальные ордера: нужен кошелёк + приватный ключ API-кошелька
            import ccxt.pro as ccxtpro
            pre = "HL_TESTNET_" if xs["testnet"] else "HL_"
            wallet, key = os.getenv(pre + "WALLET_ADDRESS"), os.getenv(pre + "PRIVATE_KEY")
            if not (wallet and key):
                raise RuntimeError(f"live-режим требует {pre}WALLET_ADDRESS и {pre}PRIVATE_KEY (см. .env.example)")
            if not xs["testnet"] and os.getenv("HL_CONFIRM_LIVE") != "YES":
                raise RuntimeError("РЕАЛЬНАЯ торговля на mainnet: для запуска задайте HL_CONFIRM_LIVE=YES "
                                   "(или execution.testnet = true для тестнета)")
            ex = getattr(ccxtpro, conf_ex["id"])({"enableRateLimit": True,
                                                  "walletAddress": wallet, "privateKey": key})
            if xs["testnet"]:
                ex.set_sandbox_mode(True)
        feed = LiveFeed(conf_ex["id"], tf, use_ws=conf_ex.get("ws", True), exchange=ex)
        book_fn = feed.order_book
        if mode == "live":
            broker = LiveBroker(pp, journal, state_path, ex, xs["leverage"], chash, risk, testnet=xs["testnet"],
                                margin_mode=xs["margin_mode"], max_slippage=xs["max_slippage"],
                                stop_slippage=xs["stop_slippage"], min_notional=xs["min_notional"],
                                orphan_policy=xs["orphan_policy"])
        else:
            broker = PaperBroker(pp, journal, state_path, chash, risk)

    old_hash = None
    if os.path.exists(state_path):
        try:
            old_hash = json.load(open(state_path, encoding="utf-8")).get("config_hash")
        except (OSError, ValueError):
            pass
    if old_hash and old_hash != chash:
        log.warning("Конфиг изменился с прошлого запуска (%s -> %s)", old_hash, chash)

    await broker.init()                          # live: капитал с биржи + сверка позиций и стопов
    journal.refresh(broker.positions, broker.marks, broker.equity0)

    slip = SlippageModel(pp["slip_bps"], pp.get("latency_bps", 1.0), pp.get("use_orderbook", True),
                         pp.get("book_levels", 50), book_fn)
    runners = {s: Runner(s, cfg, broker, slip, notifier, mk.get("htf") or None, tf_to_seconds(tf),
                         conf.get("telegram", {}).get("notify_setups", False), dlog) for s in symbols}

    wd_conf = conf.get("watchdog", {})
    watchdog = Watchdog(runners, notifier, tf_to_seconds(tf), float(wd_conf.get("stale_s", 180)),
                        float(wd_conf.get("bar_grace_s", 90)))
    control = Controller(broker, risk, runners, notifier, token, chat)

    unit = "USDC" if mode == "live" else "$"
    await notifier.send(f"🤖 Profitunity {label}-бот запущен: {', '.join(symbols)} {tf}, "
                        f"капитал {broker.equity:.2f} {unit}"
                        + (f"\n🛑 {risk.reason()}" if risk.halted else ""))
    for m in broker.drain_alerts():
        await notifier.send(m)
    stop = asyncio.Event()
    if hasattr(signal, "SIGTERM"):
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    main_task = asyncio.create_task(feed.run(runners, mk.get("history_bars", 1000)))
    extra = [asyncio.create_task(heartbeat(broker, conf.get("output", {}).get("heartbeat_min", 30))),
             asyncio.create_task(watchdog.run()), asyncio.create_task(control.run())]
    if mode == "live":
        extra.append(asyncio.create_task(reconcile_loop(broker, notifier, xs["reconcile_s"])))
    waiter = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({main_task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if main_task.done() and main_task.exception():
            raise main_task.exception()
    finally:
        for t in (main_task, waiter, *extra):
            t.cancel()
        broker.save()
        await feed.close()
        if mode == "live":
            log.warning("Бот остановлен. Открытые позиции защищены стоп-ордерами на бирже: %s",
                        ", ".join(f"{p.symbol}#{p.id}" for p in broker.positions) or "позиций нет")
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
