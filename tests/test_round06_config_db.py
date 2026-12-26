"""第06轮单测（一）：E6 配置启动前强校验 + E5 SQLite busy_timeout 与并发写保护。

全程使用 tmp_path 临时库与显式 YAML 路径，不读仓库 data/、不碰环境 secrets、不访问外网。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
import yaml

from app.common.db import SQLITE_BUSY_TIMEOUT_MS
from app.config import AppConfig, load_config
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.history import SqliteRunHistory
from app.schedule.store import SqliteJobStore


def _write_yaml(tmp_path: Path, data: dict, name: str = "cfg.yaml") -> Path:
    p = tmp_path / name
    p.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    load_config.cache_clear()
    return p


# ---------------------------------------------------------------- E6 配置强校验


@pytest.mark.parametrize(
    "partial,match_text",
    [
        ({"reminder": {"hour": 25}}, r"reminder\.hour"),
        ({"reminder": {"hour": -1}}, r"reminder\.hour"),
        ({"reminder": {"minute": 60}}, r"reminder\.minute"),
        ({"reminder": {"minute": -5}}, r"reminder\.minute"),
        ({"reminder": {"days_before": [-1]}}, r"days_before"),
        ({"reminder": {"days_before": [31]}}, r"days_before"),
        ({"reminder": {"days_before": [1.5]}}, r"days_before"),
        ({"reminder": {"days_before": ["abc"]}}, r"days_before"),
        ({"schedule": {"timezone": "Mars/Olympus_Mons"}}, r"时区"),
        ({"schedule": {"timezone": ""}}, r"时区"),
        ({"crawler": {"detail_site_budget_seconds": 0}}, r"detail_site_budget_seconds"),
        ({"crawler": {"detail_site_budget_seconds": -3}}, r"detail_site_budget_seconds"),
    ],
)
def test_config_rejects_invalid_values_with_chinese_message(tmp_path: Path, partial: dict, match_text: str):
    path = _write_yaml(tmp_path, partial)
    with pytest.raises(ValueError, match=match_text):
        load_config(path=path)
    # 报错文本本身应是中文可读说明，而不是裸英文 pydantic 摘要
    try:
        load_config(path=path)
    except ValueError as exc:
        assert "配置校验失败" in str(exc)
    load_config.cache_clear()


@pytest.mark.parametrize(
    "partial,check",
    [
        ({"reminder": {"hour": 0, "minute": 59, "days_before": [30, 0]}}, lambda c: c.reminder.hour == 0 and c.reminder.minute == 59 and c.reminder.days_before == [30, 0]),
        ({"schedule": {"timezone": "UTC"}}, lambda c: c.schedule.timezone == "UTC"),
        ({"crawler": {"detail_site_budget_seconds": 0.5}}, lambda c: c.crawler.detail_site_budget_seconds == 0.5),
        ({"reminder": {"days_before": []}}, lambda c: c.reminder.days_before == []),
    ],
)
def test_config_accepts_boundary_values(tmp_path: Path, partial: dict, check):
    path = _write_yaml(tmp_path, partial)
    cfg = load_config(path=path)
    assert check(cfg)
    load_config.cache_clear()


def _make_isolated_config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig()
    cfg.app.db_path = str(tmp_path / "ctx.db")  # 绝对路径 → _resolve 原样返回，不碰仓库 data/
    cfg.app.output_dir = str(tmp_path / "out")
    cfg.crawler.mock = True
    cfg.crawler.sites = []
    cfg.push.email.enabled = False
    cfg.summary.enabled = False
    cfg.reminder.enabled = True
    cfg.schedule.enabled = True
    return cfg


def test_empty_days_before_starts_ok_and_skips_reminder_job(tmp_path: Path):
    from app.main import AppContext

    cfg = _make_isolated_config(tmp_path)
    cfg.reminder.days_before = []
    ctx = AppContext(cfg)
    try:
        assert ctx.scheduler._scheduler.get_job("sys-deadline-reminder") is None
    finally:
        ctx.scheduler.shutdown()

    # 对照组：非空 days_before 会正常注册提醒任务
    cfg2 = _make_isolated_config(tmp_path / "nonempty")
    cfg2.reminder.days_before = [3, 0]
    ctx2 = AppContext(cfg2)
    try:
        assert ctx2.scheduler._scheduler.get_job("sys-deadline-reminder") is not None
    finally:
        ctx2.scheduler.shutdown()


# ---------------------------------------------------------------- E5 SQLite busy_timeout 与并发写


def test_all_sqlite_connections_set_busy_timeout(tmp_path: Path):
    db = tmp_path / "busy.db"
    stores = (SqliteFingerprintStore(db), SqliteJobStore(db), SqliteRunHistory(db))
    for store in stores:
        conn = store._connect()
        try:
            val = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            assert val == SQLITE_BUSY_TIMEOUT_MS
        finally:
            conn.close()
    # 句柄全部关闭后，库文件可直接删除（Windows 下若句柄泄漏这里会 PermissionError）
    db.unlink()
    assert not db.exists()


def test_concurrent_writes_no_database_locked(tmp_path: Path):
    """两线程交叉写提醒账本与 run_history 各 250 次（合计 500 次事务），不允许出现 database is locked。"""
    db = tmp_path / "concurrent.db"
    dedup = SqliteFingerprintStore(db)
    history = SqliteRunHistory(db)
    rounds = 250
    errors: list[BaseException] = []

    def worker(offset: int) -> None:
        try:
            for i in range(rounds):
                n = i + offset
                if n % 2 == 0:
                    dedup.record_reminder(f"fp-{i % 40}", n % 8, "2026-12-26", "email")
                    history.record(
                        query=f"合肥充电桩{n}", keyword="充电桩", region="合肥",
                        fetched=5, fresh=2, deduplicated=3, has_doc=False,
                        parser="rule", warnings=0,
                    )
                else:
                    history.record(
                        query=f"苏州服务器{n}", keyword="服务器", region="苏州",
                        fetched=8, fresh=3, deduplicated=5, has_doc=False,
                        parser="rule", warnings=0,
                    )
                    dedup.record_reminder(f"fp-{i % 40}", n % 8, "2026-12-26", "webhook")
        except BaseException as exc:  # noqa: BLE001 - 收集线程内任何异常统一断言
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(0,))
    t2 = threading.Thread(target=worker, args=(10000,))
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)
    assert not t1.is_alive() and not t2.is_alive(), "并发写线程超时未完成（可能发生死锁）"
    assert errors == [], f"并发写出现异常: {errors[:3]}"
    assert history.count() == rounds * 2
