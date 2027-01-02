# -*- coding: utf-8 -*-
"""判断层集成单测（第七十八轮）：配置开关、管道内联、judge_stats、预览接口与 Word 双栏表。

边界照路线 7.1.1 / 7.2：失败不阻断主链路、无画像只列要求不判断、开关默认关零回归。
"""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.config import AppConfig, SiteConfig, load_config
from app.docx_gen.generator import WordDocGenerator
from app.intent.rule_parser import RuleIntentParser
from app.judge import ProfileError, judge_text, profile_from_dict
from app.main import AppContext, app
from app.models import Notice, RawNotice
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.aggregate import group_notices
from app.pipeline.service import PipelineService

REPO_ROOT = Path(__file__).resolve().parents[1]

DETAIL_TEXT = """一、申请人的资格要求
1. 投标人须具备电子与智能化工程专业承包一级资质。
2. 注册资本不低于5000万元。
3. 项目经理须具备一级建造师证书。
4. 投标人无需提供社保缴纳证明。
"""

PROFILE_DATA = {
    "name": "示例科技有限公司",
    "registered_capital_wan": 6000,
    "established_year": 2015,
    "qualifications": {"电子与智能化工程专业承包": "一级"},
    "similar_projects": [{"name": "某园区智能化改造", "amount_wan": 860, "year": 2024}],
    "personnel": [{"role": "项目经理", "cert": "一级建造师", "level": "一级"}],
}


def _profile(**overrides):
    data = dict(PROFILE_DATA)
    data.update(overrides)
    return profile_from_dict(data)


class _DetailCrawler:
    """列表返回固定条目；详情补抓把正文换成含资格条款的固定文本（模拟详情页抓取）。"""

    last_detail_budget_exceeded = False

    def __init__(self, notices: list[RawNotice], detail_text: str) -> None:
        self._notices = notices
        self._detail = detail_text

    def fetch(self, site, intent):
        return [copy.deepcopy(n) for n in self._notices]

    def fetch_details(self, site, notices, limit=None, budget_seconds=None):
        picked = notices[: limit or len(notices)]
        for n in picked:
            n.content = self._detail
        return [n.url for n in picked]


class _FakeDocGen:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir

    def generate(self, intent, notices, summary=None, coverage=None) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        p = self.out_dir / f"judge_{len(list(self.out_dir.glob('*.docx'))) + 1}.docx"
        p.write_bytes(b"fake-docx")
        return p


def _raw_items() -> list[RawNotice]:
    return [
        RawNotice(
            source_code="demo",
            source_name="演示站",
            title="某单位服务器采购招标公告第1号",
            url="https://demo.example.com/item/1",
            publish_date="2027-01-01",
            content="摘要",
        ),
        RawNotice(
            source_code="demo",
            source_name="演示站",
            title="某医院服务器扩容采购招标公告第2号",
            url="https://demo.example.com/item/2",
            publish_date="2027-01-01",
            content="摘要",
        ),
    ]


def _make_service(tmp_path: Path, cfg: AppConfig, crawler, profile=None) -> PipelineService:
    store = SqliteFingerprintStore(tmp_path / "fp.db")
    svc = PipelineService.__new__(PipelineService)
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com")
    ]
    svc._config = cfg
    svc._crawler = crawler
    svc._cleaner = RuleCleaner(cfg)
    svc._parser = RuleIntentParser()
    svc._dedup = store
    svc._pushers = []
    svc._summarizer = None
    svc._history = None
    svc._scheduler = None
    svc._docgen = _FakeDocGen(tmp_path / "out")
    svc._judge_profile = profile
    site = cfg.crawler.sites[0]
    svc._pick_sites = lambda intent: [site]
    return svc


# ------------------------------------------------------ 配置


def test_judge_section_defaults():
    cfg = AppConfig()
    assert cfg.judge.enabled is False  # 默认关：老配置、离线包、公网沙箱零回归
    assert cfg.judge.max_items_per_notice == 40
    parsed = AppConfig.model_validate({"judge": {"enabled": True, "max_items_per_notice": 5}})
    assert parsed.judge.enabled is True and parsed.judge.max_items_per_notice == 5
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"judge": {"max_items_per_notice": 0}})


