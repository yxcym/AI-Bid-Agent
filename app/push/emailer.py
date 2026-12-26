"""邮件推送：Word 附件 + 摘要正文，挂在「文档生成成功」这个点上。

语义对齐增量推送：无新增 → 不出文档 → 不发邮件，天然免打扰。

凭据安全：授权码只放 config/secrets.yaml（已 gitignore），
不进 config.yaml，更不进 git。SMTP 服务器没配时按发件邮箱域名自动推断。

构造与发送分离（_build_message / _send）：不连网也能自测消息结构。
"""

from __future__ import annotations

import logging
import re
import smtplib
import socket
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from pathlib import Path

from app.common.tz import now_in
from app.config import AppConfig
from app.models import Notice, ParsedIntent
from app.pipeline.fields import brief_fields

log = logging.getLogger(__name__)

# 常见服务商 SMTP 预设；没命中的域名要求显式配置 smtp_host/smtp_port
_SMTP_PRESETS = {
    "qq.com": ("smtp.qq.com", 465),
    "foxmail.com": ("smtp.qq.com", 465),
    "163.com": ("smtp.163.com", 465),
    "126.com": ("smtp.126.com", 465),
    "sina.com": ("smtp.sina.com", 465),
    "gmail.com": ("smtp.gmail.com", 587),
    "outlook.com": ("smtp.office365.com", 587),
    "hotmail.com": ("smtp.office365.com", 587),
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def mask_address(addr: str) -> str:
    """邮箱打码成 `前两位***@域名`，供 health 这类公开接口回显。
    域名保留：使用者靠它认得出是哪只邮箱，但猜不出账号。"""
    addr = (addr or "").strip()
    if "@" not in addr:
        return ""
    local, domain = addr.rsplit("@", 1)
    return f"{local[:2]}***@{domain}"

_DOCX_MIME = (
    "application",
    "vnd.openxmlformats-officedocument.wordprocessingml.document",
)

# S12：邮件正文改成「项目 / 预算 / 投标截止 / 采购人」四列表，手机端扫一眼就能挑
_DIGEST_FIELD_KEYS = ("budget", "deadline", "buyer")
_CELL_STYLE = "padding:6px;border-bottom:1px solid #e5e9f0;vertical-align:top;font-size:13px"
_TH_STYLE = "padding:6px;border-bottom:1px solid #d0d7de;text-align:left;font-weight:600;font-size:13px"


def _cell_text(fields: dict[str, str] | None, key: str) -> str:
    """表格单元格取值：抽不到的字段显示「—」，不显示空白（空白会被读成漏行）。"""
    return str((fields or {}).get(key) or "").strip() or "—"


class EmailPushError(Exception):
    """推送配置或发送失败。消息面向用户，直接进 warnings / 报错弹层。"""


class EmailPusher:
    label = "邮件"

    def __init__(self, config: AppConfig) -> None:
        self._cfg = config.push.email
        self._tz = config.schedule.timezone

    # ------------------------------------------------------ 状态

    @property
    def enabled(self) -> bool:
        """enabled=true 且凭据齐全才实际发信；缺哪样都在 status 里可见。"""
        c = self._cfg
        return bool(c.enabled and c.username and c.password and c.to_addrs)

    def status(self) -> dict:
        return {
            "enabled": self._cfg.enabled,
            "ready": self.enabled,
            # 只回打码后的地址：health 是公开接口，不把用户的真实邮箱交出去。
            # 前端也只用它确认「配的是哪个邮箱」，留域名足够认人。
            "username": mask_address(self._cfg.username),
            "recipients": len(self._cfg.to_addrs),
        }

    # ------------------------------------------------------ 配置解析

    def _resolve_host_port(self) -> tuple[str, int]:
        c = self._cfg
        host, port = c.smtp_host.strip(), c.smtp_port
        if not host or not port:
            domain = c.username.rsplit("@", 1)[-1].strip().lower()
            preset_host, preset_port = _SMTP_PRESETS.get(domain, ("", 0))
            host = host or preset_host
            port = port or preset_port
        if not host or not port:
            raise EmailPushError(
                "SMTP 服务器未配置且无法按邮箱域名推断，"
                "请在 config.yaml 的 push.email 里填 smtp_host / smtp_port"
            )
        return host, port

    def _validate(self) -> None:
        c = self._cfg
        if not c.username or not _EMAIL_RE.match(c.username):
            raise EmailPushError(f"发件邮箱不合法：{c.username!r}")
        if not c.password:
            raise EmailPushError(
                "SMTP 授权码为空：请填入 config/secrets.yaml（该文件已 gitignore，不会入库）"
            )
        bad = [a for a in c.to_addrs if not _EMAIL_RE.match(a)]
        if bad:
            raise EmailPushError(f"收件邮箱不合法：{bad}")

    # ------------------------------------------------------ 消息构建（无网络副作用）

    def _digest_text(self, intent: ParsedIntent, fresh: list[Notice], summary: dict | None = None) -> str:
        c = self._cfg
        lines = [
            "AI-Bid-Agent 招标信息推送",
            "",
        ]
        if summary:
            is_rule = (summary.get("mode") or "model") == "rule"
            lines.append("【重点速览·规则整理（非模型生成）】" if is_rule else "【重点速览·模型摘要】")
            if summary.get("overview"):
                lines.append(summary["overview"])
            for pick in summary.get("picks") or []:
                lines.append(f"· {pick.get('title')}")
                if is_rule:
                    lines.append(f"  关键字段：{pick.get('fields_brief') or '—'}")
                else:
                    lines.append(f"  为什么值得看：{pick.get('why') or '—'}")
                    lines.append(f"  风险提示：{pick.get('risk') or '未见明显风险'}")
            lines.append("")
        lines += [
            f"检索原话：{intent.raw_query}",
            f"关键词：{intent.keyword or '—'}　区域：{intent.region or '不限'}"
            f"　时间：{intent.time_range_text or '不限'}",
            f"生成时间：{now_in(self._tz):%Y-%m-%d %H:%M}",
            f"本轮新增：{len(fresh)} 条（完整明细见附件 Word）",
            "",
            f"条目速览（前 {min(c.max_items_in_digest, len(fresh))} 条）：",
        ]
        for i, n in enumerate(fresh[: c.max_items_in_digest], 1):
            lines.append(f"{i}. {n.title}")
            lines.append(f"   发布：{n.publish_date or '—'}　来源：{n.source_name}")
            if brief_fields(n.fields):
                lines.append(f"   {brief_fields(n.fields)}")
            lines.append(f"   链接：{n.url}")
        lines.append("")
        lines.append("—— 由 AI-Bid-Agent 自动发送（增量语义：本轮无新增则不会有这封邮件）")
        return "\n".join(lines)

    def _digest_html(self, intent: ParsedIntent, fresh: list[Notice], summary: dict | None = None) -> str:
        """HTML 正文：条目改成轻量四列表（项目/预算/投标截止/采购人），缺字段补「—」。

        所有动态文本都过 html.escape：公告标题里带 < & 这类字符时，
        不转义会把表格标签冲开、整封邮件变成一坨乱码。
        """
        c = self._cfg
        rows = []
        for n in fresh[: c.max_items_in_digest]:
            cells = "".join(
                f'<td style="{_CELL_STYLE}">{escape(_cell_text(n.fields, key))}</td>'
                for key in _DIGEST_FIELD_KEYS
            )
            rows.append(
                "<tr>"
                f'<td style="{_CELL_STYLE}">'
                f'<a href="{escape(n.url)}" style="color:#1f4e79;text-decoration:none">{escape(n.title)}</a>'
                f'<br><small style="color:#94a3b8">{escape(n.publish_date or "—")} · {escape(n.source_name)}</small>'
                "</td>"
                f"{cells}"
                "</tr>"
            )
        head_cells = (
            f'<th style="{_TH_STYLE}">项目</th>'
            f'<th style="{_TH_STYLE}">预算</th>'
            f'<th style="{_TH_STYLE}">投标截止</th>'
            f'<th style="{_TH_STYLE}">采购人</th>'
        )
        table = (
            '<table style="width:100%;border-collapse:collapse;margin:12px 0;font-size:13px">'
            f'<thead><tr style="background:#f4f7fb">{head_cells}</tr></thead>'
            f"<tbody>{''.join(rows)}</tbody>"
            "</table>"
        )

        brief = ""
        if summary:
            is_rule = (summary.get("mode") or "model") == "rule"
            picks_html = ""
            for p in summary.get("picks") or []:
                detail = (
                    f"关键字段：{escape(p.get('fields_brief') or '—')}"
                    if is_rule
                    else (
                        f'<span style="color:#1f4e79">为什么值得看：</span>{escape(p.get("why") or "—")}<br>'
                        f'<span style="color:#b45309">风险提示：</span>{escape(p.get("risk") or "未见明显风险")}'
                    )
                )
                picks_html += (
                    '<li style="margin-bottom:10px">'
                    f'<a href="{escape(p.get("url") or "")}"><b>{escape(p.get("title") or "")}</b></a><br>'
                    f"<small>{detail}</small>"
                    "</li>"
                )
            head_text = "重点速览（规则整理，非模型生成）" if is_rule else "重点速览（模型摘要）"
            brief = (
                '<div style="background:#f4f7fb;border-left:3px solid #1f4e79;'
                'padding:12px 16px;margin:16px 0">'
                f'<h3 style="margin:0 0 8px 0;font-size:15px">{head_text}</h3>'
                f'<p style="margin:0 0 10px 0;color:#334155">{escape(summary.get("overview") or "")}</p>'
                f'<ul style="margin:0;padding-left:18px">{picks_html}</ul>'
                "</div>"
            )

        return (
            "<div style=\"font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;"
            "max-width:640px;margin:0 auto;color:#1c2733\">"
            "<h2 style=\"border-bottom:2px solid #1f4e79;padding-bottom:8px\">AI-Bid-Agent 招标信息推送</h2>"
            f"{brief}"
            f"<p>检索原话：<b>{escape(intent.raw_query)}</b></p>"
            f"<p>关键词 <b>{escape(intent.keyword or '—')}</b>　区域 <b>{escape(intent.region or '不限')}</b>"
            f"　时间 <b>{escape(intent.time_range_text or '不限')}</b>"
            f"　本轮新增 <b style=\"color:#1a7f37\">{len(fresh)}</b> 条（完整明细见附件 Word）</p>"
            f"{table}"
            "<p style=\"color:#94a3b8;font-size:12px\">增量推送：本轮无新增时不会有这封邮件。</p>"
            "</div>"
        )

    def _build_message(
        self,
        subject: str,
        intent: ParsedIntent,
        fresh: list[Notice],
        doc_path: Path | None = None,
        summary: dict | None = None,
    ) -> EmailMessage:
        self._validate()
        c = self._cfg
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = formataddr(("AI-Bid-Agent", c.from_addr or c.username))
        msg["To"] = ", ".join(c.to_addrs)
        msg.set_content(self._digest_text(intent, fresh, summary))
        msg.add_alternative(self._digest_html(intent, fresh, summary), subtype="html")
        if doc_path is not None:
            if not doc_path.exists():
                raise EmailPushError(f"附件不存在：{doc_path}")
            msg.add_attachment(
                doc_path.read_bytes(),
                maintype=_DOCX_MIME[0],
                subtype=_DOCX_MIME[1],
                filename=doc_path.name,
            )
        return msg

    # ------------------------------------------------------ 发送

    def send_digest(
        self, intent: ParsedIntent, fresh: list[Notice], doc_path: Path, summary: dict | None = None
    ) -> str:
        subject = f"AI-Bid-Agent 推送：{intent.keyword} 招标信息 {len(fresh)} 条新增"
        msg = self._build_message(subject, intent, fresh, doc_path, summary)
        self._send(msg)
        return ", ".join(self._cfg.to_addrs)

    def send_test(self) -> str:
        msg = self._build_message("AI-Bid-Agent SMTP 配置测试", ParsedIntent(raw_query="SMTP 连通性测试"), [])
        self._send(msg)
        return ", ".join(self._cfg.to_addrs)

    def send_alert(self, title: str, text: str, subject_prefix: str = "运行异常") -> str:
        """故障/提醒类纯文本消息：没有文档附件、没有新增条目，只是一段要说清楚的话。

        subject_prefix 默认「运行异常」（保留原有标题格式）；截止提醒传 "" 避免被误标成运行异常。
        """
        c = self._cfg
        msg = EmailMessage()
        prefix = f"AI-Bid-Agent {subject_prefix}：{title}" if subject_prefix else f"AI-Bid-Agent {title}"
        msg["Subject"] = prefix
        msg["From"] = formataddr(("AI-Bid-Agent", c.from_addr or c.username))
        msg["To"] = ", ".join(c.to_addrs)
        msg.set_content(text)
        self._send(msg)
        return ", ".join(c.to_addrs)

    def send_test_reminder(self, text: str) -> str:
        """S6 截止提醒试发：复用纯文本消息格式，标题明确标【测试】，不附带文档也不写提醒账本。"""
        return self.send_alert("【测试】投标截止提醒", text, subject_prefix="")

    def _send(self, msg: EmailMessage) -> None:
        host, port = self._resolve_host_port()
        c = self._cfg
        try:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=c.timeout_seconds) as s:
                    s.login(c.username, c.password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=c.timeout_seconds) as s:
                    s.starttls()
                    s.login(c.username, c.password)
                    s.send_message(msg)
        except smtplib.SMTPAuthenticationError as exc:
            raise EmailPushError(
                "SMTP 认证失败：请确认填的是授权码而非登录密码，且邮箱已开启 SMTP 服务"
            ) from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise EmailPushError(f"收件人被拒：{exc}") from exc
        except (smtplib.SMTPException, OSError, socket.timeout) as exc:
            raise EmailPushError(f"SMTP 发送失败：{type(exc).__name__}: {exc}") from exc
        log.info("邮件已发送 -> %s（%d 个附件）", c.to_addrs, 1 if msg.iter_attachments() else 0)
