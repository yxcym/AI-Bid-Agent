# -*- coding: utf-8 -*-
"""scripts/housekeeping.py：输出清理只列不删是默认，备份只留最近 N 份。"""

from __future__ import annotations

import importlib.util
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

_HK = Path(__file__).resolve().parent.parent / "scripts" / "housekeeping.py"
_spec = importlib.util.spec_from_file_location("housekeeping", _HK)
hk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hk)


def _touch(path: Path, days_ago: float) -> None:
    path.write_text("x", encoding="utf-8")
    ts = time.time() - days_ago * 86400
    import os

    os.utime(path, (ts, ts))


def test_stale_docs_only_returns_old_docx(tmp_path: Path) -> None:
    _touch(tmp_path / "old.docx", 40)
    _touch(tmp_path / "new.docx", 1)
    _touch(tmp_path / "old.txt", 40)
    got = hk.stale_docs(tmp_path, 30)
    assert [p.name for p in got] == ["old.docx"]


def test_remove_stale_docs_default_lists_without_deleting(tmp_path: Path) -> None:
    _touch(tmp_path / "old.docx", 40)
    now = datetime.now()
    listed = hk.remove_stale_docs(tmp_path, 30, apply=False, now=now)
    assert (tmp_path / "old.docx").exists()
    assert len(listed) == 1
    removed = hk.remove_stale_docs(tmp_path, 30, apply=True, now=now)
    assert len(removed) == 1
    assert not (tmp_path / "old.docx").exists()


def test_backup_db_keeps_newest(tmp_path: Path) -> None:
    db = tmp_path / "bidagent.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE bid_fingerprint (fingerprint TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO bid_fingerprint VALUES ('a')")
    conn.commit()
    conn.close()

    bdir = tmp_path / "backups"
    base = datetime(2026, 12, 1, 10, 0, 0)
    for i in range(3):
        saved = hk.backup_db(db, bdir, keep=2, now=base + timedelta(days=i))
        assert saved is not None and saved.exists()
    left = sorted(p.name for p in bdir.glob("bidagent-*.db"))
    assert len(left) == 2 and left[-1].startswith("bidagent-20261203")

    copy = sqlite3.connect(bdir / left[-1])
    assert copy.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()[0] == 1
    copy.close()


def test_backup_db_missing_returns_none(tmp_path: Path) -> None:
    assert hk.backup_db(tmp_path / "nope.db", tmp_path / "backups") is None