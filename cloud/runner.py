"""云端 RSI 巡检入口（GitHub Actions 定时执行，不需要本地电脑开机）。

一次运行做四件事：
1. 读取 cloud/cloud_config.yaml，只取 1m/5m/15m/30m/1h/4h/1d 周期的 RSI 规则，按 symbols 映射到数据源代码；
2. 按 (品种, 周期) 拉取最近 N 根 K 线，从「上次处理到的 K 线」之后逐根重放 Wilder RSI，复用本机看板的
   rules.rule_engine（边沿触发、冷却、静默时段全部沿用），并能补抓两次运行之间「冲上去又回落」
   的穿越；v1.34 起已收盘超过 alert_max_age_sec（默认 30 分钟）的积压告警不再补发邮件，
   避免「数据源断档恢复后收到几个小时前的提醒」造成困惑；
3. 命中的告警用现有 notify.email_notifier 通过 SMTP 发邮件（授权码只从环境变量读取）；
4. 把规则命中状态与「已处理到哪根 K 线」（bar_cursor）写回 state.json，由 workflow 的
   actions/cache 在下次运行时恢复，避免重复发送，也保证断档后能续上。

命令行：
    python cloud/runner.py                 # 正常巡检一次
    python cloud/runner.py --dry-run       # 只评估并打印，不发邮件
    python cloud/runner.py --test-email    # 只发一封测试邮件，验证 SMTP 与授权码
    python cloud/runner.py --config PATH   # 指定配置文件（默认 cloud/cloud_config.yaml）
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

# 直接 `python cloud/runner.py` 运行时 sys.path[0] 是 cloud/ 目录，
# 先把项目根目录（mt5_dashboard）加进搜索路径，才能复用 rules / collector / notify 包
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import yaml  # noqa: E402  (第三方依赖，workflow 里会 pip install pyyaml)

from collector.indicators import (  # noqa: E402
    compute_rsi_series,
    normalize_timeframe,
    rsi_key,
    rsi_targets_from_rules,
    timeframe_label,
)
from collector.models import Candle, Snapshot  # noqa: E402
from cloud.providers import (  # noqa: E402
    CLOUD_TIMEFRAMES,
    TIMEFRAME_SECONDS,
    ProviderChain,
    ProviderError,
    build_provider_chain,
)
from cloud.market_hours import is_market_closed, market_of  # noqa: E402
from notify.email_notifier import EmailNotifier  # noqa: E402
from rules.rule_engine import Alert, RuleEngine  # noqa: E402

# 云端只跑「纯行情」的 RSI 规则；账户类规则（浮亏/净值/掉线）依赖 MT5 实时数据，留在本地
RSI_RULE_TYPES = ("rsi_above", "rsi_below")
# CLOUD_TIMEFRAMES 由 cloud.providers 统一定义（v1.29 支持 7 档周期）
DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cloud_config.yaml")


POLL_MINUTES = (5, 6, 10, 15, 30)
AUTO_OFFSET = 2  # 每小时第 2 分钟起步，错开整点


def poll_minutes(minutes: int, offset: int = AUTO_OFFSET) -> str:
    """生成明确的分钟列表，避免依赖不同调度器对「范围/步长」的解析差异。"""
    if minutes not in POLL_MINUTES:
        raise ValueError("云端巡检间隔无效，请重新部署")
    return ",".join(str(m) for m in range(offset, 60, minutes))


def poll_cron(minutes: int, offset: int = AUTO_OFFSET) -> str:
    return poll_minutes(minutes, offset) + " * * * *"


def poll_slot(now: float, minutes: int, offset: int = AUTO_OFFSET) -> int:
    if minutes not in POLL_MINUTES:
        raise ValueError("云端巡检间隔无效，请重新部署")
    return int(now) - (int(now) - offset * 60) % (minutes * 60)


@dataclass
class RunResult:
    """一次巡检的结果汇总，供日志与测试断言使用。"""

    ok: bool = True
    alerts: List[Alert] = field(default_factory=list)       # 本轮新触发的告警（含静默期内的）
    sent: int = 0                                            # 成功发出的邮件数
    symbols_ok: int = 0                                      # 成功取到新鲜行情的品种数
    closed: int = 0                                          # 处于休市时段、正常跳过的品种数
    skipped_rules: List[str] = field(default_factory=list)   # 被跳过的规则及原因
    notes: List[str] = field(default_factory=list)           # 提示信息（行情停滞等）
    errors: List[str] = field(default_factory=list)
    state_path: str = ""
    checked_at: int = 0
    groups: int = 0
    td_attempts: int = 0
    duplicate: bool = False

    def receipt(self) -> str:
        # 仅将非敏感的聚合计数附加到原状态缓存键，不暴露品种、阈值或地址。
        # v3 增加休市跳过数量，与真正的行情过期/取数失败分开。
        return (
            f"v3-{self.checked_at}-{self.td_attempts}-"
            f"{self.symbols_ok}-{self.closed}-{self.groups}"
        )

    @property
    def deliverable(self) -> List[Alert]:
        """需要真正发邮件的告警（排除静默时段内被抑制的）。"""
        return [a for a in self.alerts if not a.suppressed]


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def load_config(path: str) -> Dict[str, Any]:
    """读取云端配置；state_file 相对路径按配置文件所在目录解析。"""
    with open(path, "r", encoding="utf-8-sig") as f:
        cfg = yaml.safe_load(f) or {}
    if not isinstance(cfg, dict):
        raise ValueError("配置文件格式错误：顶层必须是键值映射")

    base = os.path.dirname(os.path.abspath(path))
    state_file = str(cfg.get("state_file") or "state.json")
    if not os.path.isabs(state_file):
        state_file = os.path.normpath(os.path.join(base, state_file))
    cfg["state_file"] = state_file

    # 允许用环境变量覆盖收件人/发件人：仓库设为公开时可以把邮箱从配置文件里拿掉
    email_cfg = cfg.setdefault("notify", {}).setdefault("email", {})
    if not isinstance(email_cfg, dict):
        raise ValueError("配置错误：notify.email 必须是键值映射")
    to_env = str(os.environ.get("MT5_CLOUD_EMAIL_TO", "") or "").strip()
    if to_env:
        email_cfg["recipients"] = [item.strip() for item in to_env.split(",") if item.strip()]
    from_env = str(os.environ.get("MT5_CLOUD_EMAIL_FROM", "") or "").strip()
    if from_env:
        email_cfg["sender"] = from_env
    return cfg


def select_rules(cfg: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """挑出云端可执行的 RSI 规则（7 档周期），并返回被跳过规则的原因说明。"""
    active: List[Dict[str, Any]] = []
    skipped: List[str] = []
    symbol_maps = cfg.get("symbols") or {}
    for rule in cfg.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        if not rule.get("enabled", True):
            continue  # 明确禁用的规则直接忽略，不算异常
        rtype = str(rule.get("type") or "")
        rule_id = str(rule.get("id") or f"{rtype}_{rule.get('symbol', '')}")
        if rtype not in RSI_RULE_TYPES:
            skipped.append(f"{rule_id}：{rtype or '未知类型'} 依赖账户/持仓数据，云端只跑 RSI 规则")
            continue
        symbol = str(rule.get("symbol") or "").strip()
        if not symbol:
            skipped.append(f"{rule_id}：缺少 symbol")
            continue
        tf = normalize_timeframe(rule.get("timeframe", "1h"))
        if tf not in CLOUD_TIMEFRAMES:
            skipped.append(
                f"{rule_id}：周期 {tf} 暂不支持（云端支持 {'/'.join(CLOUD_TIMEFRAMES)}）"
            )
            continue
        if symbol not in symbol_maps:
            skipped.append(f"{rule_id}：品种 {symbol} 未在 symbols 段配置数据源代码")
            continue
        active.append(rule)
    return active, skipped


def _recipients_text(cfg: Dict[str, Any]) -> str:
    """返回收件人摘要，用于日志（不打印授权码）。"""
    email_cfg = (cfg.get("notify") or {}).get("email") or {}
    recipients = [str(r) for r in email_cfg.get("recipients") or [] if r]
    return f"{len(recipients)} 个收件地址" if recipients else "（未配置收件人）"


def _fmt_cooldown(minutes: float) -> str:
    """把冷却分钟数转成人类可读文本（90 → 1.5小时，10080 → 7天）。"""
    try:
        m = float(minutes)
    except (TypeError, ValueError):
        return "—"
    if m <= 0:
        return "无冷却"
    if m < 60:
        return f"{int(m)}分钟" if m == int(m) else f"{m:g}分钟"
    if m < 1440:
        hours = m / 60.0
        return f"{int(hours)}小时" if hours == int(hours) else f"{hours:g}小时"
    days = m / 1440.0
    return f"{int(days)}天" if days == int(days) else f"{days:g}天"


def build_rules_summary(cfg: Dict[str, Any]) -> str:
    """生成当前提醒设置的文本摘要（用于测试邮件正文与日志）。

    v1.44：测试邮件不再只是「通道通了」，而是同时核对一遍当前云端生效的
    巡检频率、数据源链路与启用的规则清单。
    """
    cloud_cfg = cfg.get("cloud") or {}
    active, skipped = select_rules(cfg)
    lines: List[str] = ["【当前提醒设置】", ""]

    poll_min = int(cloud_cfg.get("poll_min") or 6)
    lines.append(f"巡检频率：每 {poll_min} 分钟（GitHub Actions 云端定时）")
    stale_after = int(float(cloud_cfg.get("stale_after_sec") or 300))
    lines.append(f"行情停滞判定：最新K线超过 {stale_after} 秒未更新时本轮跳过")
    lines.append(
        "积压处理：已收盘超过 "
        f"{int(float(cloud_cfg.get('alert_max_age_sec') or 1800) / 60)} 分钟的触发不再补发；"
        "手动「立即巡检」只报最新一根K线的状态"
    )

    # 数据源链
    try:
        chain = build_provider_chain(cfg)
        names = " → ".join(p.label for p in chain.providers) if chain.providers else "默认链"
    except Exception:
        names = "默认链"
    lines.append(f"数据源：{names}")
    lines.append("")

    if not active:
        lines.append("启用规则：无（没有可执行的 RSI 规则）")
        return "\n".join(lines)

    # 按 (品种, 周期) 分组聚合展示，避免逐条刷屏
    grouped: Dict[Tuple[str, str], List[Tuple[int, str, float]]] = {}
    cooldown: Dict[Tuple[str, str], float] = {}
    for rule in active:
        key = (str(rule.get("symbol")), str(rule.get("timeframe")))
        grouped.setdefault(key, []).append(
            (int(rule.get("period") or 14), str(rule.get("type")), float(rule.get("threshold") or 0))
        )
        cd = rule.get("cooldown_min")
        if cd is not None:
            cooldown.setdefault(key, float(cd))
    lines.append(f"启用规则：{len(active)} 条（{len(grouped)} 个 品种×周期 组合）")
    for (symbol, tf), items in sorted(grouped.items()):
        period = items[0][0]
        upper = next((t for _, ty, t in items if ty == "rsi_above"), None)
        lower = next((t for _, ty, t in items if ty == "rsi_below"), None)
        cond = ""
        if upper is not None and lower is not None:
            cond = f"≥{upper:g} / ≤{lower:g}"
        elif upper is not None:
            cond = f"≥{upper:g}"
        elif lower is not None:
            cond = f"≤{lower:g}"
        cd_txt = _fmt_cooldown(cooldown.get((symbol, tf)))
        lines.append(
            f"  · {symbol} {timeframe_label(tf)}：RSI({period}) {cond}（冷却 {cd_txt}）"
        )
    if skipped:
        lines.append(f"另有 {len(skipped)} 条规则云端不可执行（已自动跳过）")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 单次巡检
# --------------------------------------------------------------------------

def _fmt_time(stamp: float) -> str:
    """把 unix 时间按本机时区格式化（workflow 里 TZ=Asia/Shanghai，即北京时间）。"""
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")


def _decorate_detail(
    detail: str, symbol: str, timeframe: str, bar: Candle, via: str, closed: bool
) -> str:
    """在规则引擎生成的快照文本后面补充云端专属信息（K 线价、数据源、是否盘中）。"""
    lines: List[str] = []
    if detail:
        lines.append(detail.rstrip())
    state_txt = "已收盘" if closed else "盘中未收盘（收盘后 RSI 可能回落，仅供参考）"
    lines.append(f"K 线：{symbol} {timeframe_label(timeframe)} 收盘价 {bar.close:.5f}（{state_txt}）")
    lines.append(f"数据源：{via}")
    lines.append("说明：本邮件由 GitHub Actions 云端定时任务发出，本地电脑无需开机。")
    return "\n".join(lines)


def _next_eval_indices(candles: List[Candle], cursor: float) -> List[int]:
    """需要评估的 K 线下标：游标之后的全部 K 线 + 始终重估最后一根（可能还在形成中）。"""
    indices = [i for i, candle in enumerate(candles) if candle.time > cursor]
    last_idx = len(candles) - 1
    if last_idx not in indices:
        indices.append(last_idx)
    indices.sort()
    return indices


def run_once(
    cfg: Dict[str, Any],
    *,
    now: Optional[float] = None,
    dry_run: bool = False,
    fresh_only: bool = False,
    automatic: bool = False,
    recovery_slot: Optional[int] = None,
    chain: Optional[ProviderChain] = None,
    notifier: Optional[EmailNotifier] = None,
    log: Callable[[str], None] = print,
) -> RunResult:
    """执行一次云端巡检：取数 → 回放 RSI → 判定规则 → 发邮件 → 保存状态。

    v1.44：``fresh_only``（手动「立即巡检」用）只评估每个 品种×周期 的**最后一根**
    K 线，不回放游标之后的历史触发；且已收盘超过 ``fresh_max_age_sec``（默认 120
    秒）的最后一根也跳过——用户手动点巡检想看的是「现在」的状态，而不是几分钟
    前积压的触发。游标照常推进，边沿触发状态不受影响。
    """
    now = time.time() if now is None else float(now)
    cloud_cfg = cfg.get("cloud") or {}
    result = RunResult(state_path=str(cfg.get("state_file") or "state.json"), checked_at=int(now))
    if automatic and (fresh_only or dry_run):
        raise ValueError("自动巡检不能混用手动试运行或只看末根模式")
    if recovery_slot is not None and not automatic:
        raise ValueError("补检必须使用自动巡检模式")

    active, skipped = select_rules(cfg)
    result.skipped_rules = skipped
    for line in skipped:
        log(f"[跳过] {line}")
    if not active:
        result.ok = False
        result.errors.append("没有可执行的 RSI 规则（检查 cloud_config.yaml 的 rules 与 symbols）")
        log(f"[错误] {result.errors[-1]}")
        return result

    # 目标：每个 (品种, 周期) 需要哪些 RSI 周期参数；同组合只取一次行情，省 API 额度
    targets = rsi_targets_from_rules(active)
    grouped: Dict[Tuple[str, str], List[int]] = {}
    for symbol, tf, period in targets:
        grouped.setdefault((symbol, tf), [])
        if period not in grouped[(symbol, tf)]:
            grouped[(symbol, tf)].append(period)
    max_period = max(max(periods) for periods in grouped.values())

    lookback = int(cloud_cfg.get("lookback_bars") or 90)
    lookback = max(lookback, max_period + 5)
    stale_after = float(cloud_cfg.get("stale_after_sec") or 300)
    # v1.34 过期告警不补发：此前长期失败后（如数据源断档）恢复的第一轮会把积压的
    # 旧 K 线触发逐条补发，用户收到「几个小时前」的提醒造成困惑。
    # 已收盘且收盘时间早于 alert_max_age_sec（默认 30 分钟）的告警只记录、不发邮件；
    # 规则引擎已把触发状态写入 state.json，边沿触发不会重复，跳过是安全的。
    alert_max_age = float(cloud_cfg.get("alert_max_age_sec") or 1800)
    # v1.44 手动「立即巡检」的更紧过期窗口：只认最新一根，且收盘超过 2 分钟即视为
    # 旧事件（数据源延迟也会让「最新已收盘」滞后，2 分钟内的仍算当前状态）
    fresh_max_age = float(cloud_cfg.get("fresh_max_age_sec") or 120)

    if chain is None:
        try:
            chain = build_provider_chain(cfg)
        except ProviderError as exc:
            result.ok = False
            result.errors.append(str(exc))
            log(f"[错误] {exc}")
            return result

    # dry-run 用状态文件的临时副本评估，跑完即丢，不会吃掉本该发出的提醒
    tmp_dir = ""
    engine_state_path = result.state_path
    if dry_run:
        tmp_dir = tempfile.mkdtemp(prefix="rsi_dry_")
        engine_state_path = os.path.join(tmp_dir, "state.json")
        if os.path.exists(result.state_path):
            shutil.copyfile(result.state_path, engine_state_path)

    # 规则引擎：沿用本机的边沿触发 + 冷却 + 静默时段 + state.json 持久化
    engine = RuleEngine(
        {"rules": active, "quiet_hours": cfg.get("quiet_hours") or {}},
        engine_state_path,
    )
    cursor = engine.state.get("bar_cursor")
    if not isinstance(cursor, dict):
        cursor = {}
        engine.state["bar_cursor"] = cursor

    result.groups = len(grouped)
    td_providers = [p for p in getattr(chain, "providers", []) if getattr(p, "name", "") == "twelvedata"]
    td_before = sum(getattr(p, "http_attempts", 0) for p in td_providers)
    if automatic:
        # 所有自动来源共用同一并发组、游标和窗口。积压数小时只查当前轮，不逐次补发。
        interval = int(cloud_cfg.get("poll_min") or 6)
        start = poll_slot(now, interval)
        last = engine.state.get("last_auto_attempt", 0)
        previous = engine.state.get("last_check_attempt", 0)
        if not isinstance(last, (int, float)) or not isinstance(previous, (int, float)) or max(last, previous) > now:
            raise ValueError("巡检状态时间异常，已暂停本轮自动取数")
        if recovery_slot is not None:
            if recovery_slot != start:
                result.duplicate = True
                log("[补检跳过] 任务已过期，不追补过去的时段")
                return result
            if not cursor or result.groups > 8 or result.groups * (1440 // interval) > 800:
                raise ValueError("无法核实上轮游标或超出补检用量保护线，未发起取数")
        if last >= start or now - max(last, previous) < 60:
            result.duplicate = True
            log("[自动去重] 本时段已巡检或距上一轮不足一分钟，不取数、不发信")
            return result
        engine.state["last_auto_attempt"] = int(now)
    if not dry_run:
        engine.state["last_check_attempt"] = int(now)
        if automatic:
            engine.save_state()  # 即使取数失败，也要阻止同一时段再发起自动请求。
            if engine._load_state().get("last_auto_attempt") != int(now):
                raise OSError("无法保存自动巡检标记，已停止本轮取数")

    symbols_cfg = cfg.get("symbols") or {}
    for (symbol, tf), periods in grouped.items():
        # 补检不追打限流接口；恢复复用数据源的原策略，避免影响随后手动或定时检查。
        saved_retries = [(p, p.retries) for p in td_providers if hasattr(p, "retries")] if recovery_slot is not None else []
        try:
            for provider, _ in saved_retries:
                provider.retries = 0
            candles, via = chain.fetch(symbol, tf, lookback)
        except ProviderError as exc:
            result.errors.append(f"{symbol} {tf} 取数失败：{exc}")
            log(f"[取数失败] {symbol} {tf}：{exc}")
            continue
        finally:
            for provider, retries in saved_retries:
                provider.retries = retries
        if not candles:
            result.errors.append(f"{symbol} {tf} 未取到任何 K 线")
            continue

        fallback = getattr(chain, "last_fallback", [])
        if fallback:
            log(f"[数据源回退] {symbol} {tf}：{'；'.join(fallback)} → {via}")
        # 长周期 K 线本身的更新间隔就长（尤其日线周末休市），停滞阈值按周期放宽
        tf_stale = max(
            stale_after,
            4 * 86400 if tf == "1d" else TIMEFRAME_SECONDS.get(tf, 60) * 3,
        )
        age = now - candles[-1].time
        if age > tf_stale:
            span = f"{age / 3600:.1f} 小时" if age >= 3600 else f"{age:.0f} 秒"
            if is_market_closed(market_of(symbols_cfg, symbol), now):
                result.closed += 1
                note = f"{symbol} {tf}：休市时段，最新 K 线已是 {span}前，本轮跳过"
                result.notes.append(note)
                log(f"[休市跳过] {note}")
            else:
                note = f"{symbol} {tf}：最新 K 线已是 {span}前（数据源延迟或非交易时段），本轮跳过"
                result.notes.append(note)
                log(f"[行情停滞] {note}")
            continue

        result.symbols_ok += 1
        key = f"{symbol}|{tf}"
        prev_cursor = float(cursor.get(key) or 0.0)
        if fresh_only:
            # 只评估最新一根：历史回放跳过（游标照常推进，状态不吃掉边沿）
            indices = [len(candles) - 1]
        else:
            indices = _next_eval_indices(candles, prev_cursor)
        closes = [c.close for c in candles]
        tf_sec = TIMEFRAME_SECONDS.get(tf, 60)
        log(
            f"[{symbol} {tf}] {via} 取回 {len(candles)} 根，处理 {len(indices)} 根"
            f"（最新 {_fmt_time(candles[-1].time)}）"
        )

        for period in sorted(periods):
            series = compute_rsi_series(closes, period)
            for idx in indices:
                value = series[idx]
                if value is None:
                    continue  # 前 period 根数据不足，跳过
                bar = candles[idx]
                closed = (bar.time + tf_sec) <= now
                stamp = bar.time if closed else now
                snap = Snapshot(
                    connected=True,
                    timestamp=stamp,
                    rsi={rsi_key(symbol, tf, period): float(value)},
                )
                for alert in engine.evaluate(snap, now=stamp):
                    alert.detail = _decorate_detail(alert.detail, symbol, tf, bar, via, closed)
                    # v1.44：立即巡检只报「现在」——最新一根已收盘超过 fresh 窗口即视为旧事件
                    if fresh_only and closed and (now - bar.time) > fresh_max_age:
                        result.notes.append(
                            f"{symbol} {tf}：{alert.title}（K 线收盘于 "
                            f"{_fmt_time(bar.time)}，手动巡检只报最新状态，视为旧事件不发送）"
                        )
                        log(
                            f"[旧事件跳过] {alert.title}｜{symbol} {tf}｜"
                            f"K 线收盘 {_fmt_time(bar.time)}（滞后 {now - bar.time:.0f} 秒）"
                        )
                        continue
                    # v1.34：积压补发的历史告警不再打扰（默认收盘超过 30 分钟即视为过期）
                    if closed and (now - bar.time) > alert_max_age:
                        result.notes.append(
                            f"{symbol} {tf}：{alert.title}（K 线收盘于 "
                            f"{_fmt_time(bar.time)}，已超过 {int(alert_max_age / 60)} 分钟，视为过期不补发）"
                        )
                        log(
                            f"[过期跳过] {alert.title}｜{symbol} {tf}｜"
                            f"K 线收盘 {_fmt_time(bar.time)}（积压 {now - bar.time:.0f} 秒）"
                        )
                        continue
                    result.alerts.append(alert)
                    log(f"[触发] {alert.title}｜{alert.message}")

        # 游标推进到本次见到的最新 K 线（盘中那根下次仍会被重估）
        new_cursor = max(prev_cursor, candles[-1].time)
        if new_cursor > prev_cursor:
            cursor[key] = new_cursor
            engine.save_state()

    # 手动检查即使未推进游标也要保留最近尝试；云端失败时仍需缓存请求回执。
    if not dry_run and not automatic and (fresh_only or result.symbols_ok or os.environ.get("GITHUB_OUTPUT")):
        engine.save_state()

    # 发邮件：静默时段内命中的只记录不发送（规则引擎已标记 suppressed）
    for alert in result.alerts:
        if alert.suppressed:
            log(f"[静默] {alert.title}（静默时段仅记录不发送）")
    deliverable = result.deliverable
    if not deliverable:
        log("[结果] 本轮无新触发")
    elif dry_run:
        for alert in deliverable:
            log(f"[dry-run] 将发送：{alert.title}｜{alert.message}")
    else:
        if notifier is None:
            notifier = EmailNotifier(cfg)
        for alert in deliverable:
            ok, message = notifier.send(alert)
            if ok:
                result.sent += 1
                log(f"[邮件] 已发送：{alert.title} → {_recipients_text(cfg)}")
            else:
                result.errors.append(f"邮件发送失败（{alert.rule_id}）：{message}")
                log(f"[邮件失败] {alert.title}：{message}")

    attempts = getattr(chain, "attempts", None)
    result.td_attempts = sum(getattr(p, "http_attempts", 0) for p in td_providers) - td_before
    if attempts is not None:
        counts = "，".join(f"{p.label} {attempts.get(p.label, 0)} 次" for p in chain.providers)
        log(f"[请求统计] {counts}（尝试次数，含失败，不等于服务商计费额度）")
    if result.symbols_ok == 0:
        if result.closed and result.closed == len(grouped):
            log(f"[休市] {result.closed} 组行情均处于休市时段，本轮不评估、不发信")
        else:
            result.ok = False
            result.errors.append("本轮没有任何品种取到新鲜行情")
    elif result.symbols_ok + result.closed < len(grouped):
        log(
            f"[提示] {len(grouped) - result.symbols_ok - result.closed} 个品种本轮未取到新鲜行情，"
            f"已跳过（其余正常评估）"
        )
    if any(err.startswith("邮件发送失败") for err in result.errors):
        result.ok = False
    if tmp_dir:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return result


# --------------------------------------------------------------------------
# 命令行入口
# --------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cloud/runner.py",
        description="MT5 看板 RSI 规则的云端巡检（GitHub Actions 定时调用）",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("MT5_CLOUD_CONFIG") or DEFAULT_CONFIG,
        help="云端配置文件路径（默认 cloud/cloud_config.yaml）",
    )
    parser.add_argument("--automatic", action="store_true", help="定时和补检共用同一时段，重复任务不再请求行情")
    parser.add_argument("--recovery-slot", type=int, help="本次补检的计划时段起点；排队过期则跳过")
    parser.add_argument("--dry-run", action="store_true", help="只评估并打印，不发邮件")
    parser.add_argument(
        "--fresh-only",
        action="store_true",
        help="手动「立即巡检」模式：只评估最新一根K线，不补发历史积压触发",
    )
    parser.add_argument("--test-email", action="store_true", help="只发一封测试邮件，验证 SMTP 与授权码")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"[cloud] 配置读取失败：{exc}")
        return 1

    print(f"[cloud] 配置：{args.config}｜state：{cfg['state_file']}")
    email_cfg = (cfg.get("notify") or {}).get("email") or {}
    print(
        f"[cloud] 邮件：{'启用' if email_cfg.get('enabled') else '未启用'}"
        f"｜SMTP {email_cfg.get('smtp_host')}:{email_cfg.get('smtp_port')}"
        f"｜收件 {_recipients_text(cfg)}"
    )

    if args.test_email:
        notifier = EmailNotifier(cfg)
        # v1.44：测试邮件带上当前提醒设置，收到邮件即可核对云端生效的规则清单
        try:
            summary = build_rules_summary(cfg)
        except Exception as exc:  # 摘要生成失败不影响链路验证
            summary = f"【当前提醒设置】（生成摘要失败：{exc}）"
        ok, message = notifier.send_test(detail=summary)
        print(f"[cloud] 测试邮件{'已发送' if ok else '发送失败：' + message}")
        return 0 if ok else 1

    result = run_once(cfg, dry_run=args.dry_run, fresh_only=args.fresh_only,
                      automatic=args.automatic, recovery_slot=args.recovery_slot)
    if result.duplicate:
        return 0
    output = os.environ.get("GITHUB_OUTPUT")
    if output and not args.dry_run and result.groups:
        with open(output, "a", encoding="utf-8") as out:
            print(f"receipt={result.receipt()}", file=out)
    print(f"[请求实测] Twelve Data HTTP 尝试 {result.td_attempts} 次（含重试，非扣点）")
    sent_txt = f"发送 {result.sent} 封邮件" if not args.dry_run else "dry-run 未发送"
    print(
        f"[cloud] 完成：{result.symbols_ok} 个品种正常评估｜触发 {len(result.alerts)} 条"
        f"｜{sent_txt}｜错误 {len(result.errors)} 条"
    )
    for err in result.errors:
        print(f"[cloud] 错误：{err}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