def test_offline_preset_keeps_judge_disabled():
    cfg = load_config(REPO_ROOT / "config" / "config.offline.yaml")
    assert cfg.judge.enabled is False


def test_invalid_profile_fails_loudly(tmp_path: Path):
    bad = tmp_path / "company_profile.yaml"
    bad.write_text("name: 示例\nno_such_field: 1\n", encoding="utf-8")
    cfg = AppConfig()
    cfg.judge.enabled = True
    cfg.judge.profile_path = str(bad)
    with pytest.raises(ProfileError):
        AppContext._load_judge_profile(cfg)


def test_missing_profile_returns_none(tmp_path: Path):
    cfg = AppConfig()
    cfg.judge.enabled = True
    cfg.judge.profile_path = str(tmp_path / "absent.yaml")
    assert AppContext._load_judge_profile(cfg) is None  # 只列要求不判断，不报错


def test_disabled_judge_skips_profile():
    assert AppContext._load_judge_profile(AppConfig()) is None


# ------------------------------------------------------ 管道内联


def test_pipeline_attaches_judge_and_stats(tmp_path: Path):
    cfg = AppConfig()
    cfg.judge.enabled = True
    svc = _make_service(tmp_path, cfg, _DetailCrawler(_raw_items(), DETAIL_TEXT), profile=_profile())
    res = svc.run("最近1周的服务器采购", write_doc=True, allow_schedule=False)
    assert res.fresh >= 1 and res.doc_path is not None  # 主链路照常
    judged = [n for n in res.items if n.judge]
    assert judged, "补到正文的条目应带资格初筛结果"
    j = judged[0].judge
    assert j["total"] == 4
    assert j["summary"]["规则明确符合"] == 2  # 资质等级 + 注册资本，纯确定性比对
    assert j["summary"]["不满足风险或待人工核实"] == 2  # 主体是项目经理 + 否定词
    assert res.judge_stats["notices"] == len(judged)
    assert res.judge_stats["clauses"] == 4 * len(judged)
    assert res.judge_stats["pass"] == 2 * len(judged)
    assert res.judge_stats["profile"] == "示例科技有限公司"
    # 聚合视图的 stage 字典也要带上 judge，前端双栏卡才有数据源
    assert all(s["judge"] for g in res.groups for s in g["stages"])


def test_judge_disabled_keeps_result_unchanged(tmp_path: Path):
    cfg = AppConfig()  # 默认关闭
    svc = _make_service(tmp_path, cfg, _DetailCrawler(_raw_items(), DETAIL_TEXT))
    res = svc.run("最近1周的服务器采购", write_doc=True, allow_schedule=False)
    assert all(n.judge is None for n in res.items)
    assert res.judge_stats == {}
    assert res.doc_path is not None


def test_judge_failure_degrades_with_warning(tmp_path: Path, monkeypatch):
    cfg = AppConfig()
    cfg.judge.enabled = True
    svc = _make_service(tmp_path, cfg, _DetailCrawler(_raw_items(), DETAIL_TEXT), profile=_profile())
    import app.pipeline.service as svc_mod

    def boom(*args, **kwargs):
        raise RuntimeError("初筛炸了")

    monkeypatch.setattr(svc_mod, "judge_text", boom)
    res = svc.run("最近1周的服务器采购", write_doc=True, allow_schedule=False)
    assert all(n.judge is None for n in res.items)
    # 开关开着但初筛失败：stats 是全零（区别于「未开启」的空字典），前端只在 clauses>0 时渲染
    assert res.judge_stats["notices"] == 0 and res.judge_stats["clauses"] == 0
    assert any("资格核对未完成" in w for w in res.warnings)
    assert res.doc_path is not None  # 失败绝不阻断主链路


