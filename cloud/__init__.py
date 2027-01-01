"""云端 RSI 提醒包（GitHub Actions 定时巡检）。

模块划分：
- providers.py：免费行情数据源适配（Twelve Data / Yahoo），统一输出 collector.models.Candle；
- runner.py：巡检入口，复用 rules.rule_engine 与 notify.email_notifier，v1.29 起处理 1m/5m/15m/30m/1h/4h/1d RSI 规则；
- cloud_config.yaml：云端独立配置（与本地看板的 config.yaml 互不影响）。

本地看板不依赖本包，删掉 cloud/ 与 .github/ 目录不会影响看板运行。
"""
