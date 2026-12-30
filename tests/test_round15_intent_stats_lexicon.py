# -*- coding: utf-8 -*-
"""第15轮（批次一）单测：D2 区域一致性、D6 按查询命中统计、D9 词表外置与「信息化」误剥修复。"""

from __future__ import annotations

import sqlite3

import pytest

from app.common.errors import BizException
from app.config import AppConfig, SiteConfig
from app.intent.lexicon import load_lexicon
from app.intent.rule_parser import RuleIntentParser
from app.models import RawNotice
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.service import PipelineService

HF_SITES = [
    SiteConfig(code="hefei_gc", name="合肥公共资源交易中心·工程建设", base_url="https://ggzy.hefei.gov.cn", list_url="https://ggzy.hefei.gov.cn/list", region="合肥"),
    SiteConfig(code="hefei_cg", name="合肥公共资源交易中心·政府采购", base_url="https://ggzy.hefei.gov.cn/cg", list_url="https://ggzy.hefei.gov.cn/cg/list", region="合肥"),
]
NATIONWIDE_SITE = SiteConfig(
    code="ccgp", name="中国政府采购网", base_url="http://www.ccgp.gov.cn",
    list_url="http://www.ccgp.gov.cn/list?kw={keyword}", region="全国",
)
GENERIC_SITE = SiteConfig(
    code="demo", name="演示站", base_url="https://demo.example.com",
    list_url="https://demo.example.com/list?kw={keyword}", region="",
)


class _RecordingCrawler:
    def __init__(self, items: list[RawNotice]) -> None:
        self.items = items
        self.seen_sites: list[str] = []

    def fetch(self, site, intent):
        self.seen_sites.append(site.code)
        return list(self.items)


def _raw(url: str, title: str = "合肥市服务器设备采购项目招标公告", content: str = "预算金额：50万元") -> RawNotice:
    return RawNotice("demo", "演示站", title, url, "2026-12-25", content)


def _svc(tmp_path, sites: list[SiteConfig], crawler, *, demo_mode: bool = False, parser=None) -> PipelineService:
    cfg = AppConfig()
    cfg.app.demo_mode = demo_mode
    cfg.crawler.sites = sites
    cfg.crawler.detail_enabled = False
    svc = PipelineService.__new__(PipelineService)
    svc._config = cfg
    svc._crawler = crawler
    svc._cleaner = RuleCleaner(cfg)
    svc._parser = parser or RuleIntentParser()
    svc._dedup = SqliteFingerprintStore(tmp_path / "f.db")
    svc._docgen = None
    svc._pushers = []
    svc._summarizer = None
    svc._history = None
    return svc


# ---------------------------------------------------------------- ② 区域一致性


def test_region_mismatch_rejects_without_fetching_or_writing_fingerprints(tmp_path):
    crawler = _RecordingCrawler([_raw("https://demo.example.com/1")])
    svc = _svc(tmp_path, HF_SITES, crawler)

    with pytest.raises(BizException) as ei:
        svc.run("最近1个月的上海服务器采购公告", write_doc=False, allow_schedule=False)
    assert "上海" in str(ei.value)
    assert "合肥" in str(ei.value)
    assert "未抓站" in str(ei.value)
    # 没抓站、没写指纹、没记按查询统计
    assert crawler.seen_sites == []
    with sqlite3.connect(tmp_path / "f.db") as conn:
        assert conn.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(1) FROM query_hit_stat").fetchone()[0] == 0

    # 紧接着跑正常合肥词不受影响（无残留锁或脏指纹）
    ok = svc.run("最近1个月的合肥服务器采购公告", write_doc=False, allow_schedule=False)
    assert ok.fresh == 1 and crawler.seen_sites


def test_region_province_matches_city_site_with_note(tmp_path):
    crawler = _RecordingCrawler([_raw("https://demo.example.com/1")])
    svc = _svc(tmp_path, HF_SITES, crawler)
    out = svc.run("最近1个月的安徽省服务器采购公告", write_doc=False, allow_schedule=False)
    assert out.fresh == 1
    assert set(crawler.seen_sites) == {"hefei_gc", "hefei_cg"}  # 安徽省 → 合肥站（省含市）
    assert any("下辖/所属地域专属站点" in n for n in out.notes)


