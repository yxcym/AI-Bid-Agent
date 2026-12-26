"""第03轮：S7 截止提醒 T-0 与停机漏档补发、S6 提醒预览与试发、S8 修改订阅、S9 订阅级推送通道。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api import routes
from app.common.errors import BizException
from app.common.tz import today_in
from app.config import AppConfig, SiteConfig, load_config
from app.intent.rule_parser import RuleIntentParser
from app.main import AppContext
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.service import PipelineService
from app.schedule.scheduler import TaskScheduler
from app.schedule.store import SqliteJobStore

TZ_NAME = "Asia/Shanghai"


def _seed(store: SqliteFingerprintStore, fp: str, title: str, deadline: str, source: str = "测试采购网") -> None:
    store.add(fp, title, f"https://example.com/{fp}.html", source)
    store.update_meta(fp, "2026-12-26", "正文", {"deadline": deadline, "budget": "100万元"})


def _reminder_log_count(store: SqliteFingerprintStore) -> int:
    with sqlite3.connect(store._path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM deadline_reminder_log").fetchone()[0])


class _ReminderPusher:
    enabled = True

    def __init__(self, name: str) -> None:
        self.name = name
        self.sent: list[tuple[str, str]] = []
        self.test_sent: list[str] = []

    def send_alert(self, title: str, text: str) -> None:
        self.sent.append((title, text))

    def send_test_reminder(self, text: str) -> str:
        self.test_sent.append(text)
        return f"{self.name}-dest"


def _reminder_ctx(store: SqliteFingerprintStore, days_before: list[int] | None = None) -> AppContext:
    ctx = AppContext.__new__(AppContext)
    ctx.config = AppConfig()
    ctx.config.reminder.enabled = True
    ctx.config.reminder.days_before = list(days_before) if days_before is not None else [7, 3, 1, 0]
    ctx.dedup = store
    ctx.pusher = _ReminderPusher("email")
    ctx.webhook = _ReminderPusher("webhook")
    return ctx


# ---------------------------------------------------------------- S7：T-0 与漏档补发


def test_s7_默认档位包含T0且yaml同步() -> None:
    assert AppConfig().reminder.days_before == [7, 3, 1, 0]
    assert 0 in load_config().reminder.days_before


def test_s7_T0当天文案为今天截止且同天不重复(tmp_path, monkeypatch) -> None:
    import app.main as main_mod

    today = today_in(TZ_NAME)
    monkeypatch.setattr(main_mod, "today_in", lambda tz: today)
    store = SqliteFingerprintStore(tmp_path / "t0.db", tz=TZ_NAME)
    _seed(store, "fp0", "今天截止的服务器采购招标", f"{today:%Y-%m-%d} 17:00")

    ctx = _reminder_ctx(store)
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1 and len(ctx.webhook.sent) == 1
    assert "今天截止：" in ctx.pusher.sent[0][1]
    assert "还有 0 天截止" not in ctx.pusher.sent[0][1]

    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1 and len(ctx.webhook.sent) == 1


def test_s7_停机错过T3在T2补发一次且同天不重复且不误伤正常T3(tmp_path, monkeypatch) -> None:
    import app.main as main_mod

    base = today_in(TZ_NAME)
    clock = [base]
    monkeypatch.setattr(main_mod, "today_in", lambda tz: clock[0])
    store = SqliteFingerprintStore(tmp_path / "catchup.db", tz=TZ_NAME)
    # A：T-3 当天停机没发；B：T-3 正常发送过
    from datetime import timedelta

    _seed(store, "fpMissed", "错过T3的服务器项目", f"{base + timedelta(days=3):%Y-%m-%d}")
    _seed(store, "fpNormal", "正常发T3的服务器项目", f"{base + timedelta(days=3):%Y-%m-%d}")

    ctx = _reminder_ctx(store)
    # 第一天（T-3）：只让 fpNormal 发成功；随后模拟当天把 fpMissed 的漏档留到明天
    ctx.config.reminder.days_before = [3]
    # 手动让 fpNormal 先完成 T-3 送达记账（等价于它那天正常收到）
    ctx.dedup.record_reminder("fpNormal", 3, base.isoformat(), "email")
    ctx.dedup.record_reminder("fpNormal", 3, base.isoformat(), "webhook")
    ctx.config.reminder.days_before = [7, 3, 1, 0]

    # 次日 T-2（剩余 2 天）：fpMissed 的 T-3 档位从未送达 → 补发一次「还有 2 天截止」
    clock[0] = base + timedelta(days=1)
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1 and len(ctx.webhook.sent) == 1
    assert "还有 2 天截止：错过T3的服务器项目" in ctx.pusher.sent[0][1]
    assert "正常发T3" not in ctx.pusher.sent[0][1]  # fpNormal 的 T-3 已送达，不误补

    # 同天再次触发（如重启或手动补跑）：不重复发
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1 and len(ctx.webhook.sent) == 1

    # 再往后一天 T-1（days_left=1 是正式档位）：照常发 T-1，不受昨天补发记录干扰
    clock[0] = base + timedelta(days=2)
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 2 and len(ctx.webhook.sent) == 2
    assert "还有 1 天截止：错过T3的服务器项目" in ctx.pusher.sent[1][1]


def test_s7_新入库非档位中间天不天天提醒(tmp_path, monkeypatch) -> None:
    import app.main as main_mod

    base = today_in(TZ_NAME)
    clock = [base]
    monkeypatch.setattr(main_mod, "today_in", lambda tz: clock[0])
    store = SqliteFingerprintStore(tmp_path / "quiet.db", tz=TZ_NAME)
    from datetime import timedelta

    # 发布时距截止 5 天（T-7 本就不存在），中间 5 天、4 天不应乱发
    _seed(store, "fp5", "五天后才截止的服务器项目", f"{base + timedelta(days=5):%Y-%m-%d}")
    ctx = _reminder_ctx(store)
    ctx._send_deadline_reminders()  # days=5
    clock[0] = base + timedelta(days=1)
    ctx._send_deadline_reminders()  # days=4
    assert ctx.pusher.sent == [] and ctx.webhook.sent == []

    clock[0] = base + timedelta(days=2)
    ctx._send_deadline_reminders()  # days=3 → 正式 T-3
    assert len(ctx.pusher.sent) == 1
    assert "还有 3 天截止" in ctx.pusher.sent[0][1]


# ---------------------------------------------------------------- S6：预览零副作用与试发不占名额


def test_s6_preview接口零副作用且与真实筛选一致(tmp_path) -> None:
    from datetime import timedelta

    today = today_in(TZ_NAME)
    store = SqliteFingerprintStore(tmp_path / "preview.db", tz=TZ_NAME)
    _seed(store, "fp0", "今天截止的采购项目", f"{today:%Y-%m-%d}")
    _seed(store, "fp3", "三天后截止的采购项目", f"{today + timedelta(days=3):%Y-%m-%d}")

    ctx = _reminder_ctx(store)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))

    before_rows = _reminder_log_count(store)
    res = routes.preview_reminders(req, date=None)
    assert res["success"] is True
    data = res["data"]
    assert data["count"] == 2
    labels = {i["label"] for i in data["items"]}
    assert labels == {"今天截止", "还有 3 天截止"}
    assert _reminder_log_count(store) == before_rows == 0  # 账本行数不变
    assert ctx.pusher.sent == [] and ctx.webhook.sent == []  # 推送 mock 收到 0 次

    # 传明天日期预览也不报错；非法日期返回 400
    tomorrow = (today + timedelta(days=1)).isoformat()
    assert routes.preview_reminders(req, date=tomorrow)["success"] is True
    with pytest.raises(BizException) as ei:
        routes.preview_reminders(req, date="not-a-date")
    assert ei.value.status_code == 400

    # 真正发送一次后：再预览今天，已发过的条目不再出现在「待提醒」里
    ctx._send_deadline_reminders()
    after_preview = routes.preview_reminders(req, date=today.isoformat())["data"]
    assert after_preview["count"] == 0
    assert _reminder_log_count(store) == 4  # 2 条 × 2 通道


def test_s6_test接口发测试格式且不消耗项目提醒名额(tmp_path, monkeypatch) -> None:
    import app.main as main_mod

    today = today_in(TZ_NAME)
    monkeypatch.setattr(main_mod, "today_in", lambda tz: today)
    store = SqliteFingerprintStore(tmp_path / "test_rem.db", tz=TZ_NAME)
    _seed(store, "fp0", "今天截止的测试项目", f"{today:%Y-%m-%d}")

    ctx = _reminder_ctx(store)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))

    res = routes.test_reminder(req)
    assert res["success"] is True
    assert "测试" in res["message"]
    assert len(ctx.pusher.test_sent) == 1 and len(ctx.webhook.test_sent) == 1
    assert "【测试】" in ctx.pusher.test_sent[0]
    assert "不消耗任何项目的正式提醒名额" in ctx.pusher.test_sent[0]
    assert "今天截止：" in ctx.pusher.test_sent[0]  # 试发内容带真实规则文案
    assert _reminder_log_count(store) == 0  # 未写提醒账本
    assert ctx.pusher.sent == []  # 未走正式提醒发送

    # 试发后立刻跑正式提醒：仍然正常发出，证明名额没被消耗
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1 and len(ctx.webhook.sent) == 1
    assert _reminder_log_count(store) == 2

    # 演示模式拒绝试发（403）；preview 只读接口在演示模式仍可用
    ctx.config.app.demo_mode = True
    with pytest.raises(BizException) as ei:
        routes.test_reminder(req)
    assert ei.value.status_code == 403
    assert routes.preview_reminders(req)["success"] is True

    # 没有任何已启用渠道时 test 抛业务异常
    ctx2 = _reminder_ctx(store)
    ctx2.pusher.enabled = False
    ctx2.webhook.enabled = False
    req2 = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx2)))
    with pytest.raises(BizException):
        routes.test_reminder(req2)


# ---------------------------------------------------------------- S8：修改频率与原话


def _req_for(sched, jobstore: SqliteJobStore | None = None, history=None, demo: bool = False):
    cfg = AppConfig()
    cfg.app.demo_mode = demo
    ctx = SimpleNamespace(config=cfg, scheduler=sched, history=history, jobstore=jobstore)
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))


def test_s8_改cron后next_run更新且重启生效且不触发抓取(tmp_path) -> None:
    db = tmp_path / "jobs.db"
    store = SqliteJobStore(db, tz=TZ_NAME)
    cfg = AppConfig()
    received: list = []
    s = TaskScheduler(cfg, store)
    s.bind(lambda q, push_channels=None: received.append((q, push_channels)))
    s.start()
    try:
        job_id = s.add("合肥 充电桩 招标", "0 9 * * *")
        before_next = s.get_job(job_id)["next_run"]
        req = _req_for(s, store)
        res = routes.update_task(job_id, routes.TaskUpdateRequest(cron="30 8 * * 1-5"), req)
        assert res["success"] is True
        assert received == []  # 改 cron 不触发抓取
        data = res["data"]
        assert data["id"] == job_id and data["cron"] == "30 8 * * 1-5"
        assert data["next_run"] != before_next and "T08:30:00" in data["next_run"]
        s.shutdown()

        # 全新实例重启恢复：新 cron 仍生效
        s2 = TaskScheduler(cfg, store)
        s2.bind(lambda q, push_channels=None: None)
        s2.start()
        try:
            assert s2.restore() == 1
            restored = s2.get_job(job_id)
            assert restored is not None and restored["cron"] == "30 8 * * 1-5"
            assert "T08:30:00" in restored["next_run"]
        finally:
            s2.shutdown()
    finally:
        s.shutdown()


def test_s8_暂停态修改后仍暂停且非法cron不改库与演示模式403(tmp_path) -> None:
    store = SqliteJobStore(tmp_path / "jobs2.db", tz=TZ_NAME)
    cfg = AppConfig()
    s = TaskScheduler(cfg, store)
    s.bind(lambda q: None)
    s.start()
    try:
        job_id = s.add("合肥 原查询 招标", "0 9 * * *")
        s.pause(job_id)
        req = _req_for(s, store)

        res = routes.update_task(
            job_id,
            routes.TaskUpdateRequest(query="合肥 新查询原话", cron="0 7 * * *"),
            req,
        )["data"]
        assert res["paused"] is True and res["next_run"] is None
        assert res["query"] == "合肥 新查询原话" and res["cron"] == "0 7 * * *"

        # 非法 cron（字段数不对 / 数值越界）均拒绝，内存和落库都不变
        for bad in ("bad cron", "99 99 * * *"):
            with pytest.raises(BizException) as ei:
                routes.update_task(job_id, routes.TaskUpdateRequest(cron=bad), req)
            assert ei.value.status_code == 400
        assert s.get_job(job_id)["cron"] == "0 7 * * *"
        assert store.all()[0][2] == "0 7 * * *"

        # 空修改 400、不存在任务 404
        with pytest.raises(BizException) as ei0:
            routes.update_task(job_id, routes.TaskUpdateRequest(), req)
        assert ei0.value.status_code == 400
        with pytest.raises(BizException) as ei404:
            routes.update_task("bid-not-exist", routes.TaskUpdateRequest(cron="0 7 * * *"), req)
        assert ei404.value.status_code == 404

        # 演示模式拒绝修改（403）
        with pytest.raises(BizException) as ei403:
            routes.update_task(job_id, routes.TaskUpdateRequest(cron="0 6 * * *"), _req_for(s, store, demo=True))
        assert ei403.value.status_code == 403

        # 重启后暂停态与新查询/新 cron 都保留
        s.shutdown()
        s2 = TaskScheduler(cfg, store)
        s2.bind(lambda q: None)
        s2.start()
        try:
            assert s2.restore() == 1
            r = s2.get_job(job_id)
            assert r["paused"] is True and r["next_run"] is None
            assert r["query"] == "合肥 新查询原话" and r["cron"] == "0 7 * * *"
        finally:
            s2.shutdown()
    finally:
        s.shutdown()


# ---------------------------------------------------------------- S9：订阅级推送通道选择


class _ChannelPusher:
    enabled = True

    def __init__(self, key: str, label: str) -> None:
        self.channel_key = key
        self.label = label
        self.sent: list = []

    def send_digest(self, intent, fresh, doc_path=None, summary=None) -> str:
        self.sent.append((list(fresh), doc_path))
        return self.label


class _DocGen:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.calls = 0

    def generate(self, intent, notices, summary=None, coverage=None) -> Path:
        self.calls += 1
        self.out_dir.mkdir(parents=True, exist_ok=True)
        p = self.out_dir / f"doc_{self.calls}.docx"
        p.write_bytes(b"PK")
        return p


def _make_svc(store, pushers, items) -> PipelineService:
    class _Crawler:
        last_detail_budget_exceeded = False

        def fetch(self, site, intent):
            return list(items)

        def fetch_details(self, site, notices, limit=None, budget_seconds=None):
            for n in notices:
                n.content = "投标截止时间详见公告原文，预算金额 50 万元。" * 5
            return [n.url for n in notices]

    from app.models import RawNotice

    svc = PipelineService.__new__(PipelineService)
    cfg = AppConfig()
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com")
    ]
    svc._config = cfg
    svc._crawler = _Crawler()
    svc._cleaner = RuleCleaner(cfg)
    svc._parser = RuleIntentParser()
    svc._dedup = store
    svc._pushers = pushers
    svc._summarizer = None
    svc._history = None
    svc._scheduler = None
    svc._docgen = _DocGen(store._path and Path(store._path).parent / "docs_s9")
    site = cfg.crawler.sites[0]
    svc._pick_sites = lambda intent: [site]
    return svc


def test_s9_仅邮件任务webhook发送为0且不误记欠账且不影响指纹去重(tmp_path) -> None:
    from app.models import RawNotice

    items = [
        RawNotice(
            source_code="demo",
            source_name="演示站",
            title=f"某单位服务器采购招标公告第{i}号",
            url=f"https://demo.example.com/s9/{i}",
            publish_date="2026-12-25",
            content="摘要短",
        )
        for i in range(3)
    ]
    store = SqliteFingerprintStore(tmp_path / "s9.db")
    email_p = _ChannelPusher("email", "邮件")
    hook_p = _ChannelPusher("webhook", "群机器人")
    svc = _make_svc(store, [email_p, hook_p], items)

    # 1. 仅邮件任务：邮件发 1 次，webhook 0 次，且未选中的 webhook 不算欠账
    res = svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False, push_channels="email")
    assert res.fresh == 3
    assert len(email_p.sent) == 1 and len(hook_p.sent) == 0
    summary = store.pending_delivery_summary(["email", "webhook"])
    assert summary["items"] == 0  # 既不误报 email 欠账，也不误报 webhook 欠账

    # 2. 另起一个全新条目集测「仅群」与「只出文档不推送」
    store2 = SqliteFingerprintStore(tmp_path / "s9b.db")
    email_p2, hook_p2 = _ChannelPusher("email", "邮件"), _ChannelPusher("webhook", "群机器人")
    svc2 = _make_svc(store2, [email_p2, hook_p2], items)
    svc2.run("最近3天的服务器采购", write_doc=True, allow_schedule=False, push_channels="webhook")
    assert len(email_p2.sent) == 0 and len(hook_p2.sent) == 1
    assert store2.pending_delivery_summary(["email", "webhook"])["items"] == 0

    store3 = SqliteFingerprintStore(tmp_path / "s9c.db")
    email_p3, hook_p3 = _ChannelPusher("email", "邮件"), _ChannelPusher("webhook", "群机器人")
    docgen3 = _DocGen(tmp_path / "docs_s9_none")
    svc3 = _make_svc(store3, [email_p3, hook_p3], items)
    svc3._docgen = docgen3
    r3 = svc3.run("最近3天的服务器采购", write_doc=True, allow_schedule=False, push_channels="none")
    assert docgen3.calls == 1 and r3.doc_path is not None
    assert len(email_p3.sent) == 0 and len(hook_p3.sent) == 0
    assert store3.pending_delivery_summary(["email", "webhook"])["items"] == 0

    # 3. 全局指纹去重不受订阅通道影响：同库再次默认跑已入库的条目 fresh=0
    res_again = svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)
    assert res_again.fresh == 0 and len(email_p.sent) == 1


def test_s9_订阅通道重启保留并透传到定时与立即执行(tmp_path) -> None:
    store = SqliteJobStore(tmp_path / "jobs3.db", tz=TZ_NAME)
    cfg = AppConfig()
    calls: list = []

    def _job(q, push_channels=None):
        calls.append((q, push_channels))

    s = TaskScheduler(cfg, store)
    s.bind(_job)
    s.start()
    try:
        job_id = s.add("合肥 储能 招标", "0 8 * * *", push_channels="email")
        assert s.get_job(job_id)["push_channels"] == "email"
        s.update(job_id, push_channels="webhook")
        assert s.get_job(job_id)["push_channels"] == "webhook"
        s.shutdown()

        s2 = TaskScheduler(cfg, store)
        seen: list = []
        s2.bind(lambda q, push_channels=None: seen.append((q, push_channels)))
        s2.start()
        try:
            assert s2.restore() == 1
            assert s2.get_job(job_id)["push_channels"] == "webhook"
            j = s2.get_job(job_id)
            # 触发 job 函数时 kwargs 携带订阅 push_channels
            job_obj = s2._scheduler.get_job(job_id)
            assert job_obj.kwargs.get("push_channels") == "webhook"
        finally:
            s2.shutdown()
    finally:
        s.shutdown()

    # _run_scheduled 与 run_task_now 把 push_channels 传给 pipeline.run
    from datetime import datetime

    class _Pipe:
        def __init__(self):
            self.calls: list = []

        def run(self, query, write_doc=True, allow_schedule=True, push_channels=None):
            self.calls.append((query, write_doc, allow_schedule, push_channels))
            return SimpleNamespace(to_dict=lambda: {"ok": True})

    pipe = _Pipe()
    AppContext._run_scheduled(SimpleNamespace(pipeline=pipe), "查询A", push_channels="email")
    assert pipe.calls == [("查询A", True, False, "email")]

    sched_fake = SimpleNamespace(get_job=lambda jid: {"id": jid, "query": "查询B", "push_channels": "none"})
    ctx = SimpleNamespace(scheduler=sched_fake, pipeline=pipe, config=cfg)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))
    routes.run_task_now("bid-1", req)
    assert pipe.calls[-1] == ("查询B", True, False, "none")
