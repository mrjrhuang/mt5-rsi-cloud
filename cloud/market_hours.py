"""按品种映射识别其当前是否处于每周休市时段。

只用于解释「最新 K 线未更新」：休市时跳过不算行情异常；
不改变取数、RSI 计算、触发、冷却和发信逻辑。不依赖 tzdata，
用美东冬夏令时规则换算；法定节假日未纳入（节假日停滞仍会告警）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

CRYPTO_BASES = {
    "BTC", "ETH", "SOL", "DOGE", "XRP", "BNB", "LTC", "ADA", "DOT",
    "AVAX", "LINK", "USDT", "USDC", "BCH", "TRX", "TON", "SHIB",
}

# 常见美股/ETF/指数的映射简写；纯字母 1~5 位的其它代码也按美股时段处理。
CURRENCIES = {
    "USD", "EUR", "JPY", "GBP", "AUD", "NZD", "CAD", "CHF",
    "CNY", "HKD", "SGD", "SEK", "NOK", "DKK", "PLN", "MXN",
    "ZAR", "TRY", "CZK", "HUF",
}
METALS = {"XAU", "XAG", "XPT", "XPD"}

US_EQUITY = {
    "QQQ", "SPY", "DIA", "IWM", "VOO", "VTI", "NVDA", "AAPL", "MSFT",
    "TSLA", "AMZN", "META", "GOOGL", "GOOG", "AMD", "NFLX", "AVGO",
    "INTC", "COIN", "MSTR", "PLTR", "BABA", "TSM", "NQ", "ES", "SPX", "NDX",
}


def classify_ticker(ticker: str) -> str:
    """把行情源代码归到 us / fx / futures / crypto / unknown。"""
    t = str(ticker or "").strip().upper()
    if not t:
        return "unknown"
    if t.endswith("=X"):
        return "fx"
    if t.endswith("=F"):
        return "futures"
    if "/" in t:
        left, right = t.split("/", 1)
        if left in CRYPTO_BASES and right in ("USD", "USDT", "USDC", "EUR", "EURT"):
            return "crypto"
        return "fx"
    if "-" in t:
        left, right = t.split("-", 1)
        if left in CRYPTO_BASES and right in ("USD", "USDT", "USDC"):
            return "crypto"
        return "unknown"
    if t.endswith("USDT") or t.endswith("USDC") or t in CRYPTO_BASES:
        return "crypto"
    if len(t) == 6 and t[:3] in (CURRENCIES | METALS) and t[3:] in CURRENCIES:
        return "fx"
    if t in US_EQUITY:
        return "us"
    if t.isalpha() and len(t) <= 5 and t not in CURRENCIES and t not in METALS:
        return "us"
    return "unknown"


def market_of(symbols_cfg: Optional[Dict[str, Any]], symbol: str) -> str:
    """按配置里该品种首选数据源代码判断市场类别；未知则返回 unknown（仍按原规则告警）。"""
    mapping = (symbols_cfg or {}).get(symbol) or {}
    if not isinstance(mapping, dict):
        return "unknown"
    for source in ("twelvedata", "yahoo"):
        kind = classify_ticker(str(mapping.get(source) or ""))
        if kind != "unknown":
            return kind
    return "unknown"


def _nth_sunday(year: int, month: int, n: int) -> datetime:
    first = datetime(year, month, 1)
    days = (6 - first.weekday()) % 7
    return first + timedelta(days=days + 7 * (n - 1))


def us_eastern(ts: float) -> datetime:
    """UTC 时间戳 → 美东本地时间（3 月第二个周日 02:00 起夏令时，11 月第一个周日 02:00 止）。"""
    utc = datetime.fromtimestamp(ts, timezone.utc)
    start = _nth_sunday(utc.year, 3, 2).replace(hour=7, tzinfo=timezone.utc)
    end = _nth_sunday(utc.year, 11, 1).replace(hour=6, tzinfo=timezone.utc)
    offset = -4 if start <= utc < end else -5
    return utc.astimezone(timezone(timedelta(hours=offset)))


def is_market_closed(market: str, ts: float) -> bool:
    """是否在该市场的每周休市窗口（美东时间，仅覆盖周末与每日维护时段）。"""
    if market not in ("us", "fx", "futures"):
        return False  # 加密 24/7；未识别的品种不做休市假设
    et = us_eastern(ts)
    wd = et.weekday()            # Mon=0 ... Sun=6
    minute = et.hour * 60 + et.minute
    if market == "us":
        if wd >= 5:
            return True
        return not (9 * 60 + 30 <= minute < 16 * 60)
    close, reopen = 17 * 60, 18 * 60  # 每日 17:00–18:00 ET 维护
    if market == "fx":
        if wd == 4 and minute >= close:
            return True           # 周五收盘后
        if wd == 5:
            return True           # 周六全天
        if wd == 6 and minute < close:
            return True           # 周日 17:00 ET 前
        return close <= minute < reopen
    # 股指等期货：周五 17:00 ET 收，周日 18:00 ET 开
    if wd == 4 and minute >= close:
        return True
    if wd == 5:
        return True
    if wd == 6 and minute < reopen:
        return True
    return close <= minute < reopen
