"""把现成制品打成「评委能直接拿走的离线包」。

快速体验包（默认）：单文件 exe + 开箱预设配置 + 一页说明 + 报错对照 + 自检脚本。
完整离线包（--with-docker）：再叠加容器镜像与前端产物，给"没有外网、但有 Docker"的机器用。

用法：
    python scripts/make_offline_bundle.py                     # 只打快速体验包
    python scripts/make_offline_bundle.py --with-docker       # 连完整离线包一起打
    python scripts/make_offline_bundle.py --neutral-name 招投标信息聚合工具
    python scripts/make_offline_bundle.py --check             # 只做前置检查，不打包

约定：
    * 只出 zip（计设只收 zip/rar，7z 判违规），名字默认带版本号；
    * --neutral-name 用于网盘分享场景：替换掉包名里的项目名，避免触发"文件名含作品名"的判定；
    * exe 已经内嵌了 config.offline.yaml，包内再放一份是让人看得见、改得动。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_EXE = ROOT / "dist" / "AI-Bid-Agent.exe"
OFFLINE_CFG = ROOT / "config" / "config.offline.yaml"
SECRETS_EXAMPLE = ROOT / "config" / "secrets.yaml.example"
QUICK_DIR = ROOT / "deploy" / "quickstart"
DOC_GUIDE = ROOT / "docs" / "评委版使用说明.md"
DOC_FAQ = ROOT / "docs" / "常见问题与报错对照.md"
RELEASE_DIR = ROOT / "release"

STORE_SUFFIX = {".exe", ".gz", ".zip", ".7z", ".rar", ".docx", ".whl"}
# 需要补 UTF-8 BOM 再进包的文件（Windows PowerShell 5.1 只认带 BOM 的 UTF-8 中文）
BOM_FILES = {"check.ps1"}


def read_version() -> str:
    text = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("app/__init__.py 里找不到 __version__")
    return m.group(1)


# ---------------------------------------------------------------- Markdown -> 纯文本


def display_width(text: str) -> int:
    """下划线的长度按显示宽度算：中文与全角标点占两格，否则在记事本里会短一截。"""
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def md_to_txt(md: str) -> str:
    """把 README 风格的 md 摊成记事本能读的纯文本：标题去井号、表格拆成「字段：值」、去加粗反引号。"""
    lines: list[str] = []
    header: list[str] | None = None
    for raw in md.splitlines():
        line = raw.rstrip()
        stripped = line.strip()

        if not stripped:
            lines.append("")
            continue

        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(c and set(c) <= set("-: ") for c in cells):
                continue  # 表头分隔行
            if header is None:
                header = cells
                continue
            parts = [f"{h}：{v}" for h, v in zip(header, cells) if v]
            lines.append("  · " + "；".join(parts))
            continue
        header = None

        m = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if m:
            title = m.group(2)
            title = re.sub(r"\*\*(.+?)\*\*", r"\1", title)
            lines.append("")
            lines.append(title)
            lines.append(("=" if len(m.group(1)) == 1 else "-") * max(4, display_width(title)))
            lines.append("")
            continue

        out = stripped
        out = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1（\2）", out)
        out = re.sub(r"\*\*(.+?)\*\*", r"\1", out)
        out = re.sub(r"`(.+?)`", r"\1", out)
        if out.startswith("- "):
            out = "  · " + out[2:]
        lines.append(out)

    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
    return text.replace("\n", "\r\n")


# ---------------------------------------------------------------- 素材


def quickstart_files(version: str) -> list[tuple[Path, str]]:
    """返回 (源文件, 包内相对路径)。包内路径用中文名，评委看得懂。"""
    guide_txt = RELEASE_DIR / f"_tmp_guide_{version}.txt"
    faq_txt = RELEASE_DIR / f"_tmp_faq_{version}.txt"
    guide_txt.write_text(md_to_txt(DOC_GUIDE.read_text(encoding="utf-8")), encoding="utf-8", newline="")
    faq_txt.write_text(md_to_txt(DOC_FAQ.read_text(encoding="utf-8")), encoding="utf-8", newline="")

    return [
        (DIST_EXE, "AI-Bid-Agent.exe"),
        (OFFLINE_CFG, "config/config.yaml"),
        (SECRETS_EXAMPLE, "config/secrets.yaml.example"),
        (guide_txt, "使用说明.txt"),
        (faq_txt, "常见问题与报错对照.txt"),
        (QUICK_DIR / "诊断.bat", "诊断.bat"),
        (QUICK_DIR / "check.ps1", "check.ps1"),
    ]


def docker_extra(version: str) -> list[tuple[Path, str]]:
    images = RELEASE_DIR / f"ai-bid-agent-images-v{version}.tar.gz"
    front = RELEASE_DIR / f"frontend-dist-v{version}.tar.gz"
    offline_doc = RELEASE_DIR / "离线包说明.md"
    return [
        (images, f"images/{images.name}"),
        (front, f"images/{front.name}"),
        (offline_doc, "离线包说明.md"),
    ]


# ---------------------------------------------------------------- 打包


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def materialize(target: Path, files: list[tuple[Path, str]]) -> None:
    """把素材拷进目录版：check.ps1 补 UTF-8 BOM（Windows PowerShell 5.1 认 BOM 才认中文），其余原样。
    最后写 SHA256SUMS.txt，清单不含自身。"""
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    for src, arc in files:
        dst = target / arc
        dst.parent.mkdir(parents=True, exist_ok=True)
        if arc in BOM_FILES:
            # utf-8-sig 会先剥掉源文件已有的 BOM 再补一个，保证幂等、绝不叠成双 BOM
            dst.write_bytes(b"\xef\xbb\xbf" + src.read_text(encoding="utf-8-sig").encode("utf-8"))
        else:
            shutil.copyfile(src, dst)
    entries = sorted(files, key=lambda x: x[1])
    sums = "\n".join(f"{sha256_of(target / arc)}  {arc}" for _, arc in entries) + "\n"
    (target / "SHA256SUMS.txt").write_text(sums, encoding="utf-8", newline="\n")


def write_zip(out: Path, target: Path, files: list[tuple[Path, str]]) -> None:
    """从目录版取文件打包（保证 BOM 等改写后的字节进包）：exe 与已压缩制品走存储，文本走 deflate。"""
    if out.exists():
        out.unlink()
    arcs = [arc for _, arc in files] + ["SHA256SUMS.txt"]
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for arc in arcs:
            src = target / arc
            ctype = zipfile.ZIP_STORED if src.suffix.lower() in STORE_SUFFIX else zipfile.ZIP_DEFLATED
            zf.write(src, arc, compress_type=ctype)


def verify_zip(path: Path) -> int:
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad:
            raise SystemExit(f"压缩包校验失败：{bad}")
        names = zf.namelist()
    print(f"  压缩包校验通过：{len(names)} 个文件")
    for n in names:
        print(f"    - {n}")
    return len(names)


def check_prereq(with_docker: bool, files: list[tuple[Path, str]]) -> None:
    problems: list[str] = []
    for src, arc in files:
        if not src.is_file():
            problems.append(f"缺少素材 {src}（包内要放成 {arc}）")
    if problems:
        raise SystemExit("前置检查未通过：\n  " + "\n  ".join(problems))


def main() -> None:
    ap = argparse.ArgumentParser(description="打评委版离线包")
    ap.add_argument("--with-docker", action="store_true", help="连完整离线包（镜像 + 前端产物）一起打")
    ap.add_argument("--neutral-name", default="", help="替换包名里的项目名，用于网盘分享避免命中作品名判定")
    ap.add_argument("--check", action="store_true", help="只做前置检查，不打包")
    ap.add_argument("--skip-dir", action="store_true", help="只出 zip，不保留解包目录")
    args = ap.parse_args()

    version = read_version()
    print(f"版本：{version}")

    files = quickstart_files(version)
    check_prereq(args.with_docker, files)
    if args.with_docker:
        extra = docker_extra(version)
        missing = [str(s) for s, _ in extra if not s.is_file()]
        if missing:
            raise SystemExit("声明了 --with-docker，但这些文件不存在：\n  " + "\n  ".join(missing))
    else:
        extra = []

    total = sum(s.stat().st_size for s, _ in files + extra)
    print(f"素材合计：{total / (1 << 20):.1f} MB（{len(files) + len(extra)} 个文件）")
    if args.check:
        print("检查通过，未打包。")
        return

    stem = args.neutral_name or "AI-Bid-Agent"

    # ---- 快速体验包
    q_dir = RELEASE_DIR / f"quickstart-v{version}"
    materialize(q_dir, files)
    q_zip = RELEASE_DIR / f"{stem}-{version}-quickstart.zip"
    write_zip(q_zip, q_dir, files)
    print(f"\n快速体验包：{q_zip}（{q_zip.stat().st_size / (1 << 20):.1f} MB）")
    verify_zip(q_zip)
    if args.skip_dir:
        shutil.rmtree(q_dir)
    else:
        print(f"  解包目录：{q_dir}")

    # ---- 完整离线包
    if extra:
        f_dir = RELEASE_DIR / f"full-offline-v{version}"
        full_files = files + extra
        materialize(f_dir, full_files)
        f_zip = RELEASE_DIR / f"{stem}-{version}-full-offline.zip"
        write_zip(f_zip, f_dir, full_files)
        print(f"\n完整离线包：{f_zip}（{f_zip.stat().st_size / (1 << 20):.1f} MB）")
        verify_zip(f_zip)
        if args.skip_dir:
            shutil.rmtree(f_dir)
        else:
            print(f"  解包目录：{f_dir}")

    # ---- 临时文件清理
    for tmp in RELEASE_DIR.glob("_tmp_*.txt"):
        tmp.unlink()

    print("\n提示：网盘分享场景加 --neutral-name，避免包名里出现项目名。")


if __name__ == "__main__":
    sys.exit(main())
