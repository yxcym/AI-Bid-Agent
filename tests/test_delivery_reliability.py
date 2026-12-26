"""第02轮：投递与提醒可靠性兜底（D4 提醒后记账、D8 详情预算、D5 投递追踪与补推、D7 停机错过可见）。"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from app.api import routes
from app.common.errors import BizException
from app.common.tz import today_in
from app.config import AppConfig, SiteConfig
from app.intent.rule_parser import RuleIntentParser
from app.main import AppContext
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.history import SqliteRunHistory
from app.pipeline.service import PipelineService
from app.schedule.scheduler import TaskScheduler

TZ = ZoneInfo("Asia/Shanghai")


# ---------------------------------------------------------------- D4 提醒先查重、发送成功后再记账


class _AlertPusher:
    enabled = True

    def __init__(self, name: str, fail_times: int = 0) -> None:
        self.name = name
        self.fail_times = fail_times
        self.sent: list[str] = []

    def send_alert(self, title: str, text: str) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError(f"{self.name} 模拟发送失败")
        self.sent.append(text)


def test_d4_提醒发送失败不记账_当天第二次仍能发出(tmp_path) -> None:
    today = today_in("Asia/Shanghai")
    store = SqliteFingerprintStore(tmp_path / "r.db", tz="Asia/Shanghai")
    deadline = f"{today + timedelta(days=3):%Y-%m-%d} 09:30"
    store.add("fp1", "三天后截止的标", "https://example.com/fp1.html", "测试站")
    store.update_meta("fp1", "2026-12-20", "正文", {"deadline": deadline})

    ctx = AppContext.__new__(AppContext)
    ctx.config = AppConfig()
    ctx.config.reminder.days_before = [7, 3, 1]
    ctx.dedup = store
    ctx.pusher = _AlertPusher("email", fail_times=1)
    ctx.webhook = _AlertPusher("webhook")

    # 第一次：email 抛异常不记账；webhook 成功记账
    ctx._send_deadline_reminders()
    assert ctx.pusher.sent == []
    assert len(ctx.webhook.sent) == 1
    assert not store.has_reminder("fp1", 3, today.isoformat(), "email")
    assert store.has_reminder("fp1", 3, today.isoformat(), "webhook")

    # 第二次（当天稍后重试）：email 补发成功，webhook 不重复发
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1
    assert len(ctx.webhook.sent) == 1
    assert store.has_reminder("fp1", 3, today.isoformat(), "email")

    # 第三次：两边都已发过，不再重发
    ctx._send_deadline_reminders()
    assert len(ctx.pusher.sent) == 1
    assert len(ctx.webhook.sent) == 1


# ---------------------------------------------------------------- D8 详情补抓单站时间预算


class _FakeHttpResp:
    text = "<html><body>正文</body></html>"

    def raise_for_status(self) -> None:
        return None


class _FakeSlowClient:
    """模拟每条详情卡几十毫秒的客户端：验证总预算能打断整批循环。"""

    calls: list[float | None] = []

    def __init__(self, *args, **kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False

    def get(self, url, timeout=None):
        type(self).calls.append(timeout)
        time.sleep(0.04)
        return _FakeHttpResp()


def test_d8_http详情超预算中断且收窄请求超时(monkeypatch) -> None:
    import app.crawler.http_client as hc

    _FakeSlowClient.calls = []
    monkeypatch.setattr(hc.httpx, "Client", _FakeSlowClient)
    monkeypatch.setattr(hc, "extract_detail", lambda *a, **k: "很丰富的详情正文" * 50)

    cfg = AppConfig()
    cfg.crawler.detail_max_per_site = 24
    cfg.crawler.detail_delay_seconds = 0.02
    client = hc.HttpCrawlerClient(cfg)
    site = SiteConfig(code="s", name="慢站", base_url="https://example.com", list_url="https://example.com")
    from app.models import RawNotice

    notices = [
        RawNotice(source_code="s", source_name="慢站", title=f"第{i}条招标", url=f"https://example.com/{i}", content="短")
        for i in range(24)
    ]
    t0 = time.monotonic()
    done = client.fetch_details(site, notices, limit=20, budget_seconds=0.08)
    elapsed = time.monotonic() - t0

    assert client.last_detail_budget_exceeded is True
    assert 0 <= len(done) < 20
    # 绝不能像过去那样 20 条逐条卡超时（20 * (0.04+0.02) 远大于 0.4 秒；即使首请求也受预算约束）
    assert elapsed < 0.4
    # 预算内请求传入了比默认 20 秒更紧的超时值
    assert any(t is not None and t < 20 for t in _FakeSlowClient.calls)


def test_d8_http详情预算充足不误报(monkeypatch) -> None:
    import app.crawler.http_client as hc

    monkeypatch.setattr(hc.httpx, "Client", _FakeSlowClient)
    monkeypatch.setattr(hc, "extract_detail", lambda *a, **k: "完整正文" * 100)
    cfg = AppConfig()
    cfg.crawler.detail_delay_seconds = 0.0
    client = hc.HttpCrawlerClient(cfg)
    site = SiteConfig(code="s", name="快站", base_url="https://example.com", list_url="https://example.com")
    from app.models import RawNotice

    notices = [
        RawNotice(source_code="s", source_name="快站", title=f"第{i}条招标", url=f"https://example.com/{i}", content="短")
        for i in range(3)
    ]
    done = client.fetch_details(site, notices, limit=3, budget_seconds=10.0)
    assert len(done) == 3
    assert client.last_detail_budget_exceeded is False


class _BudgetCrawler:
    last_detail_budget_exceeded = False

    def __init__(self, notices):
        self._notices = notices

    def fetch(self, site, intent):
        return list(self._notices)

    def fetch_details(self, site, notices, limit=None, budget_seconds=None):
        self.seen_budget = budget_seconds
        self.last_detail_budget_exceeded = True
        # 只补到 1 条，其余因预算跳过
        notices[0].content = "招标公告正文：本项目预算金额为 50 万元，投标截止时间详见正文。" * 5
        return [notices[0].url]


class _LegacySigCrawler:
    """只有 3 参数签名的老爬虫对象，不能因透传新参数报 TypeError。"""

    def __init__(self, notices):
        self._notices = notices

    def fetch(self, site, intent):
        return list(self._notices)

    def fetch_details(self, site, notices, limit=None):
        for n in notices:
            n.content = "完整正文" * 100
        return [n.url for n in notices]


def _make_service(crawler, store, pushers, docgen=None) -> PipelineService:
    svc = PipelineService.__new__(PipelineService)
    cfg = AppConfig()
    cfg.crawler.sites = [
        SiteConfig(code="demo", name="演示站", base_url="https://demo.example.com", list_url="https://demo.example.com")
    ]
    svc._config = cfg
    svc._crawler = crawler
    svc._cleaner = RuleCleaner(cfg)
    svc._parser = RuleIntentParser()
    svc._dedup = store
    svc._pushers = pushers
    svc._summarizer = None
    svc._history = None
    svc._scheduler = None
    svc._docgen = docgen
    site = cfg.crawler.sites[0]
    svc._pick_sites = lambda intent: [site]
    return svc


def _raw_items(n: int = 3):
    from app.models import RawNotice

    return [
        RawNotice(
            source_code="demo",
            source_name="演示站",
            title=f"某单位服务器采购招标公告第{i}号",
            url=f"https://demo.example.com/item/{i}",
            publish_date="2026-12-25",
            content="摘要短",
        )
        for i in range(n)
    ]


def test_d8_超预算写中性notes且不计入补全失败告警(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "d8.db")
    crawler = _BudgetCrawler(_raw_items(4))
    # 详情补抓只对「本轮新增且要出文档」触发（避免白抓不用的正文）
    svc = _make_service(crawler, store, [], _FakeDocGen(tmp_path / "d8_docs"))
    res = svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)

    assert crawler.seen_budget == 45.0
    assert any("详情补抓达时间预算" in n and "3/4 条" in n for n in res.notes)
    assert not any("详情页正文补全" in w for w in res.warnings)

    # 3 参数老签名爬虫兼容
    store2 = SqliteFingerprintStore(tmp_path / "d8_legacy.db")
    svc2 = _make_service(_LegacySigCrawler(_raw_items(2)), store2, [], _FakeDocGen(tmp_path / "d8_docs2"))
    res2 = svc2.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)
    assert res2.detail_fetched == 2 and res2.warnings == []


# ---------------------------------------------------------------- D5 投递追踪与手动补推


class _FakeDocGen:
    def __init__(self, out_dir: Path, fail: bool = False) -> None:
        self.out_dir = out_dir
        self.fail = fail
        self.calls = 0

    def generate(self, intent, notices, summary=None, coverage=None) -> Path:
        self.calls += 1
        if self.fail:
            raise OSError("模拟磁盘写入失败")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        p = self.out_dir / f"digest_{self.calls}.docx"
        p.write_bytes(b"fake-docx")
        return p


class _DigestPusher:
    def __init__(self, label: str, key: str | None = None, fail: bool = False, enabled: bool = True) -> None:
        self.label = label
        if key:
            self.channel_key = key
        self.enabled = enabled
        self.fail = fail
        self.received: list[list[str]] = []

    def send_digest(self, intent, fresh, doc_path=None, summary=None):
        if self.fail:
            raise RuntimeError(f"{self.label} 模拟推送失败")
        self.received.append([n.fingerprint for n in fresh])
        return self.label


def test_d5_老库升级迁移老行默认legacy不误报(tmp_path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE bid_fingerprint (fingerprint TEXT PRIMARY KEY, title TEXT, url TEXT, "
            "source TEXT, first_seen TEXT)"
        )
        conn.execute(
            "INSERT INTO bid_fingerprint VALUES (?, ?, ?, ?, ?)",
            ("legacy1", "老公告", "https://example.com/1", "老站", datetime.now(TZ).isoformat(timespec="seconds")),
        )
    store = SqliteFingerprintStore(db, tz="Asia/Shanghai")
    summary = store.pending_delivery_summary(["email", "webhook"])
    assert summary["items"] == 0
    assert store.list_pending_delivery(["email", "webhook"]) == []


def test_d5_word失败不抛异常_补推重新生成且不重复骚扰新轮(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "fp.db", tz="Asia/Shanghai")
    email_p = _DigestPusher("邮件")
    hook_p = _DigestPusher("群机器人", key="webhook")
    docgen = _FakeDocGen(tmp_path / "docs", fail=True)
    svc = _make_service(_BudgetCrawlerNoBudget(_raw_items(2)), store, [email_p, hook_p], docgen)

    # 首次 run：Word 生成抛异常被接住，指纹已入库，不静默抛崩
    res = svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)
    assert res.fresh == 2 and res.doc_path is None
    assert any("Word 生成失败" in w and "补推未送达" in w for w in res.warnings)
    assert email_p.received == [] and hook_p.received == []
    assert svc.pending_delivery_summary()["items"] == 2

    # 点「补推未送达」：重新生成 Word 并发送，指纹不清除
    docgen.fail = False
    retry = svc.retry_undelivered()
    assert retry["retried_items"] == 2 and retry["remaining_items"] == 0
    assert len(email_p.received) == 1 and len(email_p.received[0]) == 2
    assert len(hook_p.received) == 1
    assert svc.pending_delivery_summary()["items"] == 0

    # 关键回归：补推后跑同一查询仍全部判重（指纹没清），不会整批重推
    again = svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)
    assert again.fresh == 0 and len(email_p.received) == 1


class _BudgetCrawlerNoBudget:
    last_detail_budget_exceeded = False

    def __init__(self, notices):
        self._notices = notices

    def fetch(self, site, intent):
        return list(self._notices)


def test_d5_部分通道失败只补失败通道且多群机器人互不拖累(tmp_path) -> None:
    from app.models import Notice

    store = SqliteFingerprintStore(tmp_path / "fp2.db", tz="Asia/Shanghai")
    email_p = _DigestPusher("邮件")
    feishu_ch = _DigestPusher("飞书群", key="feishu", fail=True)
    feishu_ch.kind = "feishu"
    ding_ch = _DigestPusher("钉钉群", key="dingtalk")
    ding_ch.kind = "dingtalk"

    class _HookAgg:
        channels = [feishu_ch, ding_ch]

    hook_agg = _HookAgg()
    svc = _make_service(
        _BudgetCrawlerNoBudget(_raw_items(1)), store, [email_p, hook_agg], _FakeDocGen(tmp_path / "docs_p")
    )

    res = svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)
    assert res.doc_path is not None
    # 邮件与钉钉成功，飞书失败（飞书失败不影响钉钉，因为按单通道独立发送）
    assert len(email_p.received) == 1 and len(ding_ch.received) == 1 and len(feishu_ch.received) == 0
    summary = svc.pending_delivery_summary()
    assert summary["items"] == 1
    assert summary["by_channel"] == {"email": 0, "feishu": 1, "dingtalk": 0}

    # 修好飞书后补推：只发飞书，邮件和钉钉不重发
    feishu_ch.fail = False
    retry = svc.retry_undelivered()
    assert retry["remaining_items"] == 0
    assert len(email_p.received) == 1 and len(ding_ch.received) == 1
    assert len(feishu_ch.received) == 1 and len(feishu_ch.received[0]) == 1
    # 模型摘要没在白烧（retry 不请求摘要）——service._summarizer 为 None 也无妨
    _ = Notice


def test_d5_不生成word与超72小时与未启用通道不制造欠账(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "fp3.db", tz="Asia/Shanghai")
    email_p = _DigestPusher("邮件")
    disabled_hook = _DigestPusher("群机器人", key="webhook", enabled=False)
    svc = _make_service(_BudgetCrawlerNoBudget(_raw_items(1)), store, [email_p, disabled_hook])

    # write_doc=False：只看不推，不算欠账
    svc.run("最近3天的服务器采购", write_doc=False, allow_schedule=False)
    assert store.pending_delivery_summary(["email"])["items"] == 0

    # 新一条公告入库后超过 72 小时 → 不进入补推范围
    store.add("oldfp", "四天前公告", "https://demo.example.com/old", "演示站")
    old_ts = (datetime.now(TZ) - timedelta(hours=80)).isoformat(timespec="seconds")
    with sqlite3.connect(tmp_path / "fp3.db") as conn:
        conn.execute("UPDATE bid_fingerprint SET first_seen = ? WHERE fingerprint = ?", (old_ts, "oldfp"))
    assert store.list_pending_delivery(["email"], hours=72) == []
    # 超 72 小时与 __skip__ 均不算欠账（未启用的 webhook 通道传入 channel_keys 也不会凭空造欠账）
    assert store.pending_delivery_summary(["email", "webhook"])["items"] == 0
    # 新入库未送达的行只对「已启用」通道算欠账
    store.add("fresh2", "新公告未送达", "https://demo.example.com/new", "演示站")
    assert store.pending_delivery_summary(["email"])["by_channel"] == {"email": 1}
    assert store.pending_delivery_summary([])["items"] == 0


def test_d5_补推接口与演示模式拒绝_任务接口带错过字段(tmp_path) -> None:
    store = SqliteFingerprintStore(tmp_path / "fp4.db", tz="Asia/Shanghai")
    email_p = _DigestPusher("邮件")
    docgen = _FakeDocGen(tmp_path / "docs", fail=True)
    svc = _make_service(_BudgetCrawlerNoBudget(_raw_items(1)), store, [email_p], docgen)
    svc.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)

    cfg = AppConfig()
    cfg.app.demo_mode = False
    ctx = SimpleNamespace(config=cfg, pipeline=svc)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))

    out = None
    # 文档还没修好时手动补推：报明确业务错误，且指纹不丢
    with pytest.raises(BizException):
        routes.retry_fingerprints(req)
    assert svc.pending_delivery_summary()["items"] == 1

    docgen.fail = False
    out = routes.retry_fingerprints(req)
    assert out["success"] is True and "message" in out and out["data"]["retried_items"] == 1
    assert len(email_p.received) == 1

    cfg.app.demo_mode = True
    with pytest.raises(BizException) as exc_info:
        routes.retry_fingerprints(req)
    assert exc_info.value.status_code == 403
    # 演示模式拒绝且未补推的条目仍原样保留在待补列表里
    docgen.fail = True
    store2 = SqliteFingerprintStore(tmp_path / "fp5.db", tz="Asia/Shanghai")
    svc2 = _make_service(_BudgetCrawlerNoBudget(_raw_items(1)), store2, [email_p], docgen)
    svc2.run("最近3天的服务器采购", write_doc=True, allow_schedule=False)
    ctx.pipeline = svc2
    with pytest.raises(BizException) as exc_info2:
        routes.retry_fingerprints(req)
    assert exc_info2.value.status_code == 403
    assert svc2.pending_delivery_summary()["items"] == 1


# ---------------------------------------------------------------- D7 停机错过可见与防误报


class _FakeJobStore:
    def __init__(self, created_map: dict[str, str]) -> None:
        self._created = created_map

    def created_map(self) -> dict[str, str]:
        return self._created


class _FakeHistory:
    def __init__(self, runs: list[tuple[str, str]] | None = None) -> None:
        self.runs = runs or []

    def has_run_since(self, query: str, since_iso: str) -> bool:
        return any(q == query and ts >= since_iso for q, ts in self.runs)


def _make_scheduler(jobs: list[dict], created_map: dict[str, str], started_at: datetime) -> TaskScheduler:
    s = TaskScheduler.__new__(TaskScheduler)
    s._config = AppConfig()
    s._store = _FakeJobStore(created_map)
    s._started_at = started_at
    s.list_jobs = lambda: jobs  # type: ignore[method-assign]
    return s


def test_d7_停机错过判定与防误报边界() -> None:
    now = datetime(2026, 12, 26, 10, 0, tzinfo=TZ)
    started = datetime(2026, 12, 26, 9, 30, tzinfo=TZ)
    jobs = [{"id": "j1", "query": "每天9点服务器采购", "cron": "0 9 * * *", "paused": False}]
    created_yesterday = {"j1": "2026-12-25T10:00:00+08:00"}
    prev_iso = "2026-12-26T09:00:00+08:00"

    # 1. 停机期间错过 09:00，09:30 开机：判定为错过
    s = _make_scheduler(jobs, created_yesterday, started)
    assert s.missed_jobs(_FakeHistory(), now=now) == {"j1": prev_iso}

    # 2. 计划时刻后已有 run_history（例如用户手动补跑过）→ 不显示徽标
    s = _make_scheduler(jobs, created_yesterday, started)
    assert s.missed_jobs(_FakeHistory([("每天9点服务器采购", "2026-12-26T09:45:00+08:00")]), now=now) == {}

    # 3. 已暂停 → 不显示
    paused_jobs = [{**jobs[0], "paused": True}]
    s = _make_scheduler(paused_jobs, created_yesterday, started)
    assert s.missed_jobs(_FakeHistory(), now=now) == {}

    # 4. 09:20 才新建的任务，不能冤枉它 09:00 没跑
    s = _make_scheduler(jobs, {"j1": "2026-12-26T09:20:00+08:00"}, started)
    assert s.missed_jobs(_FakeHistory(), now=now) == {}

    # 5. 计划触发点还在 5 分钟宽限期内（例如 09:02 开机时计划 09:00）：交给 misfire 机制，不报徽标
    s = _make_scheduler(jobs, created_yesterday, datetime(2026, 12, 26, 8, 50, tzinfo=TZ))
    assert s.missed_jobs(_FakeHistory(), now=datetime(2026, 12, 26, 9, 2, tzinfo=TZ)) == {}
    # 宽限期未被改大（硬编码 300 秒锁在调度器注册代码中）
    import inspect as _inspect
    import re as _re

    graces = set(_re.findall(r"misfire_grace_time=(\d+)", _inspect.getsource(TaskScheduler)))
    assert graces == {"300"}

    # 6. 计划时刻发生在本进程启动之后（进程一直开着，不属于停机错过）→ 不报
    s = _make_scheduler(jobs, created_yesterday, datetime(2026, 12, 26, 8, 0, tzinfo=TZ))
    assert s.missed_jobs(_FakeHistory(), now=now) == {}

    # 7. 周任务上次触发点在 24 小时窗口之外 → 不报陈旧徽标
    weekly = [{"id": "w1", "query": "每周一9点", "cron": "0 9 * * mon", "paused": False}]
    s = _make_scheduler(weekly, {"w1": "2026-12-20T10:00:00+08:00"}, datetime(2026, 12, 25, 8, 0, tzinfo=TZ))
    assert s.missed_jobs(_FakeHistory(), now=datetime(2026, 12, 25, 10, 0, tzinfo=TZ)) == {}


def test_d7_sqlite历史has_run_since与任务路由字段(tmp_path) -> None:
    hist = SqliteRunHistory(tmp_path / "h.db", tz=TZ)
    assert hist.has_run_since("某订阅", "2000-01-01T00:00:00+08:00") is False
    hist.record("某订阅", "", None, 5, 1, 4, True, "rule", 0, status="ok")
    assert hist.has_run_since("某订阅", "2000-01-01T00:00:00+08:00") is True
    assert hist.has_run_since("别的查询", "2000-01-01T00:00:00+08:00") is False

    scheduler = SimpleNamespace(
        list_jobs=lambda: [{"id": "j1", "query": "某订阅", "cron": "0 9 * * *", "paused": False, "next_run": None}],
        missed_jobs=lambda h: {"j1": "2026-12-26T09:00:00+08:00"},
    )
    ctx = SimpleNamespace(scheduler=scheduler, history=hist)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))
    out = routes.list_tasks(req)
    assert out["data"][0]["missed_scheduled_at"] == "2026-12-26T09:00:00+08:00"
