"""云端行情数据源适配层：把不同免费接口的多周期 K 线统一成 Candle 列表。

设计要点：
1. 只依赖标准库（urllib），不引入 requests/pandas，GitHub Actions 里装包最快、最不容易坏；
2. 每个数据源实现同一套 `available() / fetch()` 接口，品种映射写在 cloud_config.yaml
   的 `symbols:` 段（券商品种名 → 数据源代码），失败时自动换下一个数据源；
3. 所有时间统一转成 unix 秒（UTC），RSI/游标/告警时间都基于绝对时间，和本机时区无关。

支持的数据源：
- twelvedata：免费注册拿 API Key，800 次/天、8 次/分钟；支持 1min 的 XAU/USD（黄金现货）、
  QQQ（纳指 100 ETF）、BTC/USD（加密货币），实时性最好，推荐作为主力；
- yahoo：免 Key（Yahoo Finance chart 接口），但数据中心 IP 常被 403/429 限流，只作兜底。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from collector.models import Candle

# 浏览器化的请求头：Yahoo 对脚本默认 UA 更敏感
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# 云端支持 7 档周期（v1.29）：Twelve Data 全部原生，Yahoo 的 4h 由 1h 聚合
CLOUD_TIMEFRAMES: Tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "4h", "1d")
TIMEFRAME_SECONDS: Dict[str, int] = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "4h": 14400, "1d": 86400,
}
_TWELVEDATA_INTERVALS = {
    "1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min",
    "1h": "1h", "4h": "4h", "1d": "1day",
}
_YAHOO_INTERVALS = {
    "1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1h", "4h": "1h", "1d": "1d",
}
_YAHOO_RANGES = {
    "1m": "1d", "5m": "1mo", "15m": "1mo", "30m": "1mo",
    "1h": "1y", "4h": "1y", "1d": "2y",
}
_YAHOO_AGGREGATION = {"4h": 4}  # 用 4 根 1h K 线合成 1 根 4h K 线


class ProviderError(RuntimeError):
    """单个数据源/单个品种取数失败；带上可直接照做的中文说明。"""


# --------------------------------------------------------------------------
# HTTP 工具
# --------------------------------------------------------------------------

def _http_get_json(url: str, timeout: float = 20.0, retries: int = 1, *, meter=None) -> Any:
    """GET 一个 JSON 接口，遇到 429/5xx/网络抖动重试，最终失败抛 ProviderError。"""
    last_err = ""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            if meter is not None:
                meter.http_attempts += 1
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            return json.loads(body)
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            # 4xx（除限流 429）重试也没用，直接失败
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.0 + attempt)
                continue
            raise ProviderError(f"接口返回 {last_err}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"
            if attempt < retries:
                time.sleep(1.0 + attempt)
                continue
            raise ProviderError(f"网络请求失败（{last_err}）") from None
        except ValueError:
            raise ProviderError("接口返回的不是合法 JSON（可能被网关拦截）") from None
    raise ProviderError(f"网络请求失败（{last_err}）")


def _to_float(value: Any) -> Optional[float]:
    """把数据源返回的字符串/数字转成 float；None、空串、NaN 一律返回 None。"""
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):  # NaN / Inf
        return None
    return out


def _finalize(candles: List[Candle]) -> List[Candle]:
    """按时间升序排序并去重（后到的覆盖先到的），保证游标与回放顺序可靠。"""
    by_time: Dict[float, Candle] = {}
    for candle in candles:
        if candle.close > 0:
            by_time[candle.time] = candle
    return [by_time[t] for t in sorted(by_time)]


# --------------------------------------------------------------------------
# 数据源实现
# --------------------------------------------------------------------------

class TwelveDataProvider:
    """Twelve Data 时间序列接口（需要免费 API Key，环境变量传入）。"""

    name = "twelvedata"
    label = "Twelve Data"

    def __init__(self, api_key: str = "", base_url: str = "https://api.twelvedata.com"):
        self.api_key = (api_key or "").strip()
        self.base_url = base_url.rstrip("/")
        self.http_attempts = 0
        self.retries = 1

    def available(self) -> bool:
        return bool(self.api_key)

    def fetch(self, source_symbol: str, timeframe: str, bars: int) -> List[Candle]:
        interval = _TWELVEDATA_INTERVALS.get(timeframe)
        if interval is None:
            raise ProviderError(f"Twelve Data 适配层暂不支持 {timeframe} 周期")
        query = urllib.parse.urlencode(
            {
                "symbol": source_symbol,
                "interval": interval,
                "outputsize": max(1, min(5000, int(bars))),
                "timezone": "UTC",  # 固定按 UTC 下发 datetime，避免交易所时区换算歧义
                "format": "JSON",
                "apikey": self.api_key,
            }
        )
        try:
            payload = _http_get_json(f"{self.base_url}/time_series?{query}", retries=self.retries, meter=self)
        except ProviderError as exc:
            raise ProviderError(_explain_twelvedata_http_error(str(exc))) from None
        return parse_twelvedata_payload(payload, source_symbol)

def _explain_twelvedata_http_error(message: str) -> str:
    """把 Twelve Data 的 HTTP 状态码翻译成可照做的中文说明。"""
    if "HTTP 401" in message or "HTTP 403" in message:
        return "Twelve Data 拒绝访问（API Key 无效/未开通或免费额度已用尽，检查仓库 Secret TWELVEDATA_API_KEY）"
    if "HTTP 429" in message:
        return "Twelve Data 触发限流（免费版每分钟 8 次、每天 800 次），稍后自动恢复"
    return f"Twelve Data 取数失败：{message}"


def parse_twelvedata_payload(payload: Any, source_symbol: str = "") -> List[Candle]:
    """解析 Twelve Data /time_series 返回体。

    成功：{"status":"ok","values":[{"datetime":"2027-01-01 01:37:00","close":"..."}, ...], ...}
    失败：{"code":429,"message":"...","status":"error"}
    注意 values 默认是「最新在前」，这里统一转成时间升序。
    """
    if not isinstance(payload, dict):
        raise ProviderError("Twelve Data 返回格式异常")
    status = str(payload.get("status", "ok")).lower()
    if status == "error" or "values" not in payload:
        code = payload.get("code", "")
        message = str(payload.get("message", "未知错误"))
        if str(code) == "429":
            raise ProviderError("Twelve Data 触发限流（免费版每分钟 8 次、每天 800 次）")
        if str(code) == "401":
            raise ProviderError("Twelve Data API Key 无效或未配置（检查仓库 Secret TWELVEDATA_API_KEY）")
        raise ProviderError(f"Twelve Data 返回错误 {code}: {message[:160]}")

    candles: List[Candle] = []
    for row in payload.get("values") or []:
        if not isinstance(row, dict):
            continue
        stamp = _parse_td_datetime(row.get("datetime"))
        close = _to_float(row.get("close"))
        if stamp is None or close is None:
            continue
        candles.append(
            Candle(
                time=stamp,
                open=_to_float(row.get("open")) or close,
                high=_to_float(row.get("high")) or close,
                low=_to_float(row.get("low")) or close,
                close=close,
            )
        )
    if not candles:
        raise ProviderError(f"Twelve Data 未返回 {source_symbol or '该品种'} 的 K 线（品种代码或权限问题）")
    return _finalize(candles)


def _parse_td_datetime(text: Any) -> Optional[float]:
    """解析 Twelve Data 的 'YYYY-MM-DD HH:MM:SS'（请求里已指定 timezone=UTC）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


