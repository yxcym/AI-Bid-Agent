# -*- coding: utf-8 -*-
"""改版号：一处改完，对外说法的落点跟着走。

只动三样东西，历史记录（docs/开发日志.md 等）一律不碰：
    1. app/__init__.py 的 __version__（唯一来源）
    2. README.md / release/离线包说明.md 里的 v{旧版} 字样
    3. 提醒还需要手工做的两步（重命名离线包附件、重打 exe）

用法：
    python scripts/bump_version.py 1.4.1
    python scripts/bump_version.py 1.4.1 --dry-run   # 只看会改什么
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT_FILES = ["README.md", "release/离线包说明.md"]


def current_version() -> str:
    text = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("读不到 app/__init__.py 里的 __version__")
    return match.group(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="改版号并同步对外文档")
    parser.add_argument("version", help="新版本号，如 1.4.1（不要带 v）")
    parser.add_argument("--dry-run", action="store_true", help="只打印改动，不落盘")
    args = parser.parse_args(argv)

    new = args.version.lstrip("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", new):
        raise SystemExit(f"版本号要写成 x.y.z，收到：{args.version}")

    old = current_version()
    if old == new:
        print(f"已经是 v{new}，无需改动")
        return 0

    print(f"v{old} -> v{new}")

    init = ROOT / "app" / "__init__.py"
    text = init.read_text(encoding="utf-8")
    text_new = re.sub(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{new}"', text, count=1)
    if not args.dry_run:
        init.write_text(text_new, encoding="utf-8")
    print(f"  app/__init__.py: __version__ = {new}")

    for rel in TEXT_FILES:
        path = ROOT / rel
        if not path.exists():
            print(f"  {rel}: 不存在，跳过")
            continue
        text = path.read_text(encoding="utf-8")
        hits = text.count(f"v{old}")
        if not args.dry_run and hits:
            path.write_text(text.replace(f"v{old}", f"v{new}"), encoding="utf-8")
        print(f"  {rel}: 替换 v{old} -> v{new} 共 {hits} 处")

    print("\n还要手工做两步（脚本不替你做，因为它们会动大文件/触发外部上传）：")
    print(f"  1. release/ 里的离线包按新名重命名：ai-bid-agent-images-v{new}.tar.gz、frontend-dist-v{new}.tar.gz")
    print("  2. 重打 exe（scripts/build_exe.ps1），发 tag 与 Release 前先跑 python scripts/check_version.py --ref refs/tags/v" + new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
