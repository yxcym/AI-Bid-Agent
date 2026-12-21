# -*- coding: utf-8 -*-
"""读侧聚合：同一项目的招标/更正/中标/见证书并成一组，只影响展示不动去重口径。"""

from __future__ import annotations

from docx import Document

from app.config import AppConfig, SiteConfig
from app.docx_gen.generator import WordDocGenerator
from app.models import Notice, ParsedIntent, RawNotice
from app.pipeline.aggregate import event_label, group_notices, project_key
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.service import PipelineService
from app.intent.rule_parser import RuleIntentParser


# ---------------------------------------------------------------- 归一化键


def test_project_key_strips_event_suffixes_and_whitespace():
    assert project_key("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装招标公告") == "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    assert project_key("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装 中标候选人公示") == "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    assert project_key("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装见证书") == "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    assert project_key("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装") == "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"


def test_project_key_strips_nested_variants():
    """「…安装招标答疑2」要能剥两层：答疑编号 + 招标。"""
    assert project_key("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装招标答疑2") == "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"


def test_short_generic_title_is_not_stripped():
    """剥完不足 6 字的多半是品类词：宁可各算各的，也不冒误并的险。"""
    assert project_key("电梯采购公告") == "电梯采购公告"


def test_event_label_is_the_tail_after_project_name():
    assert event_label("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装中标结果公示") == "中标结果公示"
    assert event_label("巢湖市智慧停车场设施提升项目一标段充电桩采购及安装") == "公告"


# ---------------------------------------------------------------- 分组


def _notice(title: str, date: str, url: str, is_new: bool = True) -> Notice:
    return Notice(
        source_code="demo",
        source_name="演示站",
        title=title,
        url=url,
        publish_date=date,
        content="摘要",
        fingerprint=url,
        is_new=is_new,
    )


def test_same_project_is_merged_with_shortest_title_and_date_desc():
    base = "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    notices = [
        _notice(base + "中标候选人公示", "2026-11-02", "https://a.com/2"),
        _notice(base + "招标公告", "2026-09-29", "https://a.com/1"),
        _notice(base, "2026-09-29", "https://a.com/0"),
        _notice(base + "见证书", "2026-11-06", "https://a.com/3", is_new=False),
    ]
    groups = group_notices(notices)
    assert len(groups) == 1
    g = groups[0]
    assert g["count"] == 4
    assert g["title"] == base  # 最短的那条
    assert g["has_new"] is True
    assert [s["date"] for s in g["stages"]] == ["2026-11-06", "2026-11-02", "2026-09-29", "2026-09-29"]
    assert g["stages"][0]["stage"] == "见证书"
    assert g["stages"][0]["is_new"] is False
    assert g["latest_date"] == "2026-11-06"


def test_different_projects_are_not_merged():
    notices = [
        _notice("肥东县中医医院物业（安保）服务项目见证书", "2026-11-23", "https://a.com/1"),
        _notice("肥东县中医医院物业（安保）服务项目", "2026-11-09", "https://a.com/2"),
        _notice("智联二号产业园电梯采购及安装中标结果公示", "2026-11-06", "https://a.com/3"),
    ]
    groups = group_notices(notices)
    assert len(groups) == 2
    counts = sorted(g["count"] for g in groups)
    assert counts == [1, 2]
    # 组之间按最新日期倒序
    assert groups[0]["latest_date"] >= groups[1]["latest_date"]


def test_groups_keep_every_stage_and_singleton_shape():
    groups = group_notices([_notice("某个储能电站项目招标公告", "2026-11-28", "https://a.com/1")])
    assert len(groups) == 1 and groups[0]["count"] == 1
    assert groups[0]["stages"][0]["url"] == "https://a.com/1"
    assert groups[0]["sources"] == ["演示站"]


# ---------------------------------------------------------------- 接入：结果与文档


class _Crawler:
    def fetch(self, site, intent):
        base = "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
        return [
            RawNotice(source_code="demo", source_name="演示站", title=base + "招标公告", url="https://a.com/1", publish_date="2026-09-29", content="摘要一"),
            RawNotice(source_code="demo", source_name="演示站", title=base + "中标结果公示", url="https://a.com/2", publish_date="2026-11-03", content="摘要二"),
        ]


def _service(tmp_path) -> PipelineService:
    svc = PipelineService.__new__(PipelineService)
    svc._config = AppConfig()
    svc._crawler = _Crawler()
    svc._cleaner = RuleCleaner(AppConfig())
    svc._parser = RuleIntentParser()
    svc._dedup = SqliteFingerprintStore(tmp_path / "f.db")
    svc._pushers = []
    svc._summarizer = None
    svc._history = None
    svc._pick_sites = lambda intent: [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com/list?kw={keyword}&page={page}")
    ]
    return svc


def test_pipeline_result_carries_groups_without_changing_item_counts(tmp_path):
    out = _service(tmp_path).run("充电桩 招标", write_doc=False, allow_schedule=False)
    assert len(out.items) == 2  # 指纹与条目口径不变
    assert out.fresh == 2
    assert len(out.groups) == 1 and out.groups[0]["count"] == 2
    assert out.to_dict()["groups"][0]["count"] == 2


def test_docx_groups_same_project_under_one_heading(tmp_path):
    cfg = AppConfig()
    cfg.app.output_dir = str(tmp_path / "out")
    base = "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    notices = [
        _notice(base + "招标公告", "2026-09-29", "https://a.com/1"),
        _notice(base + "中标结果公示", "2026-11-03", "https://a.com/2"),
    ]
    path = WordDocGenerator(cfg).generate(ParsedIntent(raw_query="充电桩 招标", keyword="充电桩"), notices)
    paras = [(p.style.name, p.text) for p in Document(path).paragraphs]
    heads = [t for style, t in paras if style == "Heading 2"]
    assert heads == [f"1. {base}招标公告"]  # 两条公告一条项目标题，取组内最短的那条
    joined = "\n".join(t for _, t in paras)
    assert "同项目 2 条" in joined and "【招标公告】" in joined and "【中标结果公示】" in joined
    assert "归并为 1 个项目" in joined