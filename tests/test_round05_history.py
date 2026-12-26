# -*- coding: utf-8 -*-
"""第05轮：S10（历史筛选/翻页与重新导出）、D6（Word 失效标记）、S2（站点口径）。全部离线。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from docx import Document

from app.api.routes import history_export, history_recent, history_result
from app.config import AppConfig, load_config
from app.docx_gen.generator import WordDocGenerator
from app.pipeline.history import SqliteRunHistory
from app.pipeline.service import PipelineService


def _req(ctx) -> SimpleNamespace:
    """路由只用到 request.app.state.ctx，这里造一个够用的壳。"""
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))


def _ctx(tmp_path) -> SimpleNamespace:
    cfg = AppConfig()
    cfg.app.output_dir = str(tmp_path / "out")
    svc = PipelineService.__new__(PipelineService)
    svc._docgen = WordDocGenerator(cfg)
    return SimpleNamespace(config=cfg, history=SqliteRunHistory(tmp_path / "h.db"), pipeline=svc)


def _snapshot(query: str = "最近1个月合肥充电桩招标") -> dict:
    return {
        "query": query,
        "intent": {
            "raw_query": query,
            "keyword": "充电桩",
            "region": "合肥",
            "start_date": "2026-11-20",
            "end_date": "2026-12-20",
        },
        "fetched": 12,
        "fresh": 3,
        "deduplicated": 9,
        "items": [
            {
                "source_code": "demo",
                "source_name": "演示采购网",
                "title": "充电桩设备采购项目招标公告",
                "url": "https://example.com/n/1",
                "publish_date": "2026-12-18",
                "content": "正文略。",
                "fields": {"budget": "120万元", "deadline": "2027-01-05 09:00"},
            }
        ],
        "summary": None,
    }


def _seed(hist: SqliteRunHistory) -> None:
    for i, (query, status) in enumerate(
        [
            ("最近1个月合肥充电桩招标", "ok"),
            ("最近1周苏州光伏采购", "ok"),
            ("上个月无人机采购", "failed"),
            ("充电桩月度订阅", "skipped"),
        ],
        start=1,
    ):
        hist.record(
            query=query,
            keyword="充电桩" if "充电桩" in query else "采购",
            region="合肥",
            fetched=i,
            fresh=i,
            deduplicated=0,
            has_doc=True,
            parser="rule",
            warnings=0,
            status=status,
            result=_snapshot(query) if i == 1 else None,
        )


# ---------------------------------------------------------------- S10：筛选与翻页


def test_recent_returns_page_with_total(tmp_path):
    hist = SqliteRunHistory(tmp_path / "h.db")
    _seed(hist)

    page = hist.recent(limit=2)
    assert page["total"] == 4
    assert len(page["items"]) == 2
    assert [r["id"] for r in page["items"]] == [4, 3]  # 新在前

    page2 = hist.recent(limit=2, offset=2)
    assert [r["id"] for r in page2["items"]] == [2, 1]
    assert page2["offset"] == 2


def test_recent_searches_query_keyword_and_region(tmp_path):
    hist = SqliteRunHistory(tmp_path / "h.db")
    _seed(hist)

    page = hist.recent(q="充电桩")
    # 原话命中的两条（id 4、1）都算；关键词列也是「充电桩」，去重后仍是两条
    assert page["total"] == 2
    assert {r["id"] for r in page["items"]} == {1, 4}

    assert hist.recent(q="苏州")["total"] == 1
    assert hist.recent(q="不存在的词")["total"] == 0


def test_recent_filters_by_status(tmp_path):
    hist = SqliteRunHistory(tmp_path / "h.db")
    _seed(hist)

    assert hist.recent(status="failed")["total"] == 1
    assert hist.recent(status="ok")["total"] == 2
    assert hist.recent(status="looks_ok")["total"] == 0


def test_recent_route_exposes_page_shape(tmp_path):
    ctx = _ctx(tmp_path)
    _seed(ctx.history)
    body = history_recent(_req(ctx), limit=2, offset=0, q="充电桩", status=None)
    assert body["success"] is True
    assert body["data"]["total"] == 2
    assert len(body["data"]["items"]) == 2


# ---------------------------------------------------------------- D6 + S10：失效标记与重新导出


def test_doc_exists_true_when_file_still_there(tmp_path):
    ctx = _ctx(tmp_path)
    snap = _snapshot()
    snap["doc_path"] = "output/充电桩_20261220090000.docx"
    ctx.history.record(
        query="q", keyword="k", region=None, fetched=1, fresh=1, deduplicated=0,
        has_doc=True, parser="rule", warnings=0, result=snap,
    )
    out = ctx.config.output_path()
    out.mkdir(parents=True, exist_ok=True)
    Document().save(str(out / "充电桩_20261220090000.docx"))

    assert history_result(1, _req(ctx))["data"]["doc_exists"] is True


def test_doc_exists_false_after_file_cleaned(tmp_path):
    ctx = _ctx(tmp_path)
    snap = _snapshot()
    snap["doc_path"] = "output/充电桩_20261220090000.docx"
    ctx.history.record(
        query="q", keyword="k", region=None, fetched=1, fresh=1, deduplicated=0,
        has_doc=True, parser="rule", warnings=0, result=snap,
    )
    body = history_result(1, _req(ctx))
    assert body["data"]["doc_exists"] is False


def test_export_regenerates_word_from_snapshot_only(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.history.record(
        query="q", keyword="k", region=None, fetched=1, fresh=1, deduplicated=0,
        has_doc=True, parser="rule", warnings=0, result=_snapshot(),
    )

    body = history_export(1, _req(ctx))
    assert body["success"] is True
    doc_path = body["data"]["doc_path"]
    assert doc_path.endswith(".docx")

    # 重新导出的文件真的落盘且内容来自快照（标题进正文、预算进关键信息小表）
    target = ctx.config.output_path() / doc_path.split("/")[-1]
    assert target.exists()
    doc = Document(str(target))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "充电桩设备采购项目招标公告" in text
    cells = "\n".join(c.text for t in doc.tables for row in t.rows for c in row.cells)
    assert "120万元" in cells
    # 导出不改指纹：库里的运行记录仍只有 1 条
    assert ctx.history.count() == 1


def test_export_rejects_run_without_snapshot(tmp_path):
    ctx = _ctx(tmp_path)
    from app.common.errors import BizException

    with pytest.raises(BizException):
        history_export(999, _req(ctx))


# ---------------------------------------------------------------- S2：站点口径


def test_demo_login_is_marked_placeholder():
    cfg = load_config()
    sites = {s.code: s for s in cfg.crawler.sites}
    assert sites["demo_login"].placeholder is True
    assert sites["demo_login"].needs_login is True
    assert sites["demo_login"].enabled is False
    # 真实接通的站点不能被误标成占位
    assert sites["hefei_gc"].placeholder is False


def test_calibrated_site_count_is_three():
    """已校准可用 = enabled 且不需要登录；占位站即使哪天开了也不该计入。"""
    cfg = load_config()
    calibrated = [s for s in cfg.crawler.sites if s.enabled and not s.needs_login and not s.placeholder]
    assert len(calibrated) == 3
