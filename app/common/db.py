"""SQLite 连接统一入口：写并发保护（busy_timeout）在一处收口。

后台提醒线程、定时调度线程与 HTTP 请求线程可能同时读写同一个库文件。
三处存储（指纹/订阅/历史）统一走这里，显式设置 PRAGMA busy_timeout，
不依赖各模块各自随手写 timeout=。刻意不开 WAL：WAL 会多出 -wal/-shm 文件，
改变现有「拷走 bidagent.db 即备份」与 Docker 卷/迁移脚本的行为。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SQLITE_TIMEOUT_SECONDS = 10
SQLITE_BUSY_TIMEOUT_MS = SQLITE_TIMEOUT_SECONDS * 1000


def connect_sqlite(db_path: str | Path) -> sqlite3.Connection:
    """新建一个设好 busy_timeout 与 Row 工厂的连接；调用方负责关闭（closing/with）。"""
    conn = sqlite3.connect(str(db_path), timeout=SQLITE_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    return conn
