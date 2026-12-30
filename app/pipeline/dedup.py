"""指纹去重：SQLite 一张表，够用且零运维。

赛题要的是“定时任务只推送增量”，所以这里的语义是：
  - 见过的指纹 -> 不算新增，不进本次文档
  - 第一次见的指纹 -> 入库并计入新增

指纹库是**全局**的（不分查询、不分订阅）：同一条公告不论出现在哪次查询里，
只会被计为新增一次。这是单用户工具的免打扰设计，README 有写明。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from app.common.tz import DEFAULT_TZ, now_in
from app.common.db import connect_sqlite
from pathlib import Path

# 投递追踪特殊标记（存在 pushed_channels JSON 列表里）：
# __legacy__：升级前已存在的老行，历史投递结果未知，不纳入补推提醒（避免升级后误报一堆「未送达」）；
# __skip__：本轮用户主动勾选「不生成 Word / 只看不推」，明确不需要补推。
_LEGACY_MARK = "__legacy__"
_SKIP_MARK = "__skip__"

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
-- 按查询命中统计（D6 读侧视图）：只记「哪个查询见过哪些指纹」，
-- 判新仍只看 bid_fingerprint 的 INSERT OR IGNORE，全局「只提醒一次」语义完全不变。
CREATE TABLE IF NOT EXISTS query_hit_stat (
    query_key   TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    last_hit    TEXT NOT NULL,
    PRIMARY KEY (query_key, fingerprint)
);
"""

# 老库补列：存最近一次抓到的正文与关键字段，供截止提醒跨轮读取
# doc_ready 默认 1、pushed_channels 默认 __legacy__：只针对 ALTER 时已有的老行，防止老数据被误判为未送达；
# 新行由 add() 显式写入 doc_ready=0、pushed_channels='[]'。
_ADDED_COLUMNS = (
    ("publish_date", "TEXT"),
    ("content", "TEXT"),
    ("fields_json", "TEXT"),
    ("doc_ready", "INTEGER NOT NULL DEFAULT 1"),
    ("pushed_channels", "TEXT NOT NULL DEFAULT '[\"__legacy__\"]'"),
)