def test_region_nationwide_fallback_has_explicit_note(tmp_path):
    crawler = _RecordingCrawler([_raw("https://demo.example.com/1")])
    svc = _svc(tmp_path, HF_SITES + [NATIONWIDE_SITE], crawler)
    out = svc.run("最近1个月的上海服务器采购公告", write_doc=False, allow_schedule=False)
    assert crawler.seen_sites == ["ccgp"]  # 有全国站兜底时交给全国站，不碰合肥两站
    assert any("全国性站点" in n and "意图标注" in n for n in out.notes)


def test_explicit_site_cross_region_only_adds_note_not_block(tmp_path):
    crawler = _RecordingCrawler([_raw("https://demo.example.com/1")])
    svc = _svc(tmp_path, HF_SITES, crawler)

    class _ExplicitParser(RuleIntentParser):
        def parse(self, query, available_sites):
            intent = super().parse(query, available_sites)
            intent.sites = ["hefei_cg"]
            return intent

    svc._parser = _ExplicitParser()
    out = svc.run("最近1个月的上海服务器采购公告", write_doc=False, allow_schedule=False)
    assert crawler.seen_sites == ["hefei_cg"]
    assert any("您指定了站点" in n and "未参与站点检索过滤" in n for n in out.notes)


# ---------------------------------------------------------------- ③ 按查询命中统计（不改全局指纹语义）


def test_query_hit_stats_accumulate_while_global_dedup_alerts_once(tmp_path):
    rows_a = [_raw("https://demo.example.com/1", "合肥机房电脑及网络设备采购公告"), _raw("https://demo.example.com/2", "合肥电脑采购公告")]
    crawler = _RecordingCrawler(rows_a)
    svc = _svc(tmp_path, [GENERIC_SITE], crawler, demo_mode=False)

    r1 = svc.run("合肥电脑采购", write_doc=False, allow_schedule=False)
    assert r1.fresh == 2
    assert r1.query_stats["matched_now"] == 2 and r1.query_stats["query_total"] == 2

    # 非演示模式同词第二轮：全局 fresh=0（只提醒一次），但该查询累计命中仍是 2、本轮命中也是 2
    r2 = svc.run("合肥电脑采购", write_doc=False, allow_schedule=False)
    assert r2.fresh == 0 and r2.deduplicated == 2
    assert r2.query_stats["matched_now"] == 2 and r2.query_stats["query_total"] == 2
    assert r2.query_stats["fresh_global"] == 0

    # 换一个词：1 条与上面完全同标题同链接（同指纹，全局不再算新但含「网络」相关），1 条新链接
    rows_b = [_raw("https://demo.example.com/1", "合肥机房电脑及网络设备采购公告"), _raw("https://demo.example.com/3", "合肥网络交换机采购公告")]
    svc._crawler = _RecordingCrawler(rows_b)
    r3 = svc.run("合肥网络采购", write_doc=False, allow_schedule=False)
    assert r3.fresh == 1 and r3.deduplicated == 1  # 全局只提醒一次语义不变
    assert r3.query_stats["matched_now"] == 2 and r3.query_stats["query_total"] == 2
    assert r3.query_stats["fresh_global"] == 1
    assert "query_stats" in r3.to_dict()


def test_clear_resets_query_hit_stat_and_legacy_db_auto_creates_table(tmp_path):
    store = SqliteFingerprintStore(tmp_path / "a.db")
    assert store.record_query_hits("k1", ["f1", "f2", "f2"]) == {"matched_now": 2, "query_total": 2}
    store.clear()
    assert store.record_query_hits("k1", ["f1"])["query_total"] == 1

    # 模拟升级前的老库（只有 bid_fingerprint，无 query_hit_stat）：初始化后自动建表
    old_db = tmp_path / "legacy.db"
    with sqlite3.connect(old_db) as conn:
        conn.execute("CREATE TABLE bid_fingerprint (fingerprint TEXT PRIMARY KEY, title TEXT, url TEXT, source TEXT, first_seen TEXT)")
    legacy = SqliteFingerprintStore(old_db)
    assert legacy.record_query_hits("q", ["x"])["query_total"] == 1


