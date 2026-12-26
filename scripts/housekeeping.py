# -*- coding: utf-8 -*-
"""数据生命周期维护：输出文档按天清理、SQLite 主库备份。

四样东西各有一条明确规则（README「数据与留存」一节同步写明）：
  - output/*.docx  —— 默认保留 30 天，超出由本脚本列出；加 --apply 才真删（默认只列不删）；
  - data/bidagent.db —— 用 sqlite3 的在线备份接口做一致性快照，默认留最近 7 份；
  - deadline_reminder_log / 无快照 run_history —— 默认分别保留 90 天 / 180 天，默认只报告行数，
    加 --apply 才删超期行（days<=0 关闭对应项）；删除后近 7 天提醒去重完全不受影响；
  - bid_fingerprint —— 永不自动清理。它是「这条公告推没推过」的账本，
    删掉的代价是把旧公告当新增再推一遍。真要清，界面「指纹库」已有清空按钮。

用法：
    python scripts/housekeeping.py                      # 只体检：列超期文档、超期账本行数、看库大小
    python scripts/housekeeping.py --backup             # 备份一份主库到 data/backups/
    python scripts/housekeeping.py --output-days 30 --apply   # 真删超期文档 + 超期账本行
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
DEFAULT_REMINDER_DAYS = 90
DEFAULT_HISTORY_DAYS = 180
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
        if not _table_exists(conn, "bid_fingerprint"):
            return 0
        row = conn.execute("SELECT COUNT(1) FROM bid_fingerprint").fetchone()
        return int(row[0]) if row else 0


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def ledger_candidates(
    db_path: Path,
    reminder_days: int = DEFAULT_REMINDER_DAYS,
    history_days: int = DEFAULT_HISTORY_DAYS,
    now: datetime | None = None,
) -> dict[str, int]:
    """只读统计两张日志类小表里超过保留期、可安全清理的行数（不碰指纹表）。

    - deadline_reminder_log：sent_date（YYYY-MM-DD）早于 now - reminder_days 的行；
      超期档位远超最长提前天数 30 天，删除不影响近 7 天及未来去重。
    - run_history：ts 早于 now - history_days **且** result_json IS NULL 的纯计数行；
      带快照行一律保留（最近 100 轮回看能力不动），无快照计数行留 180 天足够画趋势。
    """
    out = {"reminder_stale": 0, "history_stale": 0}
    if not db_path.exists() or (reminder_days <= 0 and history_days <= 0):
        return out
    base = now or datetime.now()
    with closing(sqlite3.connect(db_path)) as conn:
        if reminder_days > 0 and _table_exists(conn, "deadline_reminder_log"):
            cutoff_d = (base - timedelta(days=reminder_days)).date().isoformat()
            out["reminder_stale"] = int(
                conn.execute("SELECT COUNT(1) FROM deadline_reminder_log WHERE sent_date < ?", (cutoff_d,)).fetchone()[0]
            )
        if history_days > 0 and _table_exists(conn, "run_history"):
            cutoff_ts = (base - timedelta(days=history_days)).isoformat(timespec="seconds")
            out["history_stale"] = int(
                conn.execute(
                    "SELECT COUNT(1) FROM run_history WHERE ts < ? AND result_json IS NULL", (cutoff_ts,)
                ).fetchone()[0]
            )
    return out


def cleanup_ledger(
    db_path: Path,
    reminder_days: int = DEFAULT_REMINDER_DAYS,
    history_days: int = DEFAULT_HISTORY_DAYS,
    apply: bool = False,
    now: datetime | None = None,
) -> dict[str, int]:
    """默认只报告行数（apply=False）；apply=True 时在同一事务里只删超期目标行。"""
    cand = ledger_candidates(db_path, reminder_days, history_days, now)
    deleted = {"reminder_deleted": 0, "history_deleted": 0}
    if not apply or not db_path.exists():
        return {**cand, **deleted}
    base = now or datetime.now()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        if reminder_days > 0 and _table_exists(conn, "deadline_reminder_log"):
            cutoff_d = (base - timedelta(days=reminder_days)).date().isoformat()
            deleted["reminder_deleted"] = int(
                conn.execute("DELETE FROM deadline_reminder_log WHERE sent_date < ?", (cutoff_d,)).rowcount
            )
        if history_days > 0 and _table_exists(conn, "run_history"):
            cutoff_ts = (base - timedelta(days=history_days)).isoformat(timespec="seconds")
            deleted["history_deleted"] = int(
                conn.execute(
                    "DELETE FROM run_history WHERE ts < ? AND result_json IS NULL", (cutoff_ts,)
                ).rowcount
            )
    return {**cand, **deleted}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="数据生命周期维护：输出文档与账本清理 / 主库备份")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 主库路径")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT), help="输出文档目录")
    parser.add_argument("--output-days", type=int, default=DEFAULT_OUTPUT_DAYS, help="输出文档保留天数（默认 30）")
    parser.add_argument("--reminder-days", type=int, default=DEFAULT_REMINDER_DAYS,
                        help="截止提醒去重账本保留天数（默认 90，<=0 不清理）")
    parser.add_argument("--history-days", type=int, default=DEFAULT_HISTORY_DAYS,
                        help="无快照运行历史计数行保留天数（默认 180，<=0 不清理）")
    parser.add_argument("--apply", action="store_true", help="真的删除；不加只列出候选")
    parser.add_argument("--backup", action="store_true", help="备份主库到 data/backups/")
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR), help="备份目录")
    parser.add_argument("--keep-backups", type=int, default=DEFAULT_KEEP_BACKUPS, help="最多保留几份备份")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    output_dir = Path(args.output_dir)

    print(f"主库: {db_path}（{'不存在' if not db_path.exists() else str(db_path.stat().st_size) + ' 字节'}）")
    fp_before = fingerprint_count(db_path)
    print(f"指纹: {fp_before} 条（永不自动清理）")

    if args.backup:
        saved = backup_db(db_path, Path(args.backup_dir), args.keep_backups)
        print(f"备份: {saved if saved else '主库不存在，跳过'}")

    targets = remove_stale_docs(output_dir, args.output_days, args.apply)
    verb = "已删除" if args.apply else "待清理（加 --apply 才删）"
    print(f"输出文档: 超过 {args.output_days} 天的 {len(targets)} 份 {verb}")
    for p in targets:
        print(f"  - {p.name}")

    stats = cleanup_ledger(db_path, args.reminder_days, args.history_days, args.apply)
    r_verb = "已删除" if args.apply else "待清理（加 --apply 才删）"
    r_desc = f"超过 {args.reminder_days} 天" if args.reminder_days > 0 else "已关闭清理（--reminder-days<=0）"
    h_desc = f"超过 {args.history_days} 天且无快照" if args.history_days > 0 else "已关闭清理（--history-days<=0）"
    print(f"提醒账本: {r_desc}的行 {stats['reminder_stale']} 条 {r_verb}" + (f"（删 {stats['reminder_deleted']}）" if args.apply else ""))
    print(f"历史计数: {h_desc}的行 {stats['history_stale']} 条 {r_verb}" + (f"（删 {stats['history_deleted']}）" if args.apply else ""))
    fp_after = fingerprint_count(db_path)
    print(f"清理后指纹: {fp_after} 条（变化 {fp_after - fp_before:+d}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())