def _parse_channels(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data if x]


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
                "INSERT OR IGNORE INTO bid_fingerprint "
                "(fingerprint, title, url, source, first_seen, doc_ready, pushed_channels) "
                "VALUES (?, ?, ?, ?, ?, 0, '[]')",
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

    def has_reminder(self, fingerprint: str, days_left: int, sent_date: str, channel: str) -> bool:
        """只读检查是否已发过（D4：发送前先查，发送成功后才 record_reminder 记账）。"""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM deadline_reminder_log "
                "WHERE fingerprint = ? AND days_left = ? AND sent_date = ? AND channel = ? LIMIT 1",
                (fingerprint, days_left, sent_date, channel),
            ).fetchone()
            return row is not None

    def record_reminder(self, fingerprint: str, days_left: int, sent_date: str, channel: str) -> bool:
        """发送成功后落账；INSERT OR IGNORE 保证并发重复落账也只记一条。"""
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO deadline_reminder_log (fingerprint, days_left, sent_date, channel) "
                "VALUES (?, ?, ?, ?)",
                (fingerprint, days_left, sent_date, channel),
            )
            return cur.rowcount == 1

    def claim_reminder(self, fingerprint: str, days_left: int, sent_date: str, channel: str) -> bool:
        """保留给外部直接调用/老测试的原子占位接口；提醒主流程已改用 has+成功后 record。"""
        return self.record_reminder(fingerprint, days_left, sent_date, channel)

    def has_tier_delivered(self, fingerprint: str, tier_days: int) -> bool:
        """某提醒档位（如 T-3）是否曾成功送达过（不限日期）。

        S7 漏档补发判据：档位 t 当天发成功时落库的 days_left 恰等于 t；
        停机错过该档位则库中无 days_left == t 的记录，次日剩余 t-1 天可补发一次。
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM deadline_reminder_log WHERE fingerprint = ? AND days_left = ? LIMIT 1",
                (fingerprint, int(tier_days)),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------ 投递追踪与手动补推（D5）

    def set_doc_ready(self, fingerprints: list[str], ready: bool = True) -> None:
        """Word 落盘成功（或重新生成补推成功）后批量置位 doc_ready。"""
        self._update_delivery_flag(fingerprints, doc_ready=1 if ready else 0)

    def mark_channels_pushed(self, fingerprints: list[str], channel: str) -> None:
        """某推送通道发送成功后，把该通道 key 追加进 pushed_channels（不清除已成功的其它通道）。"""
        if not fingerprints or not channel:
            return
        with closing(self._connect()) as conn, conn:
            for i in range(0, len(fingerprints), 500):
                chunk = fingerprints[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT fingerprint, pushed_channels FROM bid_fingerprint WHERE fingerprint IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    channels = _parse_channels(r["pushed_channels"])
                    if _LEGACY_MARK in channels or _SKIP_MARK in channels:
                        # 老行或用户主动不推的行不在补推范围；若确实新推成功了，摘掉特殊标记按实际通道记账
                        channels = []
                    if channel not in channels:
                        channels.append(channel)
                    conn.execute(
                        "UPDATE bid_fingerprint SET pushed_channels = ? WHERE fingerprint = ?",
                        (json.dumps(channels, ensure_ascii=False), r["fingerprint"]),
                    )

    def skip_delivery_tracking(self, fingerprints: list[str]) -> None:
        """write_doc=False（只在界面看、不产文档不推送）的新指纹不制造补推欠账。"""
        if not fingerprints:
            return
        payload = json.dumps([_SKIP_MARK])
        with closing(self._connect()) as conn, conn:
            for i in range(0, len(fingerprints), 500):
                chunk = fingerprints[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE bid_fingerprint SET doc_ready = 1, pushed_channels = ? "
                    f"WHERE fingerprint IN ({placeholders})",
                    [payload, *chunk],
                )

    def list_pending_delivery(
        self, channel_keys: list[str], hours: int = 72, now: datetime | None = None
    ) -> list[dict]:
        """列出近 `hours` 小时内、至少有一个当前启用通道尚未送达的条目。

        判定规则（只按「当前启用」的通道算欠账：没启用/没配置密钥的渠道不制造永远消不掉的角标）：
        - 跳过 `__legacy__`（升级前老行）与 `__skip__`（本轮主动不生成 Word）；
        - 某行 `pending_channels = 当前启用通道 - 已成功通道`；非空才进待补推列表。
        """
        current = now or now_in(self._tz)
        cutoff = current - timedelta(hours=max(1, hours))
        tzinfo = current.tzinfo
        out: list[dict] = []
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT fingerprint, title, url, source, first_seen, publish_date, content, "
                "fields_json, doc_ready, pushed_channels FROM bid_fingerprint ORDER BY first_seen DESC"
            ).fetchall()
        for r in rows:
            raw_ts = r["first_seen"] or ""
            try:
                seen_dt = datetime.fromisoformat(raw_ts)
            except ValueError:
                continue
            if seen_dt.tzinfo is None and tzinfo is not None:
                seen_dt = seen_dt.replace(tzinfo=tzinfo)
            if seen_dt < cutoff:
                continue
            pushed = _parse_channels(r["pushed_channels"])
            if _LEGACY_MARK in pushed or _SKIP_MARK in pushed:
                continue
            pending = [ch for ch in channel_keys if ch not in pushed]
            if not pending:
                continue
            try:
                fields = json.loads(r["fields_json"] or "{}") or {}
            except ValueError:
                fields = {}
            out.append(
                {
                    "fingerprint": r["fingerprint"],
                    "title": r["title"] or "",
                    "url": r["url"] or "",
                    "source": r["source"] or "",
                    "publish_date": r["publish_date"] or "",
                    "content": r["content"] or "",
                    "first_seen": raw_ts,
                    "fields": fields if isinstance(fields, dict) else {},
                    "doc_ready": bool(r["doc_ready"]),
                    "pushed": pushed,
                    "pending_channels": pending,
                }
            )
        return out

    def pending_delivery_summary(
        self, channel_keys: list[str], hours: int = 72, now: datetime | None = None
    ) -> dict:
        """给 health / 前端角标的轻量汇总：多少条条目有待补推、各启用通道分别欠多少条。"""
        rows = self.list_pending_delivery(channel_keys, hours=hours, now=now)
        by_channel = {
            ch: sum(1 for r in rows if ch in r["pending_channels"]) for ch in channel_keys
        }
        return {"items": len(rows), "by_channel": by_channel, "hours": max(1, hours)}

    def _update_delivery_flag(self, fingerprints: list[str], doc_ready: int) -> None:
        if not fingerprints:
            return
        with closing(self._connect()) as conn, conn:
            for i in range(0, len(fingerprints), 500):
                chunk = fingerprints[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE bid_fingerprint SET doc_ready = ? WHERE fingerprint IN ({placeholders})",
                    [doc_ready, *chunk],
                )

    def clear(self) -> int:
        """清空指纹库（同时清空按查询命中统计，保持「清空即全新账本」口径一致）。演示“首次全量 vs 二次增量”时用。"""
        with closing(self._connect()) as conn, conn:
            total = int(conn.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()[0])
            conn.execute("DELETE FROM bid_fingerprint")
            conn.execute("DELETE FROM query_hit_stat")
        return total

    def record_query_hits(self, query_key: str, fingerprints: list[str]) -> dict[str, int]:
        """记录某查询本轮命中的指纹集合（含非新增老指纹），返回本轮命中数与该查询累计命中数。

        只写 query_hit_stat，绝不触碰 bid_fingerprint 与任何判新逻辑。
        同一查询内同一条公告去重计数；跨查询可各自统计命中。
        """
        uniq = sorted({fp for fp in fingerprints if fp})
        now_iso = now_in(self._tz).isoformat(timespec="seconds")
        with closing(self._connect()) as conn, conn:
            for i in range(0, len(uniq), 500):
                chunk = uniq[i : i + 500]
                rows = [(query_key, fp, now_iso) for fp in chunk]
                conn.executemany(
                    "INSERT OR IGNORE INTO query_hit_stat (query_key, fingerprint, last_hit) "
                    "VALUES (?, ?, ?)",
                    rows,
                )
            total = int(conn.execute(
                "SELECT COUNT(1) FROM query_hit_stat WHERE query_key = ?", (query_key,)
            ).fetchone()[0])
        return {"matched_now": len(uniq), "query_total": total}

    # ------------------------------------------------------ 内部

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self._path)

    def _init_schema(self) -> None:
        # `with conn` 只管提交/回滚、不关连接；外面再套 closing，长跑进程才不会攒句柄
        with closing(self._connect()) as conn, conn:
            conn.executescript(SCHEMA)
            have = {r["name"] for r in conn.execute("PRAGMA table_info(bid_fingerprint)")}
            for name, decl in _ADDED_COLUMNS:
                if name not in have:
                    conn.execute(f"ALTER TABLE bid_fingerprint ADD COLUMN {name} {decl}")