def test_group_notices_carries_judge_only_when_set():
    def _notice(fp: str, judge=None) -> Notice:
        return Notice(
            source_code="demo",
            source_name="演示站",
            title="某单位服务器采购招标公告",
            url=f"https://a.com/{fp}",
            publish_date="2027-01-01",
            content="正文",
            fingerprint=fp,
            judge=judge,
        )

    with_judge = group_notices([_notice("fp1", judge_text(DETAIL_TEXT, _profile()))])
    assert with_judge[0]["stages"][0]["judge"] is not None
    without = group_notices([_notice("fp2")])
    assert without[0]["stages"][0]["judge"] is None


# ------------------------------------------------------ 预览接口


@pytest.fixture
def client():
    c = TestClient(app, raise_server_exceptions=False)
    old = getattr(app.state, "ctx", None)
    yield c
    if old is not None:
        app.state.ctx = old


def test_preview_text_mode(client):
    cfg = AppConfig()
    cfg.judge.enabled = True
    app.state.ctx = SimpleNamespace(config=cfg, crawler=None, judge_profile=_profile())
    r = client.post("/api/judge/preview", json={"text": DETAIL_TEXT})
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["source"] == "text" and data["chars"] == len(DETAIL_TEXT.strip())
    assert data["judge"]["total"] == 4
    assert data["judge"]["profile_name"] == "示例科技有限公司"


def test_preview_rejects_when_disabled(client):
    app.state.ctx = SimpleNamespace(config=AppConfig(), crawler=None, judge_profile=None)
    r = client.post("/api/judge/preview", json={"text": DETAIL_TEXT})
    assert r.status_code == 403
    assert "资格核对未开启" in r.json()["message"]


def test_preview_url_requires_known_site(client):
    cfg = AppConfig()
    cfg.judge.enabled = True
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://x")
    ]
    app.state.ctx = SimpleNamespace(config=cfg, crawler=None, judge_profile=None)
    r = client.post("/api/judge/preview", json={"url": "https://other.example.com/a"})
    assert r.status_code == 400
    assert "已接入站点" in r.json()["message"]


def test_preview_url_fetches_and_judges(client):
    cfg = AppConfig()
    cfg.judge.enabled = True
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://x")
    ]
    app.state.ctx = SimpleNamespace(
        config=cfg, crawler=_DetailCrawler([], DETAIL_TEXT), judge_profile=_profile()
    )
    r = client.post("/api/judge/preview", json={"url": "https://demo.example.com/item/9"})
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["source"] == "url" and data["url"] == "https://demo.example.com/item/9"
    assert data["judge"]["total"] == 4


class _NoFetchCrawler:
    """一旦被调用 fetch_details 就抛错：用来证明恶意 URL 根本没走到抓取层。"""

    def fetch_details(self, *args, **kwargs):
        raise AssertionError("恶意 URL 不应触发任何抓取")


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://demo.example.com.evil.com/item/9",   # 后缀拼接绕过 startswith
        "https://demo.example.com@evil.com/item/9",   # userinfo 欺骗
        "https://evil.com/?next=https://demo.example.com",  # 参数里藏域名
        "http://demo.example.com/item/9",            # scheme 与 base_url(https) 不同
        "https://demo.example.com:8443/item/9",      # 端口不同
        "file:///etc/passwd",
    ],
)
def test_preview_url_blocks_ssrf_bypass(client, bad_url):
    cfg = AppConfig()
    cfg.judge.enabled = True
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://x")
    ]
    app.state.ctx = SimpleNamespace(config=cfg, crawler=_NoFetchCrawler(), judge_profile=None)
    r = client.post("/api/judge/preview", json={"url": bad_url})
    assert r.status_code == 400
    assert "已接入站点" in r.json()["message"]


