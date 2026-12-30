# -*- coding: utf-8 -*-
"""4C 提交包生成：把源码树打成符合网盘规范的 zip，并把「不该带的东西」变成机器判定。

为什么要脚本化：4C 明确要求「-02素材与源码」剔除 .git/.venv/node_modules/data/secrets，
且网盘只认 zip/rar、外层文件名不得出现作品中文名。人肉打包十次，漏一次就可能是密钥、
真实邮箱或 600MB 的镜像包。这里把排除清单、密钥扫描、命名规则、SHA-256 固化成一条命令。

用法：
    python scripts/build_4c_package.py --work-id 2026123456
    python scripts/build_4c_package.py --work-id 2026123456 --dry-run
    python scripts/build_4c_package.py --work-id 2026123456 --out D:\\某目录 --force

退出码：0 成功；1 参数/命名问题；2 合规扫描不通过；3 产物超限。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 目录级排除：版本库、虚拟环境、依赖、运行产物、构建产物、发布产物
EXCLUDE_DIRS = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".pytest_tmp", ".mypy_cache",
    ".ruff_cache", "node_modules", "data", "output", "logs", "dist", "build",
    "release", "frontend/dist", "frontend/node_modules", "deploy/certs",
}

# 文件级排除：产物、密钥、备份、压缩包（只进 release，不进源码包）
EXCLUDE_FILE_PATTERNS = [
    "*.pyc", "*.pyo", "*.log", "*.db", "*.sqlite", "*.sqlite3",
    "*.tar", "*.tar.gz", "*.tgz", "*.zip", "*.7z", "*.exe", "*.msi",
    "*.bak", "*.orig", "*.rej", "*.pem", "*.key", "*.p12", "*.pfx",
    "secrets.yaml", "secrets.yaml.bak", "*-secrets.yaml", "company_profile.yaml",
    "htpasswd", ".env", ".env.*",
]

# 单文件与整包体积上限：超过就说明混进了镜像/视频/模型，直接拦
MAX_SINGLE_FILE = 100 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
WARN_TOTAL = 300 * 1024 * 1024

# 私钥与常见令牌：出现在任何文本文件里都算事故
SECRET_PATTERNS = [
    ("私钥", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS AccessKey", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Token", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
    ("模型 API Key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
]

# 明文口令只扫配置与部署目录：测试里的 password="secret" 是假值，不算事故
ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api_key|apikey|authorization)\b\s*[:=]\s*[\"']?([^\s\"'#]{6,})"
)
ASSIGN_ALLOW_PREFIX = ("your", "<", "${", "***", "example", "请", "你", "填", "change", "xxx")

# 个人邮箱只扫代码与配置：测试用例里的假地址不算泄露；占位账号（xxx@、a@）放行
PERSONAL_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@(?:163|126|qq|foxmail|gmail|outlook|hotmail|sina|sohu)\.com"
)
EMAIL_ALLOW_LOCAL = {
    "a", "b", "test", "example", "your", "yourname", "someone", "user", "demo",
    "abc", "zhangsan", "lisi", "foo", "bar", "name", "mail",
}
SCAN_EXCLUDE_DIRS = ("tests",)

MANIFEST_NAME = "SOURCE_MANIFEST.txt"


class PackageError(RuntimeError):
    """打包失败：消息直接给人看，不裹技术栈。"""


@dataclass
class CollectResult:
    files: list[Path]
    total_bytes: int
    skipped_dirs: list[str] = field(default_factory=list)
    skipped_files: int = 0


def _is_excluded_file(name: str) -> bool:
    lower = name.lower()
    for pattern in EXCLUDE_FILE_PATTERNS:
        if Path(lower).match(pattern):
            return True
    return False


def collect_files(root: Path = ROOT) -> CollectResult:
    """遍历源码树，返回可入包的文件（相对路径），并记录跳过的顶层目录。"""
    root = root.resolve()
    files: list[Path] = []
    total = 0
    skipped_dirs: list[str] = []
    skipped_files = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        keep: list[str] = []
        for name in dirnames:
            rel = (rel_dir / name).as_posix()
            if rel in EXCLUDE_DIRS or name in EXCLUDE_DIRS:
                if rel_dir == Path("."):
                    skipped_dirs.append(name)
                continue
            keep.append(name)
        dirnames[:] = sorted(keep)
        for name in sorted(filenames):
            if _is_excluded_file(name):
                skipped_files += 1
                continue
            full = Path(dirpath) / name
            if full.is_symlink() or not full.is_file():
                skipped_files += 1
                continue
            files.append(full.relative_to(root))
            total += full.stat().st_size
    return CollectResult(files=files, total_bytes=total, skipped_dirs=skipped_dirs, skipped_files=skipped_files)


def _read_text(path: Path) -> str | None:
    if path.stat().st_size > 2 * 1024 * 1024:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def _mask(value: str) -> str:
    return value[:2] + "***" if len(value) > 2 else "***"


def _is_placeholder_email(addr: str) -> bool:
    local = addr.split("@", 1)[0].lower()
    if local in EMAIL_ALLOW_LOCAL:
        return True
    return bool(local) and set(local) == {"x"}


def scan_secrets(root: Path, files: list[Path]) -> list[str]:
    """返回发现的问题列表；空列表代表通过。问题只描述位置和类别，不回显密钥本身。"""
    problems: list[str] = []
    root = root.resolve()
    for rel in files:
        full = root / rel
        text = _read_text(full)
        if text is None:
            continue
        rel_posix = rel.as_posix()
        in_sensitive_dir = rel_posix.startswith(("config/", "deploy/"))
        skip_email = rel_posix.startswith(SCAN_EXCLUDE_DIRS)
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                match = pattern.search(line)
                if match:
                    problems.append(f"{rel_posix}:{lineno} 命中{label}（{_mask(match.group(0))}）")
            if in_sensitive_dir:
                match = ASSIGN_RE.search(line)
                if match:
                    value = match.group(2).strip()
                    if not value.lower().startswith(ASSIGN_ALLOW_PREFIX):
                        problems.append(f"{rel_posix}:{lineno} 疑似明文口令/令牌（{match.group(1)}）")
            if not skip_email:
                for email_match in PERSONAL_EMAIL_RE.finditer(line):
                    addr = email_match.group(0)
                    if not _is_placeholder_email(addr):
                        problems.append(f"{rel_posix}:{lineno} 出现个人邮箱（{_mask(addr)}）")
    return problems


def validate_work_id(work_id: str) -> str:
    work_id = (work_id or "").strip()
    if not work_id:
        return ""
    if not re.fullmatch(r"\d{4,20}", work_id):
        raise PackageError(f"作品编号只能是 4–20 位数字（拿到的是「{work_id}」）；正式提交前向学校要编号")
    return work_id


def zip_name(work_id: str) -> str:
    prefix = work_id or "未编号"
    return f"{prefix}-02素材与源码.zip"


def build_manifest(work_id: str, result: CollectResult, problems: list[str]) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "AI-Bid-Agent 4C 参赛源码包说明（脚本自动生成）",
        f"作品编号：{work_id or '未编号（正式提交前必须替换）'}",
        f"生成时间：{stamp}",
        f"文件数：{len(result.files)}",
        f"压缩前大小：{result.total_bytes / 1024 / 1024:.2f} MB",
        "",
        "已剔除：.git / .venv / node_modules / data / output / release / dist / build /",
        "        config/secrets.yaml / *.db / *.tar.gz / *.zip / *.exe / *.pem / .env",
        "合规扫描：私钥、云令牌、明文口令（config、deploy 目录）、个人邮箱（非 tests 目录）",
        f"扫描结论：{'通过' if not problems else '不通过（见构建输出）'}",
        "",
        "第三方组件：以仓库 requirements.txt 与 frontend/package.json 为准；",
        "          本文件不替代报名系统的《开源代码与组件使用情况说明》。",
        "AI 工具：本包不内嵌任何模型密钥；实际使用的模型与工具按报名系统要求如实勾选。",
        "",
        "注意：本包为源码与素材，不含 .git 历史；原创时间以学校报名材料与开发日志为准。",
    ]
    return "\n".join(lines) + "\n"


def build_package(
    work_id: str,
    out_dir: Path,
    *,
    root: Path = ROOT,
    force: bool = False,
    dry_run: bool = False,
    print_fn=print,
) -> Path | None:
    """执行收集→扫描→（可选）打包，返回 zip 路径；dry-run 返回 None。"""
    root = root.resolve()
    work_id = validate_work_id(work_id)
    result = collect_files(root)
    if not result.files:
        raise PackageError(f"源码树里没收集到文件：{root}")

    biggest = max(result.files, key=lambda rel: (root / rel).stat().st_size)
    biggest_size = (root / biggest).stat().st_size
    if biggest_size > MAX_SINGLE_FILE:
        raise PackageError(f"单个文件超过 100MB：{biggest.as_posix()}（{biggest_size / 1024 / 1024:.1f} MB），不应进源码包")
    if result.total_bytes > MAX_TOTAL:
        raise PackageError(f"整包超过 1GB：{result.total_bytes / 1024 / 1024:.1f} MB，先清理大文件")

    problems = scan_secrets(root, result.files)
    if problems:
        print_fn("合规扫描不通过：")
        for item in problems:
            print_fn(f"  - {item}")
        raise PackageError("请先处理上述问题，再重新打包（不会生成 zip）")

    print_fn(f"收集文件 {len(result.files)} 个，压缩前 {result.total_bytes / 1024 / 1024:.2f} MB")
    if result.skipped_dirs:
        print_fn(f"已跳过目录：{', '.join(result.skipped_dirs)}")
    if result.skipped_files:
        print_fn(f"已跳过文件：{result.skipped_files} 个（缓存/产物/密钥类）")
    if result.total_bytes > WARN_TOTAL:
        print_fn(f"提醒：整包超过 300MB（{result.total_bytes / 1024 / 1024:.1f} MB），核对是否混入构建产物")

    if dry_run:
        by_top: dict[str, list[int]] = {}
        for rel in result.files:
            top = rel.parts[0] if len(rel.parts) > 1 else "(根目录)"
            item = by_top.setdefault(top, [0, 0])
            item[0] += 1
            item[1] += (root / rel).stat().st_size
        print_fn("按顶层目录统计：")
        for top in sorted(by_top):
            count, size = by_top[top]
            print_fn(f"  {top:<24} {count:>4} 个  {size / 1024 / 1024:>8.2f} MB")
        print_fn(f"干跑通过，未生成 zip；正式文件名将是 {zip_name(work_id)}")
        return None

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / zip_name(work_id)
    if target.exists() and not force:
        raise PackageError(f"目标已存在：{target}；确认要覆盖就加 --force")

    manifest = build_manifest(work_id, result, problems)
    stamp = datetime.now().strftime("%Y%m%d")
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in result.files:
            # 固定时间戳，避免同一份源码每次打出来的哈希都不一样
            info = zipfile.ZipInfo(f"{rel.as_posix()}", date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, (root / rel).read_bytes())
        info = zipfile.ZipInfo(MANIFEST_NAME, date_time=(2026, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        zf.writestr(info, manifest)

    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    size = target.stat().st_size
    print_fn(f"已生成：{target}")
    print_fn(f"大小：{size / 1024 / 1024:.2f} MB（{size} B）")
    print_fn(f"SHA-256：{digest}")
    print_fn(f"打包日期标记：{stamp}（仅用于说明，zip 内时间戳已固定）")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 4C 参赛「-02素材与源码」zip")
    parser.add_argument("--work-id", default="", help="作品编号（4–20 位数字）；未拿到可留空，生成「未编号」包")
    parser.add_argument("--out", default=str(ROOT / "release" / "4c_package"), help="输出目录")
    parser.add_argument("--dry-run", action="store_true", help="只统计与扫描，不生成 zip")
    parser.add_argument("--force", action="store_true", help="允许覆盖同名 zip")
    args = parser.parse_args(argv)
    try:
        build_package(args.work_id, Path(args.out), dry_run=args.dry_run, force=args.force)
    except PackageError as exc:
        print(f"失败：{exc}")
        return 2 if "合规扫描" in str(exc) or "请先处理" in str(exc) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
