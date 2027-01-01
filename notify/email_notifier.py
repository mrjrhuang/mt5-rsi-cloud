"""SMTP 邮件发送器（同步方法，由主线程放到工作线程调用）。

安全约定：
- SMTP 授权码只从环境变量读取，绝不写入 config.yaml 或源码；
- 邮件发送可能耗时，调用方必须使用 QThreadPool/线程异步执行，避免阻塞看板刷新。
"""

from __future__ import annotations

import os
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from typing import Any, Dict, List, Tuple

from rules.rule_engine import Alert
from notify.secret_store import load_secret


class EmailNotifier:
    """封装 SMTP 邮件构造、发送与失败重试。"""

    def __init__(self, config: Dict[str, Any]):
        self.cfg = config.get("notify", {}).get("email", {})
        self.retries = max(1, int(self.cfg.get("retries", 3)))
        # 邮件标题前缀：云端配置写「MT5 盯盘·云端」，方便和本地看板的邮件区分/过滤
        self.title_prefix = str(self.cfg.get("title_prefix") or "MT5 盯盘")

    @property
    def password(self) -> str:
        """读取 SMTP 授权码：环境变量优先，其次本地 DPAPI 加密文件。"""
        env_name = str(self.cfg.get("password_env", "MT5_DASHBOARD_EMAIL_PASSWORD"))
        return load_secret(env_name)

    def is_ready(self) -> bool:
        """检查邮件通道是否配置完整，供提醒面板显示状态。"""
        recipients = [r for r in self.cfg.get("recipients", []) if r and "@" in str(r)]
        return bool(
            self.cfg.get("enabled", False)
            and self.cfg.get("sender")
            and self.cfg.get("smtp_host")
            and recipients
            and self.password
        )

    def status_text(self) -> str:
        """返回面向用户的通道状态说明。"""
        if not self.cfg.get("enabled", False):
            return "邮件未启用"
        if not self.cfg.get("sender") or not any(self.cfg.get("recipients", [])):
            return "请填写发件与收件邮箱"
        if not self.password:
            return "缺少 SMTP 授权码，请在下方填写"
        return "邮件通道就绪"

    @staticmethod
    def explain_error(exc: Exception) -> str:
        """把常见 SMTP 异常翻译成可直接照做的中文提示。"""
        name = type(exc).__name__
        text = str(exc)
        if "SMTPAuthenticationError" in name:
            return "授权码不正确，或邮箱未开启 SMTP 服务（QQ 邮箱：设置 → 账户 → 开启 POP3/SMTP 服务后重新生成授权码）"
        if "SMTPConnectError" in name or "SMTPServerDisconnected" in name or "TimeoutError" in name or "timeout" in text.lower():
            return "无法连接 SMTP 服务器，请检查网络、端口（QQ 用 465 + SSL）或防火墙"
        if "SMTPRecipientsRefused" in name:
            return "收件邮箱被拒绝，请检查收件人地址是否正确"
        if "SenderRefused" in name or "does not match" in text.lower():
            return "发件邮箱必须与登录邮箱一致，请检查发件邮箱填写"
        return f"{name}: {text}"

    def _build_message(self, alert: Alert) -> EmailMessage:
        """构造带触发原因与账户快照的 HTML 邮件。"""
        stamp = datetime.fromtimestamp(alert.timestamp).strftime("%Y-%m-%d %H:%M:%S")
        detail_html = (
            "<pre style='font-family:Consolas,monospace;font-size:12px;background:#f5f5f5;"
            "padding:10px;border-radius:6px;white-space:pre-wrap'>"
            + (alert.detail or "（无快照）").replace("&", "&amp;").replace("<", "&lt;")
            + "</pre>"
        )
        html = (
            "<div style='font-family:sans-serif;font-size:14px;line-height:1.6'>"
            f"<h3 style='margin:0 0 8px'>[{self.title_prefix}] {alert.title}</h3>"
            f"<p style='margin:4px 0'><b>触发时间：</b>{stamp}</p>"
            f"<p style='margin:4px 0'><b>触发原因：</b>{alert.message}</p>"
            f"<p style='margin:10px 0 4px'><b>当时快照：</b></p>{detail_html}"
            "</div>"
        )
        msg = EmailMessage()
        msg["Subject"] = f"[{self.title_prefix}] {alert.title} · {stamp}"
        msg["From"] = self.cfg.get("sender", "")
        msg["To"] = ", ".join(str(r) for r in self.cfg.get("recipients", []) if r)
        msg.set_content(f"{alert.title}\n{alert.message}\n\n{alert.detail}")
        msg.add_alternative(html, subtype="html")
        return msg

    def send(self, alert: Alert) -> Tuple[bool, str]:
        """发送一封告警邮件，失败时重试；返回 (是否成功, 说明)。"""
        if not self.is_ready():
            return False, self.status_text()

        host = str(self.cfg.get("smtp_host", ""))
        port = int(self.cfg.get("smtp_port", 465))
        use_ssl = bool(self.cfg.get("use_ssl", True))
        sender = str(self.cfg.get("sender", ""))
        recipients = [str(r) for r in self.cfg.get("recipients", []) if r]
        msg = self._build_message(alert)

        last_err = ""
        for attempt in range(1, self.retries + 1):
            try:
                if use_ssl:
                    with smtplib.SMTP_SSL(host, port, timeout=15) as smtp:
                        smtp.login(sender, self.password)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=15) as smtp:
                        smtp.starttls()
                        smtp.login(sender, self.password)
                        smtp.send_message(msg)
                return True, "邮件已发送"
            except Exception as exc:  # 网络抖动或授权码失效，逐次重试
                last_err = self.explain_error(exc)
                # 授权码错误重试也没用，直接返回，避免让用户干等
                if "SMTPAuthenticationError" in type(exc).__name__:
                    break
                if attempt < self.retries:
                    time.sleep(1.0)
        return False, last_err

    def send_test(
        self,
        detail: str = "",
        message: str = "",
    ) -> Tuple[bool, str]:
        """发送测试邮件，验证 SMTP 配置是否可用。

        v1.44：``detail`` 可携带当前提醒设置摘要（云端巡检会传入），让测试邮件
        同时起到「设置核对单」的作用；``message`` 可自定义正文摘要行。
        """
        test_alert = Alert(
            rule_id="test",
            rule_type="test",
            title="测试邮件",
            message=message or "这是 MT5 桌面看板发出的测试邮件，说明邮箱通道配置正常。",
            timestamp=time.time(),
            detail=detail,
        )
        return self.send(test_alert)