# ---------------------------------------------------------------- ④ 词表外置 YAML 与强校验


def test_lexicon_yaml_edits_take_effect_without_code_change(tmp_path):
    import yaml

    from app.intent.lexicon import DEFAULT_LEXICON_DICT

    data = yaml.safe_load(yaml.safe_dump(DEFAULT_LEXICON_DICT, allow_unicode=True))
    data["regions"].append("蜀山区")
    p_yaml = tmp_path / "lex.yaml"
    p_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")

    lex = load_lexicon(p_yaml)
    parser = RuleIntentParser(lexicon=lex)
    intent = parser.parse("最近1个月蜀山区服务器采购", HF_SITES)
    assert intent.region == "蜀山区" and intent.keyword == "服务器"

    # 覆盖 stage_rules：改词表即可让「只看合同」成为阶段偏好，无需改 Python
    data["stage_rules"] = [{"pattern": r"只看合同(?:公示)?", "stages": ["合同公示"]}]
    p_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    parser2 = RuleIntentParser(lexicon=load_lexicon(p_yaml))
    assert parser2.parse("最近1个月合肥服务器只看合同", HF_SITES).stage_filter == ["合同公示"]


def test_lexicon_validation_rejects_bad_regex_stage_extra_key_and_yaml(tmp_path):
    import yaml

    from app.intent.lexicon import DEFAULT_LEXICON_DICT

    base = yaml.safe_load(yaml.safe_dump(DEFAULT_LEXICON_DICT, allow_unicode=True))

    bad_re = dict(base, exclude_clause_pattern="[unclosed")
    p1 = tmp_path / "bad_re.yaml"
    p1.write_text(yaml.safe_dump(bad_re, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="正则"):
        load_lexicon(p1)

    bad_stage = dict(base, stage_rules=[{"pattern": "只要x", "stages": ["不存在阶段"]}])
    p2 = tmp_path / "bad_stage.yaml"
    p2.write_text(yaml.safe_dump(bad_stage, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="未知阶段名"):
        load_lexicon(p2)

    extra_key = dict(base, typo_regions=["合肥"])
    p3 = tmp_path / "extra.yaml"
    p3.write_text(yaml.safe_dump(extra_key, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError):
        load_lexicon(p3)

    p4 = tmp_path / "syntax.yaml"
    p4.write_text("regions: [未闭合\n  - 合肥\n : :", encoding="utf-8")
    with pytest.raises(ValueError, match="YAML 语法错误"):
        load_lexicon(p4)


def test_load_config_env_path_override(tmp_path, monkeypatch):
    import yaml

    from app.config import load_config

    raw = yaml.safe_load(yaml.safe_dump(AppConfig().model_dump(), allow_unicode=True))
    raw["app"]["port"] = 18765
    p = tmp_path / "custom_config.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("BIDAGENT_CONFIG_PATH", str(p))
    load_config.cache_clear()
    try:
        assert load_config().app.port == 18765
    finally:
        load_config.cache_clear()


def test_info_keywords_no_longer_swallowed_by_noise_word():
    parser = RuleIntentParser()
    it1 = parser.parse("最近1个月的合肥信息化采购", HF_SITES)
    assert it1.region == "合肥" and it1.keyword == "信息化"
    it2 = parser.parse("最近3个月的信息系统建设", HF_SITES)
    assert it2.keyword == "信息系统"
    # 原有锚点/尾部泛词行为不回退
    assert parser.parse("最近3个月的上海充电桩招标信息", HF_SITES).keyword == "充电桩"
    assert parser.parse("最近1个月的合肥充电桩信息", HF_SITES).keyword == "充电桩"
