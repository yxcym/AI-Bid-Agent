# -*- coding: utf-8 -*-
"""数据生命周期维护：输出文档按天清理、SQLite 主库备份。

三样东西各有一条明确规则（README「数据与留存」一节同步写明）：
  - output/*.docx  —— 默认保留 30 天，超出由本脚本列出；加 --apply 才真删（默认只列不删）；
  - data/bidagent.db —— 用 sqlite3 的在线备份接口做一致性快照，默认留最近 7 份；
  - bid_fingerprint —— 不自动清理。每条几十字节、293 条约 20KB；它是「这条公告推没推过」的账本，
    删掉的代价是把旧公告当新增再推一遍。真要清，界面「指纹库」已有清空按钮。

用法：
    python scripts/housekeeping.py                      # 只体检：列超期文档、看库大小
    python scripts/housekeeping.py --backup             # 备份一份主库到 data/backups/
    python scripts/housekeeping.py --output-days 30 --apply   # 真删超过 30 天的输出文档
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "bidagent.db"
DEFAULT_OUTPUT = ROOT / "output"
DEFAULT_BACKUP_DIR = ROOT / "data" / "backups"
DEFAULT_OUTPUT_DAYS = 30
DEFAULT_KEEP_BACKUPS = 7
DOC_SUFFIXES = (".docx",)


def stale_docs(output_dir: Path, days: int, now: datetime | None = None) -> list[Path]:
    """输出目录里修改时间早于 now - days 的 .docx，按修改时间从旧到新。"""
    if not output_dir.exists() or days <= 0:
        return []
    cutoff = (now or datetime.now()) - timedelta(days=days)
    rows = [
        p
        for p in output_dir.iterdir()
        if p.is_file() and p.suffix.lower() in DOC_SUFFIXES and datetime.fromtimestamp(p.stat().st_mtime) < cutoff
    ]
    return sorted(rows, key=lambda p: p.stat().st_mtime)


def remove_stale_docs(output_dir: Path, days: int, apply: bool, now: datetime | None = None) -> list[Path]:
    """列出（apply=False）或删除（apply=True）超期文档，返回涉及的路径。"""
    targets = stale_docs(output_dir, days, now)
    if apply:
        for p in targets:
            p.unlink(missing_ok=True)
    return targets


def backup_db(db_path: Path, backup_dir: Path, keep: int = DEFAULT_KEEP_BACKUPS,
              now: datetime | None = None) -> Path | None:
    """把 SQLite 主库在线备份成 data/backups/bidagent-YYYYmmdd-HHMMSS.db，只留最近 keep 份。"""
    if not db_path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"bidagent-{stamp}.db"
    with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    if keep > 0:
        old = sorted(backup_dir.glob("bidagent-*.db"))[:-keep]
        for p in old:
            p.unlink(missing_ok=True)
    return target


def fingerprint_count(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()
        return int(row[0]) if row else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="数据生命周期维护：输出文档清理 / 主库备份")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 主库路径")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT), help="输出文档目录")
    parser.add_argument("--output-days", type=int, default=DEFAULT_OUTPUT_DAYS, help="输出文档保留天数（默认 30）")
    parser.add_argument("--apply", action="store_true", help="真的删除；不加只列出候选")
    parser.add_argument("--backup", action="store_true", help="备份主库到 data/backups/")
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR), help="备份目录")
    parser.add_argument("--keep-backups", type=int, default=DEFAULT_KEEP_BACKUPS, help="最多保留几份备份")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    output_dir = Path(args.output_dir)

    print(f"主库: {db_path}（{'不存在' if not db_path.exists() else str(db_path.stat().st_size) + ' 字节'}）")
    print(f"指纹: {fingerprint_count(db_path)} 条（不自动清理）")

    if args.backup:
        saved = backup_db(db_path, Path(args.backup_dir), args.keep_backups)
        print(f"备份: {saved if saved else '主库不存在，跳过'}")

    targets = remove_stale_docs(output_dir, args.output_days, args.apply)
    verb = "已删除" if args.apply else "待清理（加 --apply 才删）"
    print(f"输出文档: 超过 {args.output_days} 天的 {len(targets)} 份 {verb}")
    for p in targets:
        print(f"  - {p.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())