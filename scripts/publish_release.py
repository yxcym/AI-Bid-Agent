# -*- coding: utf-8 -*-
"""E3 发布附件与校验和幂等脚本：默认 dry-run，加 --apply 才真正改动远端 Release。

四附件：AI-Bid-Agent.exe、ai-bid-agent-images-vX.Y.Z.tar.gz、frontend-dist-vX.Y.Z.tar.gz、SHA256SUMS.txt。
三行校验和：上述三个实体附件各一行 `<sha256>  <filename>`，严格 LF 换行（不含 CR），末尾带换行。

幂等逻辑（由纯函数 build_plan 计算）：
  - 远端同名资产 digest 与本地 sha256 一致 → skip（跳过）；
  - 远端不存在 → upload；不一致 → replace（先删旧再传新）；
  - SHA256SUMS.txt 同样按内容哈希比对，已正确则跳过；
  - 所有实体附件与校验和就位后，最后才把 Release 的 draft 撤成 false。
  - exe 默认取草稿 Release 上已由 CI 挂好的 AI-Bid-Agent.exe（下载算哈希，不重传）；
    也可通过 --exe 指定本地 exe 参与比对/补传。

用法：
    python scripts/publish_release.py --tag v1.7.0          # dry-run：只打印计划变更清单
    python scripts/publish_release.py --tag v1.7.0 --apply  # 真上传/替换、生成三行 LF 校验和、撤草稿
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "yxcym/AI-Bid-Agent"
SUMS_NAME = "SHA256SUMS.txt"


def _read_token() -> str:
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if tok:
        return tok.strip()
    cred = subprocess.run(
        ["git", "credential", "fill"],
        input=b"protocol=https\nhost=github.com\n\n",
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    for line in cred.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("未取到 GitHub token：请设 GH_TOKEN 或先 git login 配置凭据")


def read_version() -> str:
    text = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("读不到 app/__init__.py 里的 __version__")
    return m.group(1)


def local_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_sums_bytes(items: list[tuple[str, str]]) -> bytes:
    """items 为 [(filename, sha256)]，返回严格 LF 的三行 ASCII bytes。"""
    text = "".join(f"{sha.lower()}  {name}\n" for name, sha in items)
    data = text.encode("ascii")
    if b"\r" in data:
        raise AssertionError("SHA256SUMS 不允许包含 CR")
    return data


def build_plan(
    assets: list[dict[str, Any]],
    local_files: dict[str, Path],
    *,
    remote_sha_overrides: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """纯函数幂等判定（不联网）：返回每个资产项的 action（upload/replace/skip）与哈希。"""
    by_name = {a["name"]: a for a in assets}
    overrides = remote_sha_overrides or {}
    plan: list[dict[str, Any]] = []
    # 固定四附件顺序：三个实体附件在前、SHA256SUMS.txt 在最后
    ordered_names = [n for n in local_files if n != SUMS_NAME] + ([SUMS_NAME] if SUMS_NAME in local_files else [])
    for name in ordered_names:
        lp = local_files[name]
        lsha = local_sha256(lp)
        asset = by_name.get(name)
        if asset is None:
            plan.append({"name": name, "action": "upload", "local_sha": lsha, "remote_sha": None,
                         "size": lp.stat().st_size, "asset_id": None})
            continue
        rsha = overrides[name] if name in overrides else _digest_hex(asset)
        if rsha == lsha:
            action = "skip"
        else:
            action = "replace"
        plan.append({"name": name, "action": action, "local_sha": lsha, "remote_sha": rsha,
                     "size": lp.stat().st_size, "asset_id": asset["id"]})
    return plan


def _digest_hex(asset: dict[str, Any]) -> str | None:
    digest = asset.get("digest") or ""
    if isinstance(digest, str) and digest.startswith("sha256:") and len(digest) == 71:
        return digest.split(":", 1)[1].lower()
    return None  # 老资产无 digest 时由调用方下载计算后走 overrides


class Publisher:
    def __init__(self, repo: str = DEFAULT_REPO) -> None:
        self.repo = repo
        self.client = httpx.Client(
            headers={
                "Authorization": f"Bearer {_read_token()}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "bid-agent-publish-release",
            },
            timeout=httpx.Timeout(60.0, read=1800.0, write=1800.0),
            follow_redirects=True,
        )

    def _api(self, method: str, path: str, *, retries: int = 3, **kw: Any) -> httpx.Response:
        url = path if path.startswith("http") else f"https://api.github.com/repos/{self.repo}{path}"
        last: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                resp = self.client.request(method, url, **kw)
                if resp.status_code == 429 or resp.status_code >= 500:
                    raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
                return resp
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last = exc
                if attempt < retries:
                    time.sleep(3 * (2 ** (attempt - 1)))
        raise SystemExit(f"API 请求失败（重试 {retries} 次）：{method} {url}\n{last}")

    def get_release(self, tag: str) -> dict[str, Any] | None:
        # GitHub REST 的 /releases/tags/{tag} 对 draft Release 返回 404；草稿只会出现在 /releases 列表里。
        # 因此先遍历列表端点按 tag_name 找（含草稿），找不到再回退 tag 端点。
        resp = self._api("GET", "/releases?per_page=100")
        resp.raise_for_status()
        for rel in resp.json():
            if rel.get("tag_name") == tag:
                return rel
        resp = self._api("GET", f"/releases/tags/{tag}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def download_asset_to(self, asset: dict[str, Any], dest: Path) -> Path:
        last: Exception | None = None
        for attempt in range(1, 4):
            try:
                with self.client.stream(
                    "GET", asset["url"], headers={"Accept": "application/octet-stream"}, timeout=1800.0
                ) as resp:
                    resp.raise_for_status()
                    with dest.open("wb") as f:
                        for chunk in resp.iter_bytes(1024 * 256):
                            f.write(chunk)
                return dest
            except httpx.HTTPError as exc:
                last = exc
                if attempt < 3:
                    time.sleep(3 * attempt)
        raise SystemExit(f"下载资产 {asset['name']} 失败（3 次）：{last}")

    def delete_asset(self, asset_id: int) -> None:
        self._api("DELETE", f"/releases/assets/{asset_id}")

    def upload_file(self, release_id: int, path: Path) -> None:
        url = f"https://uploads.github.com/repos/{self.repo}/releases/{release_id}/assets"
        last: Exception | None = None
        for attempt in range(1, 4):
            try:
                with path.open("rb") as fh:
                    resp = self.client.post(
                        url, params={"name": path.name},
                        headers={"Content-Type": "application/octet-stream"},
                        content=fh,
                    )
                if resp.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}: {resp.text[:200]}", request=resp.request, response=resp
                    )
                return
            except httpx.HTTPError as exc:
                last = exc
                if attempt < 3:
                    wait = 5 * attempt
                    print(f"  [上传重试 {attempt}/2] {path.name}：{exc}；{wait}s 后重试", flush=True)
                    time.sleep(wait)
        raise SystemExit(f"上传资产 {path.name} 失败（3 次）：{last}")

    def close(self) -> None:
        self.client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E3 幂等发布 Release 四附件与三行 LF 校验和（默认 dry-run）")
    parser.add_argument("--tag", required=True, help="版本 tag，如 v1.7.0")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--images", default="", help="镜像离线包路径（默认 release/ai-bid-agent-images-<tag>.tar.gz）")
    parser.add_argument("--frontend", default="", help="前端产物包路径（默认 release/frontend-dist-<tag>.tar.gz）")
    parser.add_argument("--exe", default="", help="本地 exe 路径（默认用草稿 Release 上 CI 已挂好的 exe）")
    parser.add_argument("--quickstart", action="store_true", help="把 release/AI-Bid-Agent-<版本>-quickstart.zip 也纳入四实体附件与 SHA256SUMS")
    parser.add_argument("--apply", action="store_true", help="真正执行上传/替换与撤草稿；不加只输出计划")
    args = parser.parse_args(argv)

    tag = args.tag if args.tag.startswith("v") else f"v{args.tag}"
    ver = tag.lstrip("v")
    if read_version() != ver:
        raise SystemExit(f"tag {tag} 与 app/__init__.py 版本 {read_version()} 不一致")

    images = Path(args.images) if args.images else ROOT / "release" / f"ai-bid-agent-images-{tag}.tar.gz"
    frontend = Path(args.frontend) if args.frontend else ROOT / "release" / f"frontend-dist-{tag}.tar.gz"
    for p in (images, frontend):
        if not p.is_file():
            raise SystemExit(f"本地附件不存在：{p}")

    local_exe: Path | None = Path(args.exe) if args.exe else None
    if local_exe is not None and not local_exe.is_file():
        raise SystemExit(f"指定的本地 exe 不存在：{local_exe}")

    pub = Publisher(args.repo)
    tmpdir_ctx = tempfile.TemporaryDirectory(prefix="pubrel_")
    tmpdir = Path(tmpdir_ctx.name)
    try:
        release = pub.get_release(tag)
        if release is None:
            if not args.apply:
                print(f"DRY-RUN：远端还没有 tag {tag} 的 Release（推 tag 后 CI 会自动创建草稿）。")
            raise SystemExit(f"远端 Release 不存在：{tag}。请先推 tag 并等 CI 生成草稿 Release")
        if release.get("draft") is not True and not args.apply:
            print(f"提示：远端 {tag} 当前不是草稿状态（draft={release.get('draft')}），若附件齐全将只做核对。")

        assets = release.get("assets", [])
        by_name = {a["name"]: a for a in assets}
        overrides: dict[str, str] = {}

        if local_exe is None:
            ci_exe = by_name.get("AI-Bid-Agent.exe")
            if ci_exe is None:
                raise SystemExit("草稿 Release 上还没有 CI 构建的 AI-Bid-Agent.exe，请等 tag CI 的 exe job 完成后再跑")
            local_exe = tmpdir / "AI-Bid-Agent.exe"
            print(f"下载 CI 构建的 exe 到临时目录以计算哈希（{ci_exe['size']} 字节）...", flush=True)
            pub.download_asset_to(ci_exe, local_exe)
            overrides["AI-Bid-Agent.exe"] = local_sha256(local_exe)

        # 先构造除 SHA256SUMS.txt 外的三行实体附件计划，补齐无 digest 的远端 sha
        body_files = {
            "AI-Bid-Agent.exe": local_exe,
            f"ai-bid-agent-images-{tag}.tar.gz": images,
            f"frontend-dist-{tag}.tar.gz": frontend,
        }
        if args.quickstart:
            qs = ROOT / "release" / f"AI-Bid-Agent-{ver}-quickstart.zip"
            if not qs.is_file():
                raise SystemExit(f"声明了 --quickstart，但本地离线包不存在：{qs}")
            body_files[qs.name] = qs
        for name, lp in body_files.items():
            asset = by_name.get(name)
            if asset is not None and _digest_hex(asset) is None and name not in overrides:
                tmp_dl = tmpdir / f"dl_{name}"
                pub.download_asset_to(asset, tmp_dl)
                overrides[name] = local_sha256(tmp_dl)

        body_plan = build_plan(assets, body_files, remote_sha_overrides=overrides)
        sums_bytes = build_sums_bytes([(item["name"], item["local_sha"]) for item in body_plan])
        sums_path = tmpdir / SUMS_NAME
        sums_path.write_bytes(sums_bytes)

        local_files = dict(body_files)
        local_files[SUMS_NAME] = sums_path
        plan = build_plan(assets, local_files, remote_sha_overrides=overrides)
        todo = [p for p in plan if p["action"] != "skip"]
        skipped = [p for p in plan if p["action"] == "skip"]

        print(f"\nRelease {tag}（draft={release.get('draft')}）计划清单：")
        label = {"skip": "跳过（已一致）", "upload": "上传（远端缺失）", "replace": "替换（哈希不同）"}
        for p in plan:
            print(f"  - {label[p['action']]}：{p['name']}  sha256={p['local_sha'][:16]}...  ({p['size']} 字节)")
        print(f"需上传/替换: {len(todo)} 个（跳过: {len(skipped)} 个）；校验和 SHA256SUMS.txt 为 LF {len(plan) - 1} 行")

        if not args.apply:
            print("\nDRY-RUN 结束：未改动远端与本地文件。确认后加 --apply 执行。")
            return 0

        # --apply：按实体附件 → SHA256SUMS.txt 顺序执行
        for p in plan:
            if p["action"] == "skip":
                continue
            if p["action"] == "replace" and p["asset_id"] is not None:
                print(f"删除远端旧资产：{p['name']}", flush=True)
                pub.delete_asset(p["asset_id"])
            print(f"开始上传：{p['name']}", flush=True)
            pub.upload_file(release["id"], local_files[p["name"]])

        # 本地 release/SHA256SUMS.txt 同步（仅 apply 才写）
        (ROOT / "release" / SUMS_NAME).write_bytes(sums_bytes)

        # 最后才撤草稿
        if release.get("draft"):
            pub._api("PATCH", f"/releases/{release['id']}", json={"draft": False}).raise_for_status()
            print(f"已撤草稿并正式发布：{tag}")
        else:
            print(f"{tag} 本已发布（draft=false），无需改状态")

        # 复核最终资产列表
        final_rel = pub.get_release(tag)
        final_names = sorted(a["name"] for a in (final_rel or {}).get("assets", []))
        print("最终远端资产：" + "、".join(final_names))
        missing = set(local_files) - set(final_names)
        if missing:
            raise SystemExit(f"复核失败，仍缺资产：{sorted(missing)}")
        return 0
    finally:
        tmpdir_ctx.cleanup()
        pub.close()


if __name__ == "__main__":
    sys.exit(main())
