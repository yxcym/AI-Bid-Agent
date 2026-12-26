# -*- coding: utf-8 -*-
"""第04轮单测：S3 项目编号与编号聚合、S4 时间线与截止变更、S1 排除词与阶段偏好。"""

from __future__ import annotations

from app.config import AppConfig, SiteConfig
from app.intent.hybrid_parser import HybridIntentParser
from app.intent.rule_parser import RuleIntentParser
from app.models import Notice, ParsedIntent, RawNotice
from app.pipeline.aggregate import group_notices
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.fields import extract_fields, extract_project_no
from app.pipeline.service import PipelineService


def _notice(title: str, date: str, url: str, content: str = "", fields: dict[str, str] | None = None) -> Notice:
    return Notice(
        source_code="demo",
        source_name="演示站",
        title=title,
        url=url,
        publish_date=date,
        content=content,
        fingerprint=url,
        fields=fields if fields is not None else extract_fields(title, content),
    )


# ---------------------------------------------------------------- S3：项目编号抽取与归并


def test_project_no_extraction_requires_digit_and_normalizes_brackets():
    assert extract_project_no("项目编号：皖政采〔2026〕123号 预算金额：100万元") == "皖政采[2026]123"
    assert extract_project_no("采购项目编号: ah-2026-08921") == "AH-2026-08921"
    assert extract_project_no("招标编号：HF2026098") == "HF2026098"
    assert extract_project_no("招标编号 HF-2026-01预算金额：100万元") == "HF-2026-01"
    assert extract_project_no("项目编号：详见招标文件") == ""
    assert extract_project_no("项目编号：2026 年") == ""  # 单独年份不当项目编号
    # 「123号」与「123」归一成同一个键
    assert extract_project_no("项目编号：皖政采〔2026〕123号") == extract_project_no("项目编号：皖政采[2026]123")
    assert extract_fields("项目招标公告", "项目编号：2026A-8899")["project_no"] == "2026A-8899"
    # 真站回测实见：外层括号包住编号，右括号后紧跟事件词时不能吞进「中标公告/竞争性磋商公告」
    assert extract_project_no("（招标编号：TGPC-2026-A-0561）竞争性磋商公告") == "TGPC-2026-A-0561"
    assert extract_project_no("(项目编号:SHGP-2026-A701)中标公告") == "SHGP-2026-A701"
    assert extract_project_no("项目编号：清采招第20260605号(0873-2026HW3L0394)") == "清采招第20260605号(0873-2026HW3L0394)"


def test_project_no_merges_missing_chao_typo_title():
    """第五十五轮遗留漏「巢」字样例：有相同项目编号时能并成一组。"""
    base = "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    typo = "湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    tender = _notice(base + "招标公告", "2026-12-01", "https://a.com/1", "项目编号：HF-2026-0918")
    typo_result = _notice(typo + "中标结果公示", "2026-12-28", "https://a.com/2", "项目编号：HF-2026-0918")

    groups = group_notices([tender, typo_result])
    assert len(groups) == 1
    assert groups[0]["count"] == 2
    assert groups[0]["project_no"] == "HF-2026-0918"
    assert groups[0]["key"] == "no:HF-2026-0918"

    # 对照：没有编号时仍退回原标题后缀规则，漏「巢」字的两条不硬做模糊合并
    bare = [
        _notice(t.title, t.publish_date, t.url) for t in (tender, typo_result)
    ]
    for n in bare:
        n.fields = {}
    assert len(group_notices(bare)) == 2


def test_different_project_no_never_merged_and_fingerprint_untouched(tmp_path):
    title = "合肥市服务器设备采购项目招标公告"
    n1 = _notice(title, "2026-12-01", "https://a.com/1", "项目编号：AH-2026-001")
    n2 = _notice(title, "2026-12-05", "https://a.com/2", "项目编号：AH-2026-002")
    assert len(group_notices([n1, n2])) == 2  # 同标题但不同编号不误并

    class _Crawler:
        def fetch(self, site, intent):
            return [
                RawNotice("demo", "演示站", title, "https://a.com/1", "2026-12-01", "项目编号：AH-2026-001"),
                RawNotice("demo", "演示站", "合肥市服务器设备采购中标结果公示", "https://a.com/2", "2026-12-05", "项目编号：AH-2026-001"),
            ]

    svc = _make_service(tmp_path, _Crawler())
    out = svc.run("服务器招标", write_doc=False, allow_schedule=False)
    assert len(out.items) == 2 and out.fresh == 2  # 指纹仍按条记，不因为并组少推
    assert len(out.groups) == 1 and out.groups[0]["count"] == 2
    assert out.groups[0]["project_no"] == "AH-2026-001"

    # 非新增（第二轮重抓）经 _fill_fields 回填后同样带 project_no 并组
    again = svc.run("服务器招标", write_doc=False, allow_schedule=False)
    assert again.fresh == 0 and again.deduplicated == 2
    assert len(again.groups) == 1 and again.groups[0]["project_no"] == "AH-2026-001"


