"""统一数据模型。

采集层（真实 MT5 或 Demo）只输出 Snapshot，界面层与规则层不直接依赖
MetaTrader5 包，这样在没装 MT5 终端的机器上也能完整运行与验证 UI/告警链路。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Quote:
    """单个品种的实时报价。"""

    symbol: str
    bid: float
    ask: float
    # 当日涨跌幅（%），由日线前一根收盘价计算；取不到时保持 0.0
    change_pct: float = 0.0
    today_open: float = 0.0  # 今日开盘价（MT5 D1 当日 K 线开盘价）
    prev_close: float = 0.0  # 昨收价（MT5 D1 前一根 K 线收盘价）
    change_abs: float = 0.0  # 当日涨跌额 = bid - prev_close

    @property
    def spread(self) -> float:
        """买卖价差，保留足够精度供展示。"""
        return max(0.0, self.ask - self.bid)


@dataclass
class Position:
    """一笔未平仓持仓。"""

    symbol: str
    volume: float
    price_open: float
    price_current: float
    profit: float
    tp: float = 0.0  # 止盈价，0 表示未设置
    sl: float = 0.0  # 止损价，0 表示未设置
    direction: int = 1  # 1=Buy 买入，-1=Sell 卖出
    ticket: int = 0  # MT5 持仓编号，平仓时用于精确指定持仓；0 表示未知（界面不提供平仓）


@dataclass
class TradeResult:
    """一次平仓请求的结果。ok=True 表示已成交（全部或部分），message 面向用户展示。"""

    ok: bool
    message: str
    retcode: int = 0  # MT5 order_send 的 retcode，便于排查；非 MT5 场景为 0
    volume: float = 0.0  # 实际平掉的手数


@dataclass
class Account:
    """账户资金概况，币种跟随 MT5 账户货币。"""

    balance: float
    equity: float
    margin: float
    profit: float  # 持仓总浮动盈亏
    today_realized: float = 0.0  # 今日已平仓落袋盈亏（profit + swap + commission）
    login: int = 0               # 交易账号
    currency: str = ""           # 账户货币，如 USC / USD

    @property
    def margin_level_pct(self) -> float:
        """保证金占用率（%），用于看板展示。"""
        if self.equity <= 0:
            return 0.0
        return self.margin / self.equity * 100.0


@dataclass
class Candle:
    """单根 K 线（OHLC）。"""

    time: float
    open: float
    high: float
    low: float
    close: float


@dataclass
class MiniChart:
    """折叠态盯盘小图数据：某自选品种最近若干根 K 线与对齐的 RSI 序列。"""

    symbol: str
    timeframe: str
    candles: List[Candle] = field(default_factory=list)
    rsi_period: int = 14
    # 与 candles 一一对齐；数据不足的位置为 None
    rsi_series: List[Optional[float]] = field(default_factory=list)

    @property
    def rsi(self) -> Optional[float]:
        """最新 RSI 值（取序列末尾有效值）。"""
        for value in reversed(self.rsi_series):
            if value is not None:
                return float(value)
        return None


@dataclass
class Snapshot:
    """一次采集的完整快照。

    connected=False 时 account/positions/quotes 可能是上一次的有效值或空值，
    规则层据此判断是否触发「终端掉线」告警。
    """

    connected: bool
    timestamp: float
    account: Optional[Account] = None
    positions: List[Position] = field(default_factory=list)
    quotes: Dict[str, Quote] = field(default_factory=dict)
    error: str = ""
    # 周期指标值，键为 "品种|周期|参数"（见 indicators.rsi_key），如 XAUUSDc|1h|14
    rsi: Dict[str, float] = field(default_factory=dict)
    # 折叠态「盯盘状态」小 K 线图数据
    chart: Optional[MiniChart] = None