def test_preview_url_prefers_longest_base_path(client):
    seen: list[str] = []

    class _SiteSpyCrawler:
        def fetch_details(self, site, notices, limit=None):
            seen.append(site.code)
            notices[0].content = DETAIL_TEXT
            return [notices[0].url]

    cfg = AppConfig()
    cfg.judge.enabled = True
    cfg.crawler.sites = [
        SiteConfig(code="root", name="主站", base_url="https://ggzy.example.com", list_url="https://x"),
        SiteConfig(code="cg", name="采购子站", base_url="https://ggzy.example.com/cg", list_url="https://x"),
    ]
    app.state.ctx = SimpleNamespace(config=cfg, crawler=_SiteSpyCrawler(), judge_profile=None)
    r = client.post("/api/judge/preview", json={"url": "https://ggzy.example.com/cg/detail/1"})
    assert r.status_code == 200 and seen == ["cg"]


def test_preview_text_length_capped(client):
    cfg = AppConfig()
    cfg.judge.enabled = True
    app.state.ctx = SimpleNamespace(config=cfg, crawler=None, judge_profile=None)
    r = client.post("/api/judge/preview", json={"text": "资" * 200_001})
    assert r.status_code == 422


def test_health_exposes_judge_status(client):
    cfg = AppConfig()
    cfg.judge.enabled = True
    base = dict(
        config=cfg,
        parser=SimpleNamespace(name="rule"),
        dedup=SimpleNamespace(count=lambda: 0),
        scheduler=SimpleNamespace(list_jobs=lambda: []),
        pusher=SimpleNamespace(status=lambda: {}),
        webhook=SimpleNamespace(status=lambda: []),
        summarizer=SimpleNamespace(enabled=lambda: False, model=""),
        history=SimpleNamespace(count=lambda: 0, latest=lambda: None, consecutive_failures=lambda: 0),
        pipeline=SimpleNamespace(pending_delivery_summary=lambda: {}),
    )
    app.state.ctx = SimpleNamespace(**base, judge_profile=_profile())
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["data"]["judge"] == {"enabled": True, "profile": "示例科技有限公司"}

    # 壳 ctx 没有 judge_profile 属性时容错为 None，不 500
    app.state.ctx = SimpleNamespace(**base)
    r2 = client.get("/api/health")
    assert r2.status_code == 200
    assert r2.json()["data"]["judge"] == {"enabled": True, "profile": None}


# ------------------------------------------------------ Word 双栏表


def _doc_text(path: Path) -> str:
    doc = Document(str(path))
    parts = [p.text for p in doc.paragraphs]
    parts += [cell.text for t in doc.tables for row in t.rows for cell in row.cells]
    return "\n".join(parts)


def _gen(tmp_path: Path) -> WordDocGenerator:
    cfg = AppConfig()
    cfg.app.output_dir = str(tmp_path / "out")
    return WordDocGenerator(cfg)


def test_word_judge_table(tmp_path: Path):
    notice = Notice(
        source_code="demo",
        source_name="演示站",
        title="某单位服务器采购招标公告",
        url="https://a.com/1",
        publish_date="2027-01-01",
        content="正文",
        judge=judge_text(DETAIL_TEXT, _profile()),
    )
    path = _gen(tmp_path).generate(RuleIntentParser().parse("最近1周的服务器采购", []), [notice])
    text = _doc_text(path)
    assert "资格条件核对（规则初筛，4 条）" in text
    assert "公告原文" in text and "系统理解" in text
    assert "【规则明确符合】" in text
    assert "规则初筛，不替代人工核对" in text


def test_word_without_profile_lists_requirements(tmp_path: Path):
    notice = Notice(
        source_code="demo",
        source_name="演示站",
        title="某单位服务器采购招标公告",
        url="https://a.com/1",
        publish_date="2027-01-01",
        content="正文",
        judge=judge_text(DETAIL_TEXT, None),
    )
    path = _gen(tmp_path).generate(RuleIntentParser().parse("最近1周的服务器采购", []), [notice])
    text = _doc_text(path)
    assert "招标资格要求清单（未配置企业画像，只列要求不做判断，4 条）" in text
    assert "【不满足风险或待人工核实】" in text  # 全部保守档位，绝不臆造「符合」
