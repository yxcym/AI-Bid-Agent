"""指纹去重：SQLite 一张表，够用且零运维。

赛题要的是“定时任务只推送增量”，所以这里的语义是：
  - 见过的指纹 -> 不算新增，不进本次文档
  - 第一次见的指纹 -> 入库并计入新增

指纹库是**全局**的（不分查询、不分订阅）：同一条公告不论出现在哪次查询里，
只会被计为新增一次。这是单用户工具的免打扰设计，README 有写明。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime
from app.common.tz import DEFAULT_TZ, now_in
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS bid_fingerprint (
    fingerprint TEXT PRIMARY KEY,
    title       TEXT,
    url         TEXT,
    source      TEXT,
    first_seen  TEXT
);
CREATE TABLE IF NOT EXISTS deadline_reminder_log (
    fingerprint TEXT NOT NULL,
    days_left   INTEGER NOT NULL,
    sent_date   TEXT NOT NULL,
    channel     TEXT NOT NULL,
    PRIMARY KEY (fingerprint, days_left, sent_date, channel)
);
"""

# 老库补列：存最近一次抓到的正文与关键字段，供截止提醒跨轮读取
_ADDED_COLUMNS = (
    ("publish_date", "TEXT"),
    ("content", "TEXT"),
    ("fields_json", "TEXT"),
)


class SqliteFingerprintStore:
    def __init__(self, db_path: Path, tz: str = DEFAULT_TZ) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._path = str(db_path)
        self._tz = tz
        self._init_schema()

    def add(self, fp: str, title: str, url: str, source: str) -> bool:
        """判新与入库一步完成，返回「是否为新增」。

        靠 INSERT OR IGNORE 的 rowcount 判新：判与写在同一条语句里，SQLite 的写锁保证
        两个并发 run（定时 + 手动）同时遇到同一指纹时只有一边得到 1。
        原先「先 SELECT 再 INSERT」走两次独立连接，中间的窗口可被并发插队——
        两边都判新，重复出文档、重复推送。
        """
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO bid_fingerprint (fingerprint, title, url, source, first_seen) "
                "VALUES (?, ?, ?, ?, ?)",
                (fp, title, url, source, now_in(self._tz).isoformat(timespec="seconds")),
            )
            return cur.rowcount == 1

    def count(self) -> int:
        with closing(self._connect()) as conn:
            cur = conn.execute("SELECT COUNT(1) FROM bid_fingerprint")
            return int(cur.fetchone()[0])

    def update_meta(
        self,
        fingerprint: str,
        publish_date: str,
        content: str,
        fields: dict[str, str],
    ) -> None:
        """正文补抓与字段抽取完成后回填，供截止提醒跨轮读取。"""
        import json

        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE bid_fingerprint SET publish_date = ?, content = ?, fields_json = ? "
                "WHERE fingerprint = ?",
                (publish_date or "", content or "", json.dumps(fields or {}, ensure_ascii=False), fingerprint),
            )

    def get_meta_many(self, fingerprints: list[str]) -> dict[str, dict]:
        """批量读取已落库的元数据，供非新增条目判断哪些字段空缺需回填。"""
        import json

        out: dict[str, dict] = {}
        if not fingerprints:
            return out
        with closing(self._connect()) as conn:
            for i in range(0, len(fingerprints), 500):
                chunk = fingerprints[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT fingerprint, publish_date, content, fields_json FROM bid_fingerprint "
                    f"WHERE fingerprint IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    try:
                        fields = json.loads(r["fields_json"] or "{}") or {}
                    except ValueError:
                        fields = {}
                    out[r["fingerprint"]] = {
                        "publish_date": r["publish_date"] or "",
                        "content": r["content"] or "",
                        "fields": fields if isinstance(fields, dict) else {},
                    }
        return out

    def upcoming_deadlines(
        self, start: "date", end: "date"
    ) -> list[dict]:
        """取截止日期落在 [start, end] 的可提醒公告（按标题实时判阶段，旧库已存截止字段的结果公告也排除）。"""
        import json
        from datetime import date as _date

        from app.pipeline.fields import is_deadline_remindable

        out: list[dict] = []
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT fingerprint, title, url, source, publish_date, fields_json "
                "FROM bid_fingerprint WHERE fields_json IS NOT NULL AND fields_json LIKE '%\"deadline\"%'"
            ).fetchall()
        for r in rows:
            if not is_deadline_remindable(r["title"] or ""):
                continue
            try:
                fields = json.loads(r["fields_json"] or "{}")
            except ValueError:
                continue
            raw = str(fields.get("deadline") or "")[:10]
            try:
                d = _date.fromisoformat(raw)
            except ValueError:
                continue
            if start <= d <= end:
                out.append(
                    {
                        "fingerprint": r["fingerprint"],
                        "title": r["title"],
                        "url": r["url"],
                        "source": r["source"],
                        "publish_date": r["publish_date"] or "",
                        "fields": fields,
                        "deadline_date": d,
                    }
                )
        return out

    def claim_reminder(self, fingerprint: str, days_left: int, sent_date: str, channel: str) -> bool:
        """同一条公告、同一档提醒、同一天、同一通道只发一次（重启不重发）。"""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO deadline_reminder_log (fingerprint, days_left, sent_date, channel) "
                "VALUES (?, ?, ?, ?)",
                (fingerprint, days_left, sent_date, channel),
            )
            return cur.rowcount == 1

    def clear(self) -> int:
        """清空指纹库。演示“首次全量 vs 二次增量”时用。"""
        with closing(self._connect()) as conn, conn:
            total = int(conn.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()[0])
            conn.execute("DELETE FROM bid_fingerprint")
        return total

    # ------------------------------------------------------ 内部

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        # `with conn` 只管提交/回滚、不关连接；外面再套 closing，长跑进程才不会攒句柄
        with closing(self._connect()) as conn, conn:
            conn.executescript(SCHEMA)
            have = {r["name"] for r in conn.execute("PRAGMA table_info(bid_fingerprint)")}
            for name, decl in _ADDED_COLUMNS:
                if name not in have:
                    conn.execute(f"ALTER TABLE bid_fingerprint ADD COLUMN {name} {decl}")
