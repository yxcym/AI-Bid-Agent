# -*- coding: utf-8 -*-
"""失败、跳过与「今天没有公告」必须分得开。

以前三条失败路径都只进 log：站点失败只到 result.warnings，整轮异常只 log.exception，
撞锁只 log.warning。而推送规则是「无新增就不发」——于是「今天没标」和「三个站全挂」
在用户侧长得一模一样。这里守住 status 落到历史表、能被 health 读出来的那条线。
"""

from __future__ import annotations

import sqlite3

from app.config import AppConfig
from app.models import PipelineResult, ParsedIntent, RawNotice
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.history import SqliteRunHistory
from app.pipeline.service import FAILURE_ALERT_THRESHOLD, PipelineService

_OLD_SCHEMA = """
CREATE TABLE run_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT, run_date TEXT, query TEXT, keyword TEXT, region TEXT,
    fetched INTEGER, fresh INTEGER, deduplicated INTEGER,
    has_doc INTEGER, parser TEXT, warnings INTEGER
);
"""


def _rec(h: SqliteRunHistory, status: str, error: str | None = None) -> None:
    h.record(
        query="q", keyword="k", region=None, fetched=0, fresh=0, deduplicated=0,
        has_doc=False, parser="rule", warnings=0, status=status, error=error,
    )


def test_老库自动补出status与error两列且可重复执行(tmp_path) -> None:
    """CREATE TABLE IF NOT EXISTS 不会给已有表加列，老库必须靠 ALTER 补；重启会再走一遍，所以要幂等。"""
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(_OLD_SCHEMA)
        conn.execute(
            "INSERT INTO run_history (ts, run_date, query, fetched, fresh) VALUES ('2026-11-01T09:00:00','2026-11-01','旧记录',0,0)"
        )

    for _ in range(2):  # 第二次模拟进程重启
        h = SqliteRunHistory(db)
        cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(run_history)")}
        assert {"status", "error"} <= cols
        assert h.count() == 1  # 补列不能把旧数据冲掉

    h = SqliteRunHistory(db)
    _rec(h, "failed", "站点全部超时")
    latest = h.latest()
    assert latest["status"] == "failed"
    assert "站点全部超时" in latest["error"]


def test_连续失败计数遇ok或skipped即停(tmp_path) -> None:
    h = SqliteRunHistory(tmp_path / "f.db")
    _rec(h, "failed")
    _rec(h, "failed")
    assert h.consecutive_failures() == 2
    _rec(h, "skipped")  # 撞锁不算失败，但也不是「成功了」，计数就此中断
    assert h.consecutive_failures() == 0
    _rec(h, "failed")
    _rec(h, "ok")
    assert h.consecutive_failures() == 0


def _svc(tmp_path, history=None, pushers=None) -> PipelineService:
    svc = PipelineService.__new__(PipelineService)
    svc._config = AppConfig()
    svc._cleaner = RuleCleaner(AppConfig())
    svc._dedup = SqliteFingerprintStore(tmp_path / "fp.db")
    svc._history = history if history is not None else SqliteRunHistory(tmp_path / "h.db")
    svc._pushers = pushers or []
    svc._summarizer = None
    return svc


def _result(failures: list[str]) -> PipelineResult:
    result = PipelineResult(query="q", intent=ParsedIntent(raw_query="q", keyword="充电桩"))
    result.failures.extend(failures)
    return result


def test_全站失败记failed_部分失败记partial(tmp_path) -> None:
    svc = _svc(tmp_path / "a")
    svc._record_history(_result(["甲站没抓到"]), total_sites=3, failed_sites=1)
    assert svc._history.latest()["status"] == "partial"

    svc2 = _svc(tmp_path / "b")
    svc2._record_history(_result(["甲站没抓到", "乙站没抓到"]), total_sites=2, failed_sites=2)
    assert svc2._history.latest()["status"] == "failed"

    svc3 = _svc(tmp_path / "c")
    svc3._record_history(_result([]), total_sites=2, failed_sites=0)
    assert svc3._history.latest()["status"] == "ok"


def test_撞锁跳过会留一条skipped而不是什么都没有(tmp_path) -> None:
    svc = _svc(tmp_path / "d")
    svc.record_event("充电桩 招标", "skipped", "上一轮仍在执行")
    latest = svc._history.latest()
    assert latest["status"] == "skipped"
    assert "仍在执行" in latest["error"]


class _Pusher:
    def __init__(self) -> None:
        self.enabled = True
        self.sent: list[tuple[str, str]] = []

    def send_alert(self, title: str, text: str) -> str:
        self.sent.append((title, text))
        return "假通道"


def test_连续失败到阈值才告警一次(tmp_path) -> None:
    """单次失败可能是站点抽风，天天报会被关掉；连续到阈值必须让人知道。"""
    pusher = _Pusher()
    svc = _svc(tmp_path / "e", pushers=[pusher])
    for _ in range(FAILURE_ALERT_THRESHOLD - 1):
        svc.record_event("q", "failed", "超时")
    assert pusher.sent == []  # 还没到阈值，保持安静

    svc.record_event("q", "failed", "超时")
    assert len(pusher.sent) == 1
    assert "连续" in pusher.sent[0][1]

    svc.record_event("q", "failed", "超时")
    assert len(pusher.sent) == 1  # 按整数倍提醒，不连着吵