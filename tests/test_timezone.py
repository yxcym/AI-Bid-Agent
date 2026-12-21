"""时区口径回归：容器为 UTC 时，所有面向用户的日期/时间仍按配置时区。"""

from __future__ import annotations

from datetime import date, datetime

from app.config import AppConfig, LlmSection, SiteConfig, SummarySection, WebhookChannelSection
from app.intent.llm_parser import LlmIntentParser
from app.intent.rule_parser import RuleIntentParser
from app.models import Notice, ParsedIntent
from app.push.emailer import EmailPusher
from app.push.webhook import WebhookChannel
from app.summary.summarizer import NoticeSummarizer


def _site() -> SiteConfig:
    return SiteConfig(code="hefei_cg", name="合肥公共资源交易中心", base_url="https://example.com", list_url="https://example.com/list")


def _notice() -> Notice:
    return Notice(
        source_code="hefei_cg",
        source_name="合肥公共资源交易中心",
        title="充电桩采购公告",
        url="https://example.com/1.html",
        publish_date="2026-12-21",
        content="预算 100 万元，投标截止时间：2026-12-30 09:30。",
    )


def test_rule_parser_relative_day_uses_configured_tz(monkeypatch):
    """系统 UTC 还是前一天时，配置时区已经跨日——「今天」必须以配置时区为准。"""
    monkeypatch.setattr("app.intent.rule_parser.today_in", lambda tz=None: date(2026, 12, 22))
    intent = RuleIntentParser(tz="Asia/Shanghai").parse("今天的合肥充电桩招标", [_site()])
    assert intent.start_date == date(2026, 12, 22)
    assert intent.end_date == date(2026, 12, 22)


def test_llm_prompt_today_uses_configured_tz(monkeypatch):
    monkeypatch.setattr("app.intent.llm_parser.today_in", lambda tz=None: date(2026, 12, 22))
    prompt = LlmIntentParser(LlmSection(api_key="k"))._system_prompt([_site()])
    assert "2026-12-22" in prompt


def test_summary_prompt_today_uses_configured_tz(monkeypatch):
    captured: dict = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": '{"overview":"测试","picks":[]}'}}]}

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def post(self, url, json=None, headers=None):
            captured["system"] = json["messages"][0]["content"]
            return _Resp()

    monkeypatch.setattr("app.summary.summarizer.httpx.Client", _Client)
    monkeypatch.setattr("app.summary.summarizer.today_in", lambda tz=None: date(2026, 12, 22))
    cfg = AppConfig()
    cfg.summary = SummarySection(enabled=True)
    cfg.intent.llm = LlmSection(api_key="sk-test", base_url="https://llm.invalid/v1", model="m")
    NoticeSummarizer(cfg).summarize(ParsedIntent(raw_query="合肥充电桩", keyword="充电桩"), [_notice()])
    assert "2026-12-22" in captured["system"]


def test_email_and_webhook_generation_time_use_configured_tz(monkeypatch):
    fixed = datetime(2026, 12, 22, 1, 30)
    monkeypatch.setattr("app.push.emailer.now_in", lambda tz=None: fixed)
    monkeypatch.setattr("app.push.webhook.now_in", lambda tz=None: fixed)

    cfg = AppConfig()
    intent = ParsedIntent(raw_query="合肥充电桩", keyword="充电桩")
    mail_text = EmailPusher(cfg)._digest_text(intent, [_notice()])
    assert "生成时间：2026-12-22 01:30" in mail_text

    channel = WebhookChannel("feishu", WebhookChannelSection(enabled=True, webhook_url="https://example.invalid/hook"))
    hook_text = channel._digest_text(intent, [_notice()])
    assert "生成时间：2026-12-22 01:30" in hook_text