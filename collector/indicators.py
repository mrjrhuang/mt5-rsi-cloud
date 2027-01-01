"""技术指标计算与周期定义（RSI 等）。

纯函数、不依赖 MetaTrader5 包，采集器、规则引擎、提醒面板与 Demo 共用。
RSI 采用 Wilder 平滑（与 MT5、TradingView 默认 RSI 口径一致），
基于 K 线收盘价计算，当前未收盘 K 线也会计入，因此数值随行情实时变动。

周期统一用「数字 + 单位」的小写字符串表示：如 1m / 30m / 2h / 1d，
支持任意正整数（如 45m、2h、3d），采集器对 MT5 原生周期之外的组合
会先拉取可整除的基准周期再聚合。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# 常用周期的中文展示标签（面板与告警文案用）
TIMEFRAME_LABELS: Dict[str, str] = {
    "1m": "1分钟",
    "5m": "5分钟",
    "15m": "15分钟",
    "30m": "30分钟",
    "1h": "1小时",
    "4h": "4小时",
    "1d": "日线",
}

# 单位：分钟 / 小时 / 日
UNIT_MINUTES = {"m": 1, "h": 60, "d": 1440}
UNIT_LABELS = {"m": "分钟", "h": "小时", "d": "日"}

# 兼容用户手写 M1 / H1 / D1 等 MT5 风格写法
_MT5_STYLE = re.compile(r"^([mhd])(\d+)$")
_NUM_UNIT = re.compile(r"^(\d+)([mhd])$")

# 自动替换中文单位，方便配置里直接写 "30分钟" / "2小时" / "日线"
_CN_REPLACE = (("分钟", "m"), ("小时", "h"), ("日线", "d"), ("天", "d"))


def _parse(value: Any) -> Optional[Tuple[int, str]]:
    """把周期文本解析为 (数字, 单位 m/h/d)；无法识别返回 None。"""
    text = str(value or "").strip().lower()
    if not text:
        return None
    for cn, unit in _CN_REPLACE:
        if cn in text:
            text = text.replace(cn, unit)
    text = text.replace(" ", "")
    # 只写了单位（如「小时」「日线」）时按 1 个处理
    if text in UNIT_MINUTES:
        return 1, text
    m = _NUM_UNIT.match(text)
    if m:
        n, unit = int(m.group(1)), m.group(2)
    else:
        m = _MT5_STYLE.match(text)
        if not m:
            return None
        unit, n = m.group(1), int(m.group(2))
    if n < 1:
        return None
    return min(n, 99999), unit


def normalize_timeframe(value: Any, default: str = "1h") -> str:
    """把周期写法标准化为「数字+单位」小写串（如 30m / 2h / 1d）。"""
    parsed = _parse(value)
    if parsed is None:
        parsed = _parse(default) or (1, "h")
    return f"{parsed[0]}{parsed[1]}"


def parse_timeframe(value: Any, default: str = "1h") -> Tuple[int, str]:
    """返回 (数字, 单位)，非法值回退到默认周期。"""
    parsed = _parse(value)
    if parsed is None:
        parsed = _parse(default) or (1, "h")
    return parsed


def timeframe_minutes(value: Any, default: str = "1h") -> int:
    """把周期换算成总分钟数，用于缓存时长与聚合计算。"""
    n, unit = parse_timeframe(value, default)
    return n * UNIT_MINUTES[unit]


def timeframe_label(value: Any) -> str:
    """周期的中文标签：1d 显示「日线」，其余显示「N分钟 / N小时 / N日」。"""
    n, unit = parse_timeframe(value)
    if unit == "d" and n == 1:
        return "日线"
    return f"{n}{UNIT_LABELS[unit]}"


def rsi_key(symbol: str, timeframe: Any, period: int = 14) -> str:
    """Snapshot.rsi 的字典键：品种|周期|参数，保证同品种不同周期/参数互不覆盖。"""
    tf = normalize_timeframe(timeframe)
    return f"{symbol}|{tf}|{max(2, int(period or 14))}"


def rsi_targets_from_rules(rules: Optional[Iterable[Dict[str, Any]]]) -> List[Tuple[str, str, int]]:
    """从规则配置中提取需要采集 RSI 的 (品种, 周期, 参数) 组合并去重。"""
    targets: List[Tuple[str, str, int]] = []
    seen = set()
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        if rule.get("type") not in ("rsi_above", "rsi_below"):
            continue
        symbol = str(rule.get("symbol", "")).strip()
        if not symbol:
            continue
        tf = normalize_timeframe(rule.get("timeframe", "1h"))
        try:
            period = max(2, int(rule.get("period", 14) or 14))
        except (TypeError, ValueError):
            period = 14
        item = (symbol, tf, period)
        if item not in seen:
            seen.add(item)
            targets.append(item)
    return targets


def quote_rsi_targets(
    symbols: Optional[Iterable[str]], chart_config: Optional[Dict[str, Any]] = None, period: int = 14
) -> List[Tuple[str, str, int]]:
    """报价旁 RSI 需要的 (品种, 图表周期, 参数) 组合：始终跟随 chart.timeframe。"""
    tf = normalize_timeframe((chart_config or {}).get("timeframe", "1m"), "1m")
    p = max(2, int(period or 14))
    targets: List[Tuple[str, str, int]] = []
    seen = set()
    for symbol in symbols or []:
        s = str(symbol or "").strip()
        if s and s not in seen:
            seen.add(s)
            targets.append((s, tf, p))
    return targets


def _rsi_from_averages(avg_gain: float, avg_loss: float) -> float:
    """由平滑后的平均涨幅/跌幅换算 RSI。"""
    if avg_loss <= 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def compute_rsi_series(closes: Sequence[float], period: int = 14) -> List[Optional[float]]:
    """按 Wilder 平滑计算整条 RSI 序列，与 closes 一一对齐。

    前 period 根数据不足以形成首个平均值，对应位置为 None；之后逐根用
    avg = (avg * (period - 1) + 当前值) / period 平滑，口径与 MT5 一致。
    折叠态小 K 线图的 RSI 曲线直接使用该序列。
    """
    period = int(period or 14)
    n = len(closes)
    series: List[Optional[float]] = [None] * n
    if period < 2 or n < period + 1:
        return series

    gains: List[float] = []
    losses: List[float] = []
    prev = float(closes[0])
    for value in closes[1:]:
        cur = float(value)
        delta = cur - prev
        gains.append(delta if delta > 0 else 0.0)
        losses.append(-delta if delta < 0 else 0.0)
        prev = cur

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    series[period] = _rsi_from_averages(avg_gain, avg_loss)
    for idx in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[idx]) / period
        avg_loss = (avg_loss * (period - 1) + losses[idx]) / period
        series[idx + 1] = _rsi_from_averages(avg_gain, avg_loss)
    return series


def compute_rsi(closes: Sequence[float], period: int = 14) -> Optional[float]:
    """按 Wilder 平滑计算 RSI 最新值；数据不足或参数非法时返回 None。

    公式：
      avg_gain / avg_loss 先取前 period 根的简单平均，之后逐根平滑；
      RSI = 100 - 100 / (1 + avg_gain / avg_loss)。
    """
    series = compute_rsi_series(closes, period)
    for value in reversed(series):
        if value is not None:
            return float(value)
    return None
