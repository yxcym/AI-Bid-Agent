# -*- coding: utf-8 -*-
"""第05轮：S12（邮件四列表 / 群消息短行 / Word 关键信息小表）与 S11（无模型规则速览）。全部离线。

两条纪律用测试锁死：
  1. 规则速览必须自带 mode="rule" 且页脚明说「未使用模型」——不能把规则整理冒充成模型判断；
  2. 邮件 HTML 的动态文本必须转义、标签必须闭合——标题里一个 & 就能把整张表冲开。
"""

from __future__ import annotations

import zipfile

from docx import Document

from app.config import AppConfig
from app.docx_gen.generator import WordDocGenerator
from app.models import Notice, ParsedIntent, PipelineResult
from app.pipeline.service import PipelineService
from app.push.emailer import EmailPusher
from app.push.webhook import WebhookChannel
from app.summary.summarizer import (
    MODE_MODEL,
    MODE_RULE,
    NoticeSummarizer,
    rule_summary,
)

_INTENT = ParsedIntent(raw_query="最近1个月合肥服务器采购", keyword="服务器", region="合肥")


def _notice(i: int, fields: dict | None = None, title: str | None = None) -> Notice:
    return Notice(
        source_code="demo",
        source_name="演示采购网",
        title=title or f"第{i}个服务器采购项目招标公告",
        url=f"https://example.com/notice/{i}?a=1&b=2",
        publish_date="2026-12-20",
        content="正文略。",
        fields=fields or {},
    )


_FULL = {"budget": "120万元", "deadline": "2027-01-05 09:00", "buyer": "长丰县数据资源局"}
_PART = {"deadline": "2027-01-15 09:00"}


def _gen(tmp_path) -> WordDocGenerator:
    cfg = AppConfig()
    cfg.app.output_dir = str(tmp_path / "out")
    return WordDocGenerator(cfg)


def _doc_xml(path) -> str:
    with zipfile.ZipFile(path) as z:
        return z.read("word/document.xml").decode("utf-8")


# ---------------------------------------------------------------- S12：邮件 HTML


def _email_html(notices: list[Notice], summary: dict | None = None) -> str:
    return EmailPusher(AppConfig())._digest_html(_INTENT, notices, summary)


def test_email_html_is_four_column_table_with_dash_for_missing():
    html = _email_html([_notice(1, _FULL), _notice(2, _PART)])

    # 一进一出：标签闭合，不能出现半截表格
    assert html.count("<table") == 1
    assert html.count("</table>") == 1
    assert html.count("<tr") == html.count("</tr>")
    assert html.count("<td") == html.count("</td") == 8  # 每行 1 个项目格 + 3 个字段格

    for header in ("项目", "预算", "投标截止", "采购人"):
        assert f">{header}</th>" in html
    # 第二条没有预算与采购人，必须显示「—」而不是留空
    assert html.count("—") >= 2
    assert "120万元" in html
    assert "长丰县数据资源局" in html


def test_email_html_escapes_dynamic_text():
    """公告标题里带 < & 时不能把表格标签冲开，也不能原样吐出去。"""
    html = _email_html([_notice(1, _FULL, title="<测试&招标>公告")])
    assert "&lt;测试&amp;招标&gt;公告" in html
    assert "<测试" not in html
    assert html.count("<table") == 1


def test_email_html_marks_rule_summary_and_hides_model_talk():
    summary = rule_summary([_notice(1, _FULL)])
    assert summary is not None
    html = _email_html([_notice(1, _FULL)], summary)
    assert "规则整理" in html and "非模型生成" in html
    assert "关键字段" in html
    # 规则模式不许出现模型式的「为什么值得看 / 风险提示」
    assert "为什么值得看" not in html
    assert "风险提示：" not in html


# ---------------------------------------------------------------- S12：群消息短行


def _webhook_text(notices: list[Notice], summary: dict | None = None) -> str:
    channel = WebhookChannel("feishu", AppConfig().push.feishu)
    return channel._digest_text(_INTENT, notices, summary)


def test_webhook_item_is_compressed_to_short_line():
    text = _webhook_text([_notice(1, _FULL), _notice(2, _PART)])
    lines = text.splitlines()

    short_lines = [line for line in lines if "截止 " in line and "｜预算 " in line]
    assert len(short_lines) == 2
    assert "截止 2027-01-05 09:00｜预算 120万元｜2026-12-20 · 演示采购网" in text
    # 缺字段写「—」，不留空位
    assert "截止 2027-01-15 09:00｜预算 —｜2026-12-20 · 演示采购网" in text

    # 一条公告占三行（标题 / 短行 / 链接），不再一条四行刷屏
    item_block = text.split("1. 第1个服务器采购项目招标公告", 1)[1].split("2. ", 1)[0]
    assert len([ln for ln in item_block.splitlines() if ln.strip()]) == 2


def test_webhook_marks_rule_summary():
    summary = rule_summary([_notice(1, _FULL)])
    text = _webhook_text([_notice(1, _FULL)], summary)
    assert "规则整理" in text
    assert "120万元" in text
    assert "为什么值得看" not in text


# ---------------------------------------------------------------- S12：Word 关键信息小表


