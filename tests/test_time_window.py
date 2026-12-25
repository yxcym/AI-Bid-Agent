# -*- coding: utf-8 -*-
"""时间窗必须落到抓取请求上：ccgp 不带日期参数就会把「最近一个月」悄悄缩成最新若干条。"""

from __future__ import annotations

from app.common.tz import today_in

import logging
from datetime import date, timedelta

from app.api.routes import _log_file
from app.config import DEFAULT_WINDOW_DAYS, SiteConfig
from app.crawler.http_client import HttpCrawlerClient
from app.models import ParsedIntent

_CCGP_TEMPLATE = (
    "https://search.ccgp.gov.cn/bxsearch?page_index={page}&kw={keyword}"
    "&start_time={start_date_colon}&end_time={end_date_colon}&timeType=6"
)


def _site(template: str = _CCGP_TEMPLATE) -> SiteConfig:
    return SiteConfig(
        code="ccgp",
        name="中国政府采购网",
        base_url="https://www.ccgp.gov.cn",
        list_url=template,
    )


def test_日期占位符用冒号分隔() -> None:
    """ccgp 的 start_time 要 2026:11:01，不是 2026-11-01——传错格式接口会当没传。"""
    intent = ParsedIntent(
        raw_query="充电桩11月上半月",
        keyword="充电桩",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 15),
    )
    url = _site().list_url.format(**HttpCrawlerClient._format_map(_site(), intent, 1))
    assert "start_time=2026:11:01" in url
    assert "end_time=2026:11:15" in url


def test_缺日期时兜底九十天且不动原有占位符() -> None:
    """兜底只补冒号版，原有 {start_date}/{end_date} 仍给空串——

    合肥两站用空串表达「不限时间」，不能被这里的兜底顺手改掉。
    """
    intent = ParsedIntent(raw_query="充电桩", keyword="充电桩")
    fmap = HttpCrawlerClient._format_map(_site(), intent, 1)
    today = today_in()
    assert fmap["start_date"] == ""
    assert fmap["end_date"] == ""
    assert fmap["start_date_colon"] == (today - timedelta(days=90)).strftime("%Y:%m:%d")
    assert fmap["end_date_colon"] == today.strftime("%Y:%m:%d")


def test_只缺结束日时补今天() -> None:
    intent = ParsedIntent(raw_query="充电桩", keyword="充电桩", start_date=date(2026, 11, 1))
    fmap = HttpCrawlerClient._format_map(_site(), intent, 1)
    assert fmap["start_date_colon"] == "2026:11:01"
    assert fmap["end_date_colon"] == today_in().strftime("%Y:%m:%d")


def test_列表页日期原文归一化() -> None:
    """ccgp 的日期格把采购人、代理机构塞在同一格，取第一段日期再归一到 YYYY-MM-DD。"""
    from app.pipeline.service import _norm_date

    assert _norm_date("2026.11.28 19:26:57\n | 采购人：某单位\n | 代理机构：某公司") == "2026-11-28"
    assert _norm_date("2026-12-05 13:17") == "2026-12-05"
    assert _norm_date("2026年11月30日") == "2026-11-30"
    assert _norm_date("未标注") is None
    assert _norm_date("") is None


def test_未指定时间时也按兜底窗口判断截断() -> None:
    """没说时间时抓取兜底 90 天，20 条只铺了 6 天——这时更该提醒，而不是因为
    intent.start_date 是 None 就跳过判断（早先就是这么漏的）。"""
    from app.pipeline.service import _should_warn_clipped, _window_start

    intent = ParsedIntent(raw_query="充电桩", keyword="充电桩")
    window = _window_start(intent)
    assert window == today_in() - timedelta(days=DEFAULT_WINDOW_DAYS)

    oldest = (today_in() - timedelta(days=6)).isoformat()
    assert _should_warn_clipped(20, 20, oldest, window)


def test_窗口已铺满到起点或没撞上限则不提醒() -> None:
    from app.pipeline.service import _should_warn_clipped, _window_start

    today = today_in()
    window = _window_start(ParsedIntent(raw_query="充电桩", keyword="充电桩"))
    # 最老一条正好压在窗口起点：窗内已被覆盖完，不该报截断
    assert not _should_warn_clipped(20, 20, window.isoformat(), window)
    # 没撞上限
    assert not _should_warn_clipped(12, 20, (today - timedelta(days=2)).isoformat(), window)
    # 一条都没有
    assert not _should_warn_clipped(0, 20, None, window)


def test_健康检查暴露日志路径(tmp_path) -> None:
    """exe 没有控制台，日志落盘后要能通过 /api/health 指出来；源码态则为 None。"""
    assert _log_file() is None
    handler = logging.FileHandler(tmp_path / "app.log", encoding="utf-8")
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        assert _log_file() == str(tmp_path / "app.log")
    finally:
        root.removeHandler(handler)
        handler.close()
