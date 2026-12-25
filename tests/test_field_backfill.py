"""D3：非新增老指纹字段回填、改期覆盖与截止提醒阶段过滤。"""

from __future__ import annotations

from app.common.tz import today_in

import hashlib
from datetime import date, timedelta

from app.models import Notice
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.service import PipelineService


def _svc(store: SqliteFingerprintStore) -> PipelineService:
    svc = PipelineService.__new__(PipelineService)
    svc._dedup = store
    return svc


def _notice(title: str, url: str, content: str, is_new: bool = False) -> Notice:
    return Notice(
        source_code="hf_ggzy",
        source_name="合肥公共资源交易中心",
        title=title,
        url=url,
        publish_date="2026-12-20",
        content=content,
        fingerprint=hashlib.md5(url.encode("utf-8")).hexdigest()[:16],
        is_new=is_new,
    )


def test_legacy_empty_fields_backfilled_from_stored_detail(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "t.db")
    n = _notice("某项目公开招标公告", "https://example.com/a.html", "采购人：某市数据局\n投标截止时间：2099-01-05 09:30")
    # 模拟 v1.6.0 之前入库的老行：只有指纹，没有 fields_json
    store.add(n.fingerprint, n.title, n.url, n.source_name)
    # 模拟库里此前已存了更完整的详情正文
    long_content = "一、项目概况\n采购人：某市数据局\n预算金额：80万元\n提交投标文件截止时间：2099年1月5日 09:30"
    store.update_meta(n.fingerprint, n.publish_date, long_content, {})

    # 本轮非新增、列表摘要很短
    changes = _svc(store)._fill_fields([n], fresh_ids=set())
    assert changes == []
    meta = store.get_meta_many([n.fingerprint])[n.fingerprint]
    assert meta["fields"]["deadline"] == "2099-01-05 09:30"
    assert meta["fields"]["budget"] == "80万元"
    assert meta["fields"]["buyer"] == "某市数据局"
    assert meta["content"] == long_content  # 不用短摘要覆盖库存长正文
    assert n.fields["buyer"] == "某市数据局"

    rows = store.upcoming_deadlines(date(2099, 1, 1), date(2099, 1, 10))
    assert [r["fingerprint"] for r in rows] == [n.fingerprint]


def test_non_fresh_fills_gaps_without_overwriting_non_empty(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "t.db")
    n = _notice("某项目公开招标公告", "https://example.com/b.html", "预算金额：999万元\n采购人：新采购单位\n投标截止时间：2099-02-01")
    store.add(n.fingerprint, n.title, n.url, n.source_name)
    store.update_meta(n.fingerprint, n.publish_date, "旧正文", {"budget": "100万元"})

    _svc(store)._fill_fields([n], fresh_ids=set())
    meta = store.get_meta_many([n.fingerprint])[n.fingerprint]["fields"]
    assert meta["budget"] == "100万元"  # 非更正场景不用后抓的值覆盖非空旧值
    assert meta["buyer"] == "新采购单位"  # 空缺键被补上


def test_non_fresh_revision_overwrites_deadline_and_reports_change(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "t.db")
    n = _notice(
        "某项目招标更正公告",
        "https://example.com/c.html",
        "原投标截止时间：2099-02-01 09:30，现投标截止时间为2099-02-10 09:30",
    )
    store.add(n.fingerprint, n.title, n.url, n.source_name)
    store.update_meta(n.fingerprint, n.publish_date, "旧正文", {"deadline": "2099-02-01 09:30", "buyer": "某局"})

    changes = _svc(store)._fill_fields([n], fresh_ids=set())
    assert changes == [{"title": n.title, "old": "2099-02-01 09:30", "new": "2099-02-10 09:30"}]
    fields = store.get_meta_many([n.fingerprint])[n.fingerprint]["fields"]
    assert fields["deadline"] == "2099-02-10 09:30"
    assert fields["buyer"] == "某局"  # 其他旧字段保持不动


def test_non_fresh_tender_different_deadline_does_not_overwrite(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "t.db")
    n = _notice(
        "某项目公开招标公告",
        "https://example.com/d.html",
        "投标截止时间：2099-02-05 09:30",
    )
    store.add(n.fingerprint, n.title, n.url, n.source_name)
    store.update_meta(n.fingerprint, n.publish_date, "旧正文", {"deadline": "2099-02-01 09:30"})

    changes = _svc(store)._fill_fields([n], fresh_ids=set())
    assert changes == []
    fields = store.get_meta_many([n.fingerprint])[n.fingerprint]["fields"]
    assert fields["deadline"] == "2099-02-01 09:30"


def test_upcoming_deadlines_excludes_stale_result_rows_in_legacy_db(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "t.db")
    future = (today_in() + timedelta(days=3)).isoformat()
    # 模拟 v1.6.0 老库：标题是中标结果/终止公告，但 fields_json 已存了 deadline
    for fp, title in (
        ("fp_res", "某项目中标结果公告"),
        ("fp_cj", "某项目成交公告"),
        ("fp_term", "某项目终止公告"),
        ("fp_cert", "某项目交易见证书"),
        ("fp_ok", "某项目公开招标公告"),
    ):
        store.add(fp, title, f"https://example.com/{fp}.html", "测试源")
        store.update_meta(fp, "2026-12-20", "正文", {"deadline": future})

    rows = store.upcoming_deadlines(today_in(), today_in() + timedelta(days=7))
    assert [r["fingerprint"] for r in rows] == ["fp_ok"]
