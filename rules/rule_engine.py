"""盯盘规则引擎。

核心职责：
1. 按配置的规则逐条判定当前快照是否命中；
2. 阈值类规则采用「边沿触发」：只有从未命中变为命中（如价格上穿阈值）才提醒，
   持续满足不会反复弹窗；每条规则仍有独立冷却（cooldown_min）作为二次保护；
3. 首次观测只建立命中状态基线，不补发启动前就已满足条件的旧告警；
4. 静默时段内只记录告警不发出打扰；
5. 将命中状态、上次触发时间与最近告警历史持久化到 state.json，程序重启后不重复告警。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from collector.indicators import normalize_timeframe, rsi_key, timeframe_label
from collector.models import Snapshot

HISTORY_LIMIT = 100  # 最多保留的告警历史条数

# 本轮拿不到指标数据（如 K 线缺失）时的哨兵：保持原有命中状态，不重置边沿基线
_UNAVAILABLE = object()


@dataclass
class Alert:
    """一次命中的告警。"""

    rule_id: str
    rule_type: str
    title: str
    message: str
    timestamp: float
    detail: str = ""      # 账户与行情快照，用于邮件正文
    suppressed: bool = False  # 静默时段内为 True，仅记录不通知


class RuleEngine:
    """规则判定与状态管理。"""

    def __init__(self, config: Dict[str, Any], state_file: str = "state.json"):
        self.config = config
        self.state_file = state_file
        self.state: Dict[str, Any] = self._load_state()

    # ---------- 状态持久化 ----------

    def _load_state(self) -> Dict[str, Any]:
        """读取状态文件；文件损坏时回退到空状态，不影响主程序启动。"""
        if not os.path.exists(self.state_file):
            return {"last_triggered": {}, "history": [], "rule_state": {}}
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            state = {
                "last_triggered": data.get("last_triggered", {}),
                "history": data.get("history", [])[-HISTORY_LIMIT:],
                # 上轮各规则是否命中，用于边沿触发；旧版状态文件没有此字段
                "rule_state": data.get("rule_state", {}),
            }
            # 云端巡检会在同一个状态文件里额外保存「已处理到哪根 K 线」等自定义字段，
            # 原样保留，避免本地与云端共用状态格式时互相丢字段
            for extra_key, extra_val in data.items():
                if extra_key not in state:
                    state[extra_key] = extra_val
            return state
        except (OSError, ValueError):
            return {"last_triggered": {}, "history": [], "rule_state": {}}

    def _save_state(self) -> None:
        """原子写状态文件：先写临时文件再替换，避免异常退出导致 JSON 截断。"""
        directory = os.path.dirname(os.path.abspath(self.state_file))
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".state_", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.state_file)
        except OSError:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def save_state(self) -> None:
        """公开的状态落盘入口：云端巡检更新了自定义游标字段（如 bar_cursor）后调用。"""
        self._save_state()

    # ---------- 静默时段 ----------

    def is_quiet_now(self, now: Optional[float] = None) -> bool:
        """判断当前是否处于静默时段，支持跨午夜（如 23:00–07:00）。"""
        quiet = self.config.get("quiet_hours", {})
        if not quiet.get("enabled", False):
            return False
        try:
            start = datetime.strptime(str(quiet.get("start", "")), "%H:%M").time()
            end = datetime.strptime(str(quiet.get("end", "")), "%H:%M").time()
        except ValueError:
            return False

        current = datetime.fromtimestamp(now if now is not None else time.time()).time()
        if start <= end:
            return start <= current <= end
        # 跨午夜：23:00 之后 或 07:00 之前
        return current >= start or current <= end

    # ---------- 规则判定 ----------

    @staticmethod
    def _describe_rule(rule: Dict[str, Any], snap: Snapshot) -> Any:
        """返回 (标题, 说明)；未命中返回 None；数据缺失返回 _UNAVAILABLE。"""
        rtype = rule.get("type", "")
        threshold = float(rule.get("threshold", 0.0))
        symbol = str(rule.get("symbol", ""))

        if rtype == "disconnect":
            if snap.connected:
                return None
            return "MT5 终端掉线", snap.error or "无法连接 MT5 终端，请检查终端是否登录"

        if not snap.connected:
            # 断线时不做价格类判定，避免用过期数据误触发
            return None

        if rtype in ("price_above", "price_below"):
            quote = snap.quotes.get(symbol)
            if quote is None:
                return None
            if rtype == "price_above" and quote.bid >= threshold:
                return (
                    f"价格上破 · {symbol}",
                    f"{symbol} 当前买价 {quote.bid:.5f} 已达到上破阈值 {threshold:.5f}",
                )
            if rtype == "price_below" and quote.bid <= threshold:
                return (
                    f"价格下破 · {symbol}",
                    f"{symbol} 当前买价 {quote.bid:.5f} 已达到下破阈值 {threshold:.5f}",
                )
            return None

        if rtype in ("rsi_above", "rsi_below"):
            tf = normalize_timeframe(rule.get("timeframe", "1h"))
            try:
                period = max(2, int(rule.get("period", 14) or 14))
            except (TypeError, ValueError):
                period = 14
            value = snap.rsi.get(rsi_key(symbol, tf, period))
            if value is None:
                return _UNAVAILABLE  # 本轮尚未取到该组合的 RSI，保持原状态不重置基线
            tf_label = timeframe_label(tf)
            if rtype == "rsi_above" and value >= threshold:
                return (
                    f"RSI 上穿 · {symbol} {tf_label}",
                    f"{symbol} {tf_label} RSI({period}) 当前 {value:.1f}，已达到上穿阈值 {threshold:.1f}",
                )
            if rtype == "rsi_below" and value <= threshold:
                return (
                    f"RSI 下穿 · {symbol} {tf_label}",
                    f"{symbol} {tf_label} RSI({period}) 当前 {value:.1f}，已达到下穿阈值 {threshold:.1f}",
                )
            return None

        if snap.account is None:
            return None

        if rtype == "total_floating_loss" and snap.account.profit <= threshold:
            return (
                "总浮亏阈值触发",
                f"当前总浮亏 {snap.account.profit:+.2f}，已达到阈值 {threshold:+.2f}",
            )

        if rtype == "equity_below" and snap.account.equity <= threshold:
            return (
                "账户净值阈值触发",
                f"当前净值 {snap.account.equity:.2f}，已低于阈值 {threshold:.2f}",
            )

        return None

    @staticmethod
    def _snapshot_detail(snap: Snapshot) -> str:
        """生成邮件正文用的账户与行情快照文本。"""
        lines: List[str] = []
        if snap.account is not None:
            acc = snap.account
            lines.append(
                f"账户净值：{acc.equity:.2f} | 余额：{acc.balance:.2f} | "
                f"浮动盈亏：{acc.profit:+.2f} | 保证金：{acc.margin:.2f}"
            )
        if snap.positions:
            lines.append("持仓：")
            for p in snap.positions:
                lines.append(
                    f"  {p.symbol} {p.volume:.2f}手 开仓{p.price_open:.5f} "
                    f"现价{p.price_current:.5f} 盈亏{p.profit:+.2f}"
                )
        if snap.quotes:
            lines.append("自选报价：")
            for q in snap.quotes.values():
                lines.append(f"  {q.symbol} {q.bid:.5f}/{q.ask:.5f} ({q.change_pct:+.2f}%)")
        if snap.rsi:
            lines.append("RSI：")
            for key, value in snap.rsi.items():
                parts = key.split("|")
                if len(parts) == 3:
                    sym, tf, period = parts
                    lines.append(
                        f"  {sym} {timeframe_label(tf)} RSI({period})：{value:.1f}"
                    )
        return "\n".join(lines)

    def evaluate(self, snap: Snapshot, now: Optional[float] = None) -> List[Alert]:
        """对本轮快照执行全部启用规则，返回本轮新触发的告警列表。

        now：评估时刻（unix 秒）。默认取当前时间；云端巡检回放历史 K 线时传入
        该根 K 线的时间，这样邮件里的触发时间、冷却判断与静默时段都按 K 线时刻计算。
        """
        now = time.time() if now is None else float(now)
        quiet = self.is_quiet_now(now)
        alerts: List[Alert] = []
        last_triggered: Dict[str, float] = self.state["last_triggered"]
        rule_states: Dict[str, bool] = self.state.setdefault("rule_state", {})
        state_changed = False

        for rule in self.config.get("rules", []):
            if not rule.get("enabled", True):
                continue
            rule_id = str(rule.get("id") or f"{rule.get('type')}_{rule.get('symbol', '')}")
            hit = self._describe_rule(rule, snap)
            if hit is _UNAVAILABLE:
                # 数据缺失（如 K 线暂未取到）时跳过本轮，不把它当成「未命中」而重置状态
                continue
            is_hit = hit is not None

            # 记录上轮命中状态；首次观测只建立基线，不补发启动前就满足条件的旧告警
            has_baseline = rule_id in rule_states
            was_hit = bool(rule_states.get(rule_id))
            if rule_states.get(rule_id) != is_hit:
                rule_states[rule_id] = is_hit
                state_changed = True

            # 边沿触发：只有「未命中 → 命中」才提醒，持续在阈值上方不反复弹窗
            if not is_hit or was_hit or not has_baseline:
                continue

            cooldown_sec = max(0.0, float(rule.get("cooldown_min", 15))) * 60.0
            prev = float(last_triggered.get(rule_id, 0.0))
            if now - prev < cooldown_sec:
                continue  # 冷却中，直接跳过

            title, message = hit
            alert = Alert(
                rule_id=rule_id,
                rule_type=str(rule.get("type", "")),
                title=title,
                message=message,
                timestamp=now,
                detail=self._snapshot_detail(snap),
                suppressed=quiet,
            )
            alerts.append(alert)
            last_triggered[rule_id] = now
            self.state["history"].append(
                {
                    "time": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
                    "title": title,
                    "message": message,
                    "rule_id": rule_id,
                    "suppressed": quiet,
                }
            )

        if alerts or state_changed:
            self.state["history"] = self.state["history"][-HISTORY_LIMIT:]
            self._save_state()
        return alerts