# ---------------------------------------------------------------- S4：时间线与变更标注


def test_timeline_summary_and_deadline_change_markers():
    base = "巢湖市智慧停车场设施提升项目一标段充电桩采购及安装"
    ns = [
        _notice(base + "招标公告", "2026-12-01", "https://a.com/t1", "项目编号：P-1001\n投标截止时间：2027-01-10 09:00"),
        _notice(base + "更正公告", "2026-12-10", "https://a.com/c1", "项目编号：P-1001\n原投标截止时间：2027-01-10，现投标截止时间变更为2027-01-20 09:00"),
        _notice(base + "中标候选人公示", "2026-12-25", "https://a.com/r1", "项目编号：P-1001"),
    ]
    g = group_notices(ns)[0]
    assert g["earliest_tender_date"] == "2026-12-01"
    assert g["latest_clarify_date"] == "2026-12-10"
    assert g["extended"] is True and g["deadline_changed"] is True
    # timeline 按日期正序
    assert [x["date"] for x in g["timeline"]] == ["2026-12-01", "2026-12-10", "2026-12-25"]
    assert [x["deadline_changed"] for x in g["timeline"]] == [False, True, False]
    # stages 保持倒序，变更标记落在引入新截止日的那条更正公告上
    assert [s["date"] for s in g["stages"]] == ["2026-12-25", "2026-12-10", "2026-12-01"]
    assert [s["deadline_changed"] for s in g["stages"]] == [False, True, False]


def test_deadline_cut_earlier_marks_change_but_not_extension_and_singleton_clean():
    ns = [
        _notice("某项目招标公告", "2026-12-01", "https://a.com/1", "项目编号：P-2001 投标截止时间：2027-01-20 09:00"),
        _notice("某项目更正公告", "2026-12-08", "https://a.com/2", "项目编号：P-2001 投标截止时间：2027-01-12 09:00"),
    ]
    g = group_notices(ns)[0]
    assert g["deadline_changed"] is True and g["extended"] is False
    # 截止时间未变化的后续阶段不重复打标
    same_dl = group_notices(
        ns + [_notice("某项目答疑澄清", "2026-12-09", "https://a.com/3", "项目编号：P-2001")]
    )[0]
    assert [s["deadline_changed"] for s in same_dl["stages"]] == [False, True, False]

    single = group_notices([ns[0]])[0]
    assert single["count"] == 1
    assert single["extended"] is False and single["deadline_changed"] is False
    assert single["earliest_tender_date"] == "" and single["latest_clarify_date"] == ""
    assert single["stages"][0]["deadline_changed"] is False


# ---------------------------------------------------------------- S1：排除词与阶段偏好解析


