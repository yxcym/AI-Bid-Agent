"""结果快照与订阅管理（暂停/恢复/立即执行路由）。"""

from __future__ import annotations

from types import SimpleNamespace

from app.config import AppConfig
from app.pipeline.history import SqliteRunHistory
from app.schedule.scheduler import TaskScheduler
from app.schedule.store import SqliteJobStore


def test_history_stores_and_returns_snapshot(tmp_path) -> None:
    h = SqliteRunHistory(tmp_path / "h.db")
    result = {"query": "合肥充电桩", "fresh": 1, "items": [{"title": "充电桩采购公告"}]}
    h.record("合肥充电桩", "充电桩", "合肥", fetched=1, fresh=1, deduplicated=0, has_doc=True, parser="rule", warnings=0, result=result)
    h.record("无结果", "无", None, fetched=0, fresh=0, deduplicated=0, has_doc=False, parser="rule", warnings=0, result={"query": "无结果"})

    recent = h.recent(10)["items"]
    assert recent[0]["has_result"] == 1
    assert h.get_result(recent[0]["id"]) == {"query": "无结果"}
    assert h.get_result(recent[1]["id"]) == result

    latest = h.latest_for_query("合肥充电桩")
    assert latest and latest["fresh"] == 1 and latest["has_result"] == 1
    assert h.get_result(999999) is None


def test_scheduler_pause_resume_persists_and_hides_system_job(tmp_path) -> None:
    cfg = AppConfig()
    store = SqliteJobStore(tmp_path / "jobs.db")
    s = TaskScheduler(cfg, store)
    s.bind(lambda q: None)
    s.start()
    try:
        s.add_reminder_job(lambda: None)
        job_id = s.add("最近一周的合肥充电桩", "0 9 * * *")
        jobs = s.list_jobs()
        assert len(jobs) == 1  # 系统提醒任务不出现在用户任务列表
        assert jobs[0]["paused"] is False

        assert s.pause(job_id) is True
        assert s.get_job(job_id)["paused"] is True
        assert job_id in store.paused_ids()

        assert s.resume(job_id) is True
        assert s.get_job(job_id)["paused"] is False
        assert job_id not in store.paused_ids()

        # 暂停后重启：恢复出来仍然是暂停态
        s.pause(job_id)
        s.shutdown()
        s2 = TaskScheduler(cfg, store)
        s2.bind(lambda q: None)
        s2.start()
        try:
            assert s2.restore() == 1
            assert s2.get_job(job_id)["paused"] is True
        finally:
            s2.shutdown()
    finally:
        if s._scheduler.running:
            s.shutdown()