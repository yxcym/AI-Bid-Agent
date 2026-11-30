# -*- coding: utf-8 -*-
"""版号一致性校验：`app/__init__.py` 是唯一来源，README/离线包说明与 tag 都必须跟得上。

为什么需要它：exe、镜像包、dist 包三个附件各自由不同脚本产出，版号过去靠人肉改、
人肉核对；漏改一次就会出现「tag 是 v1.4.1、health 报 1.4.0、附件名还是 v1.4.0」。
CI 在推 tag 时跑这一条，把人工核对换成机器判定。

用法：
    python scripts/check_version.py                  # 只查文件之间是否自洽
    python scripts/check_version.py --ref refs/tags/v1.4.1   # 额外核对 tag
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 这些文件里必须出现当前版号（带 v 前缀）——它们是对外说法的落点
PLACES = {
    "README.md": ["frontend-dist-v{ver}.tar.gz"],
    "release/离线包说明.md": ["ai-bid-agent-images-v{ver}.tar.gz", "frontend-dist-v{ver}.tar.gz"],
}


def read_version() -> str:
    text = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("读不到 app/__init__.py 里的 __version__")
    return match.group(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校版号是否自洽")
    parser.add_argument("--ref", default="", help="git ref，如 refs/tags/v1.4.1；传了就额外核对 tag")
    args = parser.parse_args(argv)

    version = read_version()
    problems: list[str] = []

    for rel, patterns in PLACES.items():
        path = ROOT / rel
        if not path.exists():
            problems.append(f"{rel} 不存在")
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            want = pattern.format(ver=version)
            if want not in text:
                problems.append(f"{rel} 里没有 `{want}`（版号应为 {version}）")

    if args.ref:
        ref_version = args.ref.rsplit("/", 1)[-1].lstrip("v")
        if ref_version != version:
            problems.append(f"tag 是 v{ref_version}，但 app/__init__.py 是 {version}")

    if problems:
        print("版号不一致：")
        for item in problems:
            print(f"  - {item}")
        return 1

    print(f"版号一致：v{version}" + (f"，tag 也对得上（{args.ref}）" if args.ref else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