def test_word_fields_become_shaded_two_column_table(tmp_path):
    path = _gen(tmp_path).generate(_INTENT, [_notice(1, _FULL)])
    xml = _doc_xml(path)

    doc = Document(str(path))
    assert len(doc.tables) == 1
    table = doc.tables[0]
    assert len(table.columns) == 2
    assert len(table.rows) == 3  # 预算 / 投标截止 / 采购人 三行

    # 标签列浅底纹
    assert 'w:fill="F2F4F7"' in xml
    # 每条 run 都是中英分字体：ascii/hAnsi = Times New Roman，eastAsia = 宋体
    assert 'w:ascii="Times New Roman"' in xml
    assert 'w:eastAsia="宋体"' in xml

    labels = [row.cells[0].text for row in table.rows]
    values = [row.cells[1].text for row in table.rows]
    assert labels == ["预算", "投标截止", "采购人"]
    assert values[0] == "120万元"


def test_word_skips_fields_table_when_nothing_extracted(tmp_path):
    path = _gen(tmp_path).generate(_INTENT, [_notice(1, {})])
    assert len(Document(str(path)).tables) == 0


def test_word_rule_summary_page_is_labelled(tmp_path):
    summary = rule_summary([_notice(1, _FULL)])
    path = _gen(tmp_path).generate(_INTENT, [_notice(1, _FULL)], summary)
    doc = Document(str(path))
    text = "\n".join(p.text for p in doc.paragraphs)

    assert "重点速览（规则整理）" in text
    assert "未使用模型" in text
    assert "关键字段：预算 120万元" in text
    assert "为什么值得看" not in text
    assert "风险提示：" not in text  # 页脚那句「不含模型判断与风险提示」是声明，不是模型字段


def test_word_model_summary_keeps_why_and_risk(tmp_path):
    summary = {
        "mode": MODE_MODEL,
        "overview": "本批集中在机房配套",
        "picks": [
            {
                "index": 1,
                "title": "第1个服务器采购项目招标公告",
                "url": "https://example.com/notice/1",
                "why": "预算较大且截止临近",
                "risk": "资格要求未写全",
            }
        ],
        "model": "test-model",
    }
    path = _gen(tmp_path).generate(_INTENT, [_notice(1, _FULL)], summary)
    text = "\n".join(p.text for p in Document(str(path)).paragraphs)
    assert "重点速览" in text and "规则整理" not in text
    assert "为什么值得看：预算较大且截止临近" in text
    assert "test-model" in text  # 模型名写进页脚，读者知道这段判断是谁给的


# ---------------------------------------------------------------- S11：规则速览本身


def test_rule_summary_picks_by_field_completeness():
    notices = [
        _notice(1, {}),
        _notice(2, {"buyer": "某局"}),
        _notice(3, _FULL),
    ]
    summary = rule_summary(notices)
    assert summary is not None
    assert summary["mode"] == MODE_RULE
    assert [p["index"] for p in summary["picks"]] == [3, 2]  # 字段最全的排前，没字段的不入选
    assert summary["picks"][0]["fields_brief"].startswith("预算 120万元")
    assert summary["model"] is None
    assert "规则整理" in summary["overview"]


def test_rule_summary_caps_at_five_picks():
    notices = [_notice(i, _FULL) for i in range(1, 8)]
    summary = rule_summary(notices)
    assert summary is not None
    assert len(summary["picks"]) == 5
    assert summary["items_total"] == 7
    assert summary["truncated"] is False  # 截的是挑几条，不是「只分析了前 N 条」


def test_rule_summary_returns_none_without_any_field():
    assert rule_summary([_notice(1, {}), _notice(2, {})]) is None
    assert rule_summary([]) is None


# ---------------------------------------------------------------- S11：流水线接入


class _DisabledSummarizer:
    def enabled(self) -> bool:
        return False


class _BoomSummarizer:
    def enabled(self) -> bool:
        return True

    def summarize(self, intent, notices):
        raise RuntimeError("boom")


def test_pipeline_uses_rule_summary_when_llm_is_off():
    svc = PipelineService.__new__(PipelineService)
    svc._summarizer = _DisabledSummarizer()
    result = PipelineResult(query="q", intent=_INTENT)
    summary = svc._summarize(_INTENT, [_notice(1, _FULL)], result)

    assert summary is not None and summary["mode"] == MODE_RULE
    assert result.summary == summary
    assert result.warnings == []


def test_pipeline_falls_back_to_rule_summary_on_model_failure():
    svc = PipelineService.__new__(PipelineService)
    svc._summarizer = _BoomSummarizer()
    result = PipelineResult(query="q", intent=_INTENT)
    summary = svc._summarize(_INTENT, [_notice(1, _FULL)], result)

    assert summary is not None and summary["mode"] == MODE_RULE
    assert result.warnings and "摘要未生成" in result.warnings[0]
    assert "规则速览" in result.warnings[0]


def test_model_summary_is_marked_as_model_mode():
    cfg = AppConfig()
    cfg.intent.llm.api_key = "sk-test"
    cfg.intent.llm.model = "test-model"
    summarizer = NoticeSummarizer(cfg)
    notices = [_notice(1, _FULL)]
    summary = summarizer._to_summary(
        {"overview": "总体判断", "picks": [{"index": 1, "why": "预算大", "risk": "未见明显风险"}]},
        notices,
        1,
    )
    assert summary["mode"] == MODE_MODEL
    assert summary["picks"][0]["why"] == "预算大"