class YahooProvider:
    """Yahoo Finance chart 接口（免 Key，但数据中心 IP 常被限流，只作兜底）。"""

    name = "yahoo"
    label = "Yahoo Finance"

    def __init__(self, base_url: str = "https://query1.finance.yahoo.com"):
        self.base_url = base_url.rstrip("/")

    def available(self) -> bool:
        return True

    def fetch(self, source_symbol: str, timeframe: str, bars: int) -> List[Candle]:
        interval = _YAHOO_INTERVALS.get(timeframe)
        if interval is None:
            raise ProviderError(f"Yahoo 适配层暂不支持 {timeframe} 周期")
        query = urllib.parse.urlencode(
            {"interval": interval, "range": _YAHOO_RANGES.get(timeframe, "1d")}
        )
        url = f"{self.base_url}/v8/finance/chart/{urllib.parse.quote(source_symbol)}?{query}"
        try:
            payload = _http_get_json(url)
        except ProviderError as exc:
            msg = str(exc)
            if "HTTP 403" in msg or "HTTP 429" in msg:
                raise ProviderError(
                    "Yahoo 拒绝访问（GitHub 机房 IP 常被限流），建议在仓库 Secret 配置 TWELVEDATA_API_KEY 改用 Twelve Data"
                ) from None
            raise ProviderError(f"Yahoo 取数失败：{msg}") from None
        candles = parse_yahoo_payload(payload, source_symbol)
        group = _YAHOO_AGGREGATION.get(timeframe, 1)
        return _aggregate_candles(candles, group) if group > 1 else candles


def _aggregate_candles(candles: List[Candle], group: int) -> List[Candle]:
    """把原生周期 K 线按 group 根合成目标周期（不足一组的尾段保留为当前未收盘 K 线）。"""
    group = max(1, int(group))
    if group == 1:
        return candles
    out: List[Candle] = []
    for i in range(0, len(candles), group):
        chunk = candles[i:i + group]
        out.append(Candle(
            time=chunk[0].time,
            open=chunk[0].open,
            high=max(c.high for c in chunk),
            low=min(c.low for c in chunk),
            close=chunk[-1].close,
        ))
    return out


