"""Выгрузка истории: пагинация, закрытые бары, пропуски - на подставной бирже."""
import pandas as pd

from profitunity.data import load_csv
from profitunity.history import TF_MS, check_gaps, fetch_funding_all, fetch_ohlcv_all, safe_name

STEP = TF_MS["1h"]
NOW = 1_700_000_000_000 // STEP * STEP + STEP // 2         # середина бара: последний бар не закрыт


class FakeEx:
    """Биржа с лимитом страницы и «окном глубины» (как у Hyperliquid)."""

    def __init__(self, depth=5000):
        self.depth = depth
        self.calls = 0

    def milliseconds(self):
        return NOW

    def fetch_ohlcv(self, symbol, tf, since=None, limit=1000):
        self.calls += 1
        first = NOW // STEP * STEP - self.depth * STEP
        t = max(since, first)
        t = (t + STEP - 1) // STEP * STEP
        out = []
        while len(out) < limit and t <= NOW:
            out.append([t, 1.0, 2.0, 0.5, 1.5, 10.0])
            t += STEP
        return out

    def fetch_funding_rate_history(self, symbol, since=None, limit=500):
        t0 = (since + STEP - 1) // STEP * STEP
        return [{"timestamp": t0 + i * STEP, "fundingRate": 0.0001} for i in range(limit) if t0 + i * STEP <= NOW]


def test_paginates_and_drops_unclosed_bar():
    ex = FakeEx()
    df = fetch_ohlcv_all(ex, "X", "1h", 3500, page=1000)
    assert len(df) == len(set(df.index)) and df.index.is_monotonic_increasing
    assert ex.calls >= 4
    last_open = NOW // STEP * STEP                          # этот бар ещё формируется
    assert df.index[-1] < pd.to_datetime(last_open, unit="ms")
    assert check_gaps(df, "1h") == []


def test_depth_limit_returns_available_only():
    df = fetch_ohlcv_all(FakeEx(depth=1200), "X", "1h", 5000, page=1000)
    assert 1100 <= len(df) <= 1200


def test_csv_roundtrip_with_load_csv(tmp_path):
    df = fetch_ohlcv_all(FakeEx(), "X", "1h", 300)
    p = tmp_path / "x.csv"
    df.to_csv(p, index_label="ts")
    back = load_csv(str(p))
    assert len(back) == len(df) and list(back.columns) == ["open", "high", "low", "close"]


def test_gap_detection():
    df = fetch_ohlcv_all(FakeEx(), "X", "1h", 100)
    holes = df.drop(df.index[40:43])
    g = check_gaps(holes, "1h")
    assert len(g) == 1


def test_funding_pagination():
    fd = fetch_funding_all(FakeEx(), "X", NOW - 1200 * STEP, page=500)
    assert 1100 <= len(fd) <= 1201 and fd.index.is_unique


def test_safe_name():
    assert safe_name("BTC/USDC:USDC") == "BTC-USDC-USDC"


def test_retry_on_rate_limit():
    from profitunity.history import with_retry
    calls, waits = [0], []

    def flaky():
        calls[0] += 1
        if calls[0] < 3:
            raise RuntimeError("hyperliquid POST https://api.hyperliquid.xyz/info 429 Too Many Requests")
        return "ok"

    assert with_retry(flaky, sleep=waits.append) == "ok"
    assert calls[0] == 3 and waits == [2.0, 4.0]


def test_retry_does_not_hide_real_errors():
    import pytest
    from profitunity.history import with_retry
    with pytest.raises(ValueError):
        with_retry(lambda: (_ for _ in ()).throw(ValueError("bad symbol")), sleep=lambda s: None)


def test_describe_csv(tmp_path):
    from profitunity.history import describe_csv
    df = fetch_ohlcv_all(FakeEx(), "X", "1h", 50)
    p = tmp_path / "a.csv"
    df.to_csv(p, index_label="ts")
    e = describe_csv(str(p), "1h", "X")
    assert e["rows"] == len(df) and e["gaps"] == 0 and len(e["sha256"]) == 64


def test_top_symbols_filters_and_sorts():
    from profitunity.history import top_symbols

    class Ex:
        markets = {"A/USDC:USDC": {"swap": True, "linear": True, "active": True, "quote": "USDC"},
                   "B/USDC:USDC": {"swap": True, "linear": True, "active": True, "quote": "USDC"},
                   "C/USDC:USDC": {"swap": True, "linear": True, "active": False, "quote": "USDC"},
                   "D/USDC": {"swap": False, "quote": "USDC"},
                   "E/USDT:USDT": {"swap": True, "linear": True, "active": True, "quote": "USDT"}}

        def fetch_tickers(self):
            return {"A/USDC:USDC": {"quoteVolume": 5}, "B/USDC:USDC": {"quoteVolume": 50},
                    "C/USDC:USDC": {"quoteVolume": 999}, "D/USDC": {"quoteVolume": 999},
                    "E/USDT:USDT": {"quoteVolume": 999}}
    assert top_symbols(Ex(), 5, "USDC") == ["B/USDC:USDC", "A/USDC:USDC"]
    assert top_symbols(Ex(), 1, "USDC") == ["B/USDC:USDC"]
