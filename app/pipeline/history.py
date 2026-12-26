"""运行历史：每轮流水线的执行记录，SQLite 一张表。

用途：给前端画「按天新增趋势」和展示最近几轮的走向。
日期归属用 Asia/Shanghai（配置里 schedule.timezone 的默认值）计算——
容器里系统时区是 UTC，直接拿 ts 分组会把晚上 8 点后的运行记到"明天"。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing

from app.common.db import connect_sqlite
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("bidagent")

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_history (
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
    error       TEXT,
    result_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_run_history_date ON run_history(run_date);
"""

# 老库补列：CREATE TABLE IF NOT EXISTS 只建表不改表，已有的库不会自动长出新列，
# 所以这里按 PRAGMA 逐列比对后 ALTER。必须幂等——每次启动都会走一遍。
_ADDED_COLUMNS = (("status", "TEXT"), ("error", "TEXT"), ("result_json", "TEXT"))

# 历史上限：只为「最近有没有在失败」服务，不需要无限期。
_TRAILING_SCAN = 50

_TZ = ZoneInfo("Asia/Shanghai")


class SqliteRunHistory:
    def __init__(self, db_path: Path, tz: ZoneInfo = _TZ) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = str(db_path)
        self._tz = tz
        self._init_schema()

    def record(
        self,
        query: str,
        keyword: str,
        region: str | None,
        fetched: int,
        fresh: int,
        deduplicated: int,
        has_doc: bool,
        parser: str,
        warnings: int,
        status: str = "ok",
        error: str | None = None,
        result: dict | None = None,
    ) -> None:
        import json

        now = datetime.now(self._tz)
        payload = json.dumps(result, ensure_ascii=False) if result is not None else None
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO run_history (ts, run_date, query, keyword, region, fetched, fresh, "
                "deduplicated, has_doc, parser, warnings, status, error, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now.isoformat(timespec="seconds"),
                    now.date().isoformat(),
                    query,
                    keyword,
                    region,
                    fetched,
                    fresh,
                    deduplicated,
                    int(has_doc),
                    parser,
                    warnings,
                    status,
                    (error or "")[:300] or None,
                    payload,
                ),
            )
            # 只保留最近 100 轮的完整快照，更早的计数仍在，结果 JSON 置空防库无限膨胀
            conn.execute(
                "UPDATE run_history SET result_json = NULL WHERE result_json IS NOT NULL "
                "AND id < (SELECT COALESCE(MAX(id), 0) FROM run_history) - 100"
            )

    def daily(self, days: int = 14) -> list[dict]:
        """按日聚合，缺数的日期补零，前端折线不用自己补。"""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT run_date, COUNT(1) AS runs, SUM(fetched) AS fetched, SUM(fresh) AS fresh, "
                "SUM(deduplicated) AS deduplicated, SUM(has_doc) AS docs "
                "FROM run_history WHERE run_date >= date(?, ?) GROUP BY run_date ORDER BY run_date",
                (
                    datetime.now(self._tz).date().isoformat(),
                    f"-{max(days, 1) - 1} days",
                ),
            ).fetchall()
        by_date = {r["run_date"]: dict(r) for r in rows}
        out = []
        from datetime import timedelta

        today = datetime.now(self._tz).date()
        for i in range(max(days, 1) - 1, -1, -1):
            d = (today - timedelta(days=i)).isoformat()
            r = by_date.get(d)
            out.append(
                {
                    "date": d,
                    "runs": r["runs"] if r else 0,
                    "fetched": r["fetched"] if r else 0,
                    "fresh": r["fresh"] if r else 0,
                    "deduplicated": r["deduplicated"] if r else 0,
                    "docs": r["docs"] if r else 0,
                }
            )
        return out

    def recent(
        self,
        limit: int = 20,
        offset: int = 0,
        q: str | None = None,
        status: str | None = None,
    ) -> dict:
        """最近运行一页（S10）：支持按原话/关键词搜索、按状态过滤、翻页，并回总数。

        以前只回一个 list，界面上「找上周那条」只能肉眼往下翻；
        现在带 total，前端能显示「共 N 条 · 第 x/y 页」。
        查询条件用 WHERE 拼装后分别 COUNT 与取页，避免两次规则不一致。
        """
        where: list[str] = []
        params: list = []
        keyword = (q or "").strip()
        if keyword:
            # query/keyword/region 三列任一命中即可：用户 recall 的是「我说的那句话」，不是字段名
            where.append("(query LIKE ? OR keyword LIKE ? OR region LIKE ?)")
            like = f"%{keyword}%"
            params += [like, like, like]
        if status:
            where.append("status = ?")
            params.append(status)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        page_limit = max(1, min(limit, 100))
        page_offset = max(0, offset)

        with closing(self._connect()) as conn, conn:
            total = int(
                conn.execute(f"SELECT COUNT(1) FROM run_history{clause}", params).fetchone()[0]
            )
            rows = conn.execute(
                "SELECT id, ts, query, keyword, fetched, fresh, deduplicated, has_doc, parser, warnings, "
                "status, error, (result_json IS NOT NULL) AS has_result "
                f"FROM run_history{clause} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, page_limit, page_offset],
            ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": page_limit,
            "offset": page_offset,
        }

    def get_result(self, run_id: int) -> dict | None:
        """按运行记录 ID 取回完整结果快照；没有快照或已过期返回 None。"""
        import json

        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT result_json FROM run_history WHERE id = ?", (run_id,)).fetchone()
        if not row or not row["result_json"]:
            return None
        try:
            return json.loads(row["result_json"])
        except ValueError:
            return None

    def latest_for_query(self, query: str) -> dict | None:
        """某个订阅（按原话精确匹配）最近一轮的结果摘要。"""
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT id, ts, fetched, fresh, has_doc, warnings, status, error, "
                "(result_json IS NOT NULL) AS has_result "
                "FROM run_history WHERE query = ? ORDER BY id DESC LIMIT 1",
                (query,),
            ).fetchone()
        return dict(row) if row else None

    def has_run_since(self, query: str, since_iso: str) -> bool:
        """某个查询在 `since_iso`（含该时刻）之后是否已有运行记录（含失败/跳过留痕）。

        供 D7 判断停机错过用：只要计划时刻之后真跑过或已留痕跳过，就不算悄悄漏掉。
        复用 `run_date` 索引先缩日期范围，再按带时区的 ISO `ts` 精确比较。
        """
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT 1 FROM run_history WHERE query = ? AND run_date >= ? AND ts >= ? LIMIT 1",
                (query, since_iso[:10], since_iso),
            ).fetchone()
        return row is not None

    def latest(self) -> dict | None:
        """最近一次运行——界面上「昨天到底跑没跑、跑成什么样」就靠这一条。"""
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT ts, query, fetched, fresh, has_doc, warnings, status, error "
                "FROM run_history ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def consecutive_failures(self) -> int:
        """从最近一条往前数，连续 failed 的条数。撞锁跳过（skipped）不算失败，遇 ok/partial 即停。"""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT status FROM run_history ORDER BY id DESC LIMIT ?", (_TRAILING_SCAN,)
            ).fetchall()
        n = 0
        for r in rows:
            if (r["status"] or "") == "failed":
                n += 1
            else:
                break
        return n

    def count(self) -> int:
        with closing(self._connect()) as conn, conn:
            return int(conn.execute("SELECT COUNT(1) FROM run_history").fetchone()[0])

    # ------------------------------------------------------ 内部

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self._path)

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(SCHEMA)
            have = {r["name"] for r in conn.execute("PRAGMA table_info(run_history)")}
            for name, decl in _ADDED_COLUMNS:
                if name not in have:
                    conn.execute(f"ALTER TABLE run_history ADD COLUMN {name} {decl}")
                    log.info("run_history 补列: %s", name)