def parse_yahoo_payload(payload: Any, source_symbol: str = "") -> List[Candle]:
    """解析 Yahoo v8 chart 返回体；被限流或品种无数据时抛 ProviderError。"""
    if not isinstance(payload, dict):
        raise ProviderError("Yahoo 返回格式异常")
    chart = payload.get("chart") or {}
    error = chart.get("error")
    if error:
        raise ProviderError(f"Yahoo 返回错误：{str(error.get('description') or error)[:160]}")
    results = chart.get("result") or []
    if not results:
        raise ProviderError(f"Yahoo 未返回 {source_symbol or '该品种'} 的数据")
    result = results[0] or {}
    timestamps = result.get("timestamp") or []
    quotes = (result.get("indicators") or {}).get("quote") or []
    quote = quotes[0] if quotes else {}
    closes = quote.get("close") or []
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []

    candles: List[Candle] = []
    for idx, stamp in enumerate(timestamps):
        if idx >= len(closes):
            break
        close = _to_float(closes[idx])
        if stamp is None or close is None:
            continue  # 停牌/集合竞价等空档，Yahoo 用 null 占位
        open_ = _to_float(opens[idx]) if idx < len(opens) else None
        high = _to_float(highs[idx]) if idx < len(highs) else None
        low = _to_float(lows[idx]) if idx < len(lows) else None
        candles.append(
            Candle(
                time=float(stamp),
                open=open_ or close,
                high=high or close,
                low=low or close,
                close=close,
            )
        )
    if not candles:
        raise ProviderError(f"Yahoo 未返回 {source_symbol or '该品种'} 的有效 K 线")
    return _finalize(candles)


# --------------------------------------------------------------------------
# 数据源选择与回退
# --------------------------------------------------------------------------

class ProviderChain:
    """按配置顺序依次尝试数据源，单个品种取不到就换下一个，全部失败才报错。"""

    def __init__(
        self,
        providers: List[Any],
        symbol_maps: Dict[str, Dict[str, str]],
        lookback_bars: int = 90,
    ):
        self.providers = providers
        self.symbol_maps = symbol_maps or {}
        self.lookback_bars = max(1, int(lookback_bars))
        self.attempts: Dict[str, int] = {}
        self.last_fallback: List[str] = []

    def source_for(self, provider: Any, symbol: str) -> str:
        """取某个品种在某个数据源上的代码；没配置返回空串（说明该源不覆盖此品种）。"""
        mapping = self.symbol_maps.get(symbol) or {}
        return str(mapping.get(provider.name, "") or "").strip()

    def fetch(self, symbol: str, timeframe: str, bars: Optional[int] = None) -> Tuple[List[Candle], str]:
        """返回 (K线列表, 实际命中的数据源描述)；全部失败抛 ProviderError。"""
        want = max(int(bars or self.lookback_bars), 2)
        errors: List[str] = []
        self.last_fallback = []
        for provider in self.providers:
            source = self.source_for(provider, symbol)
            if not source:
                errors.append(f"{provider.label}：未配置该品种代码")
                continue
            try:
                self.attempts[provider.label] = self.attempts.get(provider.label, 0) + 1
                candles = provider.fetch(source, timeframe, want)
                self.last_fallback = list(errors)
                return candles, f"{provider.label}·{source}"
            except ProviderError as exc:
                errors.append(f"{provider.label}({source})：{exc}")
        raise ProviderError("；".join(errors) or f"没有可用的数据源能取到 {symbol}")


def build_provider_chain(cfg: Dict[str, Any], env: Optional[Dict[str, str]] = None) -> ProviderChain:
    """按 cloud_config.yaml 构建数据源链。

    cloud.provider:
      - auto（默认）：配置了 Twelve Data Key 就优先用它，否则用 Yahoo，失败自动互相回退；
      - twelvedata / yahoo：把指定源排在最前，另一个仍作为回退。
    """
    env = os.environ if env is None else env
    cloud_cfg = cfg.get("cloud") or {}
    provider_cfg = cloud_cfg.get("providers") or {}
    td_cfg = provider_cfg.get("twelvedata") or {}
    yh_cfg = provider_cfg.get("yahoo") or {}

    td_env = str(td_cfg.get("api_key_env") or "TWELVEDATA_API_KEY")
    td_key = str(env.get(td_env, "") or "").strip()
    td_base = str(td_cfg.get("base_url") or "https://api.twelvedata.com")
    yh_base = str(yh_cfg.get("base_url") or "https://query1.finance.yahoo.com")

    twelvedata = TwelveDataProvider(td_key, base_url=td_base)
    yahoo = YahooProvider(base_url=yh_base)

    choice = str(cloud_cfg.get("provider") or "auto").strip().lower()
    if choice == "yahoo":
        ordered = [yahoo, twelvedata]
    elif choice == "twelvedata":
        ordered = [twelvedata, yahoo]
    else:  # auto：有 Key 优先 Twelve Data
        ordered = [twelvedata, yahoo] if twelvedata.available() else [yahoo, twelvedata]

    usable = [p for p in ordered if p.available()]
    if not usable:
        raise ProviderError("没有可用的行情数据源：请配置仓库 Secret TWELVEDATA_API_KEY")

    return ProviderChain(
        usable,
        symbol_maps=cfg.get("symbols") or {},
        lookback_bars=int(cloud_cfg.get("lookback_bars") or 90),
    )