def test_rule_parser_extracts_stage_and_exclude_without_polluting_keyword():
    p = RuleIntentParser()
    r = p.parse("最近1个月合肥服务器采购，只要招标公告，排除中标、废标", [])
    assert r.keyword == "服务器"
    assert r.region == "合肥"
    assert r.stage_filter == ["招标中"]
    assert r.exclude_keywords == ["中标", "废标"]

    r2 = p.parse("最近1个月合肥服务器采购只要招标公告不要中标", [])
    assert (r2.keyword, r2.stage_filter, r2.exclude_keywords) == ("服务器", ["招标中"], ["中标"])

    r3 = p.parse("只要招标公告不要中标的服务器", [])
    assert (r3.keyword, r3.stage_filter, r3.exclude_keywords) == ("服务器", ["招标中"], ["中标"])

    r4 = p.parse("最近一个月南京电脑采购只要中标结果，排除废标公告", [])
    assert r4.keyword == "电脑" and r4.stage_filter == ["结果公示"] and r4.exclude_keywords == ["废标"]

    # 默认空＝保持现状：原话没有排除/阶段偏好时行为与现状完全一致
    plain = p.parse("最近3个月的合肥充电桩招标信息", [])
    assert plain.keyword == "充电桩" and plain.exclude_keywords == [] and plain.stage_filter == []
    assert plain.to_dict()["exclude_keywords"] == [] and plain.to_dict()["stage_filter"] == []

    # hybrid 无 LLM 或规则未触发升级时，直接沿用规则解析出的过滤条件
    h = HybridIntentParser(tz="Asia/Shanghai")
    hr = h.parse("最近1个月合肥服务器采购，只要招标公告，排除中标、废标", [])
    assert hr.stage_filter == ["招标中"] and hr.exclude_keywords == ["中标", "废标"]


# ---------------------------------------------------------------- S1：流水线过滤边界


class _MixedCrawler:
    def fetch(self, site, intent):
        return [
            RawNotice("demo", "演示站", "合肥服务器采购项目招标公告", "https://a.com/t1", "2026-12-20", "预算金额：50万元\n投标截止时间：2027-02-10"),
            RawNotice("demo", "演示站", "合肥服务器采购项目中标结果公示", "https://a.com/r1", "2026-12-21", "中标金额：48万元"),
            RawNotice("demo", "演示站", "合肥服务器采购项目废标公告", "https://a.com/f1", "2026-12-22", "项目终止说明"),
            RawNotice("demo", "演示站", "合肥服务器采购项目更正公告", "https://a.com/c1", "2026-12-23", "补充技术参数说明"),
        ]


def _make_service(tmp_path, crawler) -> PipelineService:
    cfg = AppConfig()
    svc = PipelineService.__new__(PipelineService)
    svc._config = cfg
    svc._crawler = crawler
    svc._cleaner = RuleCleaner(cfg)
    svc._parser = RuleIntentParser()
    svc._dedup = SqliteFingerprintStore(tmp_path / "f.db")
    svc._docgen = None
    svc._pushers = []
    svc._summarizer = None
    svc._history = None
    svc._pick_sites = lambda intent: [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com/list?kw={keyword}&page={page}")
    ]
    return svc


def test_stage_filter_and_exclude_keywords_pipeline_behavior(tmp_path):
    # 1) 只排除词不限阶段：排除标题含「中标」「废标」的，招标中与更正答疑保留
    svc1 = _make_service(tmp_path / "s1", _MixedCrawler())
    only_ex = svc1.run("合肥服务器采购，排除中标、废标", write_doc=False, allow_schedule=False)
    assert only_ex.intent.stage_filter == [] and only_ex.intent.exclude_keywords == ["中标", "废标"]
    assert sorted(n.title for n in only_ex.items) == sorted([
        "合肥服务器采购项目招标公告",
        "合肥服务器采购项目更正公告",
    ])
    assert only_ex.filtered == 2 and only_ex.fetched == 4 and any("筛除 2 条" in x for x in only_ex.notes)

    # 2) 默认空：完全保持现状全量（含中标、废标、更正、招标），不筛除
    svc2 = _make_service(tmp_path / "s2", _MixedCrawler())
    plain = svc2.run("合肥服务器采购", write_doc=False, allow_schedule=False)
    assert plain.filtered == 0 and len(plain.items) == 4

    # 3) 「只要招标公告不要中标」：结果全是招标中，且被筛掉的条目不占已见指纹
    svc3 = _make_service(tmp_path / "s3", _MixedCrawler())
    picked = svc3.run("合肥服务器采购，只要招标公告不要中标", write_doc=False, allow_schedule=False)
    assert [n.title for n in picked.items] == ["合肥服务器采购项目招标公告"]
    assert picked.filtered == 3 and picked.fresh == 1 and picked.to_dict()["filtered"] == 3

    # 下一轮不带排除词再查：刚才被筛掉的 3 条仍是「新」的（指纹未被 S1 消耗）
    later = svc3.run("合肥服务器采购", write_doc=False, allow_schedule=False)
    assert len(later.items) == 4 and later.fresh == 3 and later.deduplicated == 1
