"""定时任务持久化：SQLite 一张表，进程重启后恢复注册。

为什么不用 APScheduler 的 SQLAlchemyJobStore：那要引入 sqlalchemy 依赖，
这里要恢复的信息只有 (job_id, query, cron, push_channels) 加 paused/created_at，
启动时逐条重新注册即可，next_run 由调度器自己算。零新依赖，够用且可审查。
push_channels（S9）为空字符串＝沿用全局默认推送通道；可选值："" / all / email / webhook / none。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from app.common.tz import DEFAULT_TZ, now_in
from app.common.db import connect_sqlite
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS bid_job (
    job_id       TEXT PRIMARY KEY,
    query        TEXT NOT NULL,
    cron         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    paused       INTEGER NOT NULL DEFAULT 0,
    push_channels TEXT NOT NULL DEFAULT ''
);
"""


class SqliteJobStore:
    def __init__(self, db_path: Path, tz: str = DEFAULT_TZ) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = str(db_path)
        self._tz = tz
        self._init_schema()

    def save(self, job_id: str, query: str, cron: str, push_channels: str = "") -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO bid_job (job_id, query, cron, created_at, push_channels) "
                "VALUES (?, ?, ?, ?, ?)",
                (job_id, query, cron, now_in(self._tz).isoformat(timespec="seconds"), push_channels or ""),
            )

    def update(
        self,
        job_id: str,
        query: str,
        cron: str,
        push_channels: str | None = None,
    ) -> bool:
        """S8/S9 修改订阅：只更新 query/cron/push_channels，保留原 created_at 与 paused 状态。"""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "UPDATE bid_job SET query = ?, cron = ?, "
                "push_channels = COALESCE(?, push_channels) WHERE job_id = ?",
                (query, cron, push_channels, job_id),
            )
            return cur.rowcount > 0

    def delete(self, job_id: str) -> bool:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM bid_job WHERE job_id = ?", (job_id,))
            return cur.rowcount > 0

    def all(self) -> list[tuple[str, str, str]]:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute("SELECT job_id, query, cron FROM bid_job ORDER BY created_at")
            return [(r["job_id"], r["query"], r["cron"]) for r in cur.fetchall()]

    def rows(self) -> list[dict]:
        """完整行（含 push_channels / paused / created_at），供重启 restore 使用。"""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "SELECT job_id, query, cron, push_channels, paused, created_at "
                "FROM bid_job ORDER BY created_at"
            )
            return [
                {
                    "job_id": r["job_id"],
                    "query": r["query"],
                    "cron": r["cron"],
                    "push_channels": r["push_channels"] or "",
                    "paused": bool(r["paused"]),
                    "created_at": r["created_at"] or "",
                }
                for r in cur.fetchall()
            ]

    def set_paused(self, job_id: str, paused: bool) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE bid_job SET paused = ? WHERE job_id = ?", (int(paused), job_id))

    def paused_ids(self) -> set[str]:
        with closing(self._connect()) as conn, conn:
            rows = conn.execute("SELECT job_id FROM bid_job WHERE paused = 1").fetchall()
            return {r["job_id"] for r in rows}

    def created_map(self) -> dict[str, str]:
        """任务 ID → 首次入库时间：D7 判断停机错过时排除「注册时刻之前」的计划触发点。"""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute("SELECT job_id, created_at FROM bid_job").fetchall()
            return {r["job_id"]: (r["created_at"] or "") for r in rows}

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self._path)

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(SCHEMA)
            have = {r["name"] for r in conn.execute("PRAGMA table_info(bid_job)")}
            if "paused" not in have:
                conn.execute("ALTER TABLE bid_job ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
            if "push_channels" not in have:
                conn.execute("ALTER TABLE bid_job ADD COLUMN push_channels TEXT NOT NULL DEFAULT ''")
