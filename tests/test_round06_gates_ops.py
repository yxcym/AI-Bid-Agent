"""第06轮单测（二）：E7 演示门禁/老库迁移/run_id 回归、E1 真实进度、E10 测试数去硬编码、E12 日志上限。

注意：
- TestClient 均不以 `with` 进入（避免触发 lifespan 的 load_config 覆盖临时上下文）；
- 老库 DDL 内嵌自 `git show v1.5.4:<file>` 的真实建表语句（CI actions/checkout 默认浅克隆无 tag，不能现场跑 git show）；
- 文件日志测试结束必定 removeHandler + close，避免污染全局 root logger。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api.routes import router
from app.config import BASE_DIR, AppConfig
from app.main import _build_timed_log_handler, _setup_file_logging, app
from app.pipeline.history import SqliteRunHistory


def _req(ctx) -> SimpleNamespace:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)))


class _FakePipeline:
    def __init__(self) -> None:
        self.last_allow_schedule: bool | None = None

    def parse_only(self, query: str):
        return SimpleNamespace(to_dict=lambda: {"keyword": "充电桩", "raw_query": query})

    def run(self, query: str, write_doc: bool = True, allow_schedule: bool = True, push_channels=None):
        self.last_allow_schedule = allow_schedule
        payload = {"query": query, "scheduled_job": None, "notes": []}
        return SimpleNamespace(
            scheduled_job=None,
            notes=[],
            to_dict=lambda: dict(payload),
        )

    def progress(self):
        return {"running": False, "stage": None, "step_index": -1}


# ---------------------------------------------------------------- E7 ① 演示模式写路由门禁


# 键 = (HTTP 方法, 路由模板)，值 = (实际请求 URL, JSON body 或 None)
# 覆盖「写库 / 改删任务 / 发测试消息 / 触发真实推送抓取 / 落盘新文件」的全部非 GET 接口。
_WRITE_CASES: dict[tuple[str, str], tuple[str, dict | None]] = {
    ("POST", "/api/intent/parse"): ("/api/intent/parse", {"query": "合肥充电桩招标"}),
    ("POST", "/api/judge/preview"): ("/api/judge/preview", {"text": "投标人须具备电子与智能化工程专业承包一级资质。"}),
    ("POST", "/api/pipeline/run"): ("/api/pipeline/run", {"query": "合肥充电桩招标", "write_doc": True, "schedule": True}),
    ("POST", "/api/fingerprints/clear"): ("/api/fingerprints/clear", {}),
    ("POST", "/api/fingerprints/retry"): ("/api/fingerprints/retry", {}),
    ("POST", "/api/history/recent/{run_id}/export"): ("/api/history/recent/1/export", {}),
    ("POST", "/api/push/test"): ("/api/push/test", {}),
    ("POST", "/api/reminders/test"): ("/api/reminders/test", {}),
    ("POST", "/api/tasks/{job_id}/pause"): ("/api/tasks/job-x/pause", {}),
    ("POST", "/api/tasks/{job_id}/resume"): ("/api/tasks/job-x/resume", {}),
    ("PATCH", "/api/tasks/{job_id}"): ("/api/tasks/job-x", {"cron": "0 9 * * *"}),
    ("POST", "/api/tasks/{job_id}/run"): ("/api/tasks/job-x/run", {}),
    ("DELETE", "/api/tasks/{job_id}"): ("/api/tasks/job-x", None),
}

# 显式豁免的三个 POST：
# 1) /intent/parse 只解析不抓站、不写库、不发推送；
# 2) /pipeline/run 是演示核心（docs/操作指南.md 明确「抓取照常、出文档照常」），但定时注册被强制关闭。
# 3) /judge/preview 资格核对预览（第七十八轮）：只读——不写指纹、不落文档、不推送，纯规则初筛零成本；
#    judge.enabled=false 时接口自身 403，演示模式放行（评委可贴公告文本试用资格核对）。
_WRITE_EXEMPTIONS = {
    ("POST", "/api/intent/parse"),
    ("POST", "/api/pipeline/run"),
    ("POST", "/api/judge/preview"),
}


def _actual_write_routes() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for r in router.routes:
        methods = set(getattr(r, "methods", None) or ()) & {"POST", "PUT", "PATCH", "DELETE"}
        for m in methods:
            found.add((m, r.path))
    return found


def test_all_write_routes_registered_in_gate_table():
    """任何新增写接口若没登记进 _WRITE_CASES（也就没决策要不要 _forbid_demo），本测试立即失败。"""
    actual = _actual_write_routes()
    declared = set(_WRITE_CASES)
    assert actual == declared, f"写路由门禁表未同步：未登记={sorted(actual - declared)}，多余={sorted(declared - actual)}"


def _make_gate_ctx(tmp_path: Path, demo: bool):
    cfg = AppConfig()
    cfg.app.demo_mode = demo
    cfg.app.output_dir = str(tmp_path / "out")
    hist = SqliteRunHistory(tmp_path / "hist.db")
    fake_pipe = _FakePipeline()
    ctx = SimpleNamespace(
        config=cfg,
        pipeline=fake_pipe,
        history=hist,
        scheduler=SimpleNamespace(get_job=lambda jid: None),
    )
    return ctx, fake_pipe, hist


@pytest.fixture
def client_for_ctx():
    client = TestClient(app, raise_server_exceptions=False)
    old_ctx = getattr(app.state, "ctx", None)
    try:
        yield lambda ctx: _bind_client(client, ctx)
    finally:
        if old_ctx is not None:
            app.state.ctx = old_ctx
        elif hasattr(app.state, "ctx"):
            delattr(app.state, "ctx")


def _bind_client(client: TestClient, ctx):
    app.state.ctx = ctx
    return client


@pytest.mark.parametrize("key", sorted(_WRITE_CASES.keys()))
def test_demo_mode_write_endpoints_forbidden_or_exempt(tmp_path: Path, client_for_ctx, key):
    ctx, fake_pipe, _ = _make_gate_ctx(tmp_path, demo=True)
    client = client_for_ctx(ctx)
    if key == ("POST", "/api/judge/preview"):
        # 本测试只验证演示门禁是否放行；judge.enabled 自身的 403 由 test_judge_integration 覆盖
        ctx.config.judge.enabled = True
    url, body = _WRITE_CASES[key]
    resp = client.request(key[0], url, json=body) if body is not None else client.request(key[0], url)
    if key in _WRITE_EXEMPTIONS:
        assert resp.status_code == 200, f"{key} 是显式豁免项，不应被禁: {resp.text}"
        if key == ("POST", "/api/pipeline/run"):
            # 演示模式下跑核心全链路时强制关闭定时注册
            assert fake_pipe.last_allow_schedule is False
    else:
        assert resp.status_code == 403, f"{key} 在演示模式下未被拦截: {resp.status_code} {resp.text}"
        assert "演示模式" in resp.json()["message"]


@pytest.mark.parametrize("key", [("POST", "/api/history/recent/{run_id}/export"), ("POST", "/api/tasks/{job_id}/run")])
def test_non_demo_mode_new_gates_not_overblocking(tmp_path: Path, client_for_ctx, key):
    """新增的两个门禁（立即执行任务、历史补导出）在非演示模式下不误伤正常业务：走到业务逻辑给 404 而非 403。"""
    ctx, _, _ = _make_gate_ctx(tmp_path, demo=False)
    client = client_for_ctx(ctx)
    url, body = _WRITE_CASES[key]
    resp = client.request(key[0], url, json=body) if body is not None else client.request(key[0], url)
    assert resp.status_code == 404, f"{key} 非演示模式预期 404（无该任务/快照），实得 {resp.status_code}: {resp.text}"


# ---------------------------------------------------------------- E7 ③ run_id 非法值锁死 404/422


@pytest.mark.parametrize(
    "method,url,expected",
    [
        ("GET", "/api/history/recent/abc", 422),
        ("GET", "/api/history/recent/1.5", 422),
        ("GET", "/api/history/recent/-1", 404),
        ("GET", "/api/history/recent/99999999", 404),
        ("POST", "/api/history/recent/abc/export", 422),
        ("POST", "/api/history/recent/1.5/export", 422),
        ("POST", "/api/history/recent/-1/export", 404),
        ("POST", "/api/history/recent/99999999/export", 404),
    ],
)
def test_history_run_id_invalid_status_codes(tmp_path: Path, client_for_ctx, method: str, url: str, expected: int):
    ctx, _, _ = _make_gate_ctx(tmp_path, demo=False)
    client = client_for_ctx(ctx)
    resp = client.request(method, url, json={} if method == "POST" else None)
    assert resp.status_code == expected, f"{method} {url} 期望 {expected}，实得 {resp.status_code}"


# ---------------------------------------------------------------- E7 ② v1.5.4 老库迁移回归


# 以下三段 DDL 摘自 `git show v1.5.4:app/{pipeline/dedup.py,schedule/store.py,pipeline/history.py}`：
# v1.5.4 时 bid_fingerprint 只有 5 列、bid_job 只有 4 列、run_history 尚无 result_json。
_V154_DDL = """
CREATE TABLE bid_fingerprint (
    fingerprint TEXT PRIMARY KEY,
    title       TEXT,
    url         TEXT,
    source      TEXT,
    first_seen  TEXT
);
CREATE TABLE bid_job (
    job_id     TEXT PRIMARY KEY,
    query      TEXT NOT NULL,
    cron       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE run_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT,
    run_date    TEXT,
    query       TEXT,
    keyword     TEXT,
    region      TEXT,
    fetched     INTEGER,
    fresh       INTEGER,
    deduplicated INTEGER,
    has_doc     INTEGER,
    parser      TEXT,
    warnings    INTEGER,
    status      TEXT,
    error       TEXT
);
CREATE INDEX idx_run_history_date ON run_history(run_date);
"""


def test_v154_database_migrates_on_startup_without_losing_rows(tmp_path: Path):
    from app.main import AppContext

    db = tmp_path / "legacy_v154.db"
    conn = sqlite3.connect(db)
    try:
        conn.executescript(_V154_DDL)
        for i in range(3):
            conn.execute(
                "INSERT INTO bid_fingerprint (fingerprint, title, url, source, first_seen) VALUES (?, ?, ?, ?, ?)",
                (f"legacy-fp-{i}", f"旧版历史公告标题{i}号", f"https://example.com/old/{i}", "旧站点", f"2026-11-2{i}T08:00:00"),
            )
        for i in range(2):
            conn.execute(
                "INSERT INTO bid_job (job_id, query, cron, created_at) VALUES (?, ?, ?, ?)",
                (f"legacy-job-{i}", f"旧订阅查询词{i}", "0 9 * * *", f"2026-11-25 09:0{i}"),
            )
        for i in range(4):
            conn.execute(
                "INSERT INTO run_history (ts, run_date, query, keyword, region, fetched, fresh, deduplicated, has_doc, parser, warnings, status, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"2026-11-26 0{i}:00:00", "2026-11-26", f"旧历史查询{i}", "充电桩", "合肥", 10 + i, 2 + i, 8, 1, "rule", 0, "ok", None),
            )
        conn.commit()
    finally:
        conn.close()

    cfg = AppConfig()
    cfg.app.db_path = str(db)
    cfg.app.output_dir = str(tmp_path / "out")
    cfg.crawler.mock = True
    cfg.crawler.sites = []
    cfg.push.email.enabled = False
    cfg.summary.enabled = False
    cfg.reminder.days_before = []  # 不注册提醒任务

    ctx = AppContext(cfg)
    try:
        assert ctx.dedup.count() == 3
        assert ctx.history.count() == 4
        rows = ctx.jobstore.rows()
        assert len(rows) == 2
        assert {r["job_id"] for r in rows} == {"legacy-job-0", "legacy-job-1"}
        assert all(r["paused"] is False and r["push_channels"] == "" for r in rows)
        recent = ctx.history.recent(limit=10)["items"]
        assert {r["query"] for r in recent} == {f"旧历史查询{i}" for i in range(4)}
    finally:
        ctx.scheduler.shutdown()

    # 直接验底层 schema 与旧字段一字不差（不依赖 Python 层默认值掩盖）
    raw = sqlite3.connect(db)
    try:
        def cols(table: str) -> set[str]:
            return {r[1] for r in raw.execute(f"PRAGMA table_info({table})").fetchall()}

        assert {"fields_json", "content", "publish_date", "doc_ready", "pushed_channels"} <= cols("bid_fingerprint")
        assert {"paused", "push_channels"} <= cols("bid_job")
        assert "result_json" in cols("run_history")

        fp_rows = raw.execute("SELECT fingerprint, title, url, source FROM bid_fingerprint ORDER BY fingerprint").fetchall()
        assert fp_rows == [
            (f"legacy-fp-{i}", f"旧版历史公告标题{i}号", f"https://example.com/old/{i}", "旧站点") for i in range(3)
        ]
        job_rows = raw.execute("SELECT job_id, query, cron, created_at FROM bid_job ORDER BY job_id").fetchall()
        assert job_rows == [
            (f"legacy-job-{i}", f"旧订阅查询词{i}", "0 9 * * *", f"2026-11-25 09:0{i}") for i in range(2)
        ]
        hist_queries = [r[0] for r in raw.execute("SELECT query FROM run_history ORDER BY id").fetchall()]
        assert hist_queries == [f"旧历史查询{i}" for i in range(4)]
        # 老行的 fields_json 补列后保持 NULL 且读取不崩（后续 enrich/提醒逻辑按 None 兼容）
        assert raw.execute("SELECT COUNT(1) FROM bid_fingerprint WHERE fields_json IS NULL").fetchone()[0] == 3
    finally:
        raw.close()


# ---------------------------------------------------------------- E1 流程真实进度后端


def test_pipeline_progress_endpoint_and_live_stages(tmp_path: Path, monkeypatch):
    from app.main import AppContext
    from app.crawler.mock_client import MockCrawlerClient

    cfg = AppConfig()
    cfg.app.db_path = str(tmp_path / "prog.db")
    cfg.app.output_dir = str(tmp_path / "out")
    cfg.crawler.mock = True
    cfg.crawler.detail_enabled = False
    cfg.summary.enabled = False
    cfg.push.email.enabled = False
    cfg.reminder.days_before = []
    ctx = AppContext(cfg)
    try:
        idle = ctx.pipeline.progress()
        assert idle["running"] is False and idle["step_index"] == -1
        # 只读接口不触发抓取也不写库
        before_count = ctx.dedup.count()
        out = client_resp = None
        from app.api.routes import pipeline_progress

        out = pipeline_progress(_req(ctx))
        assert out["success"] is True and out["data"]["running"] is False
        assert ctx.dedup.count() == before_count

        # 给 mock 抓取每站加 120ms 延迟，主线程在 run 进行中采样真实进度快照
        orig_fetch = MockCrawlerClient.fetch
        def slow_fetch(self, site, intent):
            time.sleep(0.12)
            return orig_fetch(self, site, intent)

        monkeypatch.setattr(MockCrawlerClient, "fetch", slow_fetch)
        # 给 mock 注入两个启用站点，保证能观测到 sites_done 递增
        from app.config import SiteConfig
        sites = [
            SiteConfig(code="m1", name="模拟站一", base_url="https://example.com", list_url="https://example.com", enabled=True),
            SiteConfig(code="m2", name="模拟站二", base_url="https://example.com", list_url="https://example.com", enabled=True),
        ]
        monkeypatch.setattr(ctx.pipeline, "_pick_sites", lambda intent: sites)

        samples: list[dict] = []
        done = threading.Event()

        def run_one() -> None:
            try:
                ctx.pipeline.run("最近3天的服务器采购招标", write_doc=True, allow_schedule=False, push_channels="none")
            finally:
                done.set()

        th = threading.Thread(target=run_one)
        th.start()
        while not done.is_set():
            samples.append(ctx.pipeline.progress())
            time.sleep(0.02)
        th.join(timeout=20)
        samples.append(ctx.pipeline.progress())

        running_steps = [s["step_index"] for s in samples if s["running"]]
        assert running_steps, "运行期间未采到 running=True 的进度"
        assert 1 in running_steps, f"未观测到多源抓取阶段 step=1，采样={running_steps}"
        assert running_steps == sorted(running_steps), f"进度阶段发生倒退: {running_steps}"
        fetch_dones = [s["sites_done"] for s in samples if s.get("stage") == "fetch"]
        assert max(fetch_dones) <= 2 and max(fetch_dones) >= 1
        assert samples[-1]["running"] is False
    finally:
        ctx.scheduler.shutdown()


# ---------------------------------------------------------------- E10 现行说明不写死测试数


def test_readme_and_ci_no_hardcoded_test_counts():
    pattern = re.compile(r"(?<!\d)\d{2,4}\s*(?:passed|项测试|个测试|项单测|个单测)")
    for rel in ("README.md", ".github/workflows/ci.yml"):
        text = (BASE_DIR / rel).read_text(encoding="utf-8")
        hit = pattern.search(text)
        assert hit is None, f"{rel} 再次出现写死的测试数: {hit.group(0) if hit else ''}"


# ---------------------------------------------------------------- E12 日志上限与按天滚动保留


def test_compose_json_file_logging_limits():
    data = yaml.safe_load((BASE_DIR / "deploy" / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc in ("app", "nginx"):
        log_cfg = data["services"][svc].get("logging")
        assert log_cfg is not None, f"{svc} 未配置 logging"
        assert log_cfg["driver"] == "json-file"
        assert log_cfg["options"]["max-size"] == "10m"
        assert str(log_cfg["options"]["max-file"]) == "3"


def test_file_logging_default_off_and_opt_in_daily_rotation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BIDAGENT_FILE_LOG", raising=False)
    monkeypatch.delenv("BIDAGENT_LOG_FILE", raising=False)
    monkeypatch.setattr("app.main.sys.frozen", False, raising=False)
    assert _setup_file_logging() is None  # 源码默认不落盘，不污染仓库

    target = tmp_path / "logs" / "app.log"
    monkeypatch.setenv("BIDAGENT_FILE_LOG", "1")
    monkeypatch.setenv("BIDAGENT_LOG_FILE", str(target))
    added = None
    try:
        p1 = _setup_file_logging()
        assert p1 == target and target.parent.exists()
        n_handlers = sum(1 for h in logging.getLogger().handlers if getattr(h, "baseFilename", None) == str(target))
        # 幂等：重复调用不重复挂 handler
        _setup_file_logging()
        n_after = sum(1 for h in logging.getLogger().handlers if getattr(h, "baseFilename", None) == str(target))
        assert n_handlers == 1 and n_after == 1
        added = [h for h in logging.getLogger().handlers if getattr(h, "baseFilename", None) == str(target)][0]
        assert added.backupCount == 7
        assert "when" in getattr(added, "__dict__", {}) or getattr(added, "when", None) == "MIDNIGHT"
    finally:
        for h in list(logging.getLogger().handlers):
            if getattr(h, "baseFilename", None) == str(target):
                logging.getLogger().removeHandler(h)
                h.close()


def test_timed_handler_keeps_exact_backup_count(tmp_path: Path):
    """连续模拟跨天滚动 12 次（backupCount=7）：目录下只保留 7 个历史文件，最老的被清掉，格式带完整年月日。"""
    base_file = tmp_path / "rot.log"
    handler = _build_timed_log_handler(base_file, backup_days=7)
    try:
        rec = logging.LogRecord("bidagent.test", logging.INFO, __file__, 1, "hello %s", (1,), None)
        handler.emit(rec)
        # doRollover 用 t = rolloverAt - interval 的日期生成后缀；每次手动把 rolloverAt 拨到不同天即可精确模拟连续跨天
        base_ts = 1700000000  # 固定起始时刻，远离 DST 边界
        for n in range(1, 13):
            handler.rolloverAt = base_ts + n * 86400
            handler.doRollover()
            # delay=True 下 doRollover 不立即建新文件，与真实运行一致：跨天后写入下一条日志才重建并写入
            handler.emit(rec)
        backups = sorted(tmp_path.glob("rot.log.*"))
        assert len(backups) == 7, f"期望保留 7 个按天备份，实际 {len(backups)} 个: {backups}"
        suffixes = [p.name.split("rot.log.", 1)[1] for p in backups]
        assert suffixes == sorted(suffixes)  # 留下的是最新 7 天（字典序即日期序）
        fmt = handler.formatter._fmt if handler.formatter else ""
        assert "%(asctime)s" in fmt and "%(levelname)-7s" in fmt
        assert handler.formatter.datefmt is None  # 默认含完整年月日，跨天排障不会看错日期
    finally:
        handler.close()